"""Bind native scheduler writes to the database SQLite actually opened."""

from __future__ import annotations

import ctypes
import errno
import os
import sqlite3
import stat
import struct
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

if __package__ == "dispatcher":
    from native_broker_registry import LaneRefused
else:
    from ..native_broker_registry import LaneRefused


# Linux inotify ABI. Unmount, ignored watches and queue overflow are delivered
# even though they need not be requested in the watch mask.
_ENTRY_CHANGES = (
    0x00000040 | 0x00000080 | 0x00000100 | 0x00000200
)  # move, create, delete
_SELF_CHANGES = 0x00000400 | 0x00000800  # IN_DELETE_SELF | IN_MOVE_SELF
_WATCH_LOSS = 0x00002000 | 0x00004000 | 0x00008000  # unmount, overflow, ignored
_EVENT = struct.Struct("=iIII")  # wd, mask, cookie, len
_WATCH_UNAVAILABLE = {
    errno.EACCES,
    errno.EMFILE,
    errno.ENFILE,
    errno.ENOMEM,
    errno.ENOSPC,
    errno.ENOSYS,
    errno.EPERM,
}


class NativeDatabaseRefused(LaneRefused):
    """The scheduler could not prove its SQLite database binding."""


class NativeDatabaseWatchUnavailable(NativeDatabaseRefused):
    """Watch setup was unavailable without evidence of a database path change."""


def native_dispatch_enabled() -> bool:
    return (
        os.environ.get("ZEROFACTORY_NATIVE_DISPATCH") == "1"
        and sys.platform == "linux"
        and os.geteuid() != 0
    )


def _check_path(db: Path, fd: int | None = None) -> os.stat_result:
    try:
        canonical = db.resolve(strict=True)
        current = db.lstat()
        pinned = current if fd is None else os.fstat(fd)
    except (OSError, RuntimeError) as error:
        raise NativeDatabaseRefused(
            "scheduled native database identity changed"
        ) from error
    if (
        canonical != db
        or not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or pinned.st_nlink != 1
        or not os.path.samestat(current, pinned)
    ):
        raise NativeDatabaseRefused(
            "scheduled native database must be the pinned, canonical, singly linked regular file"
        )
    return pinned


class NativeDatabasePin:
    """Scoped proof of pathname continuity for one scheduler connection."""

    def __init__(
        self, db: Path, pinned_fd: int, watch_fd: int, children: dict[int, bytes]
    ) -> None:
        self._db = db
        self._pinned_fd = pinned_fd
        self._watch_fd = watch_fd
        self._children = children
        self._revoked = False

    def check(self, db: Path) -> os.stat_result:
        if db != self._db:
            raise NativeDatabaseRefused("scheduled native database path changed")
        if self._revoked:
            raise NativeDatabaseRefused("scheduled native database identity changed")
        # Draining consumes events. Leave the pin revoked if the check fails
        # or is interrupted before every queued change has been examined.
        self._revoked = True
        pinned = _check_path(db, self._pinned_fd)
        _check_events(self._watch_fd, self._children)
        self._revoked = False
        return pinned


def _check_events(watch_fd: int, children: dict[int, bytes]) -> None:
    while True:
        try:
            events = os.read(watch_fd, 4096)
        except BlockingIOError:
            return  # All queued changes have been checked.
        except OSError as error:
            raise NativeDatabaseRefused(
                "could not check scheduled native database watches"
            ) from error
        offset = 0
        while offset < len(events):
            wd, mask, _, size = _EVENT.unpack_from(events, offset)
            offset += _EVENT.size
            if mask & (_SELF_CHANGES | _WATCH_LOSS) or (
                mask & _ENTRY_CHANGES
                and events[offset : offset + size].rstrip(b"\0") == children.get(wd)
            ):
                raise NativeDatabaseRefused(
                    "scheduled native database identity changed"
                )
            offset += size


def _inotify_error() -> OSError:
    code = ctypes.get_errno()
    return OSError(code, os.strerror(code))


def _watch_refusal(error: OSError, message: str) -> NativeDatabaseRefused:
    if error.errno in _WATCH_UNAVAILABLE:
        return NativeDatabaseWatchUnavailable(message)
    return NativeDatabaseRefused(message)


