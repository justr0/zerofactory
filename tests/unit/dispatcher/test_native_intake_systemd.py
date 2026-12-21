import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from dispatcher import native_intake_keeper as startup
from dispatcher import native_intake_systemd as keeper

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")

_UNIT = "zerofactory-native-intake-0123456789abcdef0123456789abcdef.service"
_BOOT = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
_INCARNATION = "0123456789abcdef0123456789abcdef"
_START = [
    "/usr/bin/systemd-run",
    "--user",
    "--collect",
    f"--unit={_UNIT}",
    "--job-mode=fail",
    "--property=Type=notify",
    "--property=NotifyAccess=main",
    "--property=TimeoutStartSec=8s",
    "--property=Delegate=yes",
    "--property=KillMode=process",
    "--expand-environment=no",
    "--",
]


def test_runner_launch_preserves_literal_arguments_and_isolates_environment(
    tmp_path, monkeypatch
):
    cwd = tmp_path / 'working %n %% %Q="${HOME}"\\\n '
    cwd.mkdir()
    args = ["", "two words", "${HOME}", "%n", "%%", "%Q", ";", '"\n\\', "--"]
    command = [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import json, os, sys; "
        "print(json.dumps([os.getcwd(), sys.argv[1:], dict(os.environ)]))",
        *args,
    ]
    environment = {
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "VALUE": 'prefix=$HOME %Q %%\n"\\',
        "XDG_RUNTIME_DIR": "/runner-only",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/runner-only/bus",
    }
    real_run = subprocess.run
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/dispatcher/runtime")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dispatcher/bus")
    monkeypatch.setenv("LD_PRELOAD", "/do-not-forward.so")
    monkeypatch.setenv("SYSTEMD_BUS_ADDRESS", "unix:path=/do-not-forward")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")
    launches = []

    def systemd(argv, **kwargs):
        options = argv[: argv.index("--")]
        assert options == [
            "/usr/bin/systemd-run",
            "--user",
            "--quiet",
            "--no-ask-password",
            "--collect",
            f"--unit=zerofactory-native-runner-{_INCARNATION}.service",
            "--description=ZeroFactory native runner",
            "--job-mode=fail",
            "--property=Type=exec",
            "--property=Restart=no",
            "--property=KillMode=control-group",
            "--property=TimeoutStartSec=8s",
            "--property=UMask=0077",
            "--property=StandardOutput=null",
            "--property=StandardError=null",
            "--expand-environment=no",
        ]
        assert kwargs["env"] == _local_manager_environment()
        program = argv[len(options) + 1 :]
        assert program[0] == "/usr/bin/env"
        result = real_run(
            program,
            env={"SERVICE_MANAGER_VALUE": "do-not-forward"},
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        assert json.loads(result.stdout) == [str(cwd.resolve()), args, environment]
        launches.append(options)

    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    keeper.launch_runner(_INCARNATION, command, cwd=cwd, environment=environment)
    assert len(launches) == 1


def _local_manager_environment():
    runtime = f"/run/user/{os.geteuid()}"
    return {
        "LANG": "C",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }


def test_runner_launch_uses_local_manager_without_a_session(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    def systemd(argv, *, env, **kwargs):
        assert env == _local_manager_environment()

    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    keeper.launch_runner(_INCARNATION, ["/usr/bin/true"], cwd=tmp_path, environment={})


@pytest.mark.parametrize(
    ("incarnation", "command", "cwd", "environment"),
    [
        (_INCARNATION.upper(), ["/usr/bin/true"], Path("/safe"), {}),
        (_INCARNATION + "\n", ["/usr/bin/true"], Path("/safe"), {}),
        (_INCARNATION + ".service", ["/usr/bin/true"], Path("/safe"), {}),
        (_INCARNATION, ["--help"], Path("/safe"), {}),
        (_INCARNATION, ["/dir=other/run"], Path("/safe"), {}),
        (_INCARNATION, ["/usr/bin/true"], Path("relative"), {}),
        (_INCARNATION, ["/usr/bin/true", "nul\0byte"], Path("/safe"), {}),
        (_INCARNATION, ["/usr/bin/true"], Path("/safe"), {"NAME=BAD": "1"}),
    ],
)
def test_invalid_runner_launch_never_contacts_manager(
    monkeypatch, incarnation, command, cwd, environment
):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid launch reached the user systemd manager")

    monkeypatch.setattr(keeper.subprocess, "run", unexpected)
    with pytest.raises(keeper.LaneRefused, match="invalid"):
        keeper.launch_runner(incarnation, command, cwd=cwd, environment=environment)


@pytest.mark.parametrize(
    ("failure", "error", "message"),
    [
        pytest.param(
            FileNotFoundError(),
            keeper.LaneRefused,
            "cannot execute systemd-run",
            id="client-missing",
        ),
        pytest.param(
            subprocess.CalledProcessError(1, "/usr/bin/systemd-run"),
            keeper.RunnerLaunchUnconfirmed,
            "cannot confirm native runner start",
            id="manager-unavailable",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1, "/usr/bin/systemd-run", stderr=b"Unit already exists"
            ),
            keeper.RunnerLaunchUnconfirmed,
            "cannot confirm native runner start",
            id="foreign-unit",
        ),
        pytest.param(
            subprocess.TimeoutExpired("/usr/bin/systemd-run", 10),
            keeper.RunnerLaunchUnconfirmed,
            "cannot confirm native runner start",
            id="unconfirmed-acceptance",
        ),
    ],
)
def test_runner_launch_does_not_retry_or_mutate_a_unit_after_failure(
    tmp_path, monkeypatch, failure, error, message
):
    launches = []

    def systemd(argv, *, check, stdin, stdout, stderr, timeout, **kwargs):
        assert check and 0 < timeout <= 10
        assert stdin == stdout == stderr == subprocess.DEVNULL
        launches.append(argv[0])
        raise failure

    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    with pytest.raises(error, match=message) as refused:
        keeper.launch_runner(
            _INCARNATION, ["/usr/bin/true"], cwd=tmp_path, environment={}
        )
    assert type(refused.value) is error
    assert launches == ["/usr/bin/systemd-run"]


@pytest.mark.parametrize(
    "stdout",
    [
        "systemd 258 (258.1-1)\n+PAM +AUDIT\n",
        "systemd 259.3 (259.3-2~deb12u1)\n",
        "systemd 260~rc1 (v260-rc1)\n",
    ],
)
def test_provision_support_checks_literal_argv_without_starting_a_unit(
    monkeypatch, stdout
):
    def systemd(argv, *, check, **kwargs):
        assert argv == [
            "/usr/bin/systemd-run",
            "--expand-environment=no",
            "--job-mode=fail",
            "--version",
        ]
        assert check
        return SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    keeper.require_provision_support()


@pytest.mark.parametrize(
    "result",
    [
        "systemd 253.99 (253.99-1)\n",
        "systemd 254 (254.1-1)\n",
        "systemd 257.99 (257.99-1)\n",
        "",
        "warning\nsystemd 258\n",
        "systemd 258oops\n",
        "systemd 258.not-a-version\n",
        pytest.param("systemd " + "9" * 5_000, id="overlong-version"),
        FileNotFoundError(),
        subprocess.CalledProcessError(1, "/usr/bin/systemd-run"),
        subprocess.TimeoutExpired("/usr/bin/systemd-run", 10),
    ],
)
def test_provision_support_refuses_without_positive_capability_evidence(
    monkeypatch, result
):
    def systemd(argv, **kwargs):
        assert argv == [
            "/usr/bin/systemd-run",
            "--expand-environment=no",
            "--job-mode=fail",
            "--version",
        ]
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(stdout=result)

    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    with pytest.raises(keeper.LaneRefused, match="requires systemd-run 258 or newer"):
        keeper.require_provision_support()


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
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/elsewhere/user")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/elsewhere/bus")
    monkeypatch.setenv("SYSTEMD_BUS_ADDRESS", "unix:path=/elsewhere/systemd")
    monkeypatch.setattr(
        keeper,
        "_HELPER",
        tmp_path / "original release/dispatcher/native_intake_keeper.py",
    )
    job = tmp_path / "job directory"
    job.mkdir(mode=0o700)
    info = job.stat()
    job_id = info.st_dev, info.st_ino
    command = [
        "/usr/bin/python3",
        "-I",
        "-S",
        str(keeper._HELPER),
        os.fsencode(job).hex(),
        *map(str, job_id),
    ]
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
            "Type": "notify",
            "CollectMode": "inactive-or-failed",
            "Restart": "no",
            "KillMode": "process",
        },
        active=False,
        launches=[],
        start_error=False,
        publish=True,
        after_start=None,
        after_show=None,
        execstart=[[command[0], command, ["no-env-expand"], 0, 0, 0, 0, 0, 0, 0]],
        expected_start=[*_START, *command],
        job=job,
        launch=job / keeper.LAUNCH_RECEIPT,
        service=service,
        child=child,
        boot=_BOOT,
        process_start=4567,
        fdinfo=proc / "self/fdinfo",
    )

    def process(start, *, pid="1234"):
        state.fields["MainPID"] = pid
        state.process_start = start
        state.process = directory = proc / pid
        if not directory.exists():
            directory.mkdir()
            (directory / "exe").symlink_to("/usr/bin/python3")
            (directory / "cgroup").write_text(f"0::{group}\n")
            _write_cmdline(directory, command)
        (directory / "stat").write_text(
            f"{pid} (python3) S" + " 0" * 18 + f" {start}\n"
        )
        _controls(service, pid=f"{pid}\n", populated=1)

    state.replace_process = process
    process(state.process_start)

    def systemd(argv, *, env, **kwargs):
        assert env == _local_manager_environment()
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
        if state.publish:
            job_hex, device, inode = argv[-3:]
            startup._publish(
                os.fsdecode(bytes.fromhex(job_hex)),
                int(device),
                int(inode),
                startup._receipt(
                    state.fields["InvocationID"],
                    int(state.fields["MainPID"]),
                    state.process_start,
                ),
            )
        if state.after_start is not None:
            state.after_start()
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
    monkeypatch.setattr(keeper, "boot_id", lambda: state.boot)
    monkeypatch.setattr(keeper.subprocess, "run", systemd)
    state.job_fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield state
    finally:
        os.close(state.job_fd)


