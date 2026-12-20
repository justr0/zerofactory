import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dispatcher import native_intake_systemd as keeper

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")

_UNIT = "zerofactory-native-intake-0123456789abcdef0123456789abcdef.service"
_BOOT = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
_START = [
    "/usr/bin/systemd-run",
    "--user",
    "--collect",
    f"--unit={_UNIT}",
    "--property=Type=exec",
    "--property=Delegate=yes",
    "/usr/bin/sleep",
    "infinity",
]


def _controls(path: Path, *, pid: str = "", populated: int = 0) -> None:
    (path / "cgroup.type").write_text("domain\n")
    (path / "cgroup.procs").write_text(pid)
    (path / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    uid = os.geteuid()
    group = f"/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{_UNIT}"
    service = root / group[1:]
    child = service / "native-task"
    child.mkdir(parents=True)
    _controls(service, pid="1234\n", populated=1)
    _controls(child)
    state = SimpleNamespace(
        fields={
            "Id": _UNIT,
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "Transient": "yes",
            "Delegate": "yes",
            "MainPID": "1234",
            "ControlGroup": group,
            "InvocationID": "b" * 32,
            "Type": "exec",
            "CollectMode": "inactive-or-failed",
            "Restart": "no",
        },
        active=True,
        launches=[],
        execstart=[
            ["/usr/bin/sleep", ["/usr/bin/sleep", "infinity"], [], 0, 0, 0, 0, 0, 0, 0]
        ],
        service=service,
        child=child,
        boot=_BOOT,
    )

    def systemd(argv, **kwargs):
        if argv[0] == "/usr/bin/systemctl":
            fields = state.fields if state.active else {"Id": _UNIT, **keeper._ABSENT}
            return SimpleNamespace(
                stdout="".join(f"{key}={value}\n" for key, value in fields.items())
            )
        if argv[0] == "/usr/bin/busctl":
            return SimpleNamespace(
                stdout=json.dumps({"type": "a(sasasttttuii)", "data": state.execstart})
            )
        assert argv[0] == "/usr/bin/systemd-run"
        state.launches.append(argv)
        state.active = True
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(keeper, "_CGROUP_ROOT", root)
    monkeypatch.setattr(keeper, "_root_mount", lambda fd: b"10")
    monkeypatch.setattr(keeper, "_mount_id", lambda fd: b"10")
    monkeypatch.setattr(keeper, "_verify_process", lambda pid, group: None)
    monkeypatch.setattr(keeper, "boot_id", lambda: state.boot)
    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    return state


def test_provision_starts_only_a_proven_absent_unit(host):
    host.active = False
    binding = keeper.provision(_UNIT)
    assert binding["cgroup"] == str(host.child)
    assert host.launches == [_START]
    assert keeper.provision(_UNIT, start=False) == binding
    keeper.verify(_UNIT, json.loads(json.dumps(binding)))
    assert host.launches == [_START]


def test_active_keeper_adoption_creates_virgin_child(host, monkeypatch):
    host.child.rename(host.service.parent / "unused-child")
    mkdir = os.mkdir

    def create_group(path, mode=0o777, *, dir_fd=None):
        mkdir(path, mode, dir_fd=dir_fd)
        if path == "native-task" and dir_fd is not None:
            _controls(host.child)

    monkeypatch.setattr(keeper.os, "mkdir", create_group)
    binding = keeper.provision(_UNIT, start=False)
    assert binding["cgroup"] == str(host.child)
    keeper.verify(_UNIT, binding)
    assert host.launches == []


def test_recover_missing_keeper_refuses_without_starting(host):
    host.active = False
    with pytest.raises(keeper.LaneRefused, match="unit is absent"):
        keeper.provision(_UNIT, start=False)
    assert host.launches == []


def test_invalid_unit_cannot_reach_systemd(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid unit reached systemd")

    monkeypatch.setattr(keeper.subprocess, "run", unexpected)
    with pytest.raises(keeper.LaneRefused, match="invalid.*unit name"):
        keeper.provision(_UNIT.upper())


@pytest.mark.parametrize(
    ("field", "value"),
    [("Id", "unexpected.service"), ("Delegate", "no"), ("LoadState", "not-found")],
)
def test_wrong_or_ambiguous_unit_is_not_adopted_or_replaced(host, field, value):
    host.fields[field] = value
    with pytest.raises(keeper.LaneRefused):
        keeper.provision(_UNIT)
    assert host.launches == []


def test_unavailable_manager_does_not_mean_absent(host, monkeypatch):
    def unavailable(argv, **kwargs):
        if argv[0] == "/usr/bin/systemd-run":
            pytest.fail("attempted start without proving absence")
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(keeper.subprocess, "run", unavailable)
    with pytest.raises(keeper.LaneRefused, match="cannot query"):
        keeper.provision(_UNIT)


def test_same_flattened_command_does_not_prove_exact_execstart(host):
    host.execstart[0][1] = ["/usr/bin/sleep infinity"]
    with pytest.raises(keeper.LaneRefused, match="unexpected ExecStart"):
        keeper.provision(_UNIT)
    assert host.launches == []


@pytest.mark.parametrize("occupied", ["descendant", "populated", "shared"])
def test_unpinned_child_or_shared_service_is_not_adopted(host, occupied):
    if occupied == "descendant":
        (host.child / "existing-writer").mkdir()
    elif occupied == "populated":
        _controls(host.child, populated=1)
    else:
        (host.service / "another-task").mkdir()
    with pytest.raises(keeper.LaneRefused, match="not empty or dedicated|shared"):
        keeper.provision(_UNIT)
    assert host.launches == []


def test_symlink_ancestor_is_not_followed(host):
    slice_group = host.service.parent
    moved = slice_group.rename(slice_group.with_name("other.slice"))
    slice_group.symlink_to(moved, target_is_directory=True)
    with pytest.raises(keeper.LaneRefused, match="cannot establish"):
        keeper.provision(_UNIT)
    assert host.launches == []


@pytest.mark.parametrize("changed", ["invocation", "boot", "inode", "unit", "child"])
def test_verify_never_recreates_lost_or_changed_keeper(host, changed):
    binding = keeper.provision(_UNIT)
    if changed == "invocation":
        host.fields["InvocationID"] = "c" * 32
    elif changed == "boot":
        host.boot = "d47ac10b-58cc-4372-a567-0e02b2c3d479"
    elif changed == "inode":
        host.child.rename(host.service.parent / "previous-child")
        host.child.mkdir()
        _controls(host.child)
    elif changed == "unit":
        host.active = False
    else:
        host.child.rename(host.service.parent / "previous-child")

    with pytest.raises(keeper.LaneRefused):
        keeper.verify(_UNIT, binding)
    assert host.launches == []
    if changed == "child":
        assert not host.child.exists()


def test_verify_allows_pinned_job_to_have_active_descendants(host):
    binding = keeper.provision(_UNIT)
    (host.child / "existing-writer").mkdir()
    _controls(host.child, populated=1)
    keeper.verify(_UNIT, binding)
    assert host.launches == []
