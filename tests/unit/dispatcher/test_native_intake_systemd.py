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
    "--job-mode=fail",
    "--property=Type=exec",
    "--property=Delegate=yes",
    "--property=KillMode=process",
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
    service.mkdir(parents=True)
    _controls(service, pid="1234\n", populated=1)
    proc = tmp_path / "proc"
    (proc / "self/fdinfo").mkdir(parents=True)
    (proc / "self/fd").symlink_to("/proc/self/fd", target_is_directory=True)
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
            "KillMode": "process",
        },
        active=False,
        launches=[],
        start_error=False,
        after_show=None,
        execstart=[
            ["/usr/bin/sleep", ["/usr/bin/sleep", "infinity"], [], 0, 0, 0, 0, 0, 0, 0]
        ],
        service=service,
        child=child,
        boot=_BOOT,
        process_start=4567,
        fdinfo=proc / "self/fdinfo",
    )

    def systemd(argv, **kwargs):
        if argv[0] == "/usr/bin/systemctl":
            assert argv[1:3] == ["--user", "show"]
            fields = state.fields if state.active else {"Id": _UNIT, **keeper._ABSENT}
            output = "".join(f"{key}={value}\n" for key, value in fields.items())
            if state.after_show is not None:
                state.after_show()
            return SimpleNamespace(stdout=output)
        if argv[0] == "/usr/bin/busctl":
            return SimpleNamespace(
                stdout=json.dumps({"type": "a(sasasttttuii)", "data": state.execstart})
            )
        assert argv[0] == "/usr/bin/systemd-run"
        state.launches.append(argv)
        state.active = True
        if state.start_error:
            raise subprocess.CalledProcessError(1, argv)
        return SimpleNamespace(stdout="")

    mkdir = os.mkdir

    def create_group(path, mode=0o777, *, dir_fd=None):
        mkdir(path, mode, dir_fd=dir_fd)
        if path == "native-task" and dir_fd is not None:
            _controls(child)

    monkeypatch.setattr(keeper.os, "mkdir", create_group)
    monkeypatch.setattr(keeper, "_CGROUP_ROOT", root)
    monkeypatch.setattr(keeper, "_PROC", proc)
    monkeypatch.setattr(keeper, "_root_mount", lambda fd: b"10")
    monkeypatch.setattr(keeper, "_mount_id", lambda fd: b"10")
    monkeypatch.setattr(
        keeper, "_verify_process", lambda pid, group: state.process_start
    )
    monkeypatch.setattr(keeper, "boot_id", lambda: state.boot)
    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    return state


def test_provision_starts_only_a_proven_absent_unit(host):
    binding = keeper.provision(_UNIT)
    assert binding["cgroup"] == str(host.child)
    keeper.verify(_UNIT, json.loads(json.dumps(binding)))
    assert host.launches == [_START]


@pytest.mark.parametrize("has_child", [False, True])
def test_exact_looking_preexisting_keeper_is_never_adopted(host, has_child):
    host.active = True
    if has_child:
        host.child.mkdir()
        _controls(host.child)
    with pytest.raises(keeper.LaneRefused, match="unit already exists"):
        keeper.provision(_UNIT)
    assert host.launches == []
    assert host.child.exists() == has_child


def test_failed_start_cannot_adopt_unit_that_appears_during_start(host):
    host.start_error = True
    with pytest.raises(keeper.LaneRefused, match="cannot start"):
        keeper.provision(_UNIT)
    with pytest.raises(keeper.LaneRefused, match="unit already exists"):
        keeper.provision(_UNIT)
    assert host.launches == [_START]
    assert not host.child.exists()


def test_invalid_unit_cannot_reach_systemd(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid unit reached systemd")

    monkeypatch.setattr(keeper.subprocess, "run", unexpected)
    with pytest.raises(keeper.LaneRefused, match="invalid.*unit name"):
        keeper.provision(_UNIT.upper())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Id", "unexpected.service"),
        ("Delegate", "no"),
        ("LoadState", "not-found"),
        ("KillMode", "control-group"),
    ],
)
def test_wrong_or_ambiguous_unit_is_not_adopted_or_replaced(host, field, value):
    host.active = True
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
    assert host.launches == [_START]


@pytest.mark.parametrize("directory", ["native-task", "another-task"])
def test_provision_refuses_to_reuse_an_existing_cgroup(host, directory):
    existing = host.service / directory
    existing.mkdir()
    _controls(existing)
    with pytest.raises(keeper.LaneRefused, match="already has a task cgroup|shared"):
        keeper.provision(_UNIT)
    assert existing.is_dir()
    assert host.launches == [_START]


def test_symlink_ancestor_is_not_followed(host):
    slice_group = host.service.parent
    moved = slice_group.rename(slice_group.with_name("other.slice"))
    slice_group.symlink_to(moved, target_is_directory=True)
    with pytest.raises(keeper.LaneRefused, match="cannot establish"):
        keeper.provision(_UNIT)
    assert host.launches == [_START]


@pytest.mark.parametrize(
    "changed", ["invocation", "boot", "inode", "unit", "child", "process_start"]
)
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
    elif changed == "process_start":
        host.process_start += 1
    else:
        host.child.rename(host.service.parent / "previous-child")

    with pytest.raises(keeper.LaneRefused):
        keeper.verify(_UNIT, binding)
    assert host.launches == [_START]
    if changed == "child":
        assert not host.child.exists()


def test_verify_allows_pinned_job_to_have_active_descendants(host):
    binding = keeper.provision(_UNIT)
    (host.child / "existing-writer").mkdir()
    _controls(host.child, populated=1)
    keeper.verify(_UNIT, binding)
    assert host.launches == [_START]


