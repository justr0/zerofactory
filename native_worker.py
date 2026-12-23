"""Offline Linux checkout broker; not a scheduler or a provider adapter."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import selectors
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from checkout_handoff import (
    TERMINAL_ROLE,
    CheckoutHandoff,
    Generation,
    HandoffRefused,
    Seal,
    SealConflict,
    SuccessorIntent,
)


_BACKEND = "native-linux"
_WRITER = "command"
_PACKAGER_ROLE = "packager"
_LOCK = "broker.lock"
_LEDGER = "handoff.sqlite3"
_BINDING = "binding.json"
_ANCHOR = "native-worker"
_BWRAP = "/usr/bin/bwrap"
_PYTHON = "/usr/bin/python3"
_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C"}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_DRAIN_TIMEOUT = 5.0

# Both inherited descriptors close at exec, not before enrollment. The lock
# refers to the broker's own open file description even if the broker dies.
_ENROLL = """
import os
import sys
lock, group = map(int, sys.argv[1:3])
os.set_inheritable(lock, False)
os.set_inheritable(group, False)
fd = os.open('cgroup.procs', os.O_WRONLY | os.O_NOFOLLOW, dir_fd=group)
try:
    if os.write(fd, b'0') != 1:
        raise OSError('short cgroup enrollment write')
finally:
    os.close(fd)
