"""Account-wide directory reservations shared by the native broker and board."""

from __future__ import annotations

import json
import os
import stat
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path


_OWNER = "lane-owner.json"
_LOCK = "lane-runner.lock"
_REGISTRY_PARTS = (".local", "state", "zerofactory-native")
_PREFIXES = ("workspace-", "broker-workspace-")
_OVERLAP = "native provisioning overlaps a reserved workspace, state, or cgroup"
_MAX_SEARCH_ENTRIES = 8192
_MAX_SEARCH_DEPTH = 64


class LaneRefused(ValueError):
    pass


def _overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _check_private_file(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise LaneRefused("invalid private native lane file")


def _private_file(fd: int) -> None:
    _check_private_file(os.fstat(fd))


def _check_inherited_lock(registry: int, fd: int) -> None:
    try:
        supplied = os.fstat(fd)
        current = os.stat(_LOCK, dir_fd=registry, follow_symlinks=False)
    except (OSError, OverflowError) as error:
        raise LaneRefused("invalid inherited native registry lock") from error
    _check_private_file(supplied)
    _check_private_file(current)
    if _identity(supplied) != _identity(current):
        raise LaneRefused("inherited native registry lock does not match the registry")


@contextmanager
def _runner_lock(state: int, *, inherited_fd: int | None = None):
    import fcntl

    if inherited_fd is None:
        fd = os.open(
            _LOCK,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=state,
        )
    else:
        fd = inherited_fd
    try:
        if inherited_fd is None:
            _private_file(fd)
        else:
            _check_inherited_lock(state, fd)
        try:
            # An independent open of the same inode contends with the caller.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            if inherited_fd is not None:
                _check_inherited_lock(state, fd)
            yield fd
    finally:
        if inherited_fd is None:
            # Close instead of LOCK_UN so an in-flight broker subprocess also
            # fences recovery if its supervisor exits unexpectedly.
            os.close(fd)


def _read_owner(directory: int, name: str) -> dict:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        _private_file(file.fileno())
        value = json.load(file)
    if not isinstance(value, dict):
        raise LaneRefused("invalid native lane reservation")
    return value


def _check_owner(
    state: int, owner: dict, *, reserve=False, fresh=False, name=_OWNER
) -> None:
    temp = name + ".tmp"
    if reserve:
        # The caller holds the writer lock. Clean up a temporary link without
        # removing an extant reservation, including after an uncertain write.
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=state)
    try:
        actual = _read_owner(state, name)
    except FileNotFoundError:
        if not reserve:
            raise LaneRefused("native lane state has no owner reservation") from None
    else:
        if fresh:
            raise LaneRefused("native checkout already has a broker reservation")
        if actual != owner:
            raise LaneRefused(
                "native provisioning is reserved by another database, task, or incarnation"
            )
        if reserve:
            os.fsync(state)
        return
    # Publish without ever replacing an extant reservation.
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=state)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(owner, file)
            file.flush()
            os.fsync(file.fileno())
        os.link(temp, name, src_dir_fd=state, dst_dir_fd=state, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=state)
    os.fsync(state)


def _account_home() -> Path:
    import pwd

    try:
        path = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError as error:
        raise LaneRefused(
            "native registry requires an operating-system account"
        ) from error
    if path.anchor != "/" or len(path.parts) == 1 or ".." in path.parts:
        raise LaneRefused("native registry requires an absolute account home")
    return path


def _registry_path() -> Path:
    return _account_home().joinpath(*_REGISTRY_PARTS)


@contextmanager
def _registry(*, create: bool, path: Path | None = None):
    if path is None:
        path = _registry_path()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    uid = os.geteuid()
    with ExitStack() as stack:
        parent = os.open(path.anchor, flags | os.O_PATH)
        stack.callback(os.close, parent)
        home_depth = len(path.parts) - len(_REGISTRY_PARTS) - 1
        for depth, name in enumerate(path.parts[1:], start=1):
            account_owned = depth >= home_depth
            if create and depth > home_depth:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent)
                # Also persist a directory just installed by another process.
                os.fsync(parent)
            try:
                access = os.O_RDONLY if account_owned else os.O_PATH
                child = os.open(name, flags | access, dir_fd=parent)
            except FileNotFoundError as error:
                if depth <= home_depth:
                    raise LaneRefused(
                        "native registry account home is unavailable"
                    ) from error
                raise
            stack.callback(os.close, child)
            info = os.fstat(child)
            # A sticky ancestor allows a private account directory below /tmp;
            # neither its owner nor any intervening directory may be untrusted.
            sticky_ancestor = not account_owned and info.st_mode & stat.S_ISVTX
            if (info.st_uid != uid and (account_owned or info.st_uid != 0)) or (
                info.st_mode & 0o022 and not sticky_ancestor
            ):
                raise LaneRefused(
                    "native registry path has an unsafe owner or permissions"
                )
            parent = child
        if info.st_mode & 0o077:
            raise LaneRefused("native registry directory must be private")
        yield parent