@pytest.fixture
def kernel(host, monkeypatch):
    if not hasattr(os, "pidfd_open") or not hasattr(keeper.signal, "pidfd_send_signal"):
        pytest.skip("requires Python pidfd APIs")
    state = SimpleNamespace(
        pidfd_pid=1234,
        open_failed=False,
        pre_exited=False,
        send_failed=False,
        before_signal=None,
        exit_mask=keeper.select.POLLIN,
        trace=[],
        fd=None,
    )

    def open_pidfd(pid, flags):
        state.trace.append(("open", pid, flags))
        if state.open_failed:
            raise ProcessLookupError(pid)
        fd = os.open(os.devnull, os.O_RDONLY)
        state.fd = fd
        (host.fdinfo / str(fd)).write_text(f"Pid:\t{state.pidfd_pid}\n")
        return fd

    class Poller:
        def register(self, fd, events):
            state.trace.append(("register", fd, events))

        def poll(self, timeout):
            state.trace.append(("poll", timeout))
            if timeout == 0:
                if state.before_signal is not None:
                    state.before_signal()
                return [(state.fd, keeper.select.POLLIN)] if state.pre_exited else []
            return [(state.fd, state.exit_mask)] if state.exit_mask else []

    def send_signal(fd, sig, info, flags):
        state.trace.append(("signal", fd, sig, info, flags))
        if state.send_failed:
            raise ProcessLookupError(state.pidfd_pid)

    monkeypatch.setattr(keeper.os, "pidfd_open", open_pidfd)
    monkeypatch.setattr(keeper.select, "poll", Poller)
    monkeypatch.setattr(keeper.signal, "pidfd_send_signal", send_signal)
    return state


@pytest.mark.parametrize("descendants", [False, True])
def test_release_uses_exact_pidfd_and_waits_for_its_exit(host, kernel, descendants):
    binding = keeper.provision(_UNIT)
    if descendants:
        (host.child / "empty-descendant").mkdir()
    keeper.release(_UNIT, binding)
    assert kernel.trace == [
        ("open", binding["main_pid"], 0),
        ("register", kernel.fd, keeper.select.POLLIN),
        ("poll", 0),
        ("signal", kernel.fd, keeper.signal.SIGTERM, None, 0),
        ("poll", keeper._RELEASE_TIMEOUT_MS),
    ]
    assert 0 < kernel.trace[-1][1] < 30_000
    with pytest.raises(OSError):
        os.fstat(kernel.fd)
    assert host.child.is_dir()
    assert host.launches == [_START]


@pytest.mark.parametrize("changed", ["invocation", "process_start", "child", "unit"])
def test_release_does_not_signal_a_replaced_or_disappeared_keeper(
    host, kernel, changed
):
    binding = keeper.provision(_UNIT)
    if changed == "invocation":
        # Change the invocation after the first manager snapshot, keeping its PID.
        host.after_show = lambda: host.fields.update(InvocationID="f" * 32)
    elif changed == "process_start":
        host.process_start += 1
    elif changed == "child":
        host.child.rename(host.service.parent / "previous-child")
        host.child.mkdir()
        _controls(host.child)
    else:
        host.active = False
    with pytest.raises(keeper.LaneRefused):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)
    assert host.launches == [_START]


def test_release_checks_child_path_after_open_identity_checks(host, kernel):
    binding = keeper.provision(_UNIT)

    def replace_child():
        host.child.rename(host.service / "previous-child")
        host.child.mkdir()
        _controls(host.child, pid="5678\n", populated=1)

    kernel.before_signal = replace_child
    with pytest.raises(keeper.LaneRefused, match="cgroup changed before release"):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)


@pytest.mark.parametrize("descriptor", ["wrong-pid", "readable", "missing"])
def test_release_refuses_an_unproven_pidfd(host, kernel, descriptor):
    binding = keeper.provision(_UNIT)
    if descriptor == "wrong-pid":
        kernel.pidfd_pid = 4321
    elif descriptor == "readable":
        kernel.pre_exited = True
    else:
        kernel.open_failed = True
    with pytest.raises(keeper.LaneRefused):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)


@pytest.mark.parametrize(
    "events", ["populated 1\nfrozen 0\n", "", "populated 0\npopulated 1\n"]
)
def test_release_refuses_populated_or_ambiguous_descendants(host, kernel, events):
    binding = keeper.provision(_UNIT)
    descendant = host.child / "existing-writer"
    descendant.mkdir()
    _controls(descendant, pid="5678\n", populated=1)
    (host.child / "cgroup.events").write_text(events)
    with pytest.raises(keeper.LaneRefused, match="not quiescent"):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)
    assert descendant.is_dir()


def test_release_refuses_disappearance_at_signal(host, kernel):
    binding = keeper.provision(_UNIT)
    kernel.send_failed = True
    with pytest.raises(keeper.LaneRefused, match="cannot signal exact"):
        keeper.release(_UNIT, binding)
    assert kernel.trace[-1][0] == "signal"


@pytest.mark.parametrize("mask", [None, "POLLNVAL", "POLLERR"])
def test_release_requires_a_positive_exit_notification(host, kernel, mask):
    binding = keeper.provision(_UNIT)
    kernel.exit_mask = getattr(keeper.select, mask) if mask is not None else 0
    with pytest.raises(keeper.LaneRefused, match="cannot confirm.*exit"):
        keeper.release(_UNIT, binding)
    assert ("signal", kernel.fd, keeper.signal.SIGTERM, None, 0) in kernel.trace
    assert host.launches == [_START]
