"""Launch native services and pin keeper cgroups with the local user manager."""

from __future__ import annotations

import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

from .native_intake_keeper import (
    _INVOCATION,
    LAUNCH_RECEIPT,
    _check_job,
    _process_start,
    _receipt,
)

if __package__ == "dispatcher":
    from native_broker_registry import LaneRefused
else:
    from ..native_broker_registry import LaneRefused

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC = Path("/proc")
_UNIT = re.compile(r"zerofactory-native-intake-[0-9a-f]{32}\.service")
_RUNNER_ID = re.compile(r"[0-9a-f]{32}")
_BOOT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CHILD = "native-task"
_PYTHON = "/usr/bin/python3"
_SYSTEMD_RUN = "/usr/bin/systemd-run"
_LITERAL_ARGS = "--expand-environment=no"
_FAIL_JOB_MODE = "--job-mode=fail"
_MIN_SYSTEMD_RUN_VERSION = 258
_HELPER_NAME = "native_intake_keeper.py"
_HELPER = Path(__file__).resolve().with_name(_HELPER_NAME)
_RELEASE_TIMEOUT_MS = 5_000
_ABSENT = {
    "LoadState": "not-found",
    "ActiveState": "inactive",
    "SubState": "dead",
    "Transient": "no",
    "Delegate": "no",
    "MainPID": "0",
    "ControlGroup": "",
    "InvocationID": "",
    "Type": "",
    "CollectMode": "inactive",
    "Restart": "no",
    "KillMode": "control-group",
}
_ACTIVE = {
    "LoadState": "loaded",
    "ActiveState": "active",
    "SubState": "running",
    "Transient": "yes",
    "Delegate": "yes",
    "Type": "notify",
    "CollectMode": "inactive-or-failed",
    "Restart": "no",
    "KillMode": "process",
}
_PROPERTIES = ",".join(("Id", *_ABSENT))


class RunnerLaunchUnconfirmed(LaneRefused):
    """The manager may already have accepted the start request."""


def _manager_env() -> dict[str, str]:
    # Use the local manager's private socket and its canonical user bus, not
    # the dispatcher or runner session's potentially different endpoints.
    runtime = f"/run/user/{os.geteuid()}"
    return {
        "LANG": "C",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }


def launch_runner(
    incarnation: str, command: list[str], *, cwd: Path, environment: dict[str, str]
) -> None:
    """Request one detached start; the lane must still prove runner ownership.

    The caller must supply only public argv and environment values: systemd
    includes them in the transient unit's runtime definition until collection.
    """
    if not isinstance(incarnation, str) or not _RUNNER_ID.fullmatch(incarnation):
        raise LaneRefused("invalid native runner incarnation")
    # GNU env treats a token containing '=' as an assignment until the first
    # command token. An absolute executable also avoids PATH lookup.
    if not command or not command[0].startswith("/") or "=" in command[0]:
        raise LaneRefused("invalid native runner executable")
    if not cwd.is_absolute():
        raise LaneRefused("invalid native runner directory")
    if any(not name or "=" in name for name in environment):
        raise LaneRefused("invalid native runner environment")

    # StartTransientUnit is create-only. Do not query then start an existing
    # unit, retry a timed-out request, or stop anything with this name.
    # The D-Bus ExecStartEx argv is literal; systemd itself escapes '%' when
    # writing its unit file. Pass cwd as argv too, not as a unit-file setting.
    argv = [
        _SYSTEMD_RUN,
        "--user",
        "--quiet",
        "--no-ask-password",
        "--collect",
        f"--unit=zerofactory-native-runner-{incarnation}.service",
        "--description=ZeroFactory native runner",
        _FAIL_JOB_MODE,
        "--property=Type=exec",
        "--property=Restart=no",
        "--property=KillMode=control-group",
        "--property=TimeoutStartSec=8s",
        "--property=UMask=0077",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        _LITERAL_ARGS,
        "--",
        "/usr/bin/env",
        "-i",
        "--chdir",
        str(cwd),
        "--",
        *(f"{name}={value}" for name, value in environment.items()),
        *command,
    ]
    if any("\0" in argument for argument in argv):
        raise LaneRefused("invalid NUL in native runner launch arguments")
    try:
        subprocess.run(
            argv,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            env=_manager_env(),
        )
    except (FileNotFoundError, PermissionError):
        raise LaneRefused("cannot execute systemd-run for native runner") from None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        # A timeout/disconnect can follow manager acceptance. Surface uncertainty
        # without echoing a command line or attempting to compensate for it.
        raise RunnerLaunchUnconfirmed(
            "cannot confirm native runner start with user systemd"
        ) from None


