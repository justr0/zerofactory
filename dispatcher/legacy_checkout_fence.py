"""Installation-wide refusal of writes without durable legacy writer revocation."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

if __package__ == "dispatcher":
    from paths import get_zerofactory_stop_marker_root
else:
    from ..paths import get_zerofactory_stop_marker_root

if TYPE_CHECKING:
    import sqlite3

    from .worktree import _NativeReviewPublication


REFUSAL = (
    "Legacy checkout is held: the previous Hermes writer cannot be proven revoked."
)
_MARKER = "legacy-checkout-fence"


def _marker() -> Path:
    return get_zerofactory_stop_marker_root() / _MARKER


def _safe_directory(info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_reparse_tag", 0)
        and not info.st_mode & 0o022
        and (not hasattr(os, "getuid") or info.st_uid == os.getuid())
    )


def _trusted_directory_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if path == path.parent:
            raise
        _trusted_directory_exists(path.parent)
        return False
    if not _safe_directory(info):
        raise OSError(f"Unsafe legacy checkout fence directory: {path}")
    return True


def active() -> bool:
    """Treat anything but trustworthy absence as denied, including storage errors."""
    try:
        marker = _marker()
        return _trusted_directory_exists(marker.parent) and _trusted_directory_exists(
            marker
        )
    except (OSError, ValueError, RuntimeError):
        return True


def _open_directory(path: Path, *, dir_fd: int | None = None) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    if not _safe_directory(os.fstat(fd)):
        os.close(fd)
        raise OSError(f"Unsafe legacy checkout fence directory: {path}")
    return fd


def activate() -> Path:
    """Enable once, offline and only after the owner approves a quiescent cutover."""
    marker = _marker()
    if not _trusted_directory_exists(marker.parent):
        marker.parent.mkdir(mode=0o700)
        home_fd = _open_directory(marker.parent.parent)
        try:
            os.fsync(home_fd)
        finally:
            os.close(home_fd)
    parent_fd = _open_directory(marker.parent)
    try:
        try:
            os.mkdir(marker.name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        marker_fd = _open_directory(Path(marker.name), dir_fd=parent_fd)
        try:
            os.fsync(marker_fd)
            os.fsync(parent_fd)
        finally:
            os.close(marker_fd)
    finally:
        os.close(parent_fd)
    return marker


def _has_publication_reader(cursor: sqlite3.Cursor) -> bool:
    return (
        cursor.execute(
            "SELECT 1 FROM main.sqlite_schema WHERE name = 'native_publications' "
            "AND type IN ('table', 'view')"
        ).fetchone()
        is not None
    )


def native_review_tasks(cursor: sqlite3.Cursor) -> frozenset[str]:
    if not _has_publication_reader(cursor):
        return frozenset()
    return frozenset(
        task_id
        for (task_id,) in cursor.execute("SELECT task_id FROM main.native_publications")
    )


class FreshNativeReview:
    """Single dispatch's in-memory proof, backed by a non-reusable disk reservation."""

    def __init__(self, task_id: str, publication: _NativeReviewPublication):
        self.task_id = task_id
        self.publication = publication
        self.refusal: str | None = None
        self._reserved = False
        self._proof: tuple[Path, Callable[[], bool]] | None = None

    def matches(
        self, task_id: str, publication: _NativeReviewPublication | None
    ) -> bool:
        return self.task_id == task_id and self.publication == publication

    def reserve(self) -> None:
        # Key on the immutable publication PR, not on mutable task assignment,
        # board/alias or DB selection. Even a partial receipt consumes the attempt.
        if self._reserved:
            raise ValueError(REFUSAL)
        key = (self.publication.repository, self.publication.pull_number)
        name = sha256(json.dumps(key).encode()).hexdigest()
        marker = _marker()
        if not _trusted_directory_exists(marker.parent):
            raise ValueError(REFUSAL)
        parent_fd = _open_directory(marker.parent)
        try:
            marker_fd = _open_directory(Path(marker.name), dir_fd=parent_fd)
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=marker_fd,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as receipt:
                    json.dump(
                        {
                            "task_id": self.task_id,
                            "publication": asdict(self.publication),
                        },
                        receipt,
                    )
                    receipt.flush()
                    os.fsync(receipt.fileno())
                os.fsync(marker_fd)
            finally:
                os.close(marker_fd)
        finally:
            os.close(parent_fd)
        self._reserved = True

    def provisioned(self, workspace: Path, verify: Callable[[], bool]) -> None:
        if not self._reserved or self._proof is not None:
            raise ValueError(REFUSAL)
        self._proof = (workspace, verify)

    def consume(
        self,
        task_id: str,
        publication: _NativeReviewPublication | None,
        workspace: str | None,
    ) -> bool:
        proof, self._proof = self._proof, None
        self._reserved = False
        return (
            proof is not None
            and workspace == str(proof[0])
            and self.matches(task_id, publication)
            and proof[1]()
        )