def _workspace_key(
    workspace: str | Path, *, broker=False, fd: int | None = None
) -> str:
    path = Path(workspace)
    identity = os.fstat(fd) if fd is not None else path.lstat()
    if not stat.S_ISDIR(identity.st_mode) or path.resolve(strict=True) != path:
        raise LaneRefused(
            "native workspace is no longer the enrolled canonical directory"
        )
    prefix = _PREFIXES[1 if broker else 0]
    return f"{prefix}{identity.st_dev}-{identity.st_ino}.json"


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _directory_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return _identity(info) if stat.S_ISDIR(info.st_mode) else None


def _lineage_overlaps(
    path: Path, fd: int | None, workspaces: set[tuple[int, int]]
) -> bool:
    if fd is None:
        return any(_directory_identity(parent) in workspaces for parent in path.parents)
    flags = os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY
    current = os.dup(fd)
    try:
        for _ in range(len(path.parts) - 1):
            parent = os.open("..", flags, dir_fd=current)
            os.close(current)
            current = parent
            if _identity(os.fstat(current)) in workspaces:
                return True
        return False
    finally:
        os.close(current)


def _check_registry_separation(locations) -> None:
    registry_path = _registry_path()
    if any(_overlap(Path(path), registry_path) for path in locations):
        raise LaneRefused("native provisioning overlaps its reservation registry")


def _clean_registry_temps(registry: int) -> None:
    # Only called with the writer lock. A crash between linking and unlinking
    # must not leave a second link obscuring a published reservation.
    for name in os.listdir(registry):
        if name.startswith(_PREFIXES) and name.endswith(".json.tmp"):
            os.unlink(name, dir_fd=registry)


def _check_registry_overlaps(
    registry: int, locations, *, except_keys=(), directory_fds=None
) -> None:
    candidates = tuple(map(Path, locations))
    broker_workspaces = set()
    displaced = set()
    for name in os.listdir(registry):
        if name in except_keys or not (
            name.startswith(_PREFIXES) and name.endswith(".json")
        ):
            continue
        record = _read_owner(registry, name)
        paths = record.get("locations")
        if not (
            isinstance(paths, list)
            and len(paths) == 3
            and all(
                isinstance(path, str) and Path(path).is_absolute() for path in paths
            )
        ):
            raise LaneRefused("invalid native workspace reservation")
        bounds = tuple(map(Path, paths))
        if any(_overlap(path, bound) for bound in bounds for path in candidates):
            raise LaneRefused(_OVERLAP)
        if name.startswith("broker-"):
            workspace = record.get("workspace")
            if not (
                isinstance(workspace, list)
                and len(workspace) == 3
                and workspace[0] == paths[0]
                and all(type(part) is int for part in workspace[1:])
                and name == f"broker-workspace-{workspace[1]}-{workspace[2]}.json"
            ):
                raise LaneRefused("invalid native broker workspace identity")
            pinned = bounds[0]
            identity = workspace[1], workspace[2]
            broker_workspaces.add(identity)
            if (
                _directory_identity(pinned) != identity
                or pinned.resolve(strict=True) != pinned
            ):
                displaced.add(identity)
    if not broker_workspaces:
        return

    roots = []
    for path in candidates:
        fd = directory_fds.get(path) if directory_fds is not None else None
        root = _directory_identity(path) if fd is None else _identity(os.fstat(fd))
        if root in broker_workspaces or _lineage_overlaps(path, fd, broker_workspaces):
            raise LaneRefused(_OVERLAP)
        if displaced and root is not None:
            roots.append((path, fd))
    if roots:
        _check_registry_separation(path for path, _ in roots)
        _check_displaced_subtrees(roots, displaced)


def _check_displaced_subtrees(roots, displaced: set[tuple[int, int]]) -> None:
    # Only search a proposed directory, never the old pin's former surroundings.
    # Refuse if a displaced workspace cannot be excluded within this bounded walk.
    remaining = _MAX_SEARCH_ENTRIES
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def search(fd: int, depth: int) -> None:
        nonlocal remaining
        if _identity(os.fstat(fd)) in displaced:
            raise LaneRefused(_OVERLAP)
        if depth > _MAX_SEARCH_DEPTH:
            raise LaneRefused(
                "cannot exclude a displaced native workspace within depth limit"
            )
        with os.scandir(fd) as entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0:
                    raise LaneRefused(
                        "cannot exclude a displaced native workspace within entry limit"
                    )
                if stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
                    child = os.open(entry.name, flags, dir_fd=fd)
                    try:
                        search(child, depth + 1)
                    finally:
                        os.close(child)

    for path, fd in roots:
        root = os.open(path if fd is None else ".", flags, dir_fd=fd)
        try:
            search(root, 0)
        finally:
            os.close(root)
