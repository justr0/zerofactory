"""Best-effort display observations. Never used to authorize dispatcher work."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, suppress
from datetime import datetime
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


def begin_pr_observation(row: Mapping[str, Any], db: Path) -> tuple[str, int] | None:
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
                return park, watermark(conn)
    except (sqlite3.Error, OSError, ValueError):
        pass
    return None


def publish_pr_observation(
    task_id: str, db: Path, fence: tuple[str, int], fact: dict
) -> None:
    park, after = fence
    try:
        with closing(_open_database(db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if current is None or digest(current) != park or not approved_park(current):
                return
            tail = conn.execute(
                "SELECT task_id FROM task_activity WHERE id > ? ORDER BY id LIMIT 513",
                (after,),
            ).fetchall()
            if len(tail) > 512 or any(r[0] == task_id for r in tail):
                return
            if fact["result"] == "unknown":
                # Absence is already unknown. Only write when a published
                # observation could otherwise keep an old label visible.
                previous = conn.execute(
                    "SELECT action FROM (SELECT id, task_id, action FROM task_activity "
                    "ORDER BY id DESC LIMIT 512) WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if previous is None or previous[0] != "pipeline_pr_observed":
                    return
            now = int(time.time())
            payload = dict(fact, version=1, park=park)
            payload.setdefault("observed", now)
            published = conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'pipeline_pr_observed', ?, ?)",
                (task_id, json.dumps(payload, separators=(",", ":")), now),
            )
            # Keep a fresh activity ID visible to fences captured before this poll.
            conn.execute(
                "DELETE FROM task_activity WHERE task_id = ? AND actor = 'dispatcher' "
                "AND action = 'pipeline_pr_observed' AND id < ?",
                (task_id, published.lastrowid),
            )
    except (sqlite3.Error, OSError, ValueError):
        pass


def pr_observation(
    row, meta: dict, data: dict, *, head_approved: bool, queue_pending=None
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
    queue_matches = (
        isinstance(queue, dict)
        and queue.get("pr_id") == node
        and queue.get("head") == head
        and _github_pr_identity(queue.get("pr_url")) == identity
    )
    auto = data.get("autoMergeRequest")
    enabled = False
    if isinstance(auto, dict) and isinstance(auto.get("enabledAt"), str):
        try:
            enabled = (
                datetime.fromisoformat(auto["enabledAt"].replace("Z", "+00:00")).tzinfo
                is not None
            )
        except ValueError:
            pass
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
    ):
        if (queue_pending is True and queue_matches) or (
            enabled and (queue is None or queue_matches)
        ):
            result, reason = "queue", "github_queue"
        elif (
            merge_state == "CLEAN"
            and "autoMergeRequest" in data
            and auto is None
            # The cancellation flag doesn't pin the head actually checked.
            and queue is None
            and not (
                isinstance(park, dict)
                and (park.get("automerge_queued") or park.get("branch_lease"))
            )
        ):
            result, reason = "manual", "clean"
    return dict(
        result=result,
        reason=reason,
        pr=identity,
        node=node,
        head=head,
        observed=int(time.time()),
    )


def _attempt_dir(task_id: str, db: Path) -> Path:
    namespace = hashlib.sha256(
        os.fsencode(db.resolve()) + b"\0" + task_id.encode()
    ).hexdigest()
    return (
        get_zerofactory_stop_marker_root().with_name("zerofactory-pipeline") / namespace
    )


def _private_dir(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & 0x400
        and (os.name == "nt" or not info.st_mode & 0o077 and info.st_uid == os.getuid())
    )


def _read_pointer(path: Path) -> bytes:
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


def _nonce(data: dict) -> str:
    value = data["nonce"]
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Invalid attempt nonce")
    return value


def begin_packaging(row, db: Path, conn: sqlite3.Connection):
    """Publish only after the exclusive attempt handle is held; return cleanup."""
    release = None
    try:
        folder = _attempt_dir(row["id"], db)
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _private_dir(folder.parent):
            return None
        folder.mkdir(mode=0o700, exist_ok=True)
        if not _private_dir(folder):
            return None
        pointer = folder / "current"
        nonce = secrets.token_hex(16)
        leaf, temp = folder / nonce, folder / f"{nonce}.tmp"
        if row["status"] != "running":
            return None
        payload = json.dumps(
            dict(
                version=1,
                nonce=nonce,
                fingerprint=digest(row),
                audit_watermark=watermark(conn),
            )
        ).encode()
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
    except (sqlite3.Error, OSError, ValueError, TypeError, ImportError, AttributeError):
        if release is not None:
            with suppress(OSError):
                release()
            with suppress(OSError):
                leaf.unlink(missing_ok=True)
            with suppress(OSError):
                temp.unlink(missing_ok=True)
        return None

    def finish():
        nonlocal release
        if release is None:
            return
        teardown, release = release, None
        with suppress(OSError):
            teardown()
        with suppress(OSError):
            leaf.unlink(missing_ok=True)

    return finish


def _regular_leaf(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISREG(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & 0x400
    )


def packaging_active(
    row: dict, db: Path, events: list[dict], floor: int | None
) -> bool:
    try:
        folder = _attempt_dir(row["id"], db)
        pointer = folder / "current"
        if (
            not _private_dir(folder.parent)
            or not _private_dir(folder)
            or not _regular_leaf(pointer)
        ):
            return False
        raw = _read_pointer(pointer)
        data = json.loads(raw)
        after = data["audit_watermark"]
        if (
            len(raw) > 512
            or data["version"] != 1
            or type(after) is not int
            or after < 0
            or (floor is not None and floor > after)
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
