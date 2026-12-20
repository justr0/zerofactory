"""Provision and pin a dedicated cgroup from the local user systemd manager."""

from __future__ import annotations

import json
import os
import re
import select
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

if __package__ == "dispatcher":
    from native_broker_registry import LaneRefused
else:
    from ..native_broker_registry import LaneRefused

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC = Path("/proc")
_UNIT = re.compile(r"zerofactory-native-intake-[0-9a-f]{32}\.service")
_INVOCATION = re.compile(r"[0-9a-f]{32}")
_BOOT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CHILD = "native-task"
_COMMAND = ["/usr/bin/sleep", "infinity"]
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
    "Type": "exec",
    "CollectMode": "inactive-or-failed",
    "Restart": "no",
    "KillMode": "process",
}
_PROPERTIES = ",".join(("Id", *_ABSENT))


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
            env={"LANG": "C", "XDG_RUNTIME_DIR": f"/run/user/{os.geteuid()}"},
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise LaneRefused(f"cannot {operation} native intake keeper") from exc
    return result.stdout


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


def _verify_exec(unit: str) -> None:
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
        valid = (
            prop["type"] == "a(sasasttttuii)"
            and isinstance(entry, list)
            and len(entry) == 10
            and entry[:3] == [_COMMAND[0], _COMMAND, []]
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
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


def _verify_process(pid: int, cgroup: str) -> int:
    with ExitStack() as stack:
        process = _open_dir(stack, _PROC / str(pid))
        # The command name can include spaces and parentheses; fields 3+
        # follow its final closing parenthesis.
        prefix, separator, tail = _read_at(process, "stat").rpartition(b")")
        fields = tail.split()
        if (
            not separator
            or not prefix.startswith(f"{pid} (".encode("ascii"))
            or len(fields) < 20
            or fields[0] in {b"Z", b"X", b"x"}
            or not fields[19].isdigit()
        ):
            raise LaneRefused(
                "cannot establish native intake keeper process start time"
            )
        if (
            _read_at(process, "cgroup").splitlines() != [os.fsencode(f"0::{cgroup}")]
            or _read_at(process, "cmdline") != b"/usr/bin/sleep\0infinity\0"
            or not os.path.samestat(
                os.stat("exe", dir_fd=process), os.stat(_COMMAND[0])
            )
        ):
            raise LaneRefused("native intake keeper process does not match its unit")
        return int(fields[19])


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
def _inspect(unit: str, fields: dict[str, str], boot: str, *, bind: bool):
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
    _verify_exec(unit)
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
            start = _verify_process(pid, group)
            if _show(unit) != fields:
                raise LaneRefused("native intake keeper changed before cgroup creation")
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
        process_start = _verify_process(pid, group)
        if bind and process_start != start:
            raise LaneRefused("native intake keeper process changed during creation")
        yield (
            {
                "boot_id": boot,
                "unit": unit,
                "invocation_id": invocation,
                "main_pid": pid,
                "main_pid_start": process_start,
                "unit_inode": _identity(parent),
                "cgroup_inode": _identity(child),
                "cgroup": str(cgroup),
            },
            child,
        )


def provision(unit: str) -> dict:
    """Start a provably absent unit once; never adopt a preexisting keeper."""
    _validate_unit(unit)
    boot = boot_id()
    if _show(unit) is not None:
        raise LaneRefused("native intake keeper unit already exists")
    _query(
        [
            "/usr/bin/systemd-run",
            "--user",
            "--collect",
            f"--unit={unit}",
            "--job-mode=fail",
            "--property=Type=exec",
            "--property=Delegate=yes",
            "--property=KillMode=process",
            *_COMMAND,
        ],
        "start",
    )
    fields = _show(unit)
    if fields is None:
        raise LaneRefused("native intake keeper unit is absent after start")
    with _inspect(unit, fields, boot, bind=True) as (binding, _):
        return binding


@contextmanager
def _verified(unit: str, expected: dict):
    _validate_unit(unit)
    boot = boot_id()
    if expected.get("unit") != unit or expected.get("boot_id") != boot:
        raise LaneRefused("native intake keeper belongs to a different unit or boot")
    fields = _show(unit)
    if fields is None:
        raise LaneRefused("native intake keeper unit is absent")
    with _inspect(unit, fields, boot, bind=False) as (actual, child):
        if actual != expected:
            raise LaneRefused("native intake keeper identity changed")
        yield child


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
            with _verified(unit, expected) as child:
                if not _pidfd_matches(pidfd, pid) or poller.poll(0):
                    raise LaneRefused("native intake keeper pidfd identity changed")
                if not _unpopulated(child):
                    raise LaneRefused("native intake task cgroup is not quiescent")
                if os.readlink(_PROC / f"self/fd/{child}") != expected["cgroup"]:
                    raise LaneRefused(
                        "native intake task cgroup changed before release"
                    )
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