def _write_cmdline(process, command):
    (process / "cmdline").write_bytes(b"\0".join(map(os.fsencode, command)) + b"\0")


def test_provision_starts_only_a_proven_absent_unit(host):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert binding["cgroup"] == str(host.child)
    keeper.verify(_UNIT, json.loads(json.dumps(binding)))
    assert host.launches == [host.expected_start]


@pytest.mark.parametrize("changed", ["invocation", "pid", "process_start"])
def test_replacement_before_first_post_start_snapshot_is_not_adopted(host, changed):
    def replace():
        # The original finished startup. The replacement can satisfy every
        # check against a fresh snapshot, but not the original launch receipt.
        if changed == "invocation":
            host.fields["InvocationID"] = "c" * 32
        elif changed == "pid":
            host.replace_process(host.process_start, pid="2345")
        else:
            host.replace_process(5678)

    host.after_start = replace
    with pytest.raises(keeper.LaneRefused, match="launch receipt does not match"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert not host.child.exists()
    assert json.loads(host.launch.read_bytes()) == {
        "invocation_id": "b" * 32,
        "main_pid": 1234,
        "main_pid_start": 4567,
    }


def test_success_without_launch_receipt_never_creates_child(host):
    host.publish = False
    with pytest.raises(keeper.LaneRefused, match="cannot open.*launch receipt"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert not host.child.exists()


def test_startup_notifies_only_after_syncing_its_own_launch_receipt(
    tmp_path, monkeypatch
):
    job = tmp_path / "private-job"
    job.mkdir(mode=0o700)
    info = job.stat()
    invocation = "e" * 32
    monkeypatch.setattr(
        startup.sys,
        "argv",
        ["keeper", os.fsencode(job).hex(), str(info.st_dev), str(info.st_ino)],
    )
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setenv("NOTIFY_SOCKET", "@test-keeper")
    fsync = os.fsync
    trace = []

    def sync(fd):
        fsync(fd)
        trace.append(("fsync", os.fstat(fd).st_ino))

    def ready(message, address):
        trace.append(("notify", message, address))

    @contextmanager
    def socket(family, kind):
        yield SimpleNamespace(sendto=ready)

    def idle():
        raise SystemExit

    monkeypatch.setattr(startup.os, "fsync", sync)
    monkeypatch.setattr(startup.socket, "socket", socket)
    monkeypatch.setattr(startup.signal, "pause", idle)
    with pytest.raises(SystemExit):
        startup._main()

    launch = job / keeper.LAUNCH_RECEIPT
    assert trace == [
        ("fsync", launch.stat().st_ino),
        ("fsync", info.st_ino),
        ("notify", b"READY=1", b"\0test-keeper"),
    ]
    assert json.loads(launch.read_bytes()) == {
        "invocation_id": invocation,
        "main_pid": os.getpid(),
        "main_pid_start": int(
            Path("/proc/self/stat").read_bytes().rpartition(b")")[2].split()[19]
        ),
    }


def test_same_job_cannot_republish_launch_evidence(host):
    keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    contents = host.launch.read_bytes()
    info = host.job.stat()
    with pytest.raises(FileExistsError):
        startup._publish(
            str(host.job),
            info.st_dev,
            info.st_ino,
            startup._receipt("c" * 32, 2345, 5678),
        )
    host.active = False
    with pytest.raises(keeper.LaneRefused, match="launch receipt already exists"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launch.read_bytes() == contents
    assert host.launches == [host.expected_start]


@pytest.mark.parametrize("has_child", [False, True])
def test_exact_looking_preexisting_keeper_is_never_adopted(host, has_child):
    host.active = True
    if has_child:
        host.child.mkdir()
        _controls(host.child)
    with pytest.raises(keeper.LaneRefused, match="unit already exists"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == []
    assert host.child.exists() == has_child


def test_failed_start_cannot_adopt_unit_that_appears_during_start(host):
    host.start_error = True
    with pytest.raises(keeper.LaneRefused, match="cannot start"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    with pytest.raises(keeper.LaneRefused, match="unit already exists"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == [host.expected_start]
    assert not host.child.exists()


def test_invalid_unit_cannot_reach_systemd(host, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid unit reached systemd")

    monkeypatch.setattr(keeper.subprocess, "run", unexpected)
    with pytest.raises(keeper.LaneRefused, match="invalid.*unit name"):
        keeper.provision(_UNIT.upper(), host.job, job_fd=host.job_fd)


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
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == []


def test_unavailable_manager_does_not_mean_absent(host, monkeypatch):
    queries = []

    def unavailable(argv, *, env, **kwargs):
        queries.append(argv[0])
        assert env == _local_manager_environment()
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(keeper.subprocess, "run", unavailable)
    with pytest.raises(keeper.LaneRefused, match="cannot query"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert queries == ["/usr/bin/systemctl"]


def test_same_flattened_command_does_not_prove_exact_execstart(host):
    host.execstart[0][1] = [" ".join(host.execstart[0][1])]
    with pytest.raises(keeper.LaneRefused, match="unexpected ExecStart"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == [host.expected_start]


@pytest.mark.parametrize("directory", ["native-task", "another-task"])
def test_provision_refuses_to_reuse_an_existing_cgroup(host, directory):
    existing = host.service / directory
    existing.mkdir()
    _controls(existing)
    with pytest.raises(keeper.LaneRefused, match="already has a task cgroup|shared"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert existing.is_dir()
    assert host.launches == [host.expected_start]


def test_symlink_ancestor_is_not_followed(host):
    slice_group = host.service.parent
    moved = slice_group.rename(slice_group.with_name("other.slice"))
    slice_group.symlink_to(moved, target_is_directory=True)
    with pytest.raises(keeper.LaneRefused, match="cannot establish"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == [host.expected_start]


@pytest.mark.parametrize(
    "changed", ["invocation", "boot", "inode", "unit", "child", "process_start"]
)
def test_verify_never_recreates_lost_or_changed_keeper(host, changed):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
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
        host.replace_process(host.process_start + 1)
    else:
        host.child.rename(host.service.parent / "previous-child")

    with pytest.raises(keeper.LaneRefused):
        keeper.verify(_UNIT, binding)
    assert host.launches == [host.expected_start]
    if changed == "child":
        assert not host.child.exists()


def _replace_launch(host):
    retired = host.launch.rename(host.job / "retired-launch")
    host.launch.write_bytes(retired.read_bytes())
    host.launch.chmod(0o400)


@pytest.mark.parametrize("legacy", [False, True])
def test_verify_rejects_a_new_receipt_inode_with_identical_bytes(host, legacy):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    if legacy:
        del binding["command"]
    _replace_launch(host)
    with pytest.raises(keeper.LaneRefused, match="keeper identity changed"):
        keeper.verify(_UNIT, binding)


@pytest.mark.parametrize("during_query", [False, True])
def test_provision_refuses_replaced_job_directory_before_start(host, during_query):
    retired = host.job.with_name("retired-job")

    def replace():
        host.job.rename(retired)
        host.job.mkdir(mode=0o700)

    if during_query:
        host.after_show = replace
    else:
        replace()
    with pytest.raises(keeper.LaneRefused, match="job directory identity changed"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert host.launches == []
    assert not host.launch.exists()
    assert not (retired / host.launch.name).exists()
    assert not host.child.exists()


def test_provision_refuses_job_directory_replaced_after_launch(host):
    def replace():
        retired = host.job.rename(host.job.with_name("retired-job"))
        host.job.mkdir(mode=0o700)
        os.link(retired / host.launch.name, host.launch)

    host.after_start = replace
    with pytest.raises(keeper.LaneRefused, match="job directory identity changed"):
        keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert not host.child.exists()


def test_verify_allows_pinned_job_to_have_active_descendants(host):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    (host.child / "existing-writer").mkdir()
    _controls(host.child, populated=1)
    keeper.verify(_UNIT, binding)
    assert host.launches == [host.expected_start]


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


@pytest.mark.parametrize("legacy", [False, True])
def test_verify_and_release_follow_original_keeper_across_roots(
    host, kernel, tmp_path, monkeypatch, legacy
):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    assert binding["command"] == {
        "interpreter": "/usr/bin/python3",
        "helper": str(keeper._HELPER),
    }
    if legacy:
        del binding["command"]
    monkeypatch.setattr(
        keeper, "_HELPER", tmp_path / "new release/dispatcher/native_intake_keeper.py"
    )
    keeper.verify(_UNIT, json.loads(json.dumps(binding)))
    keeper.release(_UNIT, binding)
    assert ("signal", kernel.fd, keeper.signal.SIGTERM, None, 0) in kernel.trace
    assert host.launches == [host.expected_start]


def test_recorded_helper_must_match_even_if_unit_and_process_agree(host):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    argv = host.execstart[0][1]
    argv[3] = "/new-root/dispatcher/native_intake_keeper.py"
    _write_cmdline(host.process, argv)
    with pytest.raises(keeper.LaneRefused, match="unexpected ExecStart"):
        keeper.verify(_UNIT, binding)


def test_invalid_provenance_does_not_fall_back_to_legacy(host):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    binding["command"] = None
    with pytest.raises(keeper.LaneRefused, match="invalid .* command provenance"):
        keeper.verify(_UNIT, binding)


@pytest.mark.parametrize(
    ("index", "value"),
    [
        (0, "/usr/local/bin/python3"),
        (1, "-E"),
        (3, "relative/dispatcher/native_intake_keeper.py"),
        (3, "/elsewhere/../dispatcher/native_intake_keeper.py"),
        (3, "/elsewhere/dispatcher/another_helper.py"),
        (4, "00"),
        (5, "0"),
        (6, "0"),
    ],
)
def test_legacy_binding_only_recovers_helper_from_exact_command(host, index, value):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    del binding["command"]
    argv = host.execstart[0][1]
    argv[index] = value
    host.execstart[0][0] = argv[0]
    _write_cmdline(host.process, argv)
    with pytest.raises(keeper.LaneRefused, match="unexpected ExecStart"):
        keeper.verify(_UNIT, binding)


@pytest.mark.parametrize("legacy", [False, True])
def test_release_refuses_execstart_that_disagrees_with_process(host, kernel, legacy):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    if legacy:
        del binding["command"]
    argv = host.execstart[0][1].copy()
    argv[3] = "/elsewhere/dispatcher/native_intake_keeper.py"
    _write_cmdline(host.process, argv)
    with pytest.raises(keeper.LaneRefused, match="process does not match its unit"):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)


@pytest.mark.parametrize("descendants", [False, True])
def test_release_uses_exact_pidfd_and_waits_for_its_exit(host, kernel, descendants):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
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
    assert host.launches == [host.expected_start]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("changed", ["invocation", "process_start", "child", "unit"])
def test_release_does_not_signal_a_replaced_or_disappeared_keeper(
    host, kernel, changed, legacy
):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    if legacy:
        del binding["command"]
    if changed == "invocation":
        # Change the invocation after the first manager snapshot, keeping its PID.
        host.after_show = lambda: host.fields.update(InvocationID="f" * 32)
    elif changed == "process_start":
        host.replace_process(host.process_start + 1)
    elif changed == "child":
        host.child.rename(host.service.parent / "previous-child")
        host.child.mkdir()
        _controls(host.child)
    else:
        host.active = False
    with pytest.raises(keeper.LaneRefused):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)
    assert host.launches == [host.expected_start]


def test_release_refuses_receipt_replaced_after_open_identity_checks(host, kernel):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    kernel.before_signal = lambda: _replace_launch(host)
    with pytest.raises(keeper.LaneRefused, match="launch receipt does not match"):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)


def test_release_checks_child_path_after_open_identity_checks(host, kernel):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)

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
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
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
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    descendant = host.child / "existing-writer"
    descendant.mkdir()
    _controls(descendant, pid="5678\n", populated=1)
    (host.child / "cgroup.events").write_text(events)
    with pytest.raises(keeper.LaneRefused, match="not quiescent"):
        keeper.release(_UNIT, binding)
    assert not any(op == "signal" for op, *_ in kernel.trace)
    assert descendant.is_dir()


def test_release_refuses_disappearance_at_signal(host, kernel):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    kernel.send_failed = True
    with pytest.raises(keeper.LaneRefused, match="cannot signal exact"):
        keeper.release(_UNIT, binding)
    assert kernel.trace[-1][0] == "signal"


@pytest.mark.parametrize("mask", [None, "POLLNVAL", "POLLERR"])
def test_release_requires_a_positive_exit_notification(host, kernel, mask):
    binding = keeper.provision(_UNIT, host.job, job_fd=host.job_fd)
    kernel.exit_mask = getattr(keeper.select, mask) if mask is not None else 0
    with pytest.raises(keeper.LaneRefused, match="cannot confirm.*exit"):
        keeper.release(_UNIT, binding)
    assert ("signal", kernel.fd, keeper.signal.SIGTERM, None, 0) in kernel.trace
    assert host.launches == [host.expected_start]
