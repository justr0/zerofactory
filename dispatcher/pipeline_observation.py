"""Best-effort display observations. Never used to authorize dispatcher work."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager, suppress
from errno import EEXIST, ENOTEMPTY
from itertools import islice
from pathlib import Path
from typing import Any, Mapping

try:
    from ..paths import get_zerofactory_stop_marker_root
except ImportError:
    from paths import get_zerofactory_stop_marker_root

DIGEST_FIELDS = (
    "id",
    "created_at",
    "board_slug",
    "repo_alias",
    "status",
    "assignee",
    "pr_url",
    "workspace_path",
    "branch_name",
    "worker_pid",
    "started_at",
    "blocked_reason",
    "metadata",
    "updated_at",
)


def digest(row: Mapping[str, Any]) -> str:
    facts = {k: row[k] for k in DIGEST_FIELDS if k in row.keys()}
    if isinstance(facts.get("metadata"), str):
        facts["metadata"] = json.loads(facts["metadata"])
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


def approved_park(row: Mapping[str, Any]) -> bool:
    row = dict(row)
    meta = row.get("metadata")
    try:
        if isinstance(meta, str):
            meta = json.loads(meta)
    except ValueError:
        return False
    return bool(
        isinstance(meta, dict)
        and row.get("status") == "blocked"
        and row.get("assignee") == "human"
        and row.get("pr_url")
        and not row.get("worker_pid")
        and not row.get("workspace_path")
        and meta.get("blocked_reason_type") == "approved"
        and not any(
            meta.get(k)
            for k in (
                "operator_pr_hold",
                "review_cap_reached",
                "conflict_retries",
                "permanently_blocked",
                "awaiting_pr",
                "pending_review_builder_route",
                "pending_checkout_add",
                "worker_pid",
                "conflict_review_feedback",
                "pending_review_park_fix",
            )
        )
        and not any(
            meta.get(k) is not None
            for k in (
                "pending_worker_transition",
                "pending_worker_timeout",
                "reviewer_handoff_worker_stop_unconfirmed",
                "worker_teardown_unconfirmed",
            )
        )
    )


def watermark(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_activity").fetchone()[0]


def record_packaging_retry(cursor, row, metadata: dict, now: int) -> None:
    """Bind the display hint to the row committed by the actual retry path."""
    with suppress(sqlite3.Error, TypeError, ValueError):
        fingerprint = digest(dict(row, metadata=metadata, updated_at=now))
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'dispatcher', 'pipeline_packaging_retry', ?, ?)",
            (row["id"], fingerprint, now),
        )


def _open_database(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
    conn.row_factory = sqlite3.Row
    return conn


def begin_pr_observation(
    row: Mapping[str, Any], db: Path
) -> tuple[str, int, int] | None:
    if not approved_park(row):
        return None
    try:
        with closing(_open_database(db)) as conn:
            conn.execute("BEGIN")
            current = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (row["id"],)
            ).fetchone()
            park = digest(row)
            if current is not None and digest(current) == park:
                previous = conn.execute(
                    "SELECT revision FROM task_pr_observations WHERE task_id = ?",
                    (row["id"],),
                ).fetchone()
                return park, watermark(conn), previous[0] if previous is not None else 0
    except (sqlite3.Error, OSError, ValueError):
        pass
    return None


def publish_pr_observation(
    task_id: str, db: Path, fence: tuple[str, int, int], fact: dict
) -> None:
    park, after, revision = fence
    try:
        with closing(_open_database(db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if current is None or digest(current) != park or not approved_park(current):
                return
            previous = conn.execute(
                "SELECT revision FROM task_pr_observations WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if revision != (previous[0] if previous is not None else 0):
                return
            tail = conn.execute(
                "SELECT task_id FROM task_activity WHERE id > ? ORDER BY id LIMIT 513",
                (after,),
            ).fetchall()
            if len(tail) > 512 or any(r[0] == task_id for r in tail):
                return
            # Unknown is evidence too: it supersedes known results and fences out
            # other probes that started before this one published.
            payload = dict(fact, version=1, park=park)
            if "observed" not in payload:
                payload["observed"] = int(time.time())
            conn.execute(
                """
                INSERT INTO task_pr_observations (task_id, revision, audit_watermark, details)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    revision = excluded.revision,
                    audit_watermark = excluded.audit_watermark,
                    details = excluded.details
                """,
                (
                    task_id,
                    revision + 1,
                    after,
                    json.dumps(payload, separators=(",", ":")),
                ),
            )
    except (sqlite3.Error, OSError, ValueError):
        pass


def pr_observation(
    row,
    meta: dict,
    data: dict,
    *,
    head_approved: bool,
    probe_queue: Callable[[], bool | None] | None = None,
) -> dict:
    from .scheduler import _github_pr_identity

    identity = _github_pr_identity(row["pr_url"])
    head, node = data.get("headRefOid"), data.get("id")
    if (
        not identity
        or identity != _github_pr_identity(data.get("url"))
        or not isinstance(head, str)
        or not re.fullmatch(r"[a-fA-F0-9]{40}", head)
        or not isinstance(node, str)
        or not 0 < len(node) <= 128
        or data.get("state") != "OPEN"
    ):
        return {"result": "unknown"}
    result, reason = "unknown", "unconfirmed"
    merge_state = data.get("mergeStateStatus")
    queue = meta.get("review_queued_approval")
    park = meta.get("review_park_cleanup")
    anchored_node = park.get("pr_id") if isinstance(park, dict) else None
    if anchored_node and anchored_node != node:
        return {"result": "unknown"}
    if "review_queued_approval" in meta and not (
        isinstance(queue, dict)
        and queue.get("pr_id") == node
        and queue.get("head") == head
        and _github_pr_identity(queue.get("pr_url")) == identity
    ):
        return {"result": "unknown"}
    if (
        data.get("isDraft") is True
        or data.get("mergeable") == "CONFLICTING"
        or data.get("reviewDecision") == "CHANGES_REQUESTED"
        or merge_state in ("BLOCKED", "BEHIND", "DIRTY", "DRAFT")
    ):
        result, reason = "blocked", "github_hold"
    elif (
        head_approved
        and data.get("reviewDecision") == "APPROVED"
        and data.get("isDraft") is False
        and data.get("mergeable") == "MERGEABLE"
        and merge_state in ("CLEAN", "UNSTABLE", "HAS_HOOKS")
        and probe_queue is not None
    ):
        queue_pending = probe_queue()
        if queue_pending is True:
            result, reason = "queue", "github_queue"
        elif queue_pending is False and merge_state == "CLEAN":
            result, reason = "manual", "clean"
    return dict(
        result=result,
        reason=reason,
        pr=identity,
        node=node,
        head=head,
        observed=int(time.time()),
    )


def _packaging_root() -> Path:
    return get_zerofactory_stop_marker_root().with_name("zerofactory-pipeline")


def _attempt_dir(task_id: str, db: Path) -> Path:
    namespace = hashlib.sha256(
        os.fsencode(db.resolve()) + b"\0" + task_id.encode()
    ).hexdigest()
    return _packaging_root() / namespace


def _private_dir(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & 0x400
        and (os.name == "nt" or not info.st_mode & 0o077 and info.st_uid == os.getuid())
    )


def _read_pointer(path: Path) -> bytes:
    if not _regular_leaf(path):
        raise ValueError("Not a packaging observation")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Not a packaging observation")
        return source.read(513)


def _windows_leaf(path: Path, *, publish: bool):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    handle = create(
        str(path),
        0x80000000,
        0 if publish else 7,
        None,
        1 if publish else 3,
        0x00200000,
        None,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return lambda: close(handle)


def _open_leaf(path: Path, *, publish: bool):
    if os.name == "nt":
        return _windows_leaf(path, publish=publish)
    import fcntl

    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_RDWR | os.O_CREAT | os.O_EXCL if publish else os.O_RDONLY
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Not a packaging attempt")
        fcntl.flock(fd, (fcntl.LOCK_EX if publish else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return lambda: os.close(fd)


@contextmanager
def _try_packaging_store_lock(root: Path):
    from .process_manager import (
        _MARKER_LOCK_EX,
        _MARKER_LOCK_UN,
        _marker_flock,
        _open_windows_stop_marker_lock,
    )

    # Use the same lock file and platform primitives as _stop_marker_lock,
    # but don't wait for a display-only write.
    path = root / ".stop-marker.lock"
    if os.name == "nt":
        try:
            from ..zf_wincompat import LOCK_NB
        except ImportError:
            from zf_wincompat import LOCK_NB

        fd = _open_windows_stop_marker_lock(path)
    else:
        from fcntl import LOCK_NB

        fd = os.open(
            path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Not a packaging store lock")
        _marker_flock(fd, _MARKER_LOCK_EX | LOCK_NB)
        try:
            yield
        finally:
            _marker_flock(fd, _MARKER_LOCK_UN)
    finally:
        os.close(fd)


def _nonce(data: dict) -> str:
    value = data["nonce"]
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Invalid attempt nonce")
    return value


def _remove_packaging_pointer(folder: Path, payload_hash: str) -> None:
    """Remove only the retired pointer, with the store lock held."""
    try:
        if not _private_dir(folder):
            return
        pointer = folder / "current"
        try:
            current = _read_pointer(pointer)
        except FileNotFoundError:
            pass
        except ValueError:
            return
        else:
            if hashlib.sha256(current).hexdigest() != payload_hash:
                return
            pointer.unlink()
        try:
            folder.rmdir()
        except OSError as exc:
            if exc.errno not in (EEXIST, ENOTEMPTY):
                raise
    except FileNotFoundError:
        pass


_PACKAGING_SWEEP_BATCH = 16
_packaging_scan: tuple[Path, Generator[None, None, None]] | None = None


def _scan_packaging_attempts(root: Path) -> Generator[None, None, None]:
    # These are traversal cursors, not retirement tickets. Rotate through a
    # bounded set of folders so a large one cannot monopolize a cycle.
    folders: deque[Generator[None, None, None]] = deque()
    with os.scandir(root) as entries:
        root_exhausted = False
        try:
            while not root_exhausted or folders:
                for _ in range(
                    0 if root_exhausted else _PACKAGING_SWEEP_BATCH - len(folders)
                ):
                    entry = next(entries, None)
                    if entry is None:
                        root_exhausted = True
                        break
                    if re.fullmatch(r"[0-9a-f]{64}", entry.name):
                        folder = Path(entry.path)
                        with suppress(OSError, ValueError, KeyError, TypeError):
                            _reap_packaging_attempt(folder)
                        folders.append(_scan_packaging_folder(folder))

                for _ in range(_PACKAGING_SWEEP_BATCH):
                    if not folders:
                        break
                    scan = folders.popleft()
                    with suppress(StopIteration):
                        next(scan)
                        folders.append(scan)
                if not root_exhausted or folders:
                    yield
        finally:
            for scan in folders:
                scan.close()


def _scan_packaging_folder(folder: Path) -> Generator[None, None, None]:
    with suppress(OSError):
        if not _private_dir(folder):
            return
        with os.scandir(folder) as entries:
            for entry in entries:
                match = re.fullmatch(r"([0-9a-f]{32})(?:\.tmp)?", entry.name)
                if match or entry.name == "current":
                    with suppress(OSError, ValueError, KeyError, TypeError):
                        _reap_packaging_attempt(folder, match[1] if match else None)
                yield
    with suppress(OSError):
        if _private_dir(folder):
            folder.rmdir()


def _reap_abandoned_packaging_attempts(root: Path) -> None:
    global _packaging_scan
    if _packaging_scan is None or _packaging_scan[0] != root:
        if _packaging_scan is not None:
            _packaging_scan[1].close()
        _packaging_scan = root, _scan_packaging_attempts(root)
    if next(_packaging_scan[1], False) is False:
        _packaging_scan = None


def _reap_packaging_attempt(folder: Path, nonce: str | None = None) -> None:
    if not _private_dir(folder):
        return
    payload_hash = None
    try:
        raw, data = _read_packaging_attempt(folder / "current")
    except FileNotFoundError:
        if nonce is None:
            return
    else:
        current = _nonce(data)
        if nonce is None or nonce == current:
            if not re.fullmatch(r"[0-9a-f]{64}", data["fingerprint"]):
                return
            nonce = current
            payload_hash = hashlib.sha256(raw).hexdigest()

    # With publication excluded by the store lock, a missing leaf proves the
    # attempt is inactive. An existing leaf must be regular and unlocked.
    leaf = folder / nonce
    try:
        regular = _regular_leaf(leaf)
    except FileNotFoundError:
        pass
    else:
        if not regular:
            return
        # Teardown can still remove the leaf after releasing its handle.
        with suppress(FileNotFoundError):
            _open_leaf(leaf, publish=False)()
            leaf.unlink(missing_ok=True)
    temp = folder / f"{nonce}.tmp"
    with suppress(FileNotFoundError):
        if _regular_leaf(temp):
            temp.unlink(missing_ok=True)
    if payload_hash is not None:
        _remove_packaging_pointer(folder, payload_hash)


def _reap_retired_packaging_pointers(root: Path) -> None:
    # Contended/failed teardowns write tickets for exact payload hashes.
    retired = root / ".retired"
    with suppress(OSError):
        if not _private_dir(retired):
            return
        with os.scandir(retired) as entries:
            for entry in islice(entries, _PACKAGING_SWEEP_BATCH):
                match = re.fullmatch(r"([0-9a-f]{64})\.([0-9a-f]{64})", entry.name)
                if match:
                    with suppress(OSError):
                        _remove_packaging_pointer(root / match[1], match[2])
                        os.unlink(entry.path)


def sweep_retired_packaging_pointers() -> None:
    """Reap retired pointers and abandoned attempts without waiting on a publisher."""
    with suppress(OSError, ValueError, RuntimeError, ImportError, AttributeError):
        root = _packaging_root()
        if _private_dir(root):
            with _try_packaging_store_lock(root):
                _reap_retired_packaging_pointers(root)
                _reap_abandoned_packaging_attempts(root)


def begin_packaging(row, db: Path, conn: sqlite3.Connection):
    """Publish only after the exclusive attempt handle is held; return cleanup."""
    release = None
    try:
        if row["status"] != "running":
            return None
        folder = _attempt_dir(row["id"], db)
        root = folder.parent
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _private_dir(root):
            return None
        pointer = folder / "current"
        nonce = secrets.token_hex(16)
        leaf, temp = folder / nonce, folder / f"{nonce}.tmp"
        payload = json.dumps(
            dict(
                version=1,
                nonce=nonce,
                fingerprint=digest(row),
                audit_watermark=watermark(conn),
            )
        ).encode()
        # Lock the stable store, not the removable task directory, so reading
        # and unlinking current cannot straddle another publisher's replace.
        with _try_packaging_store_lock(root):
            _reap_retired_packaging_pointers(root)
            folder.mkdir(mode=0o700, exist_ok=True)
            if not _private_dir(folder):
                return None
            try:
                release = _open_leaf(leaf, publish=True)
                with suppress(OSError, ValueError, KeyError, TypeError):
                    previous = folder / _nonce(json.loads(_read_pointer(pointer)))
                    if _regular_leaf(previous):
                        _open_leaf(previous, publish=False)()
                        previous.unlink(missing_ok=True)
                with os.fdopen(
                    os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as stream:
                    stream.write(payload)
                temp.replace(pointer)
            except (OSError, ValueError, ImportError, AttributeError):
                if release is not None:
                    teardown, release = release, None
                    with suppress(OSError):
                        teardown()
                    with suppress(OSError):
                        leaf.unlink(missing_ok=True)
                    with suppress(OSError):
                        temp.unlink(missing_ok=True)
                with suppress(OSError):
                    folder.rmdir()
                return None
    except (sqlite3.Error, OSError, ValueError, TypeError, ImportError, AttributeError):
        if release is not None:
            with suppress(OSError):
                release()
        return None

    pending = True
    ticket = None

    def finish():
        nonlocal release, pending, ticket
        if not pending:
            return
        if release is not None:
            teardown, release = release, None
            with suppress(OSError):
                teardown()
            # Only this attempt owns its nonce. Retire it even if current is locked.
            with suppress(OSError):
                if _private_dir(root) and _private_dir(folder) and _regular_leaf(leaf):
                    leaf.unlink(missing_ok=True)
        payload_hash = hashlib.sha256(payload).hexdigest()
        try:
            if not _private_dir(root):
                return
            with _try_packaging_store_lock(root):
                _remove_packaging_pointer(folder, payload_hash)
                if ticket is not None:
                    with suppress(FileNotFoundError):
                        if _private_dir(ticket.parent):
                            ticket.unlink(missing_ok=True)
            pending = False
        except (ValueError, ImportError, AttributeError):
            pass
        except OSError:
            # This is not a pointer update: record the exact retired payload
            # for a later cycle or publisher, even if finish is never retried.
            with suppress(OSError):
                retired = root / ".retired"
                if _private_dir(root):
                    retired.mkdir(mode=0o700, exist_ok=True)
                    if _private_dir(retired):
                        ticket = retired / f"{folder.name}.{payload_hash}"
                        ticket.touch(mode=0o600, exist_ok=False)

    return finish


def _regular_leaf(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISREG(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & 0x400
    )


def _read_packaging_attempt(pointer: Path) -> tuple[bytes, dict]:
    raw = _read_pointer(pointer)
    if len(raw) > 512:
        raise ValueError("Oversized packaging observation")
    data = json.loads(raw)
    after = data["audit_watermark"]
    if data["version"] != 1 or type(after) is not int or after < 0:
        raise ValueError("Invalid packaging observation")
    return raw, data


def packaging_active(
    row: dict, db: Path, events: list[dict], floor: int | None
) -> bool:
    try:
        folder = _attempt_dir(row["id"], db)
        pointer = folder / "current"
        if not _private_dir(folder.parent) or not _private_dir(folder):
            return False
        raw, data = _read_packaging_attempt(pointer)
        after = data["audit_watermark"]
        if (
            (floor is not None and floor > after)
            or (events and events[0]["id"] > after)
            or data["fingerprint"] != digest(row)
        ):
            return False
        leaf = folder / _nonce(data)
        if not _regular_leaf(leaf):
            return False
        try:
            _open_leaf(leaf, publish=False)()
        except OSError as exc:
            busy = (
                getattr(exc, "winerror", None) == 32
                if os.name == "nt"
                else isinstance(exc, BlockingIOError)
            )
            return busy and raw == _read_pointer(pointer)
    except (OSError, ValueError, KeyError, TypeError, ImportError, AttributeError):
        pass
    return False