os.execve(sys.argv[3], sys.argv[3:], os.environ)
"""


@contextmanager
def _open_fd(
    path: str | Path, flags: int, mode: int = 0o600, *, at: int | None = None
) -> Iterator[int]:
    fd = os.open(path, flags, mode, dir_fd=at)
    try:
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class _Directory:
    path: Path
    fd: int

    @classmethod
    def open(
        cls, path: Path, stack: ExitStack, *, flags: int = _DIR_FLAGS
    ) -> _Directory:
        path = path.resolve(strict=True)
        return cls(path, stack.enter_context(_open_fd(path, flags)))

    def identity(self, *, account_owned: bool = False) -> list[str | int]:
        info = os.fstat(self.fd)
        if account_owned and info.st_uid != os.geteuid():
            raise HandoffRefused("the checkout must be owned by the invoking user")
        identity = _identity(info)
        if (
            self.path.resolve(strict=True) != self.path
            or _identity(self.path.lstat()) != identity
        ):
            raise HandoffRefused("a broker directory changed while opening it")
        return [str(self.path), *identity]


def _identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def _private_file(info: os.stat_result, name: str) -> list[int]:
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077
        and info.st_nlink == 1
    ):
        raise HandoffRefused(f"{name} must be a private regular file")
    return _identity(info)


def _read_control(directory: int, name: str) -> bytes:
    with open(
        name,
        "rb",
        opener=lambda path, flags: os.open(
            path, flags | os.O_NOFOLLOW, dir_fd=directory
        ),
    ) as stream:
        return stream.read()


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _overlap(first: Path, second: Path) -> bool:
    return _inside(first, second) or _inside(second, first)


def _mounts() -> dict[bytes, tuple[Path, bytes]]:
    mounts = {}
    escapes = (
        (b"\\040", b" "),
        (b"\\011", b"\t"),
        (b"\\012", b"\n"),
        (b"\\134", b"\\"),
    )
    for line in Path("/proc/self/mountinfo").read_bytes().split(b"\n"):
        if not line:
            continue
        fixed, filesystem = line.split(b" - ", 1)
        fields = fixed.split(b" ")
        mountpoint = fields[4]
        for encoded, decoded in escapes:
            mountpoint = mountpoint.replace(encoded, decoded)
        mounts[fields[0]] = (
            Path(os.fsdecode(mountpoint)),
            filesystem.split(b" ", 1)[0],
        )
    return mounts


def _check_cgroup(
    directory: _Directory, mounts: dict[bytes, tuple[Path, bytes]]
) -> None:
    fdinfo = Path(f"/proc/self/fdinfo/{directory.fd}").read_bytes()
    mount_id = next(
        (
            line.split()[1]
            for line in fdinfo.splitlines()
            if line.startswith(b"mnt_id:")
        ),
        None,
    )
    if mount_id is None or mount_id not in mounts:
        raise HandoffRefused("cannot identify the delegated cgroup mount")
    mountpoint, kind = mounts[mount_id]
    if (
        kind != b"cgroup2"
        or not directory.path.is_relative_to(mountpoint)
        or directory.path == mountpoint
    ):
        raise HandoffRefused("use a dedicated descendant of a cgroup-v2 mount")
    if _read_control(directory.fd, "cgroup.type").strip() != b"domain":
        raise HandoffRefused("the delegated cgroup must be a domain cgroup")
    if _read_control(directory.fd, "cgroup.procs").strip():
        raise HandoffRefused("the delegated cgroup must not contain host processes")
    if any(_inside(path, directory.path) for path, _ in mounts.values()):
        raise HandoffRefused("the delegated cgroup must not contain another mount")


def _runtime() -> tuple[Path, ...]:
    for executable in (_BWRAP, _PYTHON):
        info = os.stat(executable)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and not info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID)
            and os.access(executable, os.X_OK)
        ):
            raise HandoffRefused(
                f"{executable} must be a trusted unprivileged system executable"
            )
    return tuple(
        path
        for name in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
        if (path := Path(name)).is_dir()
    )


def _workspace_files(path: Path, state_fd: int) -> None:
    # An existing device, socket, FIFO, or hard link can join the sandbox to
    # unrelated host state despite the mount and namespace boundary.
    def fail(error: OSError) -> None:
        raise error

    state = os.fstat(state_fd)
    for _, directories, files, fd in os.fwalk(path, onerror=fail):
        if os.path.samestat(os.fstat(fd), state):
            raise HandoffRefused("state directory is reachable inside the checkout")
        for name in chain(directories, files):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HandoffRefused(
                    "checkout contains a special file or shared hard link"
                )


def _open_stream(
    stack: ExitStack, path: Path | None, forbidden: tuple[Path, ...], *, output: bool
) -> int | None:
    if path is None:
        return None
    canonical = (
        path.parent.resolve(strict=True) / path.name
        if output
        else path.resolve(strict=True)
    )
    if any(_inside(canonical, root) for root in forbidden):
        raise HandoffRefused(
            "input and output must be outside broker and sandbox directories"
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if output else os.O_RDONLY
    fd = stack.enter_context(_open_fd(canonical, flags | os.O_NONBLOCK | os.O_NOFOLLOW))
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise HandoffRefused("input and output must be ordinary, singly linked files")
    os.set_blocking(fd, True)
    return fd


def _relay(
    process: subprocess.Popen[bytes], source: int | None, sink: int | None
) -> None:
    # Never give the worker a host file descriptor. A procfd magic link can
    # reopen a regular input file with different access than its original FD.
    if process.stdin is None and process.stdout is None:
        return
    with selectors.DefaultSelector() as ready, ExitStack() as pipes:
        if process.stdin is not None:
            pipes.enter_context(process.stdin)
            os.set_blocking(process.stdin.fileno(), False)
            ready.register(process.stdin, selectors.EVENT_WRITE)
        if process.stdout is not None:
            pipes.enter_context(process.stdout)
            os.set_blocking(process.stdout.fileno(), False)
            ready.register(process.stdout, selectors.EVENT_READ)
        pending = memoryview(b"")
        while ready.get_map():
            for key, event in ready.select():
                pipe = key.fileobj
                if event == selectors.EVENT_WRITE:
                    assert source is not None
                    if not pending:
                        pending = memoryview(os.read(source, 65536))
                    if pending:
                        try:
                            pending = pending[os.write(key.fd, pending) :]
                        except BlockingIOError:
                            pass
                        except BrokenPipeError:
                            ready.unregister(key.fd)
                            pipe.close()
                        continue
                else:
                    assert sink is not None
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if chunk:
                        remaining = memoryview(chunk)
                        while remaining:
                            remaining = remaining[os.write(sink, remaining) :]
                        continue
                ready.unregister(key.fd)
                pipe.close()


def _directory_path(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


def _children(directory: int) -> set[str]:
    with os.scandir(_directory_path(directory)) as entries:
        return {entry.name for entry in entries if entry.is_dir(follow_symlinks=False)}


def _unpopulated(directory: int) -> bool:
    found = False
    for line in _read_control(directory, "cgroup.events").split(b"\n"):
        fields = line.split(maxsplit=1)
        if fields and fields[0] == b"populated":
            if found or line != b"populated 0":
                return False
            found = True
    return found


def _group_name(generation: Generation) -> str:
    return f"native-{generation.incarnation}-{generation.number}"


def _valid_intake_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


class _Broker:
    def __init__(
        self,
        args: argparse.Namespace,
        stack: ExitStack,
        *,
        mode: str = "standalone",
        validate_init: Callable[[int], None] | None = None,
        registry_lock_fd: int | None = None,
        intake_id: str | None = None,
    ) -> None:
        if registry_lock_fd is not None or intake_id is not None:
            if (
                mode != "pipeline"
                or args.operation != "init"
                or registry_lock_fd is None
                or registry_lock_fd < 3
                or not _valid_intake_id(intake_id)
            ):
                raise HandoffRefused("invalid inherited native intake reservation")
        self.mode = mode
        self.state = _Directory.open(args.state, stack)
        # Workers can chmod the checkout root. Advance must still be able to
        # identify the directory and drain that worker.
        self.workspace = _Directory.open(
            args.workspace, stack, flags=_DIR_FLAGS | os.O_PATH
        )
        self.parent = _Directory.open(args.cgroup, stack)
        locations = (self.state.path, self.workspace.path, self.parent.path)
        for index, location in enumerate(locations):
            if any(_overlap(location, other) for other in locations[:index]):
                raise HandoffRefused(
                    "state, workspace and cgroup must be separate directories"
                )
        info = os.fstat(self.state.fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise HandoffRefused(
                "state directory must be private and owned by the invoking user"
            )
        launching = args.operation in ("init", "run")
        if launching and not os.access(
            self.workspace.path, os.R_OK | os.W_OK | os.X_OK
        ):
            raise HandoffRefused(
                "the checkout must be readable and writable by the invoking user"
            )
        self.runtime = _runtime() if launching else ()
        runtime_roots = {path.resolve(strict=True) for path in self.runtime}
        if any(_overlap(path, root) for path in locations for root in runtime_roots):
            raise HandoffRefused(
                "broker directories must not overlap the exported system runtime"
            )
        self.forbidden_stream_roots = (*locations, *runtime_roots)

        if args.operation == "init" and validate_init is not None:
            validate_init(self.workspace.fd)
        create = os.O_CREAT if args.operation == "init" else 0
        self.lock = stack.enter_context(
            _open_fd(
                _LOCK,
                os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | create,
                at=self.state.fd,
            )
        )
        _private_file(os.fstat(self.lock), _LOCK)
        # Close only; LOCK_UN would release it for a still-enrolling child too.
        # Intake already holds the registry lock. Do not wait for state while
        # an ordinary broker may be holding state and checking the registry.
        flags = fcntl.LOCK_EX
        if registry_lock_fd is not None:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(self.lock, flags)
        except BlockingIOError as error:
            raise HandoffRefused(
                "another native broker holds the state lock"
            ) from error

        mounts = _mounts()
        _check_cgroup(self.parent, mounts)
        if launching and any(
            _inside(path, self.workspace.path)
            or any(path != root and _inside(path, root) for root in runtime_roots)
            for path, _ in mounts.values()
        ):
            raise HandoffRefused(
                "checkout and runtime exports must not include extra mounts"
            )
        self.ledger_path = Path(_directory_path(self.state.fd)) / _LEDGER
        self.drained: Seal | None = None
        self.identity = {
            "version": 1,
            "mode": self.mode,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "workspace": self.workspace.identity(account_owned=True),
            "state": self.state.identity(),
            "cgroup": self.parent.identity(),
        }
        if intake_id is not None:
            self.identity["intake_id"] = intake_id
        if args.operation == "init":
            self.generation = self._init(registry_lock_fd)
        else:
            self._check_binding()
            self._check_reservation()
            self.ledger = self._open_ledger()
            self.generation = self.ledger.current(str(self.workspace.path))
            if self.generation.backend != _BACKEND:
                raise HandoffRefused(
                    "ledger does not authorize the native Linux backend"
                )
            incarnation = self.generation.incarnation
            number = self.generation.number
            if (
                len(incarnation) != 32
                or any(character not in "0123456789abcdef" for character in incarnation)
                or not isinstance(number, int)
                or number < 1
            ):
                raise HandoffRefused("invalid generation identity in the ledger")
            if _children(self.parent.fd) - {_ANCHOR, _group_name(self.generation)}:
                raise HandoffRefused("the delegated cgroup contains an unrelated child")

    def _open_ledger(self) -> CheckoutHandoff:
        return CheckoutHandoff(
            self.ledger_path, {_BACKEND: lambda seal: seal == self.drained}
        )

    def _check_reservation(
        self, *, reserve=False, registry_lock_fd: int | None = None
    ) -> None:
        from native_broker_registry import (
            _check_inherited_lock,
            _check_owner,
            _check_registry_overlaps,
            _check_registry_separation,
            _clean_registry_temps,
            _registry,
            _runner_lock,
            _workspace_key,
        )

        directories = (self.workspace, self.state, self.parent)
        locations = [str(d.path) for d in directories]
        _check_registry_separation(locations)
        board_key = _workspace_key(self.workspace.path, fd=self.workspace.fd)
        key = f"broker-{board_key}"
        record = {**self.identity, "locations": locations}
        with _registry(create=reserve and registry_lock_fd is None) as registry:
            if not reserve:
                _check_owner(registry, record, name=key)
                return
            with _runner_lock(registry, inherited_fd=registry_lock_fd) as lock:
                if lock is None:
                    raise HandoffRefused("another native reservation is in progress")
                _clean_registry_temps(registry)
                try:
                    os.stat(board_key, dir_fd=registry, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise HandoffRefused(
                        "native checkout is already reserved by a board"
                    )
                _check_registry_overlaps(
                    registry,
                    locations,
                    except_keys=(key,),
                    directory_fds={
                        directory.path: directory.fd for directory in directories
                    },
                )
                if registry_lock_fd is not None:
                    _check_inherited_lock(registry, registry_lock_fd)
                # Never resume a partial init, even with the same directories.
                _check_owner(registry, record, reserve=True, fresh=True, name=key)
                if registry_lock_fd is not None:
                    _check_owner(registry, record, name=key)

    def _binding(self) -> dict[str, object]:
        with _open_fd(_ANCHOR, _DIR_FLAGS, at=self.parent.fd) as anchor:
            if not _unpopulated(anchor) or _children(anchor):
                raise HandoffRefused(
                    "the dedicated cgroup binding anchor must remain empty"
                )
            anchor_id = _identity(os.fstat(anchor))
        ledger_id = _private_file(
            os.stat(_LEDGER, dir_fd=self.state.fd, follow_symlinks=False), _LEDGER
        )
        return {**self.identity, "anchor": anchor_id, "ledger": ledger_id}

    def _check_binding(self) -> None:
        with open(
            self.state.path / _BINDING,
            "rb",
            opener=lambda _, flags: os.open(
                _BINDING, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.state.fd
            ),
        ) as file:
            _private_file(os.fstat(file.fileno()), _BINDING)
            saved = json.load(file)
        if isinstance(saved, dict) and "intake_id" in saved:
            intake_id = saved["intake_id"]
            if self.mode != "pipeline" or not _valid_intake_id(intake_id):
                raise HandoffRefused("invalid saved native intake identity")
            # Use the saved value only to construct the expected registry pin.
            # The reservation must still match exactly before any operation.
            self.identity["intake_id"] = intake_id
        if saved != self._binding():
            raise HandoffRefused(
                "state does not match the pinned mode, checkout, cgroup and boot identity"
            )

    def _init(self, registry_lock_fd: int | None) -> Generation:
        if set(os.listdir(_directory_path(self.state.fd))) != {_LOCK}:
            raise HandoffRefused("init requires a fresh private state directory")
        children = _children(self.parent.fd)
        if children:
            raise HandoffRefused(
                f"init requires a dedicated empty cgroup; found {sorted(children)!r}"
            )
        if not os.access(self.parent.path, os.W_OK | os.X_OK):
            raise HandoffRefused("init requires a writable delegated cgroup")
        self._check_reservation(reserve=True, registry_lock_fd=registry_lock_fd)
        os.mkdir(_ANCHOR, dir_fd=self.parent.fd)
        with _open_fd(_ANCHOR, _DIR_FLAGS, at=self.parent.fd) as anchor:
            # Check delegation and cgroup.kill support before provisioning.
            with (
                _open_fd("cgroup.procs", os.O_WRONLY | os.O_NOFOLLOW, at=anchor),
                _open_fd("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, at=anchor),
            ):
                pass
        with _open_fd(_LEDGER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, at=self.state.fd):
            pass
        self.ledger = self._open_ledger()
        generation = self.ledger.provision(str(self.workspace.path), _BACKEND)
        with os.fdopen(
            os.open(
                "binding.tmp",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=self.state.fd,
            ),
            "w",
        ) as file:
            json.dump(self._binding(), file)
            file.flush()
            os.fsync(file.fileno())
        os.rename(
            "binding.tmp", _BINDING, src_dir_fd=self.state.fd, dst_dir_fd=self.state.fd
        )
        os.fsync(self.state.fd)
        return generation

    def expect(self, incarnation: str, number: int) -> Generation:
        if (incarnation, number) != (
            self.generation.incarnation,
            self.generation.number,
        ):
            raise HandoffRefused("generation is not current")
        return self.generation

    def require_quiescent(self, generation: Generation) -> None:
        if self.ledger.writer_registered(generation, _WRITER):
            raise HandoffRefused("the current generation has a writer admission")
        if _children(self.parent.fd) != {_ANCHOR} or not _unpopulated(self.parent.fd):
            raise HandoffRefused(
                "the delegated cgroup must be unpopulated with only its binding anchor"
            )

    def _successor_intent(
        self, generation: Generation, number: int, role: str
    ) -> SuccessorIntent:
        if self.mode == "pipeline":
            if (number, role) not in (
                (2, _PACKAGER_ROLE),
                (2, TERMINAL_ROLE),
                (3, TERMINAL_ROLE),
            ):
                raise HandoffRefused("invalid role for this pipeline generation")
        elif role != _WRITER:
            raise HandoffRefused("stand-alone successors must have the command role")
        return SuccessorIntent(
            _BACKEND, role, f"{self.mode}:{generation.incarnation}:{number}"
        )

    def launch(
        self,
        generation: Generation,
        command: list[str],
        *,
        with_input: bool,
        with_output: bool,
    ) -> subprocess.Popen[bytes]:
        if self.ledger.writer_registered(generation, _WRITER):
            raise HandoffRefused(
                "a command has already been admitted for this generation"
            )
        intent = None
        if generation.number != 1:
            role = _PACKAGER_ROLE if self.mode == "pipeline" else _WRITER
            intent = self._successor_intent(generation, generation.number, role)
        _workspace_files(self.workspace.path, self.state.fd)
        group_name = _group_name(generation)
        with ExitStack() as stack:
            try:
                os.mkdir(group_name, dir_fd=self.parent.fd)
            except FileExistsError:
                # A broker may have died after mkdir but before registration.
                pass
            group = stack.enter_context(
                _open_fd(group_name, _DIR_FLAGS, at=self.parent.fd)
            )
            with _open_fd("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, at=group):
                pass
            if (
                _children(group)
                or b"populated 0"
                not in _read_control(group, "cgroup.events").splitlines()
            ):
                raise HandoffRefused("unregistered generation cgroup is not empty")
            self.ledger.begin_writer(generation, _WRITER, intent=intent)
            sandbox = [
                _BWRAP,
                "--unshare-all",
                "--unshare-user",
                "--unshare-cgroup",
                "--disable-userns",
                "--cap-drop",
                "ALL",
                "--die-with-parent",
                "--new-session",
                "--clearenv",
            ]
            for key, value in _ENV.items():
                sandbox.extend(("--setenv", key, value))
            for path in self.runtime:
                sandbox.extend(("--ro-bind", str(path), str(path)))
            sandbox.extend(
                (
                    "--dev",
                    "/dev",
                    "--proc",
                    "/proc",
                    "--tmpfs",
                    "/tmp",
                    "--bind",
                    str(self.workspace.path),
                    "/workspace",
                    "--chdir",
                    "/workspace",
                    "--",
                    *command,
                )
            )
            return subprocess.Popen(
                [
                    _PYTHON,
                    "-I",
                    "-S",
                    "-c",
                    _ENROLL,
                    str(self.lock),
                    str(group),
                    *sandbox,
                ],
                stdin=subprocess.PIPE if with_input else subprocess.DEVNULL,
                stdout=subprocess.PIPE if with_output else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                close_fds=True,
                pass_fds=(self.lock, group),
                cwd="/",
                env=_ENV,
                umask=0o077,
                bufsize=0,
            )

    def advance(self, generation: Generation, *, role: str = _WRITER) -> Generation:
        number = generation.number + 1
        intent = self._successor_intent(generation, number, role)
        try:
            seal = self.ledger.seal(generation, intent)
        except SealConflict:
            if self.mode != "pipeline" or number != 2 or role != TERMINAL_ROLE:
                raise
            # Cancellation can interrupt package preparation before grant.
            packager = self._successor_intent(generation, number, _PACKAGER_ROLE)
            seal = self.ledger.seal(generation, intent, supersede=packager)
        self._kill_and_remove(_group_name(generation))
        if self.ledger.writer_registered(generation, _WRITER):
            self.ledger.finish_writer(generation, _WRITER)
        self.drained = seal
        return self.ledger.grant(seal)

    def _kill_and_remove(self, name: str) -> None:
        try:
            group = os.open(name, _DIR_FLAGS, dir_fd=self.parent.fd)
        except FileNotFoundError:
            # Under the pinned parent, only this broker creates the group,
            # always before registration, and only removes it after kill.
            return
        try:
            with _open_fd("cgroup.kill", os.O_WRONLY | os.O_NOFOLLOW, at=group) as fd:
                if os.write(fd, b"1") != 1:
                    raise HandoffRefused("short cgroup.kill write")
            deadline = time.monotonic() + _DRAIN_TIMEOUT
            while True:
                try:
                    os.rmdir(name, dir_fd=self.parent.fd)
                    return
                except OSError as error:
                    if error.errno not in (errno.EBUSY, errno.ENOTEMPTY):
                        raise
                    if time.monotonic() >= deadline:
                        raise HandoffRefused(
                            "sealed generation cgroup could not be removed"
                        ) from error
                    time.sleep(0.025)
        finally:
            os.close(group)


def _parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--cgroup", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    operations = parser.add_subparsers(dest="operation", required=True)
    operations.add_parser(
        "init", help="bind a fresh state directory and delegated cgroup"
    )
    operations.add_parser("status", help="print the current generation, even if sealed")
    for name, help_text in (
        ("run", "run one command after literal --"),
        ("advance", "seal, drain and grant the successor"),
    ):
        operation = operations.add_parser(name, help=help_text)
        operation.add_argument("incarnation")
        operation.add_argument("number", type=int)
    args = parser.parse_args(argv[: argv.index("--")] if "--" in argv else argv)
    command = argv[argv.index("--") + 1 :] if "--" in argv else []
    if args.operation == "run":
        if not command or not command[0]:
            parser.error("run requires -- COMMAND [ARG ...]")
    elif "--" in argv or args.input is not None or args.output is not None:
        parser.error("only run accepts a command, --input or --output")
    return args, command


def main(argv: list[str] | None = None) -> int:
    args, command = _parse(sys.argv[1:] if argv is None else argv)
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise HandoffRefused("native workers require an unprivileged Linux user")
        with ExitStack() as streams:
            with ExitStack() as authority:
                broker = _Broker(args, authority)
                generation = broker.generation
                if args.operation in ("run", "advance"):
                    generation = broker.expect(args.incarnation, args.number)
                if args.operation == "run":
                    source = _open_stream(
                        streams, args.input, broker.forbidden_stream_roots, output=False
                    )
                    sink = _open_stream(
                        streams, args.output, broker.forbidden_stream_roots, output=True
                    )
                    process = broker.launch(
                        generation,
                        command,
                        with_input=source is not None,
                        with_output=sink is not None,
                    )
                elif args.operation == "advance":
                    generation = broker.advance(generation)
            if args.operation == "run":
                _relay(process, source, sink)
                code = process.wait()
                return code if code >= 0 else 128 - code
        print(
            json.dumps(
                {"incarnation": generation.incarnation, "number": generation.number}
            )
        )
        return 0
    except (HandoffRefused, OSError, sqlite3.Error, ValueError) as error:
        print(f"native_worker: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