def _init_watches() -> tuple[int, Callable[[int, bytes, int], int]]:
    message = "could not initialize scheduled native database watches"
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        init = libc.inotify_init1
        init.argtypes = (ctypes.c_int,)
        init.restype = ctypes.c_int
        add_watch = libc.inotify_add_watch
        add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        add_watch.restype = ctypes.c_int
    except AttributeError as error:
        raise NativeDatabaseWatchUnavailable(message) from error
    except OSError as error:
        raise NativeDatabaseRefused(message) from error
    try:
        watch_fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
        if watch_fd < 0:
            raise _inotify_error()
    except OSError as error:
        raise _watch_refusal(error, message) from error
    return watch_fd, add_watch


def _watch_path(
    db: Path, watch_fd: int, add_watch: Callable[[int, bytes, int], int]
) -> tuple[int, dict[int, bytes]]:
    def watch(fd: int, *, directory: bool) -> int:
        # Follow this procfs link to the pinned inode, never the mutable path.
        path = os.fsencode(f"/proc/self/fd/{fd}")
        mask = _SELF_CHANGES | (_ENTRY_CHANGES if directory else 0)
        try:
            wd = add_watch(watch_fd, path, mask)
            if wd < 0:
                raise _inotify_error()
        except OSError as error:
            raise _watch_refusal(
                error, "could not watch the scheduled native database path"
            ) from error
        return wd

    parts = db.parts[1:]
    if db.anchor != "/" or not parts:
        raise NativeDatabaseRefused("scheduled native database path must be canonical")

    children: dict[int, bytes] = {}
    flags = os.O_PATH | os.O_NOFOLLOW
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        wd = watch(fd, directory=True)
        for index, part in enumerate(parts, 1):
            children[wd] = os.fsencode(part)
            directory = index < len(parts)
            child = os.open(
                part, flags | (os.O_DIRECTORY if directory else 0), dir_fd=fd
            )
            try:
                pinned = os.fstat(child)
                if not directory and not stat.S_ISREG(pinned.st_mode):
                    raise NativeDatabaseRefused(
                        "scheduled native database must be a regular file"
                    )
                try:
                    wd = watch(child, directory=directory)
                finally:
                    # Check the pinned edge even if its own watch could not
                    # be installed. The parent also records transient changes.
                    if not os.path.samestat(
                        pinned, os.stat(part, dir_fd=fd, follow_symlinks=False)
                    ):
                        raise NativeDatabaseRefused(
                            "scheduled native database identity changed"
                        )
                if wd in children:
                    raise NativeDatabaseRefused(
                        "scheduled native database identity changed"
                    )
                fd, child = child, fd
            finally:
                os.close(child)
        return fd, children
    except BaseException as error:
        try:
            if isinstance(error, NativeDatabaseWatchUnavailable):
                # Do not degrade if the path is invalid or any installed watch
                # has already observed a change or lost continuity.
                _check_path(db)
                _check_events(watch_fd, children)
        finally:
            os.close(fd)
        raise


@contextmanager
def open_bound_db(
    db: Path, connect: Callable[[], sqlite3.Connection]
) -> Iterator[tuple[sqlite3.Connection, NativeDatabasePin]]:
    """Open one connection to an existing canonical file, or refuse authority."""
    if sys.platform != "linux":
        raise NativeDatabaseRefused("scheduled native database binding requires Linux")
    try:
        watch_fd, add_watch = _init_watches()
    except NativeDatabaseWatchUnavailable:
        _check_path(db)
        raise
    try:
        try:
            fd, children = _watch_path(db, watch_fd, add_watch)
        except OSError as error:
            raise NativeDatabaseRefused(
                "could not watch the scheduled native database path"
            ) from error
        pin = NativeDatabasePin(db, fd, watch_fd, children)
        try:
            pin.check(db)
            # SQLite's Unix VFS reuses an fd only when its inode matches a
            # stat of the requested path. Path continuity covers fresh and
            # cached opens without inferring ownership from process-wide fds.
            with closing(connect()) as conn:
                main = next(
                    (
                        name
                        for _, schema, name in conn.execute("PRAGMA database_list")
                        if schema == "main"
                    ),
                    "",
                )
                if main != str(db):
                    raise NativeDatabaseRefused(
                        "scheduled native SQLite main path does not match"
                    )
                pin.check(db)
                yield conn, pin
        finally:
            pin._revoked = True
            os.close(fd)
    finally:
        os.close(watch_fd)