def boot_id() -> str:
    try:
        value = (_PROC / "sys/kernel/random/boot_id").read_text("ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise LaneRefused("cannot read the host boot ID") from exc
    if not _BOOT.fullmatch(value) or not value.strip("0-"):
        raise LaneRefused("invalid host boot ID")
    return value


def _validate_unit(unit: str) -> None:
    if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
        raise LaneRefused("invalid native intake keeper unit name")


def _query(argv: list[str], operation: str) -> str:
    try:
        result = subprocess.run(
            argv,
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
            env=_manager_env(),
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise LaneRefused(f"cannot {operation} native intake keeper") from exc
    return result.stdout


def require_provision_support() -> None:
    """Check keeper launch options locally, without contacting the manager."""
    refusal = (
        f"native intake requires systemd-run {_MIN_SYSTEMD_RUN_VERSION} or newer "
        f"with {_LITERAL_ARGS} and {_FAIL_JOB_MODE} support"
    )
    try:
        # Parse the required flags before the early-exit --version option.
        output = _query(
            [_SYSTEMD_RUN, _LITERAL_ARGS, _FAIL_JOB_MODE, "--version"],
            "check support for",
        )
    except LaneRefused as exc:
        raise LaneRefused(refusal) from exc
    version = re.match(
        r"systemd ([0-9]{1,9})(?:\.[0-9]+)*(?:[-~][A-Za-z0-9][A-Za-z0-9._+~-]*)?"
        r"(?=[ \t\r\n]|\Z)",
        output,
    )
    if version is None or int(version[1]) < _MIN_SYSTEMD_RUN_VERSION:
        raise LaneRefused(refusal)


def _show(unit: str) -> dict[str, str] | None:
    output = _query(
        [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--no-pager",
            f"--property={_PROPERTIES}",
            "--",
            unit,
        ],
        "query",
    )
    fields = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise LaneRefused("ambiguous native intake keeper properties")
        fields[key] = value
    if fields.pop("Id", None) != unit or fields.keys() != _ABSENT.keys():
        raise LaneRefused("ambiguous native intake keeper properties")
    if fields == _ABSENT:
        return None
    if any(fields[key] != value for key, value in _ACTIVE.items()):
        raise LaneRefused("unit is not the intended active delegated intake keeper")
    return fields


def _command(helper: str, job_dir: Path, job_id: list[int]) -> list[str]:
    return [_PYTHON, "-I", "-S", helper, os.fsencode(job_dir).hex(), *map(str, job_id)]


def _verify_exec(
    unit: str, job_dir: Path, job_id: list[int], helper: str | None
) -> list[str]:
    # systemctl's textual ExecStart flattens argv, conflating distinct argument lists.
    label = unit.replace("-", "_2d").replace(".", "_2e")
    output = _query(
        [
            "/usr/bin/busctl",
            "--user",
            "--json=short",
            "get-property",
            "org.freedesktop.systemd1",
            f"/org/freedesktop/systemd1/unit/{label}",
            "org.freedesktop.systemd1.Service",
            "ExecStartEx",
        ],
        "inspect ExecStart for",
    )
    try:
        prop = json.loads(output)
        (entry,) = prop["data"]
        if (
            prop["type"] == "a(sasasttttuii)"
            and isinstance(entry, list)
            and len(entry) == 10
        ):
            argv = entry[1]
            # Legacy bindings have no command provenance. Only the helper path
            # can come from ExecStart; the rest must match the known command.
            # The caller still has to prove the exact durable keeper identity.
            candidate = argv[3] if helper is None and isinstance(argv, list) else helper
            if isinstance(candidate, str):
                path = PurePosixPath(candidate)
                if (
                    path.root == "/"
                    and path.name == _HELPER_NAME
                    and str(path) == candidate
                    and ".." not in path.parts
                    and "\0" not in candidate
                ):
                    command = _command(candidate, job_dir, job_id)
                    if entry[:3] == [_PYTHON, command, ["no-env-expand"]]:
                        return command
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    raise LaneRefused("native intake keeper has unexpected ExecStart")


def _read_at(directory: int, name: str) -> bytes:
    with open(
        name,
        "rb",
        opener=lambda path, flags: os.open(
            path, flags | os.O_NOFOLLOW, dir_fd=directory
        ),
    ) as stream:
        return stream.read()


def _identity(fd: int) -> list[int]:
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _mount_id(fd: int) -> bytes:
    for line in (_PROC / f"self/fdinfo/{fd}").read_bytes().splitlines():
        if line.startswith(b"mnt_id:\t"):
            return line.removeprefix(b"mnt_id:\t")
    raise LaneRefused("cannot identify native intake cgroup mount")


def _root_mount(fd: int) -> bytes:
    mount = _mount_id(fd)
    location = [b"/", os.fsencode(_CGROUP_ROOT)]
    for line in (_PROC / "self/mountinfo").read_bytes().splitlines():
        if line.startswith(mount + b" "):
            fixed, _, filesystem = line.partition(b" - ")
            if fixed.split()[3:5] == location and filesystem.startswith(b"cgroup2 "):
                return mount
            break
    raise LaneRefused("native intake requires the host cgroup-v2 mount")


def _subdirs(directory: int) -> set[str]:
    with os.scandir(directory) as entries:
        return {
            entry.name
            for entry in entries
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False)
        }


def _open_dir(stack: ExitStack, name: str | Path, *, at: int | None = None) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
    stack.callback(os.close, fd)
    return fd


def _cgroup_parts(unit: str, cgroup: str) -> tuple[str, ...]:
    uid = os.geteuid()
    anchor = ("user.slice", f"user-{uid}.slice", f"user@{uid}.service")
    path = PurePosixPath(cgroup)
    if (
        str(path) != cgroup
        or "\0" in cgroup
        or path.parts[:4] != ("/", *anchor)
        or path.name != unit
        or any(not part.endswith(".slice") for part in path.parts[4:-1])
    ):
        raise LaneRefused("keeper cgroup escapes the local user manager")
    return path.parts[1:]


def _verify_process(pid: int, cgroup: str, command: list[str]) -> int:
    with ExitStack() as stack:
        process = _open_dir(stack, _PROC / str(pid))
        try:
            start = _process_start(_read_at(process, "stat"), pid)
        except ValueError as exc:
            raise LaneRefused(str(exc)) from exc
        cmdline = b"\0".join(map(os.fsencode, command)) + b"\0"
        if (
            _read_at(process, "cgroup").splitlines() != [os.fsencode(f"0::{cgroup}")]
            or _read_at(process, "cmdline") != cmdline
            or not os.path.samestat(os.stat("exe", dir_fd=process), os.stat(command[0]))
        ):
            raise LaneRefused("native intake keeper process does not match its unit")
        return start


def _open_job(stack: ExitStack, path: Path) -> int:
    fd = _open_dir(stack, path)
    _check_job_path(path, fd)
    return fd


def _check_job_path(path: Path, fd: int) -> os.stat_result:
    try:
        info = os.fstat(fd)
        _check_job(info)
        if path.resolve(strict=True) == path and os.path.samestat(path.lstat(), info):
            return info
    except (OSError, ValueError) as exc:
        raise LaneRefused("cannot pin native intake keeper job directory") from exc
    raise LaneRefused("native intake keeper job directory identity changed")


class _Launch:
    def __init__(self, stack: ExitStack, path: Path, job: int):
        self.path, self.job = path, job
        try:
            self.fd = os.open(
                LAUNCH_RECEIPT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=job
            )
        except OSError as exc:
            raise LaneRefused(
                "cannot open native intake keeper launch receipt"
            ) from exc
        stack.callback(os.close, self.fd)

    def check(self, contents: bytes) -> None:
        _check_job_path(self.path, self.job)
        info = os.fstat(self.fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o400
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or not os.path.samestat(
                info, os.stat(LAUNCH_RECEIPT, dir_fd=self.job, follow_symlinks=False)
            )
            or os.pread(self.fd, len(contents) + 1, 0) != contents
        ):
            raise LaneRefused(
                "native intake keeper launch receipt does not match its process"
            )


def _unpopulated(child: int) -> bool:
    # cgroup v2's populated field covers all descendants, not just this directory.
    return [
        line
        for line in _read_at(child, "cgroup.events").splitlines()
        if line.startswith(b"populated ")
    ] == [b"populated 0"]


@contextmanager
def _cgroup_error():
    try:
        yield
    except OSError as exc:
        raise LaneRefused(
            "cannot establish native intake keeper cgroup identity"
        ) from exc


@contextmanager
def _inspect(
    unit: str,
    fields: dict[str, str],
    boot: str,
    launch: _Launch,
    *,
    bind: bool,
    helper: str | None,
):
    pid_text = fields["MainPID"]
    invocation = fields["InvocationID"]
    group = fields["ControlGroup"]
    if (
        not re.fullmatch(r"[1-9][0-9]{0,9}", pid_text)
        or not _INVOCATION.fullmatch(invocation)
        or not invocation.strip("0")
    ):
        raise LaneRefused("native intake keeper has no proven process or invocation")
    pid = int(pid_text)
    processes = [pid_text.encode("ascii")]
    parts = _cgroup_parts(unit, group)
    job_id = _identity(launch.job)
    command = _verify_exec(unit, launch.path, job_id, helper)
    with _cgroup_error(), ExitStack() as stack:
        parent = _open_dir(stack, _CGROUP_ROOT)
        mount = _root_mount(parent)
        for part in parts:
            parent = _open_dir(stack, part, at=parent)
            if _mount_id(parent) != mount:
                raise LaneRefused("keeper cgroup crosses a mount boundary")
        path = _CGROUP_ROOT.joinpath(*parts)
        if (
            _read_at(parent, "cgroup.type").strip() != b"domain"
            or _read_at(parent, "cgroup.procs").split() != processes
        ):
            raise LaneRefused("native intake keeper does not have a dedicated cgroup")
        children = _subdirs(parent)
        if children - {_CHILD}:
            raise LaneRefused("native intake keeper cgroup is shared")
        if bind:
            if children:
                raise LaneRefused("new native intake keeper already has a task cgroup")
            start = _verify_process(pid, group, command)
            if _show(unit) != fields:
                raise LaneRefused("native intake keeper changed before cgroup creation")
            launch.check(_receipt(invocation, pid, start))
            os.mkdir(_CHILD, dir_fd=parent)
        child = _open_dir(stack, _CHILD, at=parent)
        if _mount_id(child) != mount:
            raise LaneRefused("keeper task cgroup crosses a mount boundary")
        if (
            _read_at(child, "cgroup.type").strip() != b"domain"
            or _read_at(child, "cgroup.procs").split()
            or (bind and (_subdirs(child) or not _unpopulated(child)))
        ):
            raise LaneRefused("native intake task cgroup is not empty or dedicated")
        cgroup = path / _CHILD
        if (
            _show(unit) != fields
            or _subdirs(parent) != {_CHILD}
            or _read_at(parent, "cgroup.procs").split() != processes
            or any(
                os.readlink(_PROC / f"self/fd/{fd}") != str(target)
                for fd, target in ((parent, path), (child, cgroup))
            )
        ):
            raise LaneRefused("native intake keeper changed while checking its cgroup")
        process_start = _verify_process(pid, group, command)
        if bind and process_start != start:
            raise LaneRefused("native intake keeper process changed during creation")
        contents = _receipt(invocation, pid, process_start)
        launch.check(contents)
        yield (
            {
                "boot_id": boot,
                "unit": unit,
                "invocation_id": invocation,
                "main_pid": pid,
                "main_pid_start": process_start,
                "job_dir": str(launch.path),
                "job_dir_inode": job_id,
                "launch_inode": _identity(launch.fd),
                "unit_inode": _identity(parent),
                "cgroup_inode": _identity(child),
                "cgroup": str(cgroup),
                "command": {"interpreter": command[0], "helper": command[3]},
            },
            child,
            contents,
        )


def provision(unit: str, job_dir: Path, *, job_fd: int) -> dict:
    """Start a provably absent unit once for the caller's locked directory."""
    _validate_unit(unit)
    boot = boot_id()
    with _cgroup_error(), ExitStack() as stack:
        _check_job_path(job_dir, job_fd)
        if _show(unit) is not None:
            raise LaneRefused("native intake keeper unit already exists")
        try:
            os.stat(LAUNCH_RECEIPT, dir_fd=job_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise LaneRefused("native intake keeper launch receipt already exists")
        info = _check_job_path(job_dir, job_fd)
        helper = str(_HELPER)
        _query(
            [
                _SYSTEMD_RUN,
                "--user",
                "--collect",
                f"--unit={unit}",
                _FAIL_JOB_MODE,
                "--property=Type=notify",
                "--property=NotifyAccess=main",
                "--property=TimeoutStartSec=8s",
                "--property=Delegate=yes",
                "--property=KillMode=process",
                _LITERAL_ARGS,
                "--",
                *_command(helper, job_dir, [info.st_dev, info.st_ino]),
            ],
            "start",
        )
        # Type=notify makes start completion conditional on the main process
        # publishing its no-replace receipt. A later same-name unit is not it.
        launch = _Launch(stack, job_dir, job_fd)
        fields = _show(unit)
        if fields is None:
            raise LaneRefused("native intake keeper unit is absent after start")
        with _inspect(unit, fields, boot, launch, bind=True, helper=helper) as (
            binding,
            _,
            _,
        ):
            return binding


@contextmanager
def _verified(unit: str, expected: dict):
    _validate_unit(unit)
    boot = boot_id()
    if expected.get("unit") != unit or expected.get("boot_id") != boot:
        raise LaneRefused("native intake keeper belongs to a different unit or boot")
    path = expected.get("job_dir")
    if not isinstance(path, str):
        raise LaneRefused("native intake keeper binding has no job directory")
    helper = None
    if "command" in expected:
        provenance = expected["command"]
        if (
            not isinstance(provenance, dict)
            or provenance.keys() != {"interpreter", "helper"}
            or provenance["interpreter"] != _PYTHON
            or not isinstance(provenance["helper"], str)
        ):
            raise LaneRefused("invalid native intake keeper command provenance")
        helper = provenance["helper"]
    with _cgroup_error(), ExitStack() as stack:
        job_dir = Path(path)
        job = _open_job(stack, job_dir)
        launch = _Launch(stack, job_dir, job)
        fields = _show(unit)
        if fields is None:
            raise LaneRefused("native intake keeper unit is absent")
        with _inspect(unit, fields, boot, launch, bind=False, helper=helper) as (
            actual,
            child,
            contents,
        ):
            if helper is None:
                del actual["command"]
            if actual != expected:
                raise LaneRefused("native intake keeper identity changed")
            yield child, launch, contents


def verify(unit: str, expected: dict) -> None:
    """Verify a durable binding without starting a unit or creating a cgroup."""
    with _verified(unit, expected):
        pass


def _pidfd_matches(pidfd: int, pid: int) -> bool:
    # Pid in fdinfo is relative to this procfs, the same procfs used to
    # verify the keeper above. It becomes -1 when the process is reaped.
    return [
        line
        for line in (_PROC / f"self/fdinfo/{pidfd}").read_bytes().splitlines()
        if line.startswith(b"Pid:")
    ] == [f"Pid:\t{pid}".encode("ascii")]


def release(unit: str, expected: dict) -> None:
    """Signal only the exact, quiescent keeper and require proof of its exit."""
    _validate_unit(unit)
    pid = expected.get("main_pid")
    if type(pid) is not int or not 0 < pid < 2**31:
        raise LaneRefused("native intake keeper binding has no valid PID")
    if (
        sys.platform != "linux"
        or not hasattr(os, "pidfd_open")
        or not hasattr(signal, "pidfd_send_signal")
    ):
        raise LaneRefused("native intake keeper release requires Linux pidfds")

    try:
        with ExitStack() as stack:
            pidfd = os.pidfd_open(pid, 0)
            stack.callback(os.close, pidfd)
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            with _verified(unit, expected) as (child, launch, contents):
                if not _pidfd_matches(pidfd, pid) or poller.poll(0):
                    raise LaneRefused("native intake keeper pidfd identity changed")
                if not _unpopulated(child):
                    raise LaneRefused("native intake task cgroup is not quiescent")
                if os.readlink(_PROC / f"self/fd/{child}") != expected["cgroup"]:
                    raise LaneRefused(
                        "native intake task cgroup changed before release"
                    )
                launch.check(contents)
                # KillMode=process prevents systemd from signaling a late entrant.
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGTERM, None, 0)
                except OSError as exc:
                    raise LaneRefused(
                        "cannot signal exact native intake keeper"
                    ) from exc
            events = poller.poll(_RELEASE_TIMEOUT_MS)
            if (
                len(events) != 1
                or events[0][0] != pidfd
                or not events[0][1] & select.POLLIN
                or events[0][1] & (select.POLLERR | select.POLLNVAL)
            ):
                raise LaneRefused("cannot confirm native intake keeper exit")
    except OSError as exc:
        raise LaneRefused("cannot release exact native intake keeper") from exc
