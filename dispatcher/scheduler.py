"""Core dispatch loop, task claiming, scheduling, and background thread management."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager

import json
import errno
import os
import re
import sys
from pathlib import Path
import sqlite3

if os.name == "nt":
    try:
        import zf_wincompat as fcntl
    except ImportError:
        from .. import zf_wincompat as fcntl  # type: ignore
else:
    import fcntl
import subprocess
import threading
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from ..git_url import parse_git_url
except (ImportError, ValueError):
    from git_url import parse_git_url

try:
    from ..paths import (
        derive_task_stage, resolve_local_git_checkout, validate_zerofactory_db_path,
    )
except (ImportError, ValueError):
    from paths import (
        derive_task_stage, resolve_local_git_checkout, validate_zerofactory_db_path,
    )

from .block_reason import (
    park_task_with_reason,
    record_block_reason_change,
    resolve_block_reason,
)
from .config import (
    DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
    DEFAULT_IDLE_SCAN_MAX_TODO,
    DEFAULT_MAX_ACTIVE_TASKS,
    DEFAULT_MAX_CONCURRENT_LLM_WORKERS,
    DEFAULT_MAX_CONCURRENT_WORKERS,
    DISPATCH_INTERVAL_SECONDS,
    VALID_TODO_ASSIGNEES,
    _active_scanners,
    _active_workers,
    _dispatcher_lock,
    _last_idle_scan_times,
    _log,
    get_dispatcher_lock_path,
    is_worker_or_child_process,
    load_settings,
    StepTracker,
    log_step_state,
    normalize_assignee,
)
from .git_ops import git_subprocess_env
from .process_manager import (
    _active_worker_db_identity,
    _identity_is_valid,
    _kernel_boot_id,
    _windows_boot_identity,
    WorkerTeardownUnconfirmed,
    database_path_for_connection,
    get_worker_process_identity,
    is_pid_alive,
)
from .reaper import _legacy_pid_evidence_agrees
from .worker_spawner import WorkerSpawnRejected
from . import review_cap_arbitration as _cap_arb
from .state_machine import transition_task
from .worktree import (
    _CHECKOUT_OWNER_MATCH,
    _PENDING_CHECKOUT_ADD,
    _checkout_file_lock,
    _checkout_owner,
    _checkout_owner_snapshot,
    _checkout_repository_link,
    _checkout_setup_assignee,
    _task_checkout_lock_path,
)


def _apply_child_free_spawn_failure(
    conn: sqlite3.Connection,
    task_id: str,
    assignee: str,
    execution_id: str,
    original_status: str,
    error: BaseException,
    db_path: Path,
    now: int,
) -> bool:
    """Release the child-free reservation and update only its own dispatch claim."""
    import dispatcher as _disp

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        meta = {}
        if row is not None:
            try:
                meta = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                return False
            if not isinstance(meta, dict):
                return False
            if meta.get("worker_execution_id") == execution_id and (
                row["worker_pid"] is not None
                or "worker_pid" in meta
                or "worker_process_identity" in meta
                or _has_unresolved_worker_evidence(row, meta, db_path)
            ):
                return False

        removed = conn.execute(
            "DELETE FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ? AND state = 'reserved'",
            (task_id, execution_id),
        )
        if removed.rowcount != 1:
            return False
        if not _spawn_claim_matches(row, assignee, execution_id):
            return True

        revert_status = "triage" if original_status == "triage" else "todo"
        metadata_patch: dict[str, Any] = {"spawning_at": None}
        reason = None
        if isinstance(error, OSError) and error.errno in (
            errno.E2BIG,
            errno.EINVAL,
            errno.EACCES,
            errno.ENOEXEC,
            errno.ENOENT,
            errno.EIO,
        ):
            retries = int(meta.get("spawn_failure_retries", 0)) + 1
            if retries == 1:
                metadata_patch["spawn_failure_origin"] = {
                    "status": original_status,
                    "assignee": assignee,
                    "triage_phase": meta.get("triage_phase"),
                }
            max_retries = max(1, _disp.get_max_worker_retries())
            metadata_patch["spawn_failure_retries"] = retries
            metadata_patch["last_spawn_failure"] = {
                "errno": error.errno,
                "error": str(error)[:500],
                "failed_at": now,
            }
            if retries >= max_retries:
                reason = (
                    "Deterministic worker spawn failure after "
                    f"{retries} attempts (limit {max_retries}): {error}"
                )
                if meta.get("triage_phase") == "recovery":
                    summary = meta.get("blocked_reason") or meta.get("failure_summary")
                    if isinstance(summary, str) and summary:
                        metadata_patch["failure_summary"] = summary
                metadata_patch.update(
                    blocked_reason=reason,
                    blocked_reason_type="stuck",
                    permanently_blocked=True,
                )
            else:
                _log.warning(
                    "Deterministic worker spawn failure for task %s "
                    "(%d/%d); retrying: %s",
                    task_id,
                    retries,
                    max_retries,
                    error,
                )

        transition_task(
            conn,
            task_id,
            "blocked" if reason else revert_status,
            target_assignee="human" if reason else None,
            blocked_reason=reason,
            metadata_patch=metadata_patch,
            actor="dispatcher",
            comment=f"Blocked: {reason}" if reason else None,
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot=dict(row),
            caller_managed_transaction=True,
        )
    return True


def _is_stop_marker_error(error: BaseException) -> bool:
    """Recognize stop-marker failures across top-level/package import aliases."""
    return (
        getattr(type(error), "is_stop_marker_error", False) is True
        or getattr(error, "is_stop_marker_error", False) is True
    )


def _is_worker_teardown_unconfirmed(error: BaseException) -> bool:
    """Recognize tagged teardown failures across module import aliases."""
    return (
        getattr(type(error), "is_worker_teardown_unconfirmed", False) is True
        or getattr(error, "is_worker_teardown_unconfirmed", False) is True
    )


def _spawn_failure_has_no_child_evidence(
    task_id: str,
    error: BaseException,
    db_path: str | Path,
    execution_id: str,
) -> bool:
    """Release a reservation only when this spawn attempt has no child evidence."""
    proc = _active_workers.get(task_id)
    if proc is not None and (
        getattr(proc, "_zerofactory_worker_execution_id", None) == execution_id
    ):
        try:
            proc_db_path = str(
                Path(getattr(proc, "_zerofactory_worker_db_path"))
                .expanduser()
                .resolve()
            )
            requested_db_path = str(Path(db_path).expanduser().resolve())
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            proc_db_path = requested_db_path = None
        if proc_db_path is not None and proc_db_path == requested_db_path:
            return False
    return not any(
        getattr(error, name, None) is not None
        for name in (
            "pid",
            "worker_pid",
            "spawned_pid",
            "identity",
            "worker_identity",
            "session_id",
            "worker_session_id",
            "worker_process_identity",
            "process_identity",
            "process",
            "process_handle",
            "child",
        )
    )


def _has_pending_worker_outcome(meta: dict[str, Any]) -> bool:
    return "pending_worker_transition" in meta or "pending_worker_timeout" in meta


def _has_unresolved_worker_evidence(
    row: sqlite3.Row,
    meta: dict[str, Any],
    db_path: Path | None = None,
    *,
    include_quarantine: bool = True,
) -> bool:
    """Treat persisted worker evidence as occupied until teardown is confirmed.

    This probe is deliberately read-only: task IDs are not globally unique, so
    an in-memory Popen handle or PID liveness check cannot safely identify the
    worker owned by this database row.
    """
    if meta.get("reviewer_handoff_worker_stop_unconfirmed") is True:
        return True
    if meta.get("worker_teardown_unconfirmed") is True:
        return True
    if include_quarantine and meta.get("superseded_worker_stop_pending"):
        return True
    if _has_pending_worker_outcome(meta):
        return True
    if meta.get("reviewer_handoff_worker_stop_unconfirmed") is False:
        return False

    identity = meta.get("worker_process_identity")
    if (
        isinstance(identity, dict)
        and db_path is not None
        and identity.get("db_path") == _database_identity(db_path)
    ):
        return True

    for pid in (row["worker_pid"], meta.get("worker_pid")):
        if type(pid) is int and pid > 1:
            return True

    sessions = meta.get("sessions")
    return isinstance(sessions, list) and any(
        isinstance(session, dict) and session.get("status") == "ongoing"
        for session in sessions
    )


def _occupies_llm_worker_slot(row: sqlite3.Row, db_path: Path | None) -> bool:
    running = row["status"] == "running"
    if running and derive_task_stage(
        row["status"], row["assignee"], row["pr_url"], row["metadata"]
    ) != "packaging":
        return True
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    return (
        isinstance(meta, dict)
        and (running or bool(meta.get("reviewer_handoff_pending")))
        # Quarantines are counted separately by execution.
        and _has_unresolved_worker_evidence(row, meta, db_path, include_quarantine=False)
    )


def _count_running_agent_tasks(
    cursor: sqlite3.Cursor,
    excluded_task_ids: set[str] | frozenset[str] = frozenset(),
    db_path: Path | None = None,
) -> int:
    """Count running agent stages and unresolved workers outside those stages."""
    rows = cursor.execute(
        "SELECT id, status, assignee, pr_url, metadata, worker_pid "
        "FROM tasks WHERE status IN ('running', 'blocked', 'todo')"
    ).fetchall()

    return sum(
        _occupies_llm_worker_slot(row, db_path)
        for row in rows
        if str(row["id"]) not in excluded_task_ids
    )


def _task_worktree_boundary(
    board_slug: str | None, task_id: str, repo_path: Path | None
) -> tuple[Path, Path]:
    """Return the canonical worktree base and lexical per-task root."""
    from .worktree import _validate_worktree_component

    safe_task_id = _validate_worktree_component(task_id, "task_id")
    if board_slug:
        from paths import get_board_worktrees_dir

        worktree_base = get_board_worktrees_dir(board_slug)
    else:
        if repo_path is None:
            raise ValueError("repository path is required for an unboarded task")
        worktree_base = repo_path.parent / f"{repo_path.name}-worktrees"
    worktree_base = worktree_base.resolve()
    return worktree_base, worktree_base / safe_task_id


def _safe_task_workspace_path(
    workspace: str | Path,
    board_slug: str | None,
    task_id: str,
    repo_path: Path | None,
    phase: str,
) -> str | None:
    from .worktree import _validate_worktree_destination

    try:
        worktree_base, task_root = _task_worktree_boundary(
            board_slug, task_id, repo_path
        )
        return str(
            _validate_worktree_destination(Path(workspace), task_root, worktree_base)
        )
    except (OSError, TypeError, ValueError) as exc:
        log_step_state(phase, task_id, "failed", f"unsafe task workspace: {exc}")
        return None


def _resolve_task_repo(
    dispatcher: Any,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    repo_alias: str | None,
    phase: str,
) -> tuple[Path | None, bool]:
    task_id = str(row["id"])
    tenant = row["tenant"] if "tenant" in row.keys() else None
    try:
        repo_path = dispatcher.resolve_task_repo_path(
            cursor, row["board_slug"], tenant, repo_alias=repo_alias
        )
        if not repo_path:
            raise ValueError("repository path could not be resolved")
        return repo_path, False
    except Exception as exc:
        log_step_state(phase, task_id, "failed", f"repository resolution failed: {exc}")
        return None, True


def _git_common_dir(checkout: Path) -> Path:
    if not (checkout / ".git").exists():
        raise ValueError("path is not a Git checkout")
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=checkout, env=git_subprocess_env(), capture_output=True, text=True, timeout=5,
    )
    common = Path(result.stdout.strip())
    if result.returncode or not common.is_absolute():
        raise ValueError("cannot establish Git checkout repository")
    return common.resolve(strict=True)


def _repository_origin_url(repo: Path) -> str:
    origin = subprocess.run(
        ["git", "config", "--local", "--get", "remote.origin.url"],
        cwd=repo, env=git_subprocess_env(), capture_output=True, text=True, timeout=5,
    )
    return origin.stdout.strip() if origin.returncode == 0 else ""


def _require_resolved_repository_url(repo: Path, url: str | None) -> None:
    url = (url or "").strip()
    local = resolve_local_git_checkout(url) if url else None
    if local == repo:
        return
    if local is None and url and _repository_origin_url(repo) == url:
        return
    raise ValueError("resolved Git repository does not match the board link")


def _resolve_conflict_repository(dispatcher, cursor, row):
    board_slug = row["board_slug"]
    repo_alias = (row["repo_alias"] or "").strip() or None
    link = _checkout_repository_link(cursor, board_slug, repo_alias)
    repo, failed = _resolve_task_repo(dispatcher, cursor, row, repo_alias, "pr_conflict")
    if failed or repo is None:
        raise ValueError("cannot resolve the task's primary repository")
    repo = repo.resolve(strict=True)
    if link is not None:
        _require_resolved_repository_url(repo, link[2])
    if _checkout_repository_link(cursor, board_slug, repo_alias) != link:
        raise ValueError("board repository link changed during resolution")
    return repo, (board_slug, repo_alias, link)


def _remote_repository_identity(url: str) -> tuple[str, str, str] | None:
    scp = re.fullmatch(r"[^@/:]+@([^/:]+):(.+)", url)
    origin = urlsplit(f"ssh://{scp[1]}/{scp[2]}" if scp else url)
    remote = re.fullmatch(
        r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
        origin.path.rstrip("/").removesuffix(".git"),
    )
    host = origin.hostname
    port = origin.port  # Invalid ports raise and defer conflict recovery.
    if (
        origin.scheme == "ssh"
        and host == "ssh.github.com"
        and origin.username == "git"
        and origin.password is None
        and port == 443
    ):
        host = "github.com"
    if origin.scheme in {"https", "http", "ssh", "git"} and host and remote:
        return host, remote[1].lower(), remote[2].lower()
    return None


def _require_missing_checkout_pr_repository(
    cursor: sqlite3.Cursor, primary: Path, binding: tuple, pr_url: str,
) -> None:
    board_slug, _, link = binding
    board_url = str(link[2] or "").strip() if link else _zf_board_git_url(cursor, board_slug)
    if board_url and link is None:
        _require_resolved_repository_url(primary, board_url)

    pr = urlsplit(pr_url)
    reference = re.fullmatch(
        r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/[0-9]+",
        pr.path.rstrip("/"),
    )
    origin_result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=primary, env=git_subprocess_env(), capture_output=True, text=True, timeout=5,
    )
    origin_url = origin_result.stdout.strip() if origin_result.returncode == 0 else ""
    board_remote = _remote_repository_identity(board_url)
    if not (pr.scheme == "https" and pr.hostname and reference):
        raise ValueError("cannot identify the saved PR repository")
    saved = (pr.hostname, reference[1].lower(), reference[2].lower())
    if _remote_repository_identity(origin_url) != saved or (
        board_remote is not None and board_remote != saved
    ):
        raise ValueError("bound primary repository does not match the saved PR")


def _journaled_conflict_repository(pending: dict) -> str:
    phase = pending.get("phase")
    if phase == "claimed":
        destination = pending.get("destination")
        repo = destination[0] if isinstance(destination, list) and len(destination) == 3 else None
    else:
        key = "plan" if phase == "preparing" else "intent"
        record = pending.get(key)
        repo = record.get("repo") if isinstance(record, dict) else None
    if phase not in ("claimed", "preparing", "adding", "published") or not isinstance(repo, str):
        raise ValueError("conflict checkout has no exact journaled repository")
    return repo


def _resume_checkout_add(
    dispatcher: Any,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    meta: dict[str, Any],
    db_path: Path,
    phase: str,
    repo_alias: str | None,
) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    """Retry the durable setup before consumers can use its recorded workspace."""
    task_id = str(row["id"])
    workspace = dispatcher.setup_worktree(
        cursor,
        task_id,
        row["title"],
        row["assignee"],
        row["tenant"],
        db_path,
        board_slug=row["board_slug"],
        repo_alias=repo_alias,
        expected_task=row,
    )
    if workspace and Path(workspace).exists():
        resumed = _checkout_setup_snapshot(cursor, row, meta, workspace, row["assignee"])
        if resumed is not None:
            return resumed
    log_step_state(phase, task_id, "deferred", "checkout provisioning is still pending")
    return None


def _checkout_setup_snapshot(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    meta: dict[str, Any],
    workspace: str,
    assignee: str,
) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    # Setup may have committed the intent, publication and unlock on its own.
    # Do not write back the pre-setup metadata or apply a stale candidate.
    latest = cursor.execute(
        "SELECT * FROM tasks WHERE id = ?", (row["id"],)
    ).fetchone()
    normalized_assignee, fallback_assignee = _checkout_setup_assignee(assignee)
    published = {
        "assignee": normalized_assignee,
        "workspace_kind": "dir",
        "workspace_path": workspace,
        "branch_name": f"task/{row['id']}",
    }
    if fallback_assignee:
        published["skills"] = "[]"
    if latest is None or any(
        latest[key] != published.get(key, row[key])
        for key in row.keys()
        if key != "metadata"
    ):
        return None
    try:
        latest_meta = json.loads(latest["metadata"] or "{}")
    except (TypeError, ValueError):
        return None
    if latest_meta != {
        key: value
        for key, value in meta.items()
        if key not in ("pending_checkout_add", _REVIEW_CAP_CHECKOUT)
    }:
        return None
    return latest, latest_meta


def _require_package_checkout_owner(cursor, row):
    owner, raw, current_meta = _checkout_owner(cursor, str(row["id"]))
    if (
        owner != _checkout_owner_snapshot(row)
        or raw != row["metadata"]
        or "pending_checkout_add" in current_meta
    ):
        raise ValueError("task checkout ownership changed")
    return owner, raw


class _PackageCheckoutChanged(ValueError):
    pass


def _check_package_snapshot(cursor: sqlite3.Cursor, row: sqlite3.Row) -> sqlite3.Row:
    latest = cursor.execute(
        "SELECT * FROM tasks WHERE id = ?", (row["id"],)
    ).fetchone()
    if latest is None or any(latest[key] != row[key] for key in row.keys()):
        raise _PackageCheckoutChanged("task checkout ownership changed")
    current_meta = json.loads(latest["metadata"] or "{}")
    if not isinstance(current_meta, dict) or _PENDING_CHECKOUT_ADD in current_meta:
        raise _PackageCheckoutChanged("task checkout provisioning is pending")
    return latest


@contextmanager
def _package_checkout_fence(cursor, row, db_path):
    fence = _task_checkout_lock_path(cursor.connection, db_path, str(row["id"]))
    with _checkout_file_lock(fence) as fd:
        if fd is None:
            raise _PackageCheckoutChanged("task checkout setup is in progress")
        _check_package_snapshot(cursor, row)
        yield


def _recover_package_workspace(
    dispatcher, cursor, row, meta, db_path, repo, repo_alias
) -> tuple[str | None, sqlite3.Row, bool]:
    from .worktree import _validate_worktree_component, _validate_worktree_destination

    task_id = str(row["id"])
    board_slug = row["board_slug"]
    target = _validate_worktree_component(repo_alias or repo.name, "repo_alias")
    worktree_base, task_root = _task_worktree_boundary(board_slug, task_id, repo)
    fence = _task_checkout_lock_path(cursor.connection, db_path, task_id)
    with _checkout_file_lock(fence) as fd:
        if fd is None:
            raise ValueError("task checkout setup is in progress")
        owner, raw = _require_package_checkout_owner(cursor, row)
        link = _checkout_repository_link(cursor, board_slug, repo_alias)
        if link is not None:
            _require_resolved_repository_url(repo.resolve(strict=True), link[2])
        primary_common = None

        checked_out = dispatcher._find_checked_out_worktree(repo, f"task/{task_id}")
        # An unrecorded sibling is not evidence of a primary checkout, even
        # when its name coincides with the primary repository's directory name.
        primary_destination = task_root / target
        candidates = [primary_destination, task_root]
        if row["workspace_path"]:
            candidates.append(Path(row["workspace_path"]))
        if checked_out:
            candidates.append(Path(checked_out))
        for candidate in candidates:
            if not os.path.lexists(candidate):
                continue
            try:
                checkout = _validate_worktree_destination(candidate, task_root, worktree_base)
            except (OSError, ValueError):
                if candidate == primary_destination:
                    raise
                continue
            if candidate == primary_destination and checkout != candidate:
                raise ValueError("primary workspace cannot be a symlink")
            git_entry = checkout / ".git"
            if not (git_entry.is_file() or git_entry.is_dir()):
                continue
            if primary_common is None:
                primary_common = _git_common_dir(repo)
            try:
                belongs_to_primary = _git_common_dir(checkout) == primary_common
            except (OSError, subprocess.SubprocessError, ValueError):
                belongs_to_primary = False
            if not belongs_to_primary:
                raise ValueError("primary workspace belongs to a different Git repository")
            workspace = str(checkout)
            if meta.get("operator_pr_hold") is True:
                return workspace, row, False

            conn = cursor.connection
            if conn.in_transaction:
                raise ValueError("workspace adoption requires an idle connection")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if _checkout_repository_link(cursor, board_slug, repo_alias) != link:
                    raise ValueError("board repository link changed during workspace adoption")
                adopted = cursor.execute(
                    "UPDATE tasks SET workspace_path = ? WHERE id = ? "
                    f"AND {_CHECKOUT_OWNER_MATCH} AND metadata IS ? RETURNING *",
                    (workspace, task_id, *owner, raw),
                ).fetchone()
                if adopted is None:
                    raise ValueError("task checkout ownership changed during adoption")
            return workspace, adopted, False
        siblings_remain = task_root.is_dir() and any(
            os.path.lexists(child / ".git") for child in task_root.iterdir()
        )
    return None, row, siblings_remain


def _spawn_claim_matches(row, assignee, execution_id):
    if row is None or row["status"] != "running":
        return False
    if normalize_assignee(row["assignee"] or "zf-builder") != assignee:
        return False
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("worker_execution_id") == execution_id


def _spawn_claim_retry_status(assignee: str, meta: dict[str, Any]) -> str:
    # Only autonomous recovery dispatches an orchestrator from todo. Ordinary
    # orchestrator claims come from triage, including elephant drafting.
    if assignee == "zf-orchestrator" and meta.get("triage_phase") != "recovery":
        return "triage"
    return "todo"


def _release_stale_claim(
    cursor,
    task_id,
    now,
    execution_id,
    expected_assignee,
    revert_status="todo",
    allow_assignee_change=False,
):
    """Release only the exact dispatch claim whose worker was discarded."""
    cursor.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    )
    row = cursor.fetchone()
    if row is None or row["status"] != "running":
        return False
    if (
        not allow_assignee_change
        and normalize_assignee(row["assignee"] or "zf-builder") != expected_assignee
    ):
        return False
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    if (
        not isinstance(meta, dict)
        or meta.get("worker_execution_id") != execution_id
        or _has_pending_worker_outcome(meta)
    ):
        return False
    meta.pop("spawning_at", None)
    meta.pop("worker_execution_id", None)
    cursor.execute(
        "UPDATE tasks SET status = ?, metadata = ?, updated_at = ? "
        "WHERE id = ? AND status = 'running' AND assignee IS ? AND metadata IS ?",
        (revert_status, json.dumps(meta), now, task_id, row["assignee"], row["metadata"]),
    )
    return cursor.rowcount == 1


def _attach_spawned_worker(
    conn,
    cursor,
    task_id,
    assignee,
    execution_id,
    pid,
    session_id,
    process_identity,
    now,
):
    _ensure_superseded_worker_stop_table(cursor)
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        )
        row = cursor.fetchone()
        if not _spawn_claim_matches(row, assignee, execution_id):
            conn.rollback()
            return False

        meta = json.loads(row["metadata"] or "{}")
        sessions = meta.get("sessions")
        if not isinstance(sessions, list):
            sessions = []
        for session in sessions:
            if isinstance(session, dict) and session.get("status") == "ongoing":
                session["status"] = "finished"
                if not session.get("ended_at"):
                    session["ended_at"] = now
        sessions.append(
            {
                "session_id": session_id,
                "agent": assignee,
                "status": "ongoing",
                "started_at": now,
                "ended_at": None,
                "pid": pid,
            }
        )
        meta["sessions"] = sessions
        if pid:
            meta["worker_pid"] = pid
            for key in (
                "spawn_failure_retries",
                "last_spawn_failure",
                "spawn_failure_origin",
            ):
                meta.pop(key, None)
        if process_identity is not None:
            meta["worker_process_identity"] = process_identity
        else:
            meta.pop("worker_process_identity", None)
        meta["started_at"] = now
        meta.pop("spawning_at", None)
        if session_id:
            meta["session_id"] = session_id
        else:
            meta.pop("session_id", None)

        try:
            cursor.execute(
                "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ?, "
                "updated_at = ? WHERE id = ? AND status = 'running' "
                "AND assignee IS ? AND metadata IS ?",
                (
                    pid,
                    now,
                    json.dumps(meta),
                    now,
                    task_id,
                    row["assignee"],
                    row["metadata"],
                ),
            )
        except sqlite3.OperationalError:
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? "
                "WHERE id = ? AND status = 'running' AND assignee IS ? "
                "AND metadata IS ?",
                (
                    json.dumps(meta),
                    now,
                    task_id,
                    row["assignee"],
                    row["metadata"],
                ),
            )
        if cursor.rowcount != 1:
            conn.rollback()
            return False
        cursor.execute(
            "DELETE FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ? AND state = 'reserved'",
            (task_id, execution_id),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _quarantined_worker_rows(cursor, db_path):
    """Return each quarantined execution and its task row/assignee."""
    rows = {}
    db_identity = _database_identity(db_path)
    for (identity, task_id, _execution_key), (
        pid,
        _worker_identity,
        execution_id,
        quarantined_assignee,
        _original_board,
    ) in tuple(_superseded_worker_quarantine.items()):
        if identity != db_identity:
            continue
        key = (
            (task_id, execution_id)
            if isinstance(execution_id, str) and execution_id
            else (task_id, "legacy-pid", pid)
        )
        if key in rows:
            continue
        cursor.execute(
            "SELECT id, status, assignee, pr_url, metadata, worker_pid, board_slug "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
        row = cursor.fetchone()
        original_assignee = quarantined_assignee
        if not isinstance(original_assignee, str) or not original_assignee:
            original_assignee = None
            if row is not None:
                try:
                    task_meta = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    task_meta = {}
                pending = (
                    task_meta.get("superseded_worker_stop_pending")
                    if isinstance(task_meta, dict)
                    else None
                )
                if (
                    isinstance(pending, dict)
                    and pending.get("worker_execution_id") == execution_id
                ):
                    original_assignee = pending.get("assignee")
                if not isinstance(original_assignee, str) or not original_assignee:
                    original_assignee = row["assignee"]
        rows[key] = (task_id, execution_id, row, original_assignee)
    return rows


def _quarantined_worker_original_board(
    db_path: Path, task_id: str, execution_id: str | None
) -> str | None:
    if not isinstance(execution_id, str) or not execution_id:
        return None
    value = _superseded_worker_quarantine.get(
        (_database_identity(db_path), task_id, execution_id)
    )
    if value is None:
        return None
    original_board = value[4]
    return (
        original_board
        if isinstance(original_board, str) and original_board
        else None
    )


def _row_worker_execution_id(row) -> str | None:
    if row is None:
        return None
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    execution_id = meta.get("worker_execution_id")
    return execution_id if isinstance(execution_id, str) and execution_id else None


def _quarantined_worker_is_counted_for_active(
    task_id, row, pending_handoff_workers, execution_id
):
    if (
        row is None
        or not isinstance(execution_id, str)
        or not execution_id
        or _row_worker_execution_id(row) != execution_id
    ):
        return False
    return row["status"] == "running" or task_id in pending_handoff_workers


def _quarantined_worker_is_counted_for_llm(row, db_path, execution_id):
    if (
        row is None
        or not isinstance(execution_id, str)
        or not execution_id
        or _row_worker_execution_id(row) != execution_id
    ):
        return False
    return row["status"] in ("running", "blocked", "todo") and _occupies_llm_worker_slot(
        row, db_path
    )

# A worker spawned for a task that was re-routed before attachment must not be
# interpreted by the normal reaper as the new assignee's worker.
_superseded_worker_quarantine: dict[
    tuple[str, str, str | None],
    tuple[int, dict[str, Any] | None, str | None, str | None, str | None],
] = {}


def _database_identity(db_path: Path) -> str:
    """Canonical identity for process-local state associated with one database."""
    return str(Path(db_path).resolve())


def _quarantined_task_ids(db_path: Path) -> set[str]:
    identity = _database_identity(db_path)
    return {
        task_id
        for db_identity, task_id, _execution_id in _superseded_worker_quarantine
        if db_identity == identity
    }


def _task_has_quarantined_worker(db_path: Path, task_id: str) -> bool:
    identity = _database_identity(db_path)
    return any(
        db_identity == identity and quarantined_task_id == task_id
        for db_identity, quarantined_task_id, _execution_id
        in _superseded_worker_quarantine
    )


def _workerless_pending_handoff_tasks(
    cursor: sqlite3.Cursor, pending_handoff_ids: set[str], db_path: Path
) -> dict[str, tuple[str, str]]:
    """Return pending running handoffs with no persisted worker evidence."""
    workerless: dict[str, tuple[str, str]] = {}
    for task_id in pending_handoff_ids:
        cursor.execute(
            "SELECT status, assignee, board_slug, worker_pid, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
        row = cursor.fetchone()
        if row is None or row["status"] != "running":
            continue
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if _has_unresolved_worker_evidence(row, meta, db_path):
            continue

        workerless[task_id] = (
            str(row["board_slug"] or ""),
            str(row["assignee"] or ""),
        )
    return workerless

def _pending_handoff_workers_outside_running(
    cursor: sqlite3.Cursor, db_path: Path
) -> dict[str, tuple[str, str]]:
    """Return unresolved pending handoff workers whose task is blocked or todo."""
    rows = cursor.execute(
        "SELECT id, assignee, board_slug, worker_pid, metadata "
        "FROM tasks WHERE status IN ('blocked', 'todo') "
        "AND metadata LIKE '%reviewer_handoff_pending%'"
    ).fetchall()
    workers: dict[str, tuple[str, str]] = {}
    for row in rows:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        task_id = str(row["id"])
        if (
            isinstance(meta, dict)
            and meta.get("reviewer_handoff_pending")
            and _has_unresolved_worker_evidence(row, meta, db_path)
        ):
            workers[task_id] = (
                str(row["board_slug"] or ""),
                str(row["assignee"] or ""),
            )
    return workers

_LINUX_BOOT_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_WINDOWS_BOOT_ID_PATTERN = re.compile(r"[0-9a-f]{16}\Z")


def _valid_boot_identity(value: Any) -> bool:
    return isinstance(value, str) and bool(
        _LINUX_BOOT_ID_PATTERN.fullmatch(value)
        or _WINDOWS_BOOT_ID_PATTERN.fullmatch(value)
    )


def _current_boot_identity() -> str | None:
    """Return a supported, validated per-boot identity or fail closed."""
    if os.name == "nt":
        value = _windows_boot_identity()
    elif sys.platform == "linux":
        value = _kernel_boot_id()
    else:
        return None
    return value if _valid_boot_identity(value) else None


def _reclaim_prior_boot_reservation(
    cursor: sqlite3.Cursor,
    reservation: sqlite3.Row,
    current_boot_id: str | None,
    now: int,
    db_path: Path,
) -> bool:
    """Remove a child-free reservation only after an exact transactional CAS."""
    recorded_boot_id = reservation["boot_id"]
    if (
        reservation["state"] != "reserved"
        or reservation["pid"] not in (None, 0)
        or reservation["identity"] is not None
        or not _valid_boot_identity(recorded_boot_id)
        or not _valid_boot_identity(current_boot_id)
        or recorded_boot_id == current_boot_id
    ):
        return False

    task_id = str(reservation["task_id"])
    execution_id = reservation["worker_execution_id"]
    key = (_database_identity(db_path), task_id, execution_id)
    known = _superseded_worker_quarantine.get(key)
    if known is not None and (known[0] != 0 or known[1] is not None):
        return False

    savepoint = "zf_reclaim_prior_boot_reservation"
    connection = cursor.connection
    cursor.execute(f"SAVEPOINT {savepoint}")

    def abort() -> bool:
        cursor.execute(f"ROLLBACK TO {savepoint}")
        cursor.execute(f"RELEASE {savepoint}")
        return False

    try:
        cursor.execute(
            "SELECT pid, identity, assignee, created_at, board_slug, boot_id, state "
            "FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        )
        current = cursor.fetchone()
        if (
            current is None
            or current["state"] != reservation["state"]
            or current["pid"] != reservation["pid"]
            or current["identity"] != reservation["identity"]
            or current["assignee"] != reservation["assignee"]
            or current["created_at"] != reservation["created_at"]
            or current["board_slug"] != reservation["board_slug"]
            or current["boot_id"] != recorded_boot_id
            or current["state"] != "reserved"
            or current["pid"] not in (None, 0)
            or current["identity"] is not None
            or not _valid_boot_identity(current["boot_id"])
            or current["boot_id"] == current_boot_id
        ):
            return abort()
        cursor.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
        task = cursor.fetchone()
        if task is not None and task["status"] == "running":
            try:
                meta = json.loads(task["metadata"] or "{}")
            except (TypeError, ValueError):
                return abort()
            if not isinstance(meta, dict):
                return abort()
            if meta.get("worker_execution_id") == execution_id:
                assignee = reservation["assignee"]
                sessions = meta.get("sessions")
                has_ongoing_session = isinstance(sessions, list) and any(
                    isinstance(session, dict)
                    and session.get("status") == "ongoing"
                    for session in sessions
                )
                if (
                    not isinstance(assignee, str)
                    or not assignee
                    or normalize_assignee(task["assignee"] or "zf-builder")
                    != normalize_assignee(assignee)
                    or task["worker_pid"] is not None
                    or meta.get("worker_pid") is not None
                    or meta.get("worker_process_identity") is not None
                    or meta.get("worker_teardown_unconfirmed") is True
                    or meta.get("superseded_worker_stop_pending") is not None
                    or has_ongoing_session
                    or (sessions is not None and not isinstance(sessions, list))
                    or "pending_worker_transition" in meta
                    or "pending_worker_timeout" in meta
                ):
                    return abort()
                released_meta = dict(meta)
                released_meta.pop("spawning_at", None)
                released_meta.pop("worker_execution_id", None)

                status = _spawn_claim_retry_status(normalize_assignee(assignee), meta)
                cursor.execute(
                    "UPDATE tasks SET status = ?, metadata = ?, worker_pid = NULL, "
                    "started_at = NULL, updated_at = ? "
                    "WHERE id = ? AND status IS ? AND assignee IS ? "
                    "AND metadata IS ? AND worker_pid IS ? AND started_at IS ?",
                    (
                        status,
                        json.dumps(released_meta),
                        now,
                        task_id,
                        task["status"],
                        task["assignee"],
                        task["metadata"],
                        task["worker_pid"],
                        task["started_at"],
                    ),
                )
                if cursor.rowcount != 1:
                    return abort()

        cursor.execute(
            "DELETE FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ? "
            "AND state = 'reserved' AND pid IS ? AND identity IS ? "
            "AND assignee IS ? AND created_at IS ? AND board_slug IS ? "
            "AND boot_id IS ?",
            (
                task_id,
                execution_id,
                current["pid"],
                current["identity"],
                current["assignee"],
                current["created_at"],
                current["board_slug"],
                current["boot_id"],
            ),
        )
        if cursor.rowcount != 1:
            return abort()
        cursor.execute(f"RELEASE {savepoint}")
        connection.commit()
        return True
    except sqlite3.Error:
        try:
            abort()
        except sqlite3.Error:
            connection.rollback()
        return False


def _ensure_superseded_worker_stop_table(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS superseded_worker_stops ("
        "task_id TEXT NOT NULL, "
        "worker_execution_id TEXT NOT NULL, "
        "pid INTEGER NOT NULL, "
        "identity TEXT, "
        "assignee TEXT, "
        "created_at INTEGER NOT NULL, "
        "board_slug TEXT, "
        "boot_id TEXT, "
        "state TEXT NOT NULL DEFAULT 'quarantined', "
        "PRIMARY KEY (task_id, worker_execution_id))"
    )
    columns = {
        row[1]
        for row in cursor.execute(
            "PRAGMA table_info(superseded_worker_stops)"
        ).fetchall()
    }
    if "board_slug" not in columns:
        cursor.execute(
            "ALTER TABLE superseded_worker_stops ADD COLUMN board_slug TEXT"
        )
    if "state" not in columns:
        cursor.execute(
            "ALTER TABLE superseded_worker_stops "
            "ADD COLUMN state TEXT NOT NULL DEFAULT 'quarantined'"
        )
    if "boot_id" not in columns:
        cursor.execute(
            "ALTER TABLE superseded_worker_stops ADD COLUMN boot_id TEXT"
        )


def _reserve_superseded_worker_stop_ledger(
    cursor: sqlite3.Cursor,
    task_id: str,
    execution_id: str,
    assignee: str,
    board_slug: str | None,
    now: int,
) -> None:
    """Commit a fail-closed execution reservation before a worker can exist."""
    _ensure_superseded_worker_stop_table(cursor)
    cursor.execute(
        "INSERT INTO superseded_worker_stops "
        "(task_id, worker_execution_id, pid, identity, assignee, created_at, "
        "board_slug, boot_id, state) "
        "VALUES (?, ?, 0, NULL, ?, ?, ?, ?, 'reserved')",
        (task_id, execution_id, assignee, now, board_slug, _current_boot_identity()),
    )
    cursor.connection.commit()


def _validated_spawn_worker_identity(
    pid: int, identity: Any, db_path: Path
) -> dict[str, Any] | None:
    if type(pid) is not int or pid <= 1 or not isinstance(identity, dict):
        return None
    if not _identity_is_valid(identity) or identity.get("pid") != pid:
        return None
    try:
        identity_db_path = Path(identity["db_path"]).expanduser().resolve()
        expected_db_path = Path(db_path).expanduser().resolve()
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    return identity if identity_db_path == expected_db_path else None


def _promote_superseded_worker_stop_reservation(
    cursor: sqlite3.Cursor,
    task_id: str,
    execution_id: str,
    pid: int,
    identity: Any,
    assignee: str,
    board_slug: str | None,
    db_path: Path,
) -> dict[str, Any] | None:
    """Persist this execution's actual child evidence before task attachment."""
    verified_identity = _validated_spawn_worker_identity(pid, identity, db_path)
    key = (_database_identity(db_path), task_id, execution_id)
    _superseded_worker_quarantine[key] = (
        pid,
        verified_identity,
        execution_id,
        assignee,
        board_slug,
    )
    encoded_identity = (
        json.dumps(verified_identity) if verified_identity is not None else None
    )
    try:
        _ensure_superseded_worker_stop_table(cursor)
        cursor.execute(
            "UPDATE superseded_worker_stops SET pid = ?, identity = ? "
            "WHERE task_id = ? AND worker_execution_id = ? AND state = 'reserved' "
            "AND pid = 0 AND identity IS NULL",
            (pid, encoded_identity, task_id, execution_id),
        )
        if cursor.rowcount != 1:
            cursor.execute(
                "SELECT pid, identity, state FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ?",
                (task_id, execution_id),
            )
            row = cursor.fetchone()
            try:
                stored_identity = (
                    json.loads(row["identity"]) if row and row["identity"] else None
                )
            except (TypeError, ValueError):
                stored_identity = None
            if not (
                row is not None
                and row["state"] == "reserved"
                and row["pid"] == pid
                and stored_identity == verified_identity
            ):
                raise RuntimeError(
                    f"Could not promote worker reservation for task {task_id} "
                    f"execution {execution_id}"
                )
        cursor.connection.commit()
    except Exception:
        cursor.connection.rollback()
        raise
    return verified_identity




def _persist_superseded_worker_stop_ledger(
    cursor: sqlite3.Cursor,
    task_id: str,
    pid: int,
    identity: dict[str, Any] | None,
    execution_id: str,
    assignee: str,
    now: int,
    board_slug: str | None = None,
    *,
    stopped: bool = False,
) -> None:
    _ensure_superseded_worker_stop_table(cursor)
    cursor.execute(
        "INSERT INTO superseded_worker_stops "
        "(task_id, worker_execution_id, pid, identity, assignee, created_at, "
        "board_slug, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(task_id, worker_execution_id) DO UPDATE SET "
        "pid = excluded.pid, identity = excluded.identity, "
        "assignee = excluded.assignee, created_at = excluded.created_at, "
        "board_slug = COALESCE(superseded_worker_stops.board_slug, "
        "excluded.board_slug), state = excluded.state",
        (
            task_id,
            execution_id,
            pid,
            json.dumps(identity) if isinstance(identity, dict) else None,
            assignee,
            now,
            board_slug,
            "stopped" if stopped else "quarantined",
        ),
    )
    cursor.connection.commit()



def _persist_superseded_worker_stop(
    cursor: sqlite3.Cursor,
    task_id: str,
    pid: int,
    identity: dict[str, Any] | None,
    execution_id: str,
    assignee: str,
    now: int,
) -> None:
    """CAS-merge the pending-stop marker into task metadata when the row exists."""
    marker = {
        "pid": pid,
        "identity": identity,
        "worker_execution_id": execution_id,
        "assignee": assignee,
    }
    for _ in range(5):
        cursor.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        )
        row = cursor.fetchone()
        if row is None:
            cursor.connection.commit()
            return
        raw_status = row["status"]
        raw_assignee = row["assignee"]
        raw_worker_pid = row["worker_pid"]
        raw_metadata = row["metadata"]
        try:
            meta = json.loads(raw_metadata or "{}")
        except (TypeError, ValueError) as exc:
            cursor.connection.commit()
            raise RuntimeError(
                f"Could not merge superseded worker stop marker into task {task_id} metadata"
            ) from exc
        if not isinstance(meta, dict):
            cursor.connection.commit()
            raise RuntimeError(
                f"Could not merge superseded worker stop marker into task {task_id} metadata"
            )
        meta["superseded_worker_stop_pending"] = marker
        cursor.execute(
            "UPDATE tasks SET metadata = ?, updated_at = ? "
            "WHERE id = ? AND status IS ? AND assignee IS ? "
            "AND worker_pid IS ? AND metadata IS ?",
            (
                json.dumps(meta),
                now,
                task_id,
                raw_status,
                raw_assignee,
                raw_worker_pid,
                raw_metadata,
            ),
        )
        if cursor.rowcount == 1:
            cursor.connection.commit()
            return

    # The independent ledger remains durable even when task metadata keeps
    # changing concurrently.
    cursor.connection.commit()
    raise RuntimeError(
        f"Could not persist superseded worker stop marker for task {task_id} "
        "after 5 compare-and-swap attempts"
    )

def _load_superseded_worker_stops(cursor: sqlite3.Cursor, db_path: Path) -> None:
    _ensure_superseded_worker_stop_table(cursor)
    db_identity = _database_identity(db_path)
    current_boot_id = _current_boot_identity()
    cursor.execute(
        "SELECT id, metadata FROM tasks "
        "WHERE metadata LIKE '%superseded_worker_stop_pending%'"
    )
    durable_keys: set[tuple[str, str, str | None]] = set()
    uncertain_task_ids: set[str] = set()
    for row in cursor.fetchall():
        task_id = str(row["id"])
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            uncertain_task_ids.add(task_id)
            continue
        if not isinstance(meta, dict):
            uncertain_task_ids.add(task_id)
            continue
        pending = meta.get("superseded_worker_stop_pending")
        if isinstance(pending, dict):
            pid = pending.get("pid")
            worker_identity = pending.get("identity")
            execution_id = pending.get("worker_execution_id")
            original_assignee = pending.get("assignee")
            original_board = pending.get("board_slug")
        else:
            # Legacy PID-only entries remain quarantined, but are not trusted
            # as process identity or execution evidence.
            pid = pending
            worker_identity = None
            execution_id = None
            original_assignee = None
            original_board = None
        if type(pid) is not int or pid <= 1:
            # Keep malformed legacy evidence as an unidentifiable, fail-closed
            # reservation; it may count against capacity but is never signaled.
            pid = 0
        if (
            not isinstance(worker_identity, dict)
            or worker_identity.get("db_path") != db_identity
            or worker_identity.get("pid") != pid
        ):
            worker_identity = None
        if not isinstance(execution_id, str) or not execution_id:
            execution_id = None
        if not isinstance(original_assignee, str) or not original_assignee:
            original_assignee = None
        if not isinstance(original_board, str) or not original_board:
            original_board = None
        key = (db_identity, task_id, execution_id)
        durable_keys.add(key)
        value = (pid, worker_identity, execution_id, original_assignee, original_board)
        _superseded_worker_quarantine.setdefault(key, value)

    cursor.execute(
        "SELECT task_id, pid, identity, worker_execution_id, assignee, "
        "board_slug, created_at, state, boot_id FROM superseded_worker_stops "
        "ORDER BY created_at DESC, rowid DESC"
    )
    for row in cursor.fetchall():
        execution_id = row["worker_execution_id"]
        if not isinstance(execution_id, str) or not execution_id:
            uncertain_task_ids.add(str(row["task_id"]))
            continue
        key = (db_identity, str(row["task_id"]), execution_id)
        if row["state"] == "reserved" and _reclaim_prior_boot_reservation(
            cursor, row, current_boot_id, int(time.time()), db_path
        ):
            known = _superseded_worker_quarantine.get(key)
            if known is not None and known[0] == 0 and known[1] is None:
                _superseded_worker_quarantine.pop(key, None)
            continue
        durable_keys.add(key)
        state = row["state"]
        is_reservation = state == "reserved"
        pid = row["pid"]
        if type(pid) is not int or pid <= 1:
            pid = 0
        try:
            worker_identity = json.loads(row["identity"]) if row["identity"] else None
        except (TypeError, ValueError):
            worker_identity = None
        if (
            not isinstance(worker_identity, dict)
            or worker_identity.get("db_path") != db_identity
            or worker_identity.get("pid") != pid
        ):
            worker_identity = None
        original_assignee = row["assignee"]
        if not isinstance(original_assignee, str) or not original_assignee:
            original_assignee = None
        original_board = row["board_slug"]
        if not isinstance(original_board, str) or not original_board:
            original_board = None
        key = (db_identity, str(row["task_id"]), execution_id)
        if is_reservation:
            known = _superseded_worker_quarantine.get(key)
            if known is not None:
                (
                    known_pid,
                    known_identity,
                    known_execution,
                    known_assignee,
                    known_board,
                ) = known
                if (
                    known_execution == execution_id
                    and type(known_pid) is int
                    and known_pid > 1
                    and isinstance(known_identity, dict)
                    and _identity_is_valid(known_identity)
                    and known_identity.get("db_path") == db_identity
                    and known_identity.get("pid") == known_pid
                ):
                    pid = known_pid
                    worker_identity = known_identity
                    if not original_assignee:
                        original_assignee = known_assignee
                    if not original_board:
                        original_board = known_board
        _superseded_worker_quarantine[key] = (
            pid,
            worker_identity,
            execution_id,
            original_assignee,
            original_board,
        )

    for key in tuple(_superseded_worker_quarantine):
        if (
            key[0] == db_identity
            and key not in durable_keys
            and key[1] not in uncertain_task_ids
        ):
            _superseded_worker_quarantine.pop(key, None)

def _remove_superseded_worker_stop_ledger(
    cursor: sqlite3.Cursor, task_id: str, execution_id: str
) -> None:
    _ensure_superseded_worker_stop_table(cursor)
    cursor.execute(
        "DELETE FROM superseded_worker_stops "
        "WHERE task_id = ? AND worker_execution_id = ?",
        (task_id, execution_id),
    )
    cursor.connection.commit()


def _clear_superseded_worker_stop(
    cursor: sqlite3.Cursor,
    task_id: str,
    pid: int,
    worker_identity: dict[str, Any] | None,
    execution_id: str,
    original_assignee: str | None,
    now: int,
    *,
    release_claim: bool = False,
) -> tuple[bool, bool]:
    """Finalize this stop, or bind its exact evidence for the pending-outcome reaper.

    The result is (quarantine cleared, matching outcome ready to reap).
    A conflict retains the durable stop without authorizing the reaper.
    """
    for _ in range(3):
        cursor.execute(
            "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
            (task_id,),
        )
        row = cursor.fetchone()
        if row is None:
            _remove_superseded_worker_stop_ledger(cursor, task_id, execution_id)
            return True, False
        raw_status = row["status"]
        raw_assignee = row["assignee"]
        raw_metadata = row["metadata"]
        row_pid = row["worker_pid"]
        try:
            meta = json.loads(raw_metadata or "{}")
        except (TypeError, ValueError):
            return False, False
        if not isinstance(meta, dict):
            return False, False
        pending = meta.get("superseded_worker_stop_pending")
        marker_matches = (
            isinstance(pending, dict)
            and pending.get("pid") == pid
            and pending.get("identity") == worker_identity
            and pending.get("worker_execution_id") == execution_id
        )

        if marker_matches:
            meta.pop("superseded_worker_stop_pending", None)
        sessions = meta.get("sessions")
        has_other_ongoing_session = isinstance(sessions, list) and any(
            isinstance(session, dict)
            and session.get("status") == "ongoing"
            and session.get("pid") != pid
            for session in sessions
        )
        current_identity = meta.get("worker_process_identity")
        metadata_pid = meta.get("worker_pid")
        current_claim_matches = (
            meta.get("worker_execution_id") == execution_id
            and current_identity in (None, worker_identity)
            and metadata_pid in (None, pid)
            and row_pid in (None, pid)
            and not has_other_ongoing_session
        )
        new_row_pid = row_pid
        new_status = raw_status
        verdict_ready = False
        if (
            meta.get("worker_execution_id") == execution_id
            and _has_pending_worker_outcome(meta)
        ):
            # A worker may record its verdict before its PID has been attached.
            # Hand the exact target back to the reaper, not to a new execution.
            if (
                not current_claim_matches
                or raw_status not in ("running", "triage")
                or not _identity_is_valid(worker_identity)
                or worker_identity.get("pid") != pid
            ):
                return False, False
            for key in ("pending_worker_transition", "pending_worker_timeout"):
                if key not in meta:
                    continue
                outcome = meta[key]
                if (
                    not isinstance(outcome, dict)
                    or outcome.get("worker_execution_id") != execution_id
                    or (
                        key == "pending_worker_timeout"
                        and str(outcome.get("pid")) != str(pid)
                    )
                ):
                    return False, False
            if marker_matches:
                meta["superseded_worker_stop_pending"] = pending
            if row_pid == metadata_pid == pid and current_identity == worker_identity:
                return False, True
            meta["worker_process_identity"] = worker_identity
            meta["worker_pid"] = pid
            new_row_pid = pid
            verdict_ready = True
        elif (
            meta.get("worker_execution_id") == execution_id
            and raw_status == "running"
            and (release_claim or (current_claim_matches and not marker_matches))
        ):
            # Release the superseded spawn claim without clearing unrelated PID
            # evidence that may already be present on its task row.
            new_status = (
                _spawn_claim_retry_status(original_assignee, meta)
                if original_assignee is not None
                and normalize_assignee(raw_assignee or "zf-builder") == original_assignee
                else "todo"
            )
            meta.pop("spawning_at", None)
            if not current_claim_matches:
                meta.pop("worker_execution_id", None)
        if not verdict_ready and current_claim_matches:
            meta.pop("worker_execution_id", None)
            if current_identity == worker_identity:
                meta.pop("worker_process_identity", None)
            if metadata_pid == pid:
                meta.pop("worker_pid", None)
            if row_pid == pid:
                new_row_pid = None
            if meta.get("worker_process_identity") is None:
                meta.pop("worker_teardown_unconfirmed", None)
            if isinstance(sessions, list):
                for session in sessions:
                    if (
                        isinstance(session, dict)
                        and session.get("status") == "ongoing"
                        and session.get("pid") == pid
                    ):
                        session["status"] = "finished"
                        if not session.get("ended_at"):
                            session["ended_at"] = now

        cursor.execute(
            "UPDATE tasks SET status = ?, metadata = ?, worker_pid = ?, updated_at = ? "
            "WHERE id = ? AND status IS ? AND assignee IS ? "
            "AND metadata IS ? AND worker_pid IS ?",
            (
                new_status,
                json.dumps(meta),
                new_row_pid,
                now,
                task_id,
                raw_status,
                raw_assignee,
                raw_metadata,
                row_pid,
            ),
        )
        if cursor.rowcount == 1:
            if verdict_ready:
                cursor.connection.commit()
                return False, True
            _remove_superseded_worker_stop_ledger(cursor, task_id, execution_id)
            return True, False
    return False, False


def _retry_superseded_worker_stops(
    cursor: sqlite3.Cursor, now: int, db_path: Path
) -> set[str]:
    db_identity = _database_identity(db_path)
    _ensure_superseded_worker_stop_table(cursor)
    verdicts_ready: dict[str, str] = {}
    cursor.execute(
        "SELECT task_id, worker_execution_id FROM superseded_worker_stops "
        "WHERE state = 'stopped'"
    )
    stopped_executions = {tuple(row) for row in cursor.fetchall()}
    for key, (
        pid,
        worker_identity,
        execution_id,
        original_assignee,
        original_board,
    ) in tuple(_superseded_worker_quarantine.items()):
        db_scope, task_id, _execution_key = key
        if db_scope != db_identity:
            continue
        stopped = (task_id, execution_id) in stopped_executions
        if not stopped and (
            not isinstance(worker_identity, dict)
            or worker_identity.get("db_path") != db_identity
            or worker_identity.get("pid") != pid
            or not isinstance(execution_id, str)
            or not execution_id
        ):
            log_step_state(
                "dispatch.spawn_superseded_retry",
                task_id,
                "deferred",
                "full database-scoped worker identity and execution ID are unavailable; preserving quarantine",
            )
            continue
        if not stopped:
            if not _stop_worker_for_cleanup(
                task_id,
                None,
                "dispatch.spawn_superseded_retry",
                pid=pid,
                identity=worker_identity,
                db_path=db_path,
                execution_id=execution_id,
            ):
                continue
            _persist_superseded_worker_stop_ledger(
                cursor,
                task_id,
                pid,
                worker_identity,
                execution_id,
                original_assignee,
                now,
                original_board,
                stopped=True,
            )
        cleared, ready = _clear_superseded_worker_stop(
            cursor, task_id, pid, worker_identity, execution_id, original_assignee, now
        )
        if ready:
            verdicts_ready[task_id] = execution_id
        if cleared and _superseded_worker_quarantine.get(key) == (
            pid,
            worker_identity,
            execution_id,
            original_assignee,
            original_board,
        ):
            _superseded_worker_quarantine.pop(key, None)

    # Expose only the bound execution, not a row that has another unresolved
    # quarantine for the same task ID.
    return {
        task_id
        for task_id, execution_id in verdicts_ready.items()
        if not any(
            scope == db_identity and other_task == task_id and other_id != execution_id
            for scope, other_task, other_id in _superseded_worker_quarantine
        )
    }


def _reap_active_workers_excluding(
    cursor: sqlite3.Cursor,
    now: int,
    db_path: Path,
    pending_handoff_ids: set[str],
    quarantined_task_ids: set[str],
    post_commit_callbacks: list[Callable[[], None]],
) -> int:
    """Reap workers except task-local handoffs or quarantined spawns."""
    import dispatcher as _disp

    reaper_handoff_exclusions = pending_handoff_ids.copy()
    if reaper_handoff_exclusions:
        # Pending outcomes and attached, tokenless legacy packaging workers
        # need the reaper's proof; the handoff cannot stop them itself.
        cursor.execute(
            "SELECT id, status, assignee, worker_pid, metadata FROM tasks "
            "WHERE status IN ('running', 'triage') "
            "AND (metadata LIKE '%pending_worker_transition%' "
            "OR metadata LIKE '%pending_worker_timeout%' "
            "OR (worker_pid IS NOT NULL AND metadata LIKE '%awaiting_pr%'))"
        )
        for task_id, status, assignee, pid, raw_metadata in cursor.fetchall():
            if task_id not in reaper_handoff_exclusions:
                continue
            try:
                meta = json.loads(raw_metadata)
            except (TypeError, ValueError):
                continue
            if isinstance(meta, dict) and (
                _has_pending_worker_outcome(meta)
                or (
                    status == "running"
                    and str(assignee or "").strip().lower()
                    not in {"human", "zf-reviewer", "zf-orchestrator"}
                    and meta.get("awaiting_pr") is True
                    and "worker_execution_id" not in meta
                    and "worker_process_identity" not in meta
                    and _legacy_pid_evidence_agrees(meta.get("worker_pid"), pid)
                )
            ):
                reaper_handoff_exclusions.discard(task_id)

    return _disp.reap_active_workers(
        cursor,
        now,
        db_path=db_path,
        excluded_task_ids=reaper_handoff_exclusions | quarantined_task_ids,
        post_commit_callbacks=post_commit_callbacks,
    )

def _quarantine_superseded_worker(
    cursor: sqlite3.Cursor,
    task_id: str,
    pid: int,
    identity: dict[str, Any] | None,
    execution_id: str,
    assignee: str,
    now: int,
    db_path: Path,
    original_board: str | None = None,
) -> None:
    proc = _active_workers.get(task_id)
    if proc is not None and getattr(proc, "pid", None) == pid:
        from .process_manager import transfer_windows_job_handle_to_guardian

        if transfer_windows_job_handle_to_guardian(proc):
            _active_workers.pop(task_id, None)
        else:
            _log.warning(
                "Retaining worker handle for %s because its Job guardian was not confirmed",
                task_id,
            )
            # Keep the process handle as the safe owner for the retry, but still
            # persist the independently scoped identity and execution record.
    worker_identity = dict(identity) if isinstance(identity, dict) else None
    key = (_database_identity(db_path), task_id, execution_id)
    _superseded_worker_quarantine[key] = (
        pid,
        worker_identity,
        execution_id,
        assignee,
        original_board,
    )
    _persist_superseded_worker_stop_ledger(
        cursor,
        task_id,
        pid,
        worker_identity,
        execution_id,
        assignee,
        now,
        original_board,
    )
    _persist_superseded_worker_stop(
        cursor,
        task_id,
        pid,
        worker_identity,
        execution_id,
        assignee,
        now,
    )


# Parks that wait on a person or the arbiter rather than on a parent task.
_DECISION_WAIT_PARK_TYPES = frozenset({"approved", "human-gate", "stuck"})


def _waits_on_a_decision(task_meta: Any, *, status: Any, assignee: Any) -> bool:
    """A blocked task that waits on a decision, not on its parents.

    Step 1 releases a blocked child once its parents are done; a decision-wait
    park had its parents done before it was parked, so that is no release
    signal. The review-cap park, an open fix round and the typed parks
    ``approved``, ``human-gate`` and ``stuck`` all hold.
    """
    if status == "blocked" and str(assignee or "").strip().lower() == "human":
        return True
    if not isinstance(task_meta, dict):
        return False
    if task_meta.get("operator_pr_hold") is True:
        return True
    if _cap_arb.is_review_cap_park(task_meta, status=status, assignee=assignee):
        return True
    if _cap_arb.fix_round_brief(task_meta):
        return True
    park_type = str(task_meta.get("blocked_reason_type") or "").strip().lower()
    return park_type in _DECISION_WAIT_PARK_TYPES


def _recover_pending_reviewer_handoffs(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    db_path: Path,
    now: int,
) -> tuple[set[str], set[str], int]:
    """Recover accepted-PR handoffs before reaping or dispatching workers."""
    import dispatcher as _disp

    cursor.execute(
        """
        SELECT * FROM tasks
        WHERE status != 'done'
          AND pr_url IS NOT NULL AND pr_url != ''
          AND metadata LIKE '%reviewer_handoff_pending%'
        """
    )
    pending_ids: set[str] = set()
    attempted_ids: set[str] = set()
    recovered = 0
    for row in cursor.fetchall():
        task_id = str(row["id"])
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict) or not meta.get("reviewer_handoff_pending"):
            continue
        if "pending_checkout_add" in meta:
            pending_ids.add(task_id)
            attempted_ids.add(task_id)
            log_step_state(
                "package", task_id, "deferred", "checkout provisioning is still pending"
            )
            continue
        if _has_pending_worker_outcome(meta):
            pending_ids.add(task_id)
            attempted_ids.add(task_id)
            continue

        # An operator's requeue clears awaiting_pr. Older reapers could leave
        # the handoff flags behind after applying a builder verdict or timeout.
        if (
            row["status"] == "todo"
            and row["assignee"] == "zf-builder"
            and not meta.get("awaiting_pr")
            and row["started_at"] is None
            and _has_finished_builder_session(row, meta, allow_timed_out=True)
            and not _task_has_quarantined_worker(db_path, task_id)
        ):
            for key in (
                "reviewer_handoff_pending",
                "reviewer_handoff_worker_stop_unconfirmed",
                "last_reviewer_handoff_error",
            ):
                meta.pop(key, None)
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? "
                "WHERE id = ? AND status = 'todo' AND assignee = 'zf-builder' "
                "AND metadata IS ? AND worker_pid IS NULL "
                "AND started_at IS NULL AND pr_url IS ?",
                (json.dumps(meta), now, task_id, row["metadata"], row["pr_url"]),
            )
            if cursor.rowcount == 1:
                conn.commit()
            else:
                pending_ids.add(task_id)
                attempted_ids.add(task_id)
            continue

        if row["status"] == "todo" and row["assignee"] == "zf-reviewer":
            cursor.execute(
                "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
                (task_id,),
            )
            current = cursor.fetchone()
            if (
                current is not None
                and current["status"] == "todo"
                and current["assignee"] == "zf-reviewer"
            ):
                try:
                    current_meta = json.loads(current["metadata"] or "{}")
                except (TypeError, ValueError):
                    current_meta = {}
                if isinstance(current_meta, dict):
                    if _has_unresolved_worker_evidence(current, current_meta, db_path):
                        stopped, stopped_meta = _stop_task_worker_and_clear_evidence(
                            cursor,
                            task_id,
                            "package.reviewer_handoff_retry",
                            db_path,
                            now,
                            expected_status="todo",
                            expected_assignee="zf-reviewer",
                            expected_metadata=current["metadata"],
                            expected_worker_pid=current["worker_pid"],
                        )
                        if not stopped or stopped_meta is None:
                            pending_ids.add(task_id)
                            attempted_ids.add(task_id)
                            continue
                        cursor.execute(
                            "SELECT status, assignee, metadata, worker_pid "
                            "FROM tasks WHERE id = ?",
                            (task_id,),
                        )
                        current = cursor.fetchone()
                        if (
                            current is None
                            or current["status"] != "todo"
                            or current["assignee"] != "zf-reviewer"
                            or current["metadata"] != json.dumps(stopped_meta)
                            or current["worker_pid"] is not None
                        ):
                            pending_ids.add(task_id)
                            attempted_ids.add(task_id)
                            continue
                        current_meta = stopped_meta
                    if isinstance(current_meta, dict):
                        if _has_unresolved_worker_evidence(
                            current, current_meta, db_path
                        ):
                            pending_ids.add(task_id)
                            attempted_ids.add(task_id)
                            continue
                        for key in (
                            "awaiting_pr",
                            "reviewer_handoff_pending",
                            "last_reviewer_handoff_error",
                            "reviewer_handoff_worker_stop_unconfirmed",
                            "worker_execution_id",
                        ):
                            current_meta.pop(key, None)
                        cursor.execute(
                            "UPDATE tasks SET metadata = ?, updated_at = ? "
                            "WHERE id = ? AND status = 'todo' AND assignee = 'zf-reviewer' "
                            "AND metadata IS ? AND worker_pid IS ?",
                            (
                                json.dumps(current_meta),
                                now,
                                task_id,
                                current["metadata"],
                                current["worker_pid"],
                            ),
                        )
                        if cursor.rowcount == 1:
                            conn.commit()
                            continue

            cursor.execute(
                "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
                (task_id,),
            )
            latest = cursor.fetchone()
            if (
                latest is not None
                and latest["status"] == "todo"
                and latest["assignee"] == "zf-reviewer"
            ):
                try:
                    latest_meta = json.loads(latest["metadata"] or "{}")
                except (TypeError, ValueError):
                    latest_meta = {}
                if isinstance(latest_meta, dict) and latest_meta.get(
                    "reviewer_handoff_pending"
                ):
                    pending_ids.add(task_id)
                    attempted_ids.add(task_id)
            continue


        pending_ids.add(task_id)
        if _task_has_quarantined_worker(db_path, task_id):
            attempted_ids.add(task_id)
            continue
        if row["status"] == "blocked" and row["assignee"] == "human":
            log_step_state(
                "package",
                task_id,
                "deferred",
                "manual hold blocks reviewer handoff pending operator authorization",
            )
            continue
        attempted_ids.add(task_id)

        repo_alias = (
            str(row["repo_alias"]).strip()
            if ("repo_alias" in row.keys() and row["repo_alias"])
            else None
        )
        repo_path, failed = _resolve_task_repo(
            _disp, cursor, row, repo_alias, "package"
        )
        if failed or not repo_path or not Path(repo_path).exists():
            continue

        workspace_path = row["workspace_path"]
        if workspace_path and Path(workspace_path).exists():
            workspace_path = _safe_task_workspace_path(
                workspace_path,
                row["board_slug"] if "board_slug" in row.keys() else None,
                task_id,
                Path(repo_path),
                "package",
            )
            if not workspace_path:
                continue
        else:
            workspace_path = None

        if _package_candidate_safely(
            conn,
            cursor,
            row,
            meta,
            workspace_path,
            Path(repo_path),
            row["board_slug"] if "board_slug" in row.keys() else None,
            row["tenant"] if "tenant" in row.keys() else None,
            db_path,
            now,
        ):
            recovered += 1

        cursor.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
        latest = cursor.fetchone()
        try:
            latest_meta = json.loads(latest["metadata"] or "{}") if latest else {}
        except (TypeError, ValueError):
            latest_meta = {}
        if not isinstance(latest_meta, dict) or not latest_meta.get(
            "reviewer_handoff_pending"
        ):
            pending_ids.discard(task_id)

    return pending_ids, attempted_ids, recovered


def run_dispatch_cycle(db_path: Path | None = None) -> dict[str, Any]:
    """Execute one full dispatch cycle."""
    import dispatcher as _disp

    _subprocess = getattr(_disp, "subprocess", subprocess)

    if db_path is None:
        db_path = _disp.get_db_path()

    validate_zerofactory_db_path(db_path)

    if not db_path.exists():
        return {"ok": False, "message": f"Database not found: {db_path}"}

    unblocked = 0
    promoted = 0
    dispatched = 0
    prs_opened = 0
    reaped = 0
    scans_triggered = 0
    now = int(time.time())

    with _dispatcher_lock:
        lock_path = _disp.get_dispatcher_lock_path()
        lock_fd: int | None = None
        try:
            lock_flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_CLOEXEC"):
                lock_flags |= os.O_CLOEXEC
            lock_fd = os.open(str(lock_path), lock_flags, 0o666)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except Exception:
                    pass
            _log.debug(
                "Another process is currently running a Zero Factory dispatch cycle; skipping."
            )
            return {"ok": True, "skipped": True, "reason": "concurrent_cycle_active"}
        except Exception as e:
            _log.debug("Failed to acquire cross-process lock %s: %s", lock_path, e)
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except Exception:
                    pass
            lock_fd = None

        try:
            with sqlite3.connect(str(db_path), timeout=15.0) as conn:
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                _load_superseded_worker_stops(cursor, db_path)
                quarantined_verdicts_ready = _retry_superseded_worker_stops(
                    cursor, now, db_path
                )
                quarantined_task_ids = _quarantined_task_ids(db_path)

                # 0. Load global settings
                try:
                    settings = load_settings(cursor)
                except Exception:
                    settings = {}

                pending_handoff_ids: set[str] = set()
                pending_handoff_attempted: set[str] = set()
                if not os.environ.get("ZEROFACTORY_SKIP_GIT"):
                    (
                        pending_handoff_ids,
                        pending_handoff_attempted,
                        recovered_handoffs,
                    ) = _recover_pending_reviewer_handoffs(
                        conn, cursor, db_path, now
                    )
                    prs_opened += recovered_handoffs

                # 1. Unblock tasks whose parent dependencies are all done
                cursor.execute("""
                    SELECT id, status, assignee, metadata, worker_pid, started_at FROM tasks
                    WHERE status = 'blocked'
                    AND id IN (SELECT child_id FROM task_links WHERE link_type = 'blocks' OR link_type IS NULL)
                    AND NOT EXISTS (
                        SELECT 1 FROM task_links tl
                        JOIN tasks pt ON pt.id = tl.parent_id
                        WHERE tl.child_id = tasks.id
                        AND (tl.link_type = 'blocks' OR tl.link_type IS NULL)
                        AND pt.status != 'done'
                    )
                """)
                for row in cursor.fetchall():
                    try:
                        row_meta = json.loads(row["metadata"] or "{}")
                    except (TypeError, ValueError):
                        row_meta = {}
                    if _has_unresolved_worker_evidence(row, row_meta, db_path):
                        continue
                    if isinstance(row_meta, dict) and "pending_checkout_add" in row_meta:
                        # Keep the provisioning status binding until its lane can resume it.
                        continue
                    if _waits_on_a_decision(
                        row_meta, status=row["status"], assignee=row["assignee"]
                    ):
                        # A decision-wait park does not wait on its parents.
                        continue
                    # This caller-managed transition must never release live
                    # evidence or hold a write lock across the scanner reap.
                    if row["worker_pid"] is not None or any(
                        key in row_meta
                        for key in (
                            "worker_pid",
                            "worker_execution_id",
                            "worker_process_identity",
                        )
                    ):
                        continue
                    owns_unblock_transaction = not conn.in_transaction
                    if owns_unblock_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    try:
                        transition_task(
                            conn,
                            row["id"],
                            "todo",
                            actor="dispatcher",
                            worker_teardown_done=True,
                            worker_teardown_snapshot=dict(row),
                            caller_managed_transaction=True,
                        )
                    except Exception as exc:
                        if _is_worker_teardown_unconfirmed(exc):
                            if owns_unblock_transaction:
                                conn.rollback()
                            continue
                        raise
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'unblock', 'All parent dependencies satisfied; moved to todo', ?)",
                        (row["id"], now),
                    )
                    if owns_unblock_transaction:
                        conn.commit()
                    unblocked += 1

                # The cycle owns any pending handoff/unblock writes. The
                # reaper must be free to commit a new timeout intent before
                # attempting worker teardown.
                if conn.in_transaction:
                    conn.commit()

                # Hand off workers first unless the reaper owns their outcome.
                # Unconfirmed superseded spawns remain excluded from reaping.
                post_commit_callbacks: list[Callable[[], None]] = []

                reaped = _reap_active_workers_excluding(
                    cursor,
                    now,
                    db_path,
                    pending_handoff_ids,
                    quarantined_task_ids - quarantined_verdicts_ready,
                    post_commit_callbacks,
                )
                _disp.reap_active_scanners(db_path=db_path)

                max_active_tasks = int(
                    settings.get("max_active_tasks", DEFAULT_MAX_ACTIVE_TASKS)
                )
                max_llm_workers = int(
                    settings.get(
                        "max_concurrent_llm_workers", DEFAULT_MAX_CONCURRENT_LLM_WORKERS
                    )
                )

                workerless_handoffs = _workerless_pending_handoff_tasks(
                    cursor, pending_handoff_ids, db_path
                )
                pending_handoff_workers = _pending_handoff_workers_outside_running(
                    cursor, db_path
                )
                cursor.execute("SELECT COUNT(*) FROM tasks WHERE status = 'running'")
                active_count = max(
                    0,
                    cursor.fetchone()[0]
                    - len(workerless_handoffs)
                    + len(pending_handoff_workers),
                )
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(
                        cursor,
                        excluded_task_ids=workerless_handoffs,
                        db_path=db_path,
                    ),
                    db_path=db_path,
                )

                quarantined_rows = _quarantined_worker_rows(cursor, db_path)
                for (
                    _quarantine_key,
                    (quarantined_id, execution_id, quarantined_row, _quarantined_assignee),
                ) in quarantined_rows.items():
                    if not _quarantined_worker_is_counted_for_active(
                        quarantined_id,
                        quarantined_row,
                        pending_handoff_workers,
                        execution_id,
                    ):
                        active_count += 1
                    if not _quarantined_worker_is_counted_for_llm(
                        quarantined_row,
                        db_path,
                        execution_id,
                    ):
                        llm_workers += 1

                # Per-board concurrent running caps (boards.max_concurrent_running, default 1).
                board_max_running: dict[str, int] = {}
                try:
                    for b_row in cursor.execute(
                        "SELECT slug, max_concurrent_running FROM boards"
                    ).fetchall():
                        b_mcr = b_row["max_concurrent_running"]
                        board_max_running[str(b_row["slug"])] = (
                            max(1, int(b_mcr))
                            if b_mcr
                            else DEFAULT_MAX_CONCURRENT_WORKERS
                        )
                except Exception:
                    board_max_running = {}

                running_per_board: dict[str, int] = {}
                for rc_row in cursor.execute(
                    "SELECT board_slug, COUNT(*) AS cnt FROM tasks WHERE status = 'running' GROUP BY board_slug"
                ).fetchall():
                    running_per_board[str(rc_row["board_slug"] or "")] = rc_row["cnt"]
                for board_slug, _assignee in workerless_handoffs.values():
                    running_per_board[board_slug] = max(
                        0, running_per_board.get(board_slug, 0) - 1
                    )
                for board_slug, _assignee in pending_handoff_workers.values():
                    running_per_board[board_slug] = (
                        running_per_board.get(board_slug, 0) + 1
                    )
                for (
                    _quarantine_key,
                    (quarantined_id, execution_id, quarantined_row, _quarantined_assignee),
                ) in quarantined_rows.items():
                    original_board = _quarantined_worker_original_board(
                        db_path, quarantined_id, execution_id
                    )
                    current_board = (
                        str(quarantined_row["board_slug"] or "")
                        if quarantined_row is not None
                        else None
                    )
                    board_slug = original_board or current_board
                    counted_on_original_board = (
                        board_slug is not None
                        and board_slug == current_board
                        and _quarantined_worker_is_counted_for_active(
                            quarantined_id,
                            quarantined_row,
                            pending_handoff_workers,
                            execution_id,
                        )
                    )
                    if board_slug is not None and not counted_on_original_board:
                        running_per_board[board_slug] = (
                            running_per_board.get(board_slug, 0) + 1
                        )

                if active_count < max_active_tasks and llm_workers < max_llm_workers:
                    cursor.execute(
                        "SELECT COUNT(*) FROM tasks WHERE status = 'running' AND assignee IN ('zf-orchestrator', 'zf-goldfish')"
                    )
                    running_triage_workers = cursor.fetchone()[0] - sum(
                        assignee in ("zf-orchestrator", "zf-goldfish")
                        for _board_slug, assignee in workerless_handoffs.values()
                    ) + sum(
                        assignee in ("zf-orchestrator", "zf-goldfish")
                        for _board_slug, assignee in pending_handoff_workers.values()
                    )
                    for (
                        _quarantine_key,
                        (
                            quarantined_id,
                            execution_id,
                            quarantined_row,
                            quarantined_assignee,
                        ),
                    ) in quarantined_rows.items():
                        if (
                            quarantined_row is not None
                            and isinstance(execution_id, str)
                            and execution_id
                            and _row_worker_execution_id(quarantined_row)
                            == execution_id
                        ):
                            current_assignee = quarantined_row["assignee"]
                            if (
                                quarantined_row["status"] == "running"
                                and current_assignee
                                in ("zf-orchestrator", "zf-goldfish")
                            ):
                                running_triage_workers -= 1
                            pending_handoff = pending_handoff_workers.get(
                                quarantined_id
                            )
                            if (
                                pending_handoff is not None
                                and pending_handoff[1]
                                in ("zf-orchestrator", "zf-goldfish")
                            ):
                                running_triage_workers -= 1
                        if quarantined_assignee in ("zf-orchestrator", "zf-goldfish"):
                            running_triage_workers += 1

                    def count_quarantined_worker(board_key, is_triage_worker):
                        nonlocal active_count, llm_workers, dispatched, promoted
                        nonlocal running_triage_workers
                        running_per_board[board_key] = (
                            running_per_board.get(board_key, 0) + 1
                        )
                        active_count += 1
                        llm_workers += 1
                        if is_triage_worker:
                            running_triage_workers += 1
                        dispatched += 1
                        promoted += 1

                    def quarantine_spawned_worker(
                        spawned_pid,
                        worker_identity,
                        execution_id,
                        assignee,
                        original_board,
                        task_id,
                        board_key,
                        is_triage_worker,
                    ):
                        try:
                            _quarantine_superseded_worker(
                                cursor,
                                task_id,
                                spawned_pid,
                                worker_identity,
                                execution_id,
                                assignee,
                                now,
                                db_path,
                                original_board,
                            )
                        except Exception as quarantine_error:
                            _log.error(
                                "Could not fully persist quarantine for spawned "
                                "worker %s execution %s: %s",
                                task_id,
                                execution_id,
                                quarantine_error,
                            )
                        count_quarantined_worker(board_key, is_triage_worker)


                    cursor.execute("""
                        SELECT * FROM tasks
                        WHERE status = 'todo' OR (status = 'triage' AND assignee = 'zf-orchestrator')
                        ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, created_at ASC
                    """)
                    for row in cursor.fetchall():
                        if (
                            active_count >= max_active_tasks
                            or llm_workers >= max_llm_workers
                        ):
                            break
                        task_id = str(row["id"])
                        if task_id in quarantined_task_ids:
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "a superseded worker stop is still unconfirmed",
                            )
                            continue
                        if task_id in pending_handoff_ids:
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "accepted PR reviewer handoff is still pending",
                            )
                            continue

                        cursor.execute(
                            """
                            SELECT 1 FROM task_links tl
                            JOIN tasks parent ON parent.id = tl.parent_id
                            WHERE tl.child_id = ?
                            AND (tl.link_type = 'blocks' OR tl.link_type IS NULL)
                            AND parent.status != 'done'
                            LIMIT 1
                            """,
                            (task_id,),
                        )
                        if cursor.fetchone():
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "blocking parent dependencies are not all done; will dispatch next cycle",
                            )
                            continue
                        proc = _active_workers.get(task_id)
                        if proc is not None and proc.poll() is None:
                            continue
                        try:
                            cand_meta = json.loads(row["metadata"] or "{}")
                        except (TypeError, ValueError):
                            continue
                        if (
                            not isinstance(cand_meta, dict)
                            or cand_meta.get("operator_pr_hold") is True
                            or _has_pending_worker_outcome(cand_meta)
                        ):
                            continue
                        pending_checkout = cand_meta.get("pending_checkout_add")
                        if (
                            isinstance(pending_checkout, dict)
                            and pending_checkout.get("purpose") == "pr_conflict"
                        ):
                            continue  # Only the PR conflict handler owns this attempt.
                        assignee = normalize_assignee(row["assignee"] or "zf-builder")
                        if (
                            row["status"] == "todo"
                            and assignee not in VALID_TODO_ASSIGNEES
                            and not (
                                assignee == "zf-orchestrator"
                                and cand_meta.get("triage_phase") == "recovery"
                            )
                        ):
                            if "pending_checkout_add" in cand_meta:
                                continue  # Do not change the assignee bound to the intent.
                            assignee = "zf-builder"
                            where, expected = _review_poll_snapshot(row)
                            repaired = cursor.execute(
                                "UPDATE tasks SET assignee = ?, updated_at = ? "
                                f"WHERE {where} RETURNING *",
                                (assignee, now, *expected),
                            ).fetchone()
                            conn.commit()
                            if repaired is None:
                                continue
                            row = repaired
                        if assignee == "human":
                            continue

                        if (
                            row["status"] == "todo"
                            and assignee == "zf-reviewer"
                            and cand_meta.get("reviewer_orphan_recovered")
                        ):
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "recovered reviewer remains available for PR verdict polling",
                            )
                            continue

                        is_triage_worker = assignee in (
                            "zf-orchestrator",
                            "zf-goldfish",
                        )
                        if is_triage_worker and running_triage_workers >= 1:
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                f"triage worker concurrency cap (1) reached ({running_triage_workers} active); will dispatch next cycle",
                            )
                            continue
                        cand_sessions = cand_meta.get("sessions")
                        if isinstance(cand_sessions, list) and any(
                            isinstance(s, dict) and s.get("status") == "ongoing"
                            for s in cand_sessions
                        ):
                            cand_pid = cand_meta.get("worker_pid")
                            if cand_pid and is_pid_alive(int(cand_pid)):
                                continue
                        title = row["title"] or ""
                        description = row["description"] or ""
                        priority = row["priority"] or "P2"
                        tenant = row["tenant"] if "tenant" in row.keys() else None
                        workspace_path = row["workspace_path"]
                        branch_name = (
                            row["branch_name"] if "branch_name" in row.keys() else None
                        )
                        board_slug = (
                            row["board_slug"] if "board_slug" in row.keys() else None
                        )
                        repo_alias = (
                            str(row["repo_alias"]).strip()
                            if ("repo_alias" in row.keys() and row["repo_alias"])
                            else None
                        )
                        board_key = str(board_slug or "")
                        board_cap = board_max_running.get(
                            board_key, DEFAULT_MAX_CONCURRENT_WORKERS
                        )
                        board_active = running_per_board.get(board_key, 0)
                        if board_active >= board_cap:
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                f"board {board_key or 'global'} at running limit {board_active}/{board_cap}; will dispatch next cycle",
                            )
                            continue

                        needs_fresh_checkout = _REVIEW_CAP_CHECKOUT in cand_meta
                        if "pending_checkout_add" in cand_meta:
                            conn.commit()
                            resumed = _resume_checkout_add(
                                _disp,
                                cursor,
                                row,
                                cand_meta,
                                db_path,
                                "dispatch",
                                repo_alias,
                            )
                            if resumed is None:
                                continue
                            row, cand_meta = resumed
                            workspace_path = row["workspace_path"]
                            branch_name = row["branch_name"]
                        elif (
                            needs_fresh_checkout
                            or not workspace_path
                            or not Path(workspace_path).exists()
                        ):
                            conn.commit()
                            wt = _disp.setup_worktree(
                                cursor,
                                task_id,
                                title,
                                assignee,
                                tenant,
                                db_path,
                                board_slug=board_slug,
                                repo_alias=repo_alias,
                                expected_task=row,
                            )
                            if wt:
                                workspace_path = wt
                                refreshed = _checkout_setup_snapshot(
                                    cursor, row, cand_meta, workspace_path, assignee
                                )
                                if refreshed is None:
                                    continue
                                row, cand_meta = refreshed
                                branch_name = row["branch_name"]
                            elif needs_fresh_checkout:
                                continue  # A retained checkout is never dispatchable.
                            else:
                                # A failed add can still create the old path. Only
                                # a successful setup can make that path usable.
                                workspace_path = None

                        if (
                            workspace_path
                            and Path(workspace_path).exists()
                            and not os.environ.get("ZEROFACTORY_SKIP_GIT")
                        ):
                            repo_for_task, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "dispatch"
                            )
                            if failed:
                                continue
                            workspace_path = _safe_task_workspace_path(
                                workspace_path,
                                board_slug,
                                task_id,
                                repo_for_task,
                                "dispatch",
                            )
                            if not workspace_path:
                                continue

                        if (
                            (not workspace_path or not Path(workspace_path).exists())
                            and assignee in ("zf-builder", "zf-reviewer")
                            and not os.environ.get("ZEROFACTORY_SKIP_GIT")
                        ):
                            log_step_state(
                                "dispatch",
                                task_id,
                                "failed",
                                f"could not setup worktree for {assignee}",
                            )
                            _log.error(
                                "Task %s dispatch aborted: could not provision worktree for %s",
                                task_id,
                                assignee,
                            )
                            continue

                        meta = cand_meta

                        is_conflict_resolution = int(
                            meta.get("conflict_retries", 0)
                        ) > 0 or bool(meta.get("is_conflict_resolution"))

                        # Guardrail: Always pull git to latest before implement
                        if (
                            not os.environ.get("ZEROFACTORY_SKIP_GIT")
                            and assignee == "zf-builder"
                            and workspace_path
                            and Path(workspace_path).exists()
                        ):
                            _pre_verify_ok, _pre_verify_files, _pre_verify_err = (
                                _disp.check_unresolved_conflicts_safe(
                                    Path(workspace_path)
                                )
                            )
                            if _pre_verify_ok and bool(_pre_verify_files):
                                is_conflict_resolution = True
                            if not is_conflict_resolution:
                                if not _pre_verify_ok:
                                    _log.warning(
                                        "Task %s pre-implement conflict check unverifiable; skipping auto-merge: %s",
                                        task_id,
                                        _pre_verify_err,
                                    )
                                else:
                                    repo_for_task, failed = _resolve_task_repo(
                                        _disp, cursor, row, repo_alias, "dispatch"
                                    )
                                    if failed:
                                        continue
                                    if repo_for_task and repo_for_task.exists():
                                        merged_ok, conflict_files, merge_err = (
                                            _disp.pull_and_merge_main(
                                                Path(workspace_path), repo_for_task
                                            )
                                        )
                                        if not merged_ok:
                                            _log.warning(
                                                "Task %s pre-implement merge conflict with main: %s (%s)",
                                                task_id,
                                                conflict_files,
                                                merge_err,
                                            )
                                            _disp._handle_local_merge_conflict(
                                                cursor,
                                                task_id,
                                                conflict_files,
                                                now,
                                            )
                                            continue

                        # Atomic claim to prevent double-dispatch across processes
                        task_orig_status = (
                            str(row["status"]) if "status" in row.keys() else "todo"
                        )
                        target_dispatch_status = "running"
                        if (
                            task_orig_status == "triage"
                            and assignee == "zf-orchestrator"
                        ):
                            target_repos_c = meta.get("target_repos") or []
                            is_egm_task = bool(
                                meta.get("egm")
                                or (
                                    isinstance(target_repos_c, list)
                                    and len(target_repos_c) > 1
                                )
                                or meta.get("category") == "epic"
                                or meta.get("triage_phase") == "elephant_drafting"
                            )
                            if is_egm_task:
                                meta["egm"] = True
                                meta["triage_phase"] = "elephant_drafting"
                            else:
                                meta["egm"] = False
                                meta.pop("triage_phase", None)
                        elif assignee == "zf-goldfish":
                            meta["triage_phase"] = "goldfish_auditing"
                        meta.pop("legacy_packaging_worker_detached", None)
                        execution_id = uuid.uuid4().hex
                        meta["worker_execution_id"] = execution_id

                        where, expected = _review_poll_snapshot(row)
                        cursor.execute(
                            f"""
                            UPDATE tasks
                            SET status = ?, updated_at = ?, metadata = ?
                            WHERE {where}
                            AND NOT EXISTS (
                                SELECT 1 FROM task_links tl
                                JOIN tasks parent ON parent.id = tl.parent_id
                                WHERE tl.child_id = tasks.id
                                AND (tl.link_type = 'blocks' OR tl.link_type IS NULL)
                                AND parent.status != 'done'
                            )
                            """,
                            (
                                target_dispatch_status,
                                now,
                                json.dumps({**meta, "spawning_at": now}),
                                *expected,
                            ),
                        )
                        if cursor.rowcount == 0:
                            continue
                        original_board = row["board_slug"]
                        try:
                            _reserve_superseded_worker_stop_ledger(
                                cursor,
                                task_id,
                                execution_id,
                                assignee,
                                original_board,
                                now,
                            )
                        except Exception as reservation_error:
                            _log.error(
                                "Refusing to spawn worker for %s because its durable "
                                "quarantine reservation failed: %s",
                                task_id,
                                reservation_error,
                            )
                            conn.rollback()
                            if _release_stale_claim(
                                cursor,
                                task_id,
                                now,
                                execution_id,
                                assignee,
                                "triage" if task_orig_status == "triage" else "todo",
                            ):
                                conn.commit()
                            continue
                        _superseded_worker_quarantine[
                            (_database_identity(db_path), task_id, execution_id)
                        ] = (0, None, execution_id, assignee, original_board)

                        conn.commit()

                        try:
                            pid, session_id = _disp.spawn_agent_worker(
                                task_id,
                                title,
                                description,
                                priority,
                                assignee,
                                workspace_path,
                                branch_name,
                                board_slug=row["board_slug"],
                                metadata=json.dumps(meta),
                                repo_alias=repo_alias,
                                db_path=db_path,
                            )
                            recovered_identity_for_spawn = None
                            if type(pid) is not int or pid <= 1:
                                proc = _active_workers.get(task_id)
                                proc_pid = getattr(proc, "pid", None)
                                proc_db_path = getattr(
                                    proc, "_zerofactory_worker_db_path", None
                                )
                                try:
                                    proc_db_matches = (
                                        proc is not None
                                        and getattr(
                                            proc,
                                            "_zerofactory_worker_execution_id",
                                            None,
                                        )
                                        == execution_id
                                        and proc_pid is not None
                                        and Path(proc_db_path)
                                        .expanduser()
                                        .resolve()
                                        == Path(db_path).expanduser().resolve()
                                    )
                                except (OSError, RuntimeError, TypeError, ValueError):
                                    proc_db_matches = False
                                if not proc_db_matches:
                                    raise WorkerSpawnRejected(
                                        "Worker spawn returned no child PID or "
                                        "matching registered process"
                                    )
                                pid = proc_pid
                                try:
                                    recovered_identity = get_worker_process_identity(
                                        task_id, db_path=db_path
                                    )
                                except Exception as identity_error:
                                    _log.warning(
                                        "Could not recover worker identity for %s: %s",
                                        task_id,
                                        identity_error,
                                    )
                                    recovered_identity = None
                                if (
                                    not isinstance(recovered_identity, dict)
                                    or not _identity_is_valid(recovered_identity)
                                    or recovered_identity.get("pid") != pid
                                    or str(
                                        Path(str(recovered_identity.get("db_path")))
                                        .expanduser()
                                        .resolve()
                                    )
                                    != str(Path(db_path).expanduser().resolve())
                                ):
                                    raise WorkerTeardownUnconfirmed(
                                        "Worker spawn returned no PID despite a "
                                        "registered child without recoverable identity",
                                        task_id=task_id,
                                        pid=pid,
                                        identity=None,
                                        db_path=db_path,
                                        session_id=session_id,
                                    )
                                recovered_identity_for_spawn = recovered_identity
                            meta.pop("worker_process_identity", None)
                            if isinstance(recovered_identity_for_spawn, dict):
                                meta["worker_process_identity"] = (
                                    recovered_identity_for_spawn
                                )
                            if type(pid) is int and pid > 1:
                                try:
                                    identity = get_worker_process_identity(
                                        task_id, db_path=db_path
                                    )
                                except Exception as identity_error:
                                    _log.warning(
                                        "Could not capture worker identity for %s: %s",
                                        task_id,
                                        identity_error,
                                    )
                                else:
                                    if isinstance(identity, dict):
                                        meta["worker_process_identity"] = identity
                        except WorkerSpawnRejected as e:
                            _log.warning(
                                "Worker spawn was rejected before process creation for %s: %s",
                                task_id,
                                e,
                            )
                            try:
                                _remove_superseded_worker_stop_ledger(
                                    cursor, task_id, execution_id
                                )
                            except Exception as cleanup_error:
                                _log.warning(
                                    "Could not remove reservation for rejected "
                                    "worker %s: %s",
                                    task_id,
                                    cleanup_error,
                                )
                            else:
                                _superseded_worker_quarantine.pop(
                                    (_database_identity(db_path), task_id, execution_id),
                                    None,
                                )
                            revert_status = (
                                "triage" if task_orig_status == "triage" else "todo"
                            )
                            if _release_stale_claim(
                                cursor,
                                task_id,
                                now,
                                execution_id,
                                assignee,
                                revert_status,
                            ):
                                conn.commit()
                            continue
                        except Exception as e:
                            if _is_worker_teardown_unconfirmed(e):
                                error_pid = getattr(e, "pid", None)
                                if type(error_pid) is not int:
                                    error_pid = getattr(e, "worker_pid", None)
                                spawned_pid = error_pid
                                identity = getattr(e, "identity", None)
                                if not isinstance(identity, dict):
                                    identity = getattr(e, "worker_identity", None)
                                session_id = getattr(e, "session_id", None)
                                if session_id is None:
                                    session_id = getattr(e, "worker_session_id", None)
                                effective_db_path = str(
                                    Path(db_path).expanduser().resolve()
                                )
                                try:
                                    error_db_path = str(
                                        Path(getattr(e, "db_path"))
                                        .expanduser()
                                        .resolve()
                                    )
                                except (OSError, RuntimeError, TypeError, ValueError):
                                    error_db_path = None
                                try:
                                    identity_db_path = str(
                                        Path(identity["db_path"])
                                        .expanduser()
                                        .resolve()
                                    )
                                except (
                                    KeyError,
                                    OSError,
                                    RuntimeError,
                                    TypeError,
                                    ValueError,
                                ):
                                    identity_db_path = None
                                identity_valid = identity is None or (
                                    isinstance(identity, dict)
                                    and _identity_is_valid(identity)
                                    and type(identity.get("pid")) is int
                                    and identity.get("pid") == spawned_pid
                                    and identity_db_path == effective_db_path
                                )
                                if (
                                    getattr(e, "task_id", None) != task_id
                                    or type(spawned_pid) is not int
                                    or spawned_pid <= 1
                                    or not identity_valid
                                    or error_db_path != effective_db_path
                                ):
                                    raise RuntimeError(
                                        "Worker teardown failure returned invalid "
                                        "spawned-process identity evidence"
                                    ) from e

                                worker_identity = _validated_spawn_worker_identity(
                                    spawned_pid, identity, db_path
                                )
                                try:
                                    worker_identity = (
                                        _promote_superseded_worker_stop_reservation(
                                            cursor,
                                            task_id,
                                            execution_id,
                                            spawned_pid,
                                            worker_identity,
                                            assignee,
                                            original_board,
                                            db_path,
                                        )
                                    )
                                    attached = (
                                        False
                                        if worker_identity is None
                                        else _attach_spawned_worker(
                                            conn,
                                            cursor,
                                            task_id,
                                            assignee,
                                            execution_id,
                                            spawned_pid,
                                            session_id,
                                            worker_identity,
                                            now,
                                        )
                                    )
                                except Exception as attachment_error:
                                    _log.error(
                                        "Could not promote or attach spawned worker "
                                        "%s PID %s; retaining quarantine: %s",
                                        task_id,
                                        spawned_pid,
                                        attachment_error,
                                    )
                                    attached = False
                                if attached:
                                    cursor.execute(
                                        "INSERT INTO task_activity "
                                        "(task_id, actor, action, details, created_at) "
                                        "VALUES (?, 'dispatcher', 'start', ?, ?)",
                                        (
                                            task_id,
                                            f"Agent {assignee} spawned as PID "
                                            f"{spawned_pid}; teardown was unconfirmed, "
                                            "preserving worker evidence",
                                            now,
                                        ),
                                    )
                                    conn.commit()
                                    _superseded_worker_quarantine.pop(
                                        (
                                            _database_identity(db_path),
                                            task_id,
                                            execution_id,
                                        ),
                                        None,
                                    )
                                    _log.error(
                                        "Worker teardown is unconfirmed for task %s; "
                                        "preserving spawned PID %s and keeping it running",
                                        task_id,
                                        spawned_pid,
                                    )
                                    running_per_board[board_key] = (
                                        running_per_board.get(board_key, 0) + 1
                                    )
                                    active_count += 1
                                    llm_workers += 1
                                    if is_triage_worker:
                                        running_triage_workers += 1
                                    dispatched += 1
                                    promoted += 1
                                else:
                                    _log.error(
                                        "Worker teardown is unconfirmed for task %s; "
                                        "quarantining PID %s without attaching%s",
                                        task_id,
                                        spawned_pid,
                                        " because process identity is unavailable"
                                        if worker_identity is None
                                        else " because the task claim was superseded",
                                    )
                                    quarantine_spawned_worker(
                                        spawned_pid,
                                        worker_identity,
                                        execution_id,
                                        assignee,
                                        original_board,
                                        task_id,
                                        board_key,
                                        is_triage_worker,
                                    )
                                continue

                            _log.error(
                                "Failed to spawn agent worker for %s: %s", task_id, e
                            )

                            released = False
                            if _spawn_failure_has_no_child_evidence(
                                task_id, e, db_path, execution_id
                            ):
                                try:
                                    released = _apply_child_free_spawn_failure(
                                        conn,
                                        task_id,
                                        assignee,
                                        execution_id,
                                        task_orig_status,
                                        e,
                                        db_path,
                                        now,
                                    )
                                except Exception as cleanup_error:
                                    _log.warning(
                                        "Could not release reservation for worker "
                                        "%s after child-free spawn failure: %s",
                                        task_id,
                                        cleanup_error,
                                    )
                            if released:
                                _superseded_worker_quarantine.pop(
                                    (_database_identity(db_path), task_id, execution_id),
                                    None,
                                )
                            else:
                                count_quarantined_worker(board_key, is_triage_worker)
                            continue

                        worker_identity = _validated_spawn_worker_identity(
                            pid, meta.get("worker_process_identity"), db_path
                        )
                        try:
                            if type(pid) is int and pid > 1:
                                worker_identity = (
                                    _promote_superseded_worker_stop_reservation(
                                        cursor,
                                        task_id,
                                        execution_id,
                                        pid,
                                        worker_identity,
                                        assignee,
                                        original_board,
                                        db_path,
                                    )
                                )
                            attached = _attach_spawned_worker(
                                conn,
                                cursor,
                                task_id,
                                assignee,
                                execution_id,
                                pid,
                                session_id,
                                worker_identity,
                                now,
                            )
                        except Exception as attachment_error:
                            if type(pid) is not int or pid <= 1:
                                raise
                            _log.error(
                                "Could not promote or attach spawned worker %s PID "
                                "%s; retaining quarantine: %s",
                                task_id,
                                pid,
                                attachment_error,
                            )
                            quarantine_spawned_worker(
                                pid,
                                worker_identity,
                                execution_id,
                                assignee,
                                original_board,
                                task_id,
                                board_key,
                                is_triage_worker,
                            )
                            continue
                        if not attached:
                            _log.warning(
                                "Task %s claim changed while a %s worker was spawning; "
                                "stopping worker PID %s instead of attaching",
                                task_id,
                                assignee,
                                pid,
                            )
                            stopped = not (
                                type(pid) is int
                                and pid > 1
                                and not _stop_worker_for_cleanup(
                                    task_id,
                                    None,
                                    "dispatch.spawn_superseded_stop",
                                    pid=pid,
                                    identity=worker_identity,
                                    db_path=db_path,
                                    execution_id=execution_id,
                                )
                            )
                            if not stopped and type(pid) is int and pid > 1:
                                quarantine_spawned_worker(
                                    pid,
                                    worker_identity,
                                    execution_id,
                                    assignee,
                                    original_board,
                                    task_id,
                                    board_key,
                                    is_triage_worker,
                                )
                            elif type(pid) is int and pid > 1:
                                _persist_superseded_worker_stop_ledger(
                                    cursor,
                                    task_id,
                                    pid,
                                    worker_identity,
                                    execution_id,
                                    assignee,
                                    now,
                                    original_board,
                                    stopped=True,
                                )
                                cleared, _ = _clear_superseded_worker_stop(
                                    cursor,
                                    task_id,
                                    pid,
                                    worker_identity,
                                    execution_id,
                                    assignee,
                                    now,
                                    release_claim=True,
                                )
                                if cleared:
                                    _superseded_worker_quarantine.pop(
                                        (_database_identity(db_path), task_id, execution_id),
                                        None,
                                    )
                                else:
                                    count_quarantined_worker(board_key, is_triage_worker)
                            else:
                                _remove_superseded_worker_stop_ledger(
                                    cursor, task_id, execution_id
                                )
                                _superseded_worker_quarantine.pop(
                                    (_database_identity(db_path), task_id, execution_id),
                                    None,
                                )
                                _release_stale_claim(
                                    cursor,
                                    task_id,
                                    now,
                                    execution_id,
                                    assignee,
                                    allow_assignee_change=True,
                                )
                                conn.commit()
                            continue

                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                            "VALUES (?, 'dispatcher', 'start', ?, ?)",
                            (
                                task_id,
                                f"Agent {assignee} dispatched to work on task "
                                f"(PID: {pid or 'skipped'}, Session: {session_id or 'auto'})",
                                now,
                            ),
                        )
                        if is_conflict_resolution:
                            retry_count = int(meta.get("conflict_retries", 1))
                            cursor.execute(
                                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_fixing', ?, ?)",
                                (
                                    task_id,
                                    f"Agent {assignee} dispatched to resolve merge conflicts (attempt {retry_count}, PID: {pid or 'skipped'})",
                                    now,
                                ),
                            )
                        conn.commit()
                        _superseded_worker_quarantine.pop(
                            (_database_identity(db_path), task_id, execution_id), None
                        )
                        running_per_board[board_key] = (
                            running_per_board.get(board_key, 0) + 1
                        )
                        active_count += 1
                        llm_workers += 1
                        if is_triage_worker:
                            running_triage_workers += 1
                        dispatched += 1
                        promoted += 1


                # 3. Handle Blocked / Completed Tasks (PR generation & Reviewer handoff)
                if not os.environ.get("ZEROFACTORY_SKIP_GIT"):
                    conn.commit()
                    cursor.execute("""
                        SELECT * FROM tasks
                        WHERE (status != 'done' AND pr_url IS NOT NULL AND pr_url != '')
                           OR (status = 'blocked' AND assignee NOT IN ('zf-reviewer', 'human', 'zf-orchestrator'))
                           OR (status = 'running' AND metadata LIKE '%"awaiting_pr": true%')
                           OR (status = 'done' AND (workspace_path IS NOT NULL
                               OR metadata LIKE '%"close_pr": true%'
                               OR metadata LIKE '%"pending_checkout_add"%'))
                    """)
                    for row in cursor.fetchall():
                        # A preceding candidate may have recorded a local
                        # outcome. Close that writer before the next poll.
                        if conn.in_transaction:
                            conn.commit()
                        task_id = str(row["id"])
                        if task_id in pending_handoff_attempted:
                            continue
                        if task_id in quarantined_task_ids or task_id in _quarantined_task_ids(db_path):
                            quarantined_task_ids.add(task_id)
                            log_step_state(
                                "package",
                                task_id,
                                "deferred",
                                "a superseded worker stop is still unconfirmed",
                            )
                            continue
                        conn.commit()
                        if not _owns_committed_snapshot(conn, *_review_poll_snapshot(row)):
                            continue

                        title = row["title"]
                        assignee = row["assignee"]
                        status = row["status"]
                        # Triage and orchestrator tasks must never be routed to reviewer or PR generation
                        if (
                            assignee
                            in (
                                "zf-reviewer",
                                "human",
                                "zf-orchestrator",
                            )
                            or status == "triage"
                        ) and not row["pr_url"]:
                            log_step_state(
                                "package",
                                task_id,
                                "skip",
                                f"owned by {assignee or 'unassigned'} (status={status}, no PR); not a packaging candidate",
                            )
                            continue
                        workspace_path = row["workspace_path"]
                        tenant = row["tenant"] if "tenant" in row.keys() else None
                        board_slug = (
                            row["board_slug"] if "board_slug" in row.keys() else None
                        )
                        repo_alias = (
                            str(row["repo_alias"]).strip()
                            if ("repo_alias" in row.keys() and row["repo_alias"])
                            else None
                        )
                        raw_meta = row["metadata"] if "metadata" in row.keys() else "{}"
                        meta = {}
                        try:
                            meta = json.loads(raw_meta or "{}")
                        except Exception:
                            pass
                        if isinstance(meta, dict) and _has_pending_worker_outcome(meta):
                            log_step_state(
                                "package",
                                task_id,
                                "deferred",
                                "waiting for the reaper to process the worker outcome",
                            )
                            continue

                        if isinstance(meta, dict) and "pending_checkout_add" in meta:
                            pending_checkout = meta["pending_checkout_add"]
                            if (
                                isinstance(pending_checkout, dict)
                                and pending_checkout.get("purpose") == "pr_conflict"
                            ):
                                if meta.get("operator_pr_hold") is True:
                                    continue
                                try:
                                    repo_path, binding = _resolve_conflict_repository(_disp, cursor, row)
                                    if _journaled_conflict_repository(pending_checkout) != str(repo_path):
                                        raise ValueError("journaled repository does not match the bound primary")
                                except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
                                    log_step_state("pr_conflict", task_id, "deferred", str(exc))
                                    continue
                                validated_workspace = None
                                if workspace_path and Path(workspace_path).exists():
                                    validated_workspace = _safe_task_workspace_path(
                                        workspace_path, board_slug, task_id,
                                        repo_path, "package",
                                    )
                                _disp._handle_pr_conflict_from_github(
                                    cursor, task_id, title, validated_workspace,
                                    repo_path, tenant, db_path, board_slug, now,
                                    expected_task=row, expected_repository=binding,
                                )
                                continue
                            if (
                                assignee in ("zf-reviewer", "human", "zf-orchestrator")
                                or status in ("done", "triage")
                                or (
                                    row["pr_url"]
                                    and status != "blocked"
                                    and not meta.get("awaiting_pr")
                                )
                                or meta.get("operator_pr_hold") is True
                                or meta.get("reviewer_handoff_pending")
                                or meta.get("permanently_blocked")
                                or meta.get("last_worker_failure")
                                or _has_unresolved_worker_evidence(row, meta, db_path)
                            ):
                                log_step_state(
                                    "package",
                                    task_id,
                                    "deferred",
                                    "checkout provisioning is still pending",
                                )
                                continue
                            resumed = _resume_checkout_add(
                                _disp, cursor, row, meta, db_path, "package", repo_alias
                            )
                            if resumed is None:
                                continue
                            row, meta = resumed
                            workspace_path = row["workspace_path"]

                        repo_for_task: Path | None = None
                        siblings_remain = False
                        # A parked approval can retain its recorded checkout,
                        # but must never discover one while polling that park.
                        approval_park = (
                            status == "blocked" and assignee == "human"
                            and meta.get("blocked_reason_type") == "approved"
                        )
                        cap_checkout = _REVIEW_CAP_CHECKOUT in meta
                        if status == "done" and cap_checkout and not meta.get("close_pr"):
                            # A terminal poll retained an unverifiable checkout.
                            # Generic Done cleanup cannot adopt its path.
                            continue
                        parked_without_checkout = (
                            not workspace_path and status == "blocked" and assignee == "human"
                            and meta.get("review_cap_reached")
                        )
                        if not approval_park and not cap_checkout and not parked_without_checkout and (
                            not workspace_path or not Path(workspace_path).exists()
                        ):
                            repo_for_task, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "package"
                            )
                            if failed:
                                continue
                            try:
                                workspace_path, row, siblings_remain = _recover_package_workspace(
                                    _disp, cursor, row, meta, db_path, repo_for_task, repo_alias
                                )
                            except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
                                log_step_state("package", task_id, "deferred", str(exc))
                                continue
                        else:
                            # A path from an older row can become visible while
                            # another scheduler is still provisioning it.
                            try:
                                fence = _task_checkout_lock_path(conn, db_path, task_id)
                                with _checkout_file_lock(fence) as fd:
                                    if fd is None:
                                        raise ValueError("task checkout setup is in progress")
                                    _require_package_checkout_owner(cursor, row)
                            except (OSError, ValueError) as exc:
                                log_step_state("package", task_id, "deferred", str(exc))
                                continue

                        if not (status == "done" and cap_checkout) and workspace_path and Path(workspace_path).exists():
                            if repo_for_task is None:
                                repo_for_task, failed = _resolve_task_repo(
                                    _disp, cursor, row, repo_alias, "package"
                                )
                                if failed:
                                    continue
                            workspace_path = _safe_task_workspace_path(
                                workspace_path,
                                board_slug,
                                task_id,
                                repo_for_task,
                                "package",
                            )
                            if not workspace_path:
                                continue

                        repo_path = None
                        if not cap_checkout and workspace_path and Path(workspace_path).exists():
                            try:
                                rev_res = _subprocess.run(
                                    [
                                        "git",
                                        "rev-parse",
                                        "--path-format=absolute",
                                        "--git-common-dir",
                                    ],
                                    cwd=workspace_path,
                                    capture_output=True,
                                    text=True,
                                    timeout=5,
                                )
                                if rev_res.returncode == 0:
                                    common_git = Path(rev_res.stdout.strip())
                                    repo_path = (
                                        common_git.parent
                                        if common_git.name == ".git"
                                        else common_git
                                    )
                            except Exception:
                                pass

                        if not repo_path or not repo_path.exists():
                            repo_path, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "package"
                            )
                            if failed:
                                continue

                        if not repo_path or not repo_path.exists():
                            log_step_state(
                                "package",
                                task_id,
                                "skip",
                                f"repo path unresolvable (board={board_slug or '-'}, tenant={tenant or '-'})",
                            )
                            continue

                        if status == "done":
                            conn.commit()
                            _finalize_terminal_done(
                                cursor, row, meta, workspace_path, repo_path, db_path, now
                            )
                            continue

                        # Siblings cannot authorize routing or packaging for a missing primary.
                        operator_hold = meta.get("operator_pr_hold") is True
                        if siblings_remain or operator_hold or (
                            status == "blocked"
                            and assignee == "human"
                            and meta.get("reviewer_handoff_pending")
                        ):
                            if row["pr_url"] and (operator_hold or status != "triage"):
                                conn.commit()
                                _poll_pr_and_route_review(
                                    conn,
                                    cursor,
                                    row,
                                    meta,
                                    workspace_path,
                                    repo_path,
                                    board_slug,
                                    tenant,
                                    db_path,
                                    now,
                                    terminal_only=True,
                                    siblings_remain=siblings_remain,
                                )
                            continue

                        if not cap_checkout and meta.get("reviewer_handoff_pending") and row["pr_url"]:
                            if _package_candidate_safely(
                                conn,
                                cursor,
                                row,
                                meta,
                                workspace_path,
                                repo_path,
                                board_slug,
                                tenant,
                                db_path,
                                now,
                            ):
                                prs_opened += 1
                            continue


                        if row["pr_url"]:
                            if status == "triage" and (
                                assignee in ("zf-reviewer", "human", "zf-orchestrator")
                                or not workspace_path
                                or not Path(workspace_path).exists()
                            ):
                                continue

                            # GitHub may block or let another writer supersede
                            # this snapshot. Do not hold an earlier write lock.
                            conn.commit()
                            if _poll_pr_and_route_review(
                                conn,
                                cursor,
                                row,
                                meta,
                                workspace_path,
                                repo_path,
                                board_slug,
                                tenant,
                                db_path,
                                now,
                            ):
                                continue
                            if conn.in_transaction:
                                # A non-routing poll can publish bookkeeping for
                                # this exact row. Carry that result, not the
                                # pre-poll snapshot, into the packaging CAS.
                                row = cursor.execute(
                                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                                ).fetchone()
                                meta = json.loads(row["metadata"] or "{}")
                                conn.commit()
                        if cap_checkout:
                            continue  # Packaging cannot adopt a retained checkout.
                        if (
                            assignee not in ("zf-reviewer", "human", "zf-orchestrator")
                            and status != "triage"
                            and (
                                not row["pr_url"]
                                or status == "blocked"
                                or meta.get("awaiting_pr")
                            )
                        ):
                            if meta.get("permanently_blocked") or meta.get(
                                "last_worker_failure"
                            ):
                                log_step_state(
                                    "package",
                                    task_id,
                                    "skip",
                                    f"permanently_blocked={bool(meta.get('permanently_blocked'))} last_failure={str(meta.get('last_worker_failure') or '')[:80]}",
                                )
                                continue

                            if not workspace_path or not Path(workspace_path).exists():
                                if _has_unresolved_worker_evidence(row, meta, db_path):
                                    log_step_state(
                                        "package", task_id, "deferred",
                                        "missing workspace still belongs to an unresolved worker",
                                    )
                                    continue
                                conn.commit()
                                wt = _disp.setup_worktree(
                                    cursor,
                                    task_id,
                                    title,
                                    assignee,
                                    tenant,
                                    db_path,
                                    board_slug=board_slug,
                                    repo_alias=repo_alias,
                                    expected_task=row,
                                )
                                if wt and Path(wt).exists():
                                    workspace_path = wt
                                    refreshed = _checkout_setup_snapshot(
                                        cursor, row, meta, workspace_path, assignee
                                    )
                                    if refreshed is None:
                                        continue
                                    row, meta = refreshed
                                else:
                                    log_step_state(
                                        "package",
                                        task_id,
                                        "skip",
                                        "worktree missing and re-provisioning failed",
                                    )
                                    continue
                            conn.commit()
                            if _package_candidate_safely(
                                conn,
                                cursor,
                                row,
                                meta,
                                workspace_path,
                                repo_path,
                                board_slug,
                                tenant,
                                db_path,
                                now,
                            ):
                                prs_opened += 1
                        else:
                            # No packaging candidate and no PR handling above took
                            # the task: say why, or the row sits in silence (the
                            # zf-hdz-4dc03cee stall: assignee=human + running +
                            # awaiting_pr matched every selector but no actor).
                            log_step_state(
                                "package",
                                task_id,
                                "skip",
                                f"no candidate (assignee={assignee}, status={row['status']}, pr={bool(row['pr_url'])}, awaiting_pr={bool(meta.get('awaiting_pr'))})",
                            )

                # 4. Capacity-driven / Idle Improvement Scanner Check
                _disp.reap_active_scanners(db_path=db_path)
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(cursor, db_path=db_path),
                    db_path=db_path,
                )
                scanner_pending_handoff_workers = (
                    _pending_handoff_workers_outside_running(cursor, db_path)
                )
                scanner_quarantined_rows = _quarantined_worker_rows(cursor, db_path)
                for (
                    _quarantine_key,
                    (quarantined_id, execution_id, quarantined_row, _quarantined_assignee),
                ) in scanner_quarantined_rows.items():
                    if not _quarantined_worker_is_counted_for_llm(
                        quarantined_row,
                        db_path,
                        execution_id,
                    ):
                        llm_workers += 1

                cursor.execute(
                    "SELECT board_slug, COUNT(*) AS cnt FROM tasks "
                    "WHERE status = 'running' GROUP BY board_slug"
                )
                running_per_board = {
                    str(row["board_slug"] or ""): row["cnt"]
                    for row in cursor.fetchall()
                }
                cursor.execute(
                    "SELECT id FROM tasks WHERE status = 'running' "
                    "AND metadata LIKE '%reviewer_handoff_pending%'"
                )
                running_handoff_ids = {str(row["id"]) for row in cursor.fetchall()}
                workerless_handoffs = _workerless_pending_handoff_tasks(
                    cursor, running_handoff_ids, db_path
                )
                for board_slug, _assignee in workerless_handoffs.values():
                    running_per_board[board_slug] = max(
                        0, running_per_board.get(board_slug, 0) - 1
                    )
                for board_slug, _assignee in scanner_pending_handoff_workers.values():
                    running_per_board[board_slug] = (
                        running_per_board.get(board_slug, 0) + 1
                    )
                for (
                    _quarantine_key,
                    (quarantined_id, execution_id, quarantined_row, _quarantined_assignee),
                ) in scanner_quarantined_rows.items():
                    original_board = _quarantined_worker_original_board(
                        db_path, quarantined_id, execution_id
                    )
                    current_board = (
                        str(quarantined_row["board_slug"] or "")
                        if quarantined_row is not None
                        else None
                    )
                    board_slug = original_board or current_board
                    counted_on_original_board = (
                        board_slug is not None
                        and board_slug == current_board
                        and _quarantined_worker_is_counted_for_active(
                            quarantined_id,
                            quarantined_row,
                            scanner_pending_handoff_workers,
                            execution_id,
                        )
                    )
                    if board_slug is not None and not counted_on_original_board:
                        running_per_board[board_slug] = (
                            running_per_board.get(board_slug, 0) + 1
                        )

                try:
                    b_rows = cursor.execute(
                        "SELECT slug, max_concurrent_running FROM boards"
                    ).fetchall()
                except Exception as e:
                    _log.warning("Failed to query boards for idle scanner check: %s", e)
                    b_rows = []

                todo_per_board: dict[str, int] = {}
                todo_count_query_succeeded = True
                try:
                    for td_row in cursor.execute(
                        "SELECT board_slug, COUNT(*) AS cnt FROM tasks WHERE status = 'todo' GROUP BY board_slug"
                    ).fetchall():
                        todo_per_board[str(td_row["board_slug"] or "")] = td_row["cnt"]
                except Exception as e:
                    _log.warning(
                        "Failed to query Todo counts for idle scanner check: %s", e
                    )
                    todo_count_query_succeeded = False

                for b_row in b_rows:
                    if not todo_count_query_succeeded:
                        break
                    if llm_workers >= max_llm_workers:
                        break
                    board_slug = str(b_row["slug"] or "")
                    if not board_slug:
                        continue
                    scanner_cooldown_key = (
                        str(Path(db_path).expanduser().resolve()),
                        board_slug,
                    )

                    cron_cfg = _disp.get_scanner_cron_config(
                        board_slug, db_path=db_path
                    )
                    if not cron_cfg.get("scan_on_idle"):
                        continue

                    cooldown_minutes = int(
                        cron_cfg.get(
                            "idle_scan_cooldown_minutes",
                            DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
                        )
                    )
                    cooldown_seconds = cooldown_minutes * 60
                    max_todo = int(
                        cron_cfg.get("idle_scan_max_todo", DEFAULT_IDLE_SCAN_MAX_TODO)
                    )

                    board_mcr = max(
                        1,
                        int(b_row["max_concurrent_running"])
                        if (
                            "max_concurrent_running" in b_row.keys()
                            and b_row["max_concurrent_running"]
                        )
                        else DEFAULT_MAX_CONCURRENT_WORKERS,
                    )
                    board_active_running = running_per_board.get(board_slug, 0)
                    board_todo_count = todo_per_board.get(board_slug, 0)

                    if board_active_running < board_mcr and board_todo_count < max_todo:
                        active_scanners = (
                            _disp.get_active_scanner_pids(db_path=db_path)
                            if hasattr(_disp, "get_active_scanner_pids")
                            else _active_scanners
                        )
                        if board_slug not in active_scanners:
                            last_scan = max(
                                _last_idle_scan_times.get(scanner_cooldown_key, 0),
                                int(cron_cfg.get("last_run_timestamp") or 0),
                            )
                            if (now - last_scan) >= cooldown_seconds:
                                repo_for_task = _disp.resolve_task_repo_path(
                                    cursor, board_slug, None
                                )
                                if not repo_for_task:
                                    _log.warning(
                                        "Skipping idle improvement scan for board '%s': repository could not be resolved",
                                        board_slug,
                                    )
                                    continue
                                pid = _disp.spawn_board_scanner(
                                    board_slug, repo_for_task, db_path=db_path
                                )
                                if pid is not None:
                                    _last_idle_scan_times[scanner_cooldown_key] = now
                                    scans_triggered += 1
                                    llm_workers += 1
                                    _log.info(
                                        "Triggered idle improvement scan for board '%s' (running: %d < %d, todo: %d, PID: %d)",
                                        board_slug,
                                        board_active_running,
                                        board_mcr,
                                        board_todo_count,
                                        pid,
                                    )
                                else:
                                    try:
                                        active_after = (
                                            _disp.get_active_scanner_pids(
                                                db_path=db_path
                                            )
                                            if hasattr(
                                                _disp, "get_active_scanner_pids"
                                            )
                                            else _active_scanners
                                        )
                                    except Exception as occupancy_error:
                                        _log.warning(
                                            "Could not refresh scanner occupancy "
                                            "after uncertain spawn for '%s': %s",
                                            board_slug,
                                            occupancy_error,
                                        )
                                        llm_workers = max_llm_workers
                                    else:
                                        llm_workers += max(
                                            0,
                                            len(active_after) - len(active_scanners),
                                        )
                                    _log.warning(
                                        "Idle improvement scan spawn failed for board '%s'; "
                                        "cooldown NOT consumed, will retry next cycle",
                                        board_slug,
                                    )

                conn.commit()
                for callback in post_commit_callbacks:
                    callback()

            cycle_summary = (
                f"{unblocked} unblocked, {promoted} promoted, {dispatched} dispatched, "
                f"{reaped} reaped, {prs_opened} PRs, {scans_triggered} scans"
            )
            # Rate-limited heartbeat: repeats of an identical outcome log at most
            # once per interval; any change logs immediately.
            log_step_state("dispatch_cycle", None, "done", cycle_summary)

            return {
                "ok": True,
                "unblocked": unblocked,
                "promoted": promoted,
                "dispatched": dispatched,
                "reaped": reaped,
                "prs_opened": prs_opened,
                "scans_triggered": scans_triggered,
                "message": f"Dispatch cycle complete: {cycle_summary}.",
            }
        except Exception as e:
            _log.error("Error during dispatch cycle: %s", e)
            return {"ok": False, "error": str(e)}
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    os.close(lock_fd)
                except Exception:
                    pass


def _zf_board_git_url(cursor: "sqlite3.Cursor | None", board_slug: str | None) -> str:
    """Best-effort board git_url used as owner/repo fallback for issue comments."""
    if not board_slug or cursor is None:
        return ""
    try:
        row = cursor.execute(
            "SELECT git_url FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
            (board_slug,),
        ).fetchone()
        if row and row[0]:
            return str(row[0]).strip()
    except Exception:
        pass
    try:
        row = cursor.execute(
            "SELECT git_url FROM boards WHERE slug = ?", (board_slug,)
        ).fetchone()
        return str(row[0]).strip() if row and row[0] else ""
    except Exception:
        return ""


def _zf_board_owner_repo(
    cursor: "sqlite3.Cursor | None", board_slug: str | None
) -> str:
    """Extract 'owner/repo' from a board git_url, or '' if unparseable."""
    git_url = _zf_board_git_url(cursor, board_slug).strip()
    if not git_url:
        return ""
    owner, repo, _ = parse_git_url(git_url)
    return f"{owner}/{repo}" if owner and repo else ""


def _zf_issue_has_pr_marker(issue_id: str, target_repo: str, marker: str) -> bool:
    """Check existing issue comments for the task's dedup marker via `gh issue view`.

    A fetch failure returns False so the caller can still attempt posting (the
    post itself is guarded by its own try/except and stays non-fatal).
    """
    try:
        res = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                issue_id,
                "--repo",
                target_repo,
                "--json",
                "comments",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode != 0:
            return False
        response = json.loads(res.stdout or "{}")
        comments = response.get("comments", []) if isinstance(response, dict) else []
        if not isinstance(comments, list):
            return False
        return any(
            marker in ((c.get("body") or "") if isinstance(c, dict) else str(c or ""))
            for c in comments
        )
    except Exception as e:
        _log.debug(
            "Issue comment dedup check failed for %s#%s: %s", target_repo, issue_id, e
        )
        return False


def post_issue_pr_comment(
    task_id: str,
    ext_issue: dict[str, Any],
    pr_url: str,
    *,
    cursor: "sqlite3.Cursor | None" = None,
    board_slug: str | None = None,
) -> bool:
    """Post a single 'PR opened' status reply onto the source GitHub issue.

    Option B of the reply-on-issue decision: exactly one comment, posted only
    when a PR has just been opened successfully. Gated on
    ``external_issue.source == 'github'`` + a present issue id +
    ``has_ai_request`` (baked in at import time — no label re-fetch). Idempotent
    via the ``<!-- zf-task:<task_id> -->`` HTML marker: existing comments are
    checked through ``gh issue view --json comments`` and a posted comment is
    recorded by the caller in task metadata. Any failure is logged as a
    warning and never propagates.
    """
    marker = f"<!-- zf-task:{task_id} -->"
    issue_id = str(ext_issue.get("id") or "").strip()
    target_repo = str(ext_issue.get("repo_or_project") or "").strip()
    try:
        if ext_issue.get("source") != "github" or not issue_id:
            return False
        if not ext_issue.get("has_ai_request"):
            return False
        if not pr_url:
            return False
        if not target_repo:
            target_repo = _zf_board_owner_repo(cursor, board_slug)
        if not target_repo:
            _log.warning(
                "Cannot resolve owner/repo for issue PR comment on task %s; skipping.",
                task_id,
            )
            return False
        if _zf_issue_has_pr_marker(issue_id, target_repo, marker):
            _log.info(
                "Issue PR comment already posted for task %s (marker found on %s#%s); skipping.",
                task_id,
                target_repo,
                issue_id,
            )
            return True
        body = (
            f"🔀 **PR opened** — task `{task_id}` is now under review.\n\n"
            f"PR: {pr_url}\n\n"
            f"Fixes #{issue_id}\n\n"
            f"{marker}"
        )
        res = subprocess.run(
            [
                "gh",
                "issue",
                "comment",
                issue_id,
                "--repo",
                target_repo,
                "--body",
                body,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            _log.info(
                "Posted PR-opened comment on issue %s#%s for task %s: %s",
                target_repo,
                issue_id,
                task_id,
                pr_url,
            )
            return True
        _log.warning(
            "Failed to post issue PR comment for task %s on %s#%s (exit %s): %s",
            task_id,
            target_repo,
            issue_id,
            res.returncode,
            (res.stderr or res.stdout or "").strip(),
        )
        return False
    except Exception as e:
        _log.warning("Failed to post issue PR comment for task %s: %s", task_id, e)
        return False


def _request_review_cap_arbitration(
    *, row, task_meta, head_sha, rounds, now, pr_url, repo_path
):
    """Hand a review-cap park to the arbiter.

    Returns ``(state, body)`` for a live, posted request, or None when
    arbitration is disabled, opted out, has no arbiter profile on this host,
    is out of budget, or the request comment could not be posted or verified -
    in which case the caller keeps the plain park-for-human behaviour. Nothing
    is persisted here: a failed POST consumes no attempt and leaves no request.
    """
    cfg = _cap_arb.arbitration_settings()
    if not cfg["enabled"]:
        return None
    if _cap_arb.is_human_review_task(
        task_meta, row["tags"] if "tags" in row.keys() else None
    ):
        return None
    if not _cap_arb.arbiter_profile_available(cfg["arbiter"]):
        return None
    state = _cap_arb.build_arbitration_request(
        task_meta,
        task_id=str(row["id"]),
        arbiter=cfg["arbiter"],
        now=now,
        head_sha=head_sha,
        rounds=rounds,
        max_arbitrations=cfg["max_arbitrations"],
    )
    if state is None:
        return None
    body = _cap_arb.format_arbitration_request(
        task_id=str(row["id"]),
        title=row["title"],
        head_sha=state["request_head"],
        rounds=rounds,
        arbiter=cfg["arbiter"],
        attempt=state["attempts"],
        max_arbitrations=state["max_arbitrations"],
    )
    posted = _cap_arb.post_arbitration_request(
        pr_url=pr_url,
        repo_path=repo_path,
        body=body,
        key=state["request_key"],
        head_sha=state["request_head"],
    )
    if posted is None:
        _log.warning(
            "Task %s: arbitration request %s was not posted; parking for a human instead",
            row["id"],
            state["request_key"],
        )
        return None
    state["comment_id"] = posted["comment_id"]
    state["posted_by"] = posted.get("author") or ""
    if posted.get("created_at"):
        # Anchor the deadline to when the request comment really went up.
        state["requested_at"] = posted["created_at"]
    elif posted.get("timestamp_pending"):
        # Posted, but GitHub's timestamp for the comment is not verified. No
        # local stand-in: with no verified request time no verdict is consumed
        # and nothing expires until the poll reads the timestamp back.
        state["requested_at"] = 0
        state["timestamp_pending"] = True
    if posted.get("adopted"):
        # The comment already existed (a previous cycle lost its local state).
        state["adopted"] = True
    return state, body


def _review_poll_snapshot(row: sqlite3.Row | dict[str, Any]) -> tuple[str, tuple]:
    columns = (
        "status assignee pr_url metadata workspace_kind workspace_path worker_pid started_at "
        "created_at updated_at tags board_slug repo_alias tenant branch_name title description "
        "priority blocked_reason"
    ).split()
    keys = row.keys()
    columns = [column for column in columns if column in keys]
    where = "id = ?" + "".join(f" AND {column} IS ?" for column in columns)
    return where, (row["id"], *(row[column] for column in columns))


def _owns_committed_snapshot(
    conn: sqlite3.Connection, where: str, expected: tuple
) -> bool:
    return (
        not conn.in_transaction
        and conn.execute(f"SELECT 1 FROM tasks WHERE {where}", expected).fetchone()
        is not None
    )


def _has_registered_worker_for_db(task_id: str, db_path: Path | None) -> bool:
    proc = _active_workers.get(task_id)
    return proc is not None and _active_worker_db_identity(proc) == db_path


def _stop_polled_review_worker(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    phase: str,
    *,
    require_target: bool = False,
) -> bool:
    snapshot = {
        key: row[key]
        for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        if key in row.keys()
    }
    task_id = row["id"]
    # An unpublished handle does not authorize a signal, but prevents
    # treating this task as workerless for the polled write.
    require_target |= _has_registered_worker_for_db(
        task_id, database_path_for_connection(cursor.connection)
    )
    return _stop_worker_for_cleanup(
        task_id,
        cursor,
        phase,
        worker_teardown_snapshot=snapshot,
        require_target=require_target,
    )


def _persist_review_park(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    task_meta: dict[str, Any],
    now: int,
    *,
    replace_workspace: bool = False,
    status: str = "blocked",
    assignee: str | None = None,
    metadata_only: bool = False,
    record_followup: Callable[[bool], None] | None = None,
) -> bool | None:
    """Persist a review park, transition, or bookkeeping with its follow-up.

    Return whether block history changed, or None if the task was superseded
    or teardown was deferred. Leave successful writes pending for the caller.
    """
    where, expected = _review_poll_snapshot(row)
    conn = cursor.connection
    started_transaction = not conn.in_transaction
    if started_transaction:
        # Releasing an outermost savepoint commits. Keep successful parks
        # pending for the caller, just as with an implicit UPDATE transaction.
        conn.execute("BEGIN IMMEDIATE")
    savepoint_open = keep_transaction = False
    try:
        _check_package_snapshot(cursor, row)
        previous = cursor.execute(
            f"SELECT blocked_reason FROM tasks WHERE {where}", expected
        ).fetchone()
        if previous is None:
            return None
        previous_reason = previous[0]
        cursor.execute("SAVEPOINT zf_review_park")
        savepoint_open = True

        if metadata_only:
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ?, "
                "workspace_path = CASE WHEN ? THEN NULL ELSE workspace_path END "
                f"WHERE {where}",
                (json.dumps(task_meta), now, replace_workspace, *expected),
            )
        else:
            if assignee is None:
                assignee = "human" if status == "blocked" else row["assignee"]
            reason = resolve_block_reason(
                row["status"], previous_reason, status, task_meta.get("blocked_reason")
            )
            if reason is not None:
                task_meta["blocked_reason"] = reason
            cursor.execute(
                "UPDATE tasks SET assignee = ?, status = ?, blocked_reason = ?, "
                "metadata = ?, workspace_path = CASE WHEN ? THEN NULL ELSE workspace_path END, "
                f"updated_at = ? WHERE {where}",
                (
                    assignee,
                    status,
                    reason,
                    json.dumps(task_meta),
                    replace_workspace,
                    now,
                    *expected,
                ),
            )
        changed = None
        if cursor.rowcount == 1:
            changed = False
            if not metadata_only:
                changed = record_block_reason_change(
                    cursor,
                    row["id"],
                    actor="dispatcher",
                    now=now,
                    previous_status=row["status"],
                    previous_reason=previous_reason,
                    next_status=status,
                    next_reason=reason,
                )
            if record_followup is not None:
                record_followup(changed)
        else:
            cursor.execute("ROLLBACK TO zf_review_park")
        cursor.execute("RELEASE zf_review_park")
        keep_transaction = changed is not None
        return changed
    except BaseException:
        # ABORT only undoes the failed statement, not the preceding UPDATE.
        if not started_transaction and savepoint_open and conn.in_transaction:
            cursor.execute("ROLLBACK TO zf_review_park")
            cursor.execute("RELEASE zf_review_park")
        raise
    finally:
        if started_transaction and not keep_transaction:
            conn.rollback()


def _apply_review_cap_arbitration_decision(
    *,
    cursor,
    row,
    task_meta,
    state,
    decision,
    builder_author,
    now,
    remove_builder_worktree: Callable[[], bool],
    setup_builder_worktree: Callable[[str, sqlite3.Row], None],
    record_staged: Callable[[bool], None],
):
    """Record an arbiter verdict on a task parked at the review cap.

    Only called for a verdict already bound to ``state``'s request key and
    head. MERGE keeps the task parked while the arbiter merges under its own
    sweep rules; FIX re-opens the task for one bounded fix round whose brief
    is the verdict body, with a fresh review budget; ESCALATE leaves it parked
    for the human.
    """
    task_id = row["id"]
    arbiter = str(state.get("arbiter") or _cap_arb.DEFAULT_ARBITER)
    verdict = decision["verdict"]
    attempts, max_attempts = _cap_arb.attempt_counts(state)
    short = " ".join(str(decision.get("rationale") or "").split())[:200]
    verdict_body = str(decision.get("body") or "").strip()[:4000]

    state.update(
        status={
            _cap_arb.VERDICT_FIX: _cap_arb.STATUS_FIX_REQUESTED,
            _cap_arb.VERDICT_MERGE: _cap_arb.STATUS_MERGE_APPROVED,
        }.get(verdict, _cap_arb.STATUS_ESCALATED),
        decision=verdict,
        decided_at=int(now),
        # The head the verdict was bound to (== the live head at consumption).
        decision_head=str(state.get("request_head") or ""),
        decision_comment_id=decision.get("comment_id"),
        decision_author=decision.get("author"),
        decision_created_at=decision.get("created_at"),
        # The verdict body is the builder's brief for the FIX round.
        decision_body=verdict_body,
    )
    task_meta[_cap_arb.STATE_KEY] = state

    if verdict == _cap_arb.VERDICT_FIX:
        # One bounded fix round: same reset a human "recover" performs.
        for key in (
            "review_cap_reached",
            _REVIEW_CAP_CHECKOUT,
            "review_round",
            "commit_review_count",
            "blocked_reason",
            "blocked_reason_type",
        ):
            task_meta.pop(key, None)

        def _record_fix(history_changed: bool) -> None:
            record_staged(history_changed)
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'zf-dispatcher', ?, ?)",
                (
                    task_id,
                    "[AI:zf-dispatcher] Arbitration fix round "
                    f"({attempts}/{max_attempts}): the arbiter's verdict below defines the "
                    "scope of this round. Fix exactly the blocking defects it lists, with a "
                    "test or repro for each, and change nothing else. A reviewer will "
                    "check the new commit once more.\n\n"
                    "=== ARBITRATION VERDICT: FIX ===\n"
                    f"{verdict_body}",
                    now,
                ),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration', ?, ?)",
                (
                    task_id,
                    f"Arbiter verdict FIX (attempt {attempts}/{max_attempts}); one bounded fix round routed to {builder_author}: {short}",
                    now,
                ),
            )

        def _route_fix() -> bool:
            return _persist_review_park(
                cursor, row, task_meta, now, replace_workspace=True,
                status="todo", assignee=builder_author, record_followup=_record_fix,
            ) is not None

        conn = cursor.connection
        if conn.in_transaction:
            return True
        # Test the exact publish, including its audit, before touching the
        # checkout. Release the writer lock; failure leaves FIX unconsumed.
        try:
            can_route = _route_fix()
        finally:
            conn.rollback()
        where, expected = _review_poll_snapshot(row)
        if not (
            can_route
            and _owns_committed_snapshot(conn, where, expected)
            and _stop_polled_review_worker(cursor, row, "review_cap")
            and not _has_registered_worker_for_db(task_id, database_path_for_connection(conn))
            and _owns_committed_snapshot(conn, where, expected)
            and remove_builder_worktree()
        ):
            return True
        with conn:
            routed = (
                cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if _route_fix()
                else None
            )
        if routed is not None:
            setup_builder_worktree(builder_author, routed)
        return True

    if verdict == _cap_arb.VERDICT_MERGE:
        task_meta["blocked_reason"] = (
            f"Review cap reached; arbiter approved the merge ({short}); awaiting merge by {arbiter}."
        )
    else:
        task_meta["blocked_reason"] = (
            f"Review cap reached; arbiter escalated to human: {short}"
        )
    task_meta["blocked_reason_type"] = "human-gate"

    def _record_verdict(history_changed: bool) -> None:
        record_staged(history_changed)
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration', ?, ?)",
            (task_id, f"Arbiter verdict {verdict}: {short}", now),
        )

    _persist_review_park(
        cursor,
        row,
        task_meta,
        now,
        record_followup=_record_verdict,
    )
    return True


def _board_additional_reviewers(cursor, row, board_slug) -> set[str]:
    """Reviewer accounts the board allows beyond the built-in trust filter."""
    additional: set[str] = set()
    if not board_slug:
        return additional
    try:
        task_repo_alias = (
            row["repo_alias"].strip()
            if ("repo_alias" in row.keys() and row["repo_alias"])
            else None
        )
        if task_repo_alias:
            repo_row = cursor.execute(
                "SELECT additional_reviewer_usernames FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
                (board_slug, task_repo_alias),
            ).fetchone()
            if repo_row and repo_row[0]:
                additional = set(json.loads(repo_row[0]))
        else:
            repo_rows = cursor.execute(
                "SELECT additional_reviewer_usernames FROM board_repositories WHERE board_slug = ?",
                (board_slug,),
            ).fetchall()
            for r in repo_rows:
                if r and r[0]:
                    try:
                        additional.update(json.loads(r[0]))
                    except Exception:
                        pass
    except (TypeError, ValueError, json.JSONDecodeError):
        _log.warning(
            "Ignoring malformed additional reviewer allowlist for board %s",
            board_slug,
        )
    return additional


def _poll_arbitration_park(
    *,
    cursor,
    row,
    task_meta,
    state,
    pr_data,
    current_pr_url,
    builder_author,
    now,
    repo_path,
    board_slug,
    fence_result: Callable[[], None],
    remove_builder_worktree: Callable[[], bool],
    setup_builder_worktree: Callable[[str, sqlite3.Row], None],
) -> bool:
    """Hold a task parked on an arbitration request; consume only a bound verdict.

    Called instead of every other routing for a parked task (see
    ``is_arbitration_park``). For an open request it re-checks the settings the
    request was created under, then looks for a verdict bound to this request
    key and head (``find_arbitration_verdict`` fails closed on anything else)
    and finally the deadline. Any other outcome keeps the task parked until the
    PR is merged/closed or an operator recovers it.
    """
    import dispatcher as _disp

    task_id = str(row["id"])
    processed_cmt_ids = set(task_meta.get("processed_review_comment_ids", []))
    # Gather comments and audit events without holding a write lock during
    # GitHub reads. Publish them only if the polled park still owns the row.
    staged_comments: list[dict] = []
    staged_activity: list[tuple[str, str]] = []

    def _activity(action: str, details: str) -> None:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', ?, ?, ?)",
            (task_id, action, details, now),
        )

    def _stage_comment(comment: dict) -> None:
        comment_id = comment["comment_id"]
        if comment_id not in processed_cmt_ids:
            staged_comments.append(comment)
            processed_cmt_ids.add(comment_id)

    def _record_staged(_history_changed: bool) -> None:
        for comment in staged_comments:
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (
                    task_id,
                    comment.get("author") or "",
                    _disp.format_task_comment_body(comment),
                    now,
                ),
            )
            _activity(
                "review_comment",
                f"PR review comment on {comment.get('path') or 'PR'}: {str(comment.get('body') or '')[:80]}",
            )
        for action, details in staged_activity:
            _activity(action, details)

    def _hold(
        activity: tuple[str, str] | None = None,
        *,
        replacement_reason: str | None = None,
    ) -> bool:
        if replacement_reason is not None:
            task_meta["blocked_reason"] = replacement_reason
            task_meta["blocked_reason_type"] = "human-gate"
        if activity is not None:
            staged_activity.append(activity)
        if replacement_reason is not None or staged_comments or staged_activity:
            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)

            _persist_review_park(
                cursor,
                row,
                task_meta,
                now,
                metadata_only=replacement_reason is None,
                record_followup=_record_staged,
            )
        return True

    # Comments while parked are recorded for visibility only - except the
    # dispatcher's own requests, which the cap branch already put on the task
    # (an earlier attempt's request included: it asks for a decision, it is
    # not feedback).
    own_request_id = state.get("comment_id")
    for comment in _disp.fetch_pr_review_comments(
        repo_path=repo_path,
        pr_url=current_pr_url,
        task_id=task_id,
        pr_data=pr_data,
        additional_reviewer_usernames=_board_additional_reviewers(cursor, row, board_slug),
    ):
        if comment.get("comment_id") == own_request_id:
            continue
        first_line = str(comment.get("body") or "").strip().splitlines()[:1]
        if first_line and first_line[0].strip() == _cap_arb.REQUEST_PREFIX:
            continue
        _stage_comment(comment)

    cfg = _cap_arb.arbitration_settings()
    requested = state.get("status") == _cap_arb.STATUS_REQUESTED
    disabled = not cfg["enabled"]
    reserved = _cap_arb.is_human_review_task(
        task_meta, row["tags"] if "tags" in row.keys() else None
    )
    created = None
    conversation = None
    allowed_logins = set()
    if requested and not disabled and not reserved:
        if state.get("timestamp_pending"):
            created = _cap_arb.fetch_issue_comment_created_at(
                repo_path=repo_path,
                pr_url=current_pr_url,
                comment_id=state.get("comment_id"),
            )
        if not state.get("timestamp_pending") or created is not None:
            conversation = _disp.fetch_pr_conversation_comments(
                repo_path=repo_path, pr_url=current_pr_url
            )
            if conversation is not None:
                allowed_logins = _cap_arb.arbiter_github_logins(current_pr_url, repo_path)
    fence_result()

    if not requested:
        # MERGE / ESCALATE / expired / void: parked until the PR is merged or
        # closed, or an operator recovers the task. Never re-arbitrated.
        return _hold()

    if disabled or reserved:
        # Consumption-time guard: the request was opened under settings that
        # changed since. Void it and leave a plain park for the human.
        reason = "arbitration disabled" if disabled else "task reserved for human review"
        task_meta[_cap_arb.STATE_KEY] = _cap_arb.voided(state, reason, now)
        _log.info("Task %s: arbitration request voided (%s)", task_id, reason)
        return _hold(
            (
                "review_cap_arbitration_void",
                f"Arbitration request voided ({reason}); task stays parked for human review",
            ),
            replacement_reason=(
                "Review cap reached; arbitration request voided "
                f"({reason}); human review and merge decision required."
            ),
        )

    if state.get("timestamp_pending"):
        # The request was posted without a readable thread, so its comment time
        # was never verified. Resolve it by id before anything else: a verdict
        # is consumed, and the deadline measured, from GitHub's time only.
        if created is None:
            _log.info(
                "Task %s: arbitration request %s has no verified timestamp yet; holding",
                task_id,
                state.get("request_key"),
            )
            return _hold()
        state["requested_at"] = created
        state["timestamp_verified_at"] = int(now)
        state.pop("timestamp_pending", None)
        task_meta[_cap_arb.STATE_KEY] = state
        staged_activity.append(
            (
                "review_cap_arbitration_timestamp_verified",
                f"Arbitration request {state.get('request_key')} timestamp verified "
                f"from GitHub comment {state.get('comment_id')}",
            )
        )

    if conversation is None:
        # Unknown thread: no verdict can be read, and "unanswered" cannot be
        # established either. Decide nothing on this tick - not even the
        # deadline - so an API hiccup never discards an in-window verdict.
        _log.warning(
            "Task %s: arbitration poll could not read the PR conversation; holding",
            task_id,
        )
        return _hold()
    poll = _cap_arb.find_arbitration_verdict(
        conversation,
        arbiter=str(state.get("arbiter") or cfg["arbiter"]),
        key=str(state.get("request_key") or ""),
        request_head=str(state.get("request_head") or ""),
        requested_at=state.get("requested_at"),
        live_head=str(pr_data.get("headRefOid") or ""),
        allowed_logins=allowed_logins,
        now=now,
        timeout_hours=cfg["timeout_hours"],
    )
    for rejected in _cap_arb.record_rejections(state, poll["rejected"], now):
        _log.warning(
            "Task %s: ignoring arbitration verdict comment %s by %s: %s",
            task_id,
            rejected.get("comment_id"),
            rejected.get("author"),
            rejected.get("reason"),
        )
        staged_activity.append(
            (
                "review_cap_arbitration_ignored",
                f"Arbitration verdict comment {rejected.get('comment_id')} by "
                f"{rejected.get('author')} ignored: {rejected.get('reason')}",
            )
        )
    task_meta[_cap_arb.STATE_KEY] = state

    decision = poll["decision"]
    if decision is not None:
        verdict_comment = {
            "comment_id": decision.get("comment_id"),
            "type": "pr_comment",
            "author": decision.get("author") or "",
            "body": decision["body"],
            "path": None,
            "line": None,
        }
        if verdict_comment["comment_id"]:
            _stage_comment(verdict_comment)
        task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
        return _apply_review_cap_arbitration_decision(
            cursor=cursor,
            row=row,
            task_meta=task_meta,
            state=state,
            decision=decision,
            builder_author=builder_author,
            now=now,
            remove_builder_worktree=remove_builder_worktree,
            setup_builder_worktree=setup_builder_worktree,
            record_staged=_record_staged,
        )

    if _cap_arb.arbitration_is_stale(state, now, cfg["timeout_hours"]):
        state["status"] = _cap_arb.STATUS_EXPIRED
        state["expired_at"] = int(now)
        return _hold(
            (
                "review_cap_arbitration_expired",
                "Arbitration request unanswered; task stays parked for human review",
            ),
            replacement_reason=(
                f"Review cap reached; arbiter did not answer within {cfg['timeout_hours']}h; "
                "human decision required."
            ),
        )
    return _hold()


_REVIEW_CAP_CHECKOUT = "review_cap_checkout"


def _checkout_revision(workspace_path: str | None) -> tuple[int, int, int] | None:
    if not workspace_path:
        return None
    try:
        entry = Path(workspace_path).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return entry.st_dev, entry.st_ino, entry.st_ctime_ns


def _remove_observed_pr_checkout(
    workspace_path: str, repo_path: Path, original: tuple[int, int, int],
) -> tuple[bool | None, tuple[int, int, int] | None]:
    """Return the cleanup result and the revision, if any, still observed."""
    import dispatcher as _disp

    fd = None
    try:
        if hasattr(os, "O_PATH"):
            # Keep the inode allocated through this removal attempt so a
            # replacement cannot look like partial cleanup through inode reuse.
            fd = os.open(workspace_path, os.O_PATH | os.O_NOFOLLOW)
            entry = os.fstat(fd)
            observed = (entry.st_dev, entry.st_ino, entry.st_ctime_ns)
            if observed != original:
                return False, observed if observed[:2] != original[:2] else None
        try:
            _disp._remove_worktree(workspace_path, repo_path)
        except Exception as exc:
            remaining = _checkout_revision(workspace_path)
            if remaining is not None and remaining[:2] != original[:2]:
                return False, remaining
            _log.warning("Checkout cleanup failed for %s: %s", workspace_path, exc)
            # Only a pinned inode permits carrying a changed ctime forward
            # after partial cleanup. Otherwise retain the prior proof.
            return None, remaining if fd is not None else None
        remaining = _checkout_revision(workspace_path)
        # The baseline remover is best effort: a normal return is final for
        # this poll even when the original remains. Do not authorize a retry.
        if remaining is None or remaining[:2] == original[:2]:
            return True, remaining
        return False, remaining
    finally:
        if fd is not None:
            os.close(fd)


def _poll_pr_and_route_review(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    tenant: str | None,
    db_path: Path,
    now: int,
    terminal_only: bool = False,
    *,
    siblings_remain: bool = False,
) -> bool:
    """Poll the task's PR and route on its state and review verdicts.

    Returns True when the row is fully handled (the caller moves on); False
    means fall through to the packaging flow. Handles MERGED/CLOSED
    finalization, GitHub CONFLICTING -> builder conflict flow, and deterministic
    verdict routing (blocked_reason_type code or GitHub reviewDecision).
    """
    import dispatcher as _disp

    if "pending_checkout_add" in meta:
        return True  # Only the owning provisioning lane may consume this row.

    task_id = str(row["id"])
    title = row["title"]
    assignee = row["assignee"]
    reviewer_orphan_recovered = (
        bool(meta.get("reviewer_orphan_recovered"))
        and row["status"] == "todo"
        and assignee == "zf-reviewer"
    )
    operator_hold = meta.get("operator_pr_hold") is True
    pr_state = None
    where, expected = _review_poll_snapshot(row)
    owner_db = database_path_for_connection(conn)
    approval_park = (
        row["status"] == "blocked" and assignee == "human"
        and meta.get("blocked_reason_type") == "approved"
    )
    cap_checkout = _REVIEW_CAP_CHECKOUT in meta and bool(row["workspace_path"])
    fence = ExitStack()
    fenced = False

    def _fence_result() -> None:
        nonlocal fenced
        if fenced:
            _check_package_snapshot(cursor, row)
            return
        try:
            fence.enter_context(_package_checkout_fence(cursor, row, db_path))
        except (OSError, ValueError) as exc:
            raise _PackageCheckoutChanged(str(exc)) from exc
        fenced = True

    def _record_poll_memory(record: Callable[[], None]) -> None:
        # Memory recording interleaves its inserts with remote calls.
        fence.close()
        isolation_level = conn.isolation_level
        conn.isolation_level = None
        try:
            record()
        finally:
            conn.isolation_level = isolation_level

    def _cap_checkout_fact(revision: tuple[int, ...] | None) -> dict[str, Any]:
        return {"path": row["workspace_path"], "pr_url": row["pr_url"], "revision": revision}

    def _cap_checkout_matches(revision: tuple[int, ...] | None) -> bool | None:
        """True for owned/absent, False for a known replacement, None if uncertain."""
        from .worktree import _matches_validated_checkout

        if not cap_checkout:
            return True
        fact = meta[_REVIEW_CAP_CHECKOUT]
        if not (
            isinstance(fact, dict)
            and fact.get("recovery") is not True
            and fact.get("path") == row["workspace_path"]
            and fact.get("pr_url") == row["pr_url"]
            and _matches_validated_checkout(row["workspace_path"], workspace_path)
            and revision != ()
        ):
            return None
        original = fact.get("revision")
        if revision is None:
            return True
        if isinstance(original, list) and len(original) == 3 and all(type(part) is int for part in original):
            if tuple(original) == revision:
                return True
            if original[:2] == list(revision[:2]):
                return None
        elif original is not None or "revision" not in fact:
            return None
        # A rerouted task may now own this path. Never clear its pointer
        # based on an earlier park proof.
        return False if row["status"] == "blocked" and assignee == "human" else None

    def _owns_polled_task() -> bool:
        if conn.in_transaction or _has_registered_worker_for_db(task_id, owner_db):
            return False
        _check_package_snapshot(cursor, row)
        return True

    def _checkout_matches_poll() -> bool:
        from .worktree import _matches_validated_checkout

        try:
            return (
                _matches_validated_checkout(row["workspace_path"], workspace_path)
                and _cap_checkout_matches(polled_checkout) is True
                and _checkout_revision(workspace_path) == polled_checkout
            )
        except OSError:
            return False

    def _remove_polled_checkout() -> tuple[bool | None, tuple[int, int, int] | None]:
        if polled_checkout == ():
            return None, None
        if branch_conflict or not _checkout_matches_poll():
            return False, None
        if workspace_path and polled_checkout:
            return _remove_observed_pr_checkout(workspace_path, repo_path, polled_checkout)
        return True, None

    def _checkout_unchanged_after_cleanup(revision: tuple[int, int, int] | None) -> bool:
        try:
            return _checkout_revision(workspace_path) == revision
        except OSError:
            return False

    def _complete_polled_pr(
        task_meta: dict[str, Any], record_followup: Callable[[bool], None]
    ) -> bool:
        if not _stop_owned_review_worker():
            return False
        with conn:
            # Manual holds serialize their terminal cleanup with edits to
            # the held row. Other polls use the checkout fence during Git
            # cleanup and reserve the writer only to publish the result.
            if terminal_only or operator_hold:
                conn.execute("BEGIN IMMEDIATE")
            _check_package_snapshot(cursor, row)
            matches_cap = _cap_checkout_matches(polled_checkout)
            replace_workspace = True
            if siblings_remain:
                # The primary is absent. A sibling cannot authorize Git cleanup.
                removed, remaining = False, None
            elif matches_cap is not True:
                removed, remaining = False, None
                replace_workspace = matches_cap is False
            else:
                removed, remaining = _remove_polled_checkout()
                # A thrown cleanup error leaves the PR eligible for retry.
                if removed is None:
                    if cap_checkout and remaining is not None:
                        updated_meta = dict(meta)
                        updated_meta[_REVIEW_CAP_CHECKOUT] = _cap_checkout_fact(remaining)
                        if not conn.in_transaction:
                            conn.execute("BEGIN IMMEDIATE")
                        _check_package_snapshot(cursor, row)
                        cursor.execute(
                            f"UPDATE tasks SET metadata = ? WHERE {where}",
                            (json.dumps(updated_meta), *expected),
                        )
                    return False
                if cap_checkout and not removed:
                    replace_workspace = (
                        remaining is not None and _cap_checkout_matches(remaining) is False
                    )
            if replace_workspace:
                task_meta.pop(_REVIEW_CAP_CHECKOUT, None)
            if removed and polled_checkout is None and workspace_path is None:
                _disp._remove_worktree(None, repo_path)
            if _has_registered_worker_for_db(task_id, owner_db):
                return False
            if _persist_review_park(
                cursor, row, task_meta, now, replace_workspace=replace_workspace,
                status="done", record_followup=record_followup,
            ) is None:
                return False
            latest = (
                cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if removed and branch_pr and not operator_hold else None
            )
        if (
            latest is not None and _owns_committed_snapshot(conn, *_review_poll_snapshot(latest))
            and not _has_registered_worker_for_db(task_id, owner_db)
            and _checkout_unchanged_after_cleanup(remaining)
        ):
            _check_package_snapshot(cursor, latest)
            _disp._delete_remote_branch(task_id, repo_path)
        return True

    def _stop_owned_review_worker() -> bool:
        _fence_result()
        return (
            _stop_polled_review_worker(cursor, row, "pr_poll")
            and _owns_polled_task()
        )

    def _setup_builder_worktree(builder_author: str, routed: sqlite3.Row) -> None:
        fence.close()  # Durable setup acquires the same task fence.
        repo_alias = (
            str(row["repo_alias"]).strip()
            if "repo_alias" in row.keys() and row["repo_alias"]
            else None
        )
        _disp.setup_worktree(
            cursor,
            task_id,
            title,
            builder_author,
            tenant,
            db_path,
            board_slug=board_slug,
            repo_alias=repo_alias,
            expected_task=routed,
        )

    def _remove_builder_worktree() -> bool:
        _fence_result()
        if not _checkout_matches_poll():
            return False
        _disp._remove_worktree(workspace_path, repo_path)
        if _checkout_revision(workspace_path) is not None:
            raise OSError(f"Arbitration FIX could not remove checkout {workspace_path}")
        return True

    def _view_pr(ref: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "gh",
                "pr",
                "view",
                ref,
                "--json",
                "reviewDecision,state,url,mergeable,headRefOid,reviews",
            ],
            capture_output=True,
            text=True,
            cwd=str(repo_path),
            timeout=10,
        )

    saved_pr_url = row["pr_url"]
    saved_pr_identity = saved_pr_url.rstrip("/") if saved_pr_url else None

    def _matches_saved_pr(data: object) -> bool:
        url = data.get("url") if isinstance(data, dict) else None
        return isinstance(url, str) and bool(url) and url.rstrip("/") == saved_pr_identity

    branch_conflict = False

    if conn.in_transaction:
        log_step_state("pr_poll", task_id, "skip", "PR polling requires an idle connection")
        return True
    try:
        try:
            polled_checkout = _checkout_revision(workspace_path)
            if workspace_path is None and row["workspace_path"]:
                # Discovery may return no candidate after an earlier cleanup
                # removed the recorded path but its audit did not commit.
                # Prove absence at that exact path; never adopt a new occupant.
                recorded = _safe_task_workspace_path(
                    row["workspace_path"], board_slug, task_id, repo_path, "pr_poll"
                )
                if recorded and _checkout_revision(recorded) is None:
                    workspace_path = recorded
        except OSError:
            # An uninspectable checkout cannot authorize removal, but does not
            # change the state of the PR.
            polled_checkout = ()
        # A terminal-only poll restricts outcomes, not PR discovery.
        res = _view_pr(saved_pr_url if operator_hold else f"task/{task_id}")
        pr_data = json.loads(res.stdout) if res.returncode == 0 else None
        branch_pr = not operator_hold and _matches_saved_pr(pr_data)
        branch_conflict = not operator_hold and res.returncode == 0 and not branch_pr
        if not operator_hold and not branch_pr and saved_pr_url:
            # Branch discovery is not authority for a different PR. Ask for
            # the exact saved ref, then verify that response independently.
            res = _view_pr(saved_pr_url)
            pr_data = json.loads(res.stdout) if res.returncode == 0 else None
        if res.returncode != 0:
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"gh pr view failed (rc={res.returncode})",
            )
            _fence_result()
            return branch_conflict
        if not _matches_saved_pr(pr_data):
            log_step_state("pr_poll", task_id, "skip", "PR does not match the task's saved URL")
            return True
        pr_state = pr_data.get("state")
        decision = pr_data.get("reviewDecision")
        mergeable = pr_data.get("mergeable")
        current_pr_url = pr_data.get("url")

        if operator_hold and pr_state in ("MERGED", "CLOSED"):
            # The GitHub result belongs to the hold we polled, not to a task
            # the operator has since released, reassigned, or paired to another PR.
            latest = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if latest is None or any(latest[key] != row[key] for key in row.keys()):
                log_step_state(
                    "pr_poll", task_id, "skip", "operator hold changed during PR poll"
                )
                return True
            if (
                latest["worker_pid"] is not None
                or latest["started_at"] is not None
                or meta.get("worker_execution_id") is not None
                or _has_unresolved_worker_evidence(latest, meta, db_path)
            ):
                log_step_state(
                    "pr_poll", task_id, "skip", "operator hold has new worker evidence"
                )
                return True
        if pr_state in ("MERGED", "CLOSED"):
            merged = pr_state == "MERGED"
            action = "merged" if merged else "closed"
            log_step_state(
                "pr_poll",
                task_id,
                action,
                (
                    f"{current_pr_url} merged; completing"
                    if merged
                    else f"{current_pr_url} closed; archiving"
                ),
            )
            terminal_meta = dict(meta)
            # This PR is already terminal. Do not defer a close or branch
            # deletion to an unfenced done pass.
            terminal_meta.pop("close_pr", None)
            arb_state = _cap_arb.state_of(meta)
            voided = arb_state.get("status") == _cap_arb.STATUS_REQUESTED
            if voided:
                terminal_meta[_cap_arb.STATE_KEY] = _cap_arb.voided(arb_state, f"pr-{action}", now)
            terminal_meta.pop("blocked_reason", None)
            terminal_meta.pop("blocked_reason_type", None)
            terminal_meta.pop("operator_pr_hold", None)

            def _record_terminal_poll(_history_changed: bool) -> None:
                if voided:
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                        (task_id, f"Arbitration request voided (pr-{action})", now),
                    )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', ?, ?, ?)",
                    (
                        task_id,
                        action,
                        (
                            "PR merged by human, task completed"
                            if merged
                            else "PR closed on GitHub, task archived"
                        ),
                        now,
                    ),
                )

            if not _complete_polled_pr(terminal_meta, _record_terminal_poll):
                return True

            def _record_merge_memory() -> None:
                description = row["description"] if "description" in row.keys() else ""
                task_text = f"{title or ''}\n{description or ''}".strip()
                if not task_text:
                    return
                try:
                    from ..dashboard.plugin_api import extract_and_record_memory
                except (ImportError, ValueError):
                    from dashboard.plugin_api import extract_and_record_memory
                extract_and_record_memory(
                    conn,
                    board_slug=board_slug,
                    text=task_text,
                    task_id=task_id,
                    author="task-done",
                )

            if merged and board_slug:
                try:
                    _record_poll_memory(_record_merge_memory)
                except Exception as exc:
                    _log.debug(
                        "Auto-record memory on PR merge failed for task %s: %s",
                        task_id,
                        exc,
                    )
            return True

        # Review-cap arbitration park. While a request is open - and after any
        # of its outcomes - the task is parked: conflict handling, ordinary
        # review-comment routing and auto-merge never see it. Only an accepted
        # verdict, the request deadline, a merged/closed PR or an operator
        # recovery moves it.
        _arb_state = _cap_arb.state_of(meta)
        _arb_parked = _cap_arb.is_arbitration_park(
            meta, status=row["status"], assignee=assignee
        )
        if terminal_only or operator_hold or branch_conflict:
            return True
        voided_request = (
            not _arb_parked
            and _arb_state.get("status") == _cap_arb.STATUS_REQUESTED
        )
        if voided_request:
            # The old request no longer applies. Stage this change until the
            # routing outcome is known, without writing across GitHub calls.
            meta = dict(meta)
            meta[_cap_arb.STATE_KEY] = _cap_arb.voided(_arb_state, "task-left-park", now)

        def _record_voided_request() -> None:
            if voided_request:
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                    (task_id, "Arbitration request voided (task-left-park)", now),
                )

        fix_round_closed = False

        def _persist_poll_metadata() -> bool:
            _fence_result()
            if not (voided_request or fix_round_closed):
                return True
            return _persist_review_park(
                cursor, row, meta, now, metadata_only=True,
                record_followup=lambda _changed: _record_voided_request(),
            ) is not None

        if _arb_parked:
            return _poll_arbitration_park(
                cursor=cursor,
                row=row,
                task_meta=meta,
                state=_arb_state,
                pr_data=pr_data,
                current_pr_url=current_pr_url,
                builder_author=normalize_assignee(
                    meta.get("packaged_by") or "zf-builder"
                ),
                now=now,
                repo_path=repo_path,
                board_slug=board_slug,
                fence_result=_fence_result,
                remove_builder_worktree=_remove_builder_worktree,
                setup_builder_worktree=_setup_builder_worktree,
            )

        if (
            meta.get("permanently_blocked")
            or (
                row["status"] in ("running", "todo")
                and not meta.get("awaiting_pr")
                and not reviewer_orphan_recovered
            )
        ):
            _persist_poll_metadata()
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"worker in flight (status={row['status']}, awaiting_pr={bool(meta.get('awaiting_pr'))}, permanently_blocked={bool(meta.get('permanently_blocked'))})",
            )
            return True
        # While an arbitration FIX brief is open, only approval of the
        # packaged head answers it. GitHub may retain a pre-fix approval.
        head = (pr_data.get("headRefOid") or "").strip()
        _approved_park = (
            row["status"] == "blocked" and meta.get("blocked_reason_type") == "approved"
        )
        _pr_approval = decision == "APPROVED" and (
            _cap_arb.fix_round_brief(meta) is None
            or (
                not meta.get("awaiting_pr")
                and _cap_arb.approval_on_head(pr_data.get("reviews"), head)
            )
        )
        if _pr_approval or _approved_park:
            if not voided_request:
                meta = dict(meta)
            fix_round_closed = _cap_arb.close_fix_round(meta, now, by="approval")

        feedback: list[dict] | None = None

        def _unprocessed_feedback() -> list[dict]:
            """PR comments this task has not processed, minus the arbitration
            protocol's own records: requests and verdicts are not feedback."""
            nonlocal feedback
            if feedback is not None:
                return feedback
            processed = set(meta.get("processed_review_comment_ids", []))
            feedback = [
                c
                for c in _disp.fetch_pr_review_comments(
                    repo_path=repo_path,
                    pr_url=current_pr_url,
                    task_id=task_id,
                    pr_data=pr_data,
                    additional_reviewer_usernames=_board_additional_reviewers(
                        cursor, row, board_slug
                    ),
                )
                if c["comment_id"] not in processed
                and not _cap_arb.is_protocol_comment(c)
            ]
            return feedback

        # A park waits on a person, whatever GitHub reports about the PR. On a
        # quiet poll - no unprocessed comment that is feedback - a plain
        # review-cap park (arbitration off, spent or unavailable) and a stuck
        # park hold before any routing: a standing approval would auto-merge
        # them, a conflict would hand them to a builder, a stale
        # CHANGES_REQUESTED would burn a review round on nothing new. New
        # feedback routes exactly as before.
        _park_type = str(meta.get("blocked_reason_type") or "").strip().lower()
        if (
            _cap_arb.is_review_cap_park(meta, status=row["status"], assignee=assignee)
            or _park_type == "stuck"
        ):
            if not _unprocessed_feedback():
                _persist_poll_metadata()
                log_step_state(
                    "pr_poll",
                    task_id,
                    "park_hold",
                    f"{_park_type or 'review-cap'} park; no new comment; holding",
                )
                return True

        # An approval that answered a fix round is not sent back to a builder
        # over a conflict: the routing below keeps it at the human gate.
        _approval_answered = (_pr_approval or _approved_park) and (
            _cap_arb.fix_round_closed_by(meta) == "approval"
        )

        if (
            mergeable == "CONFLICTING"
            and row["status"] in ("blocked", "done")
            and not _approval_answered
        ):
            if cap_checkout and not _checkout_matches_poll():
                return True
            limit = int(os.environ.get("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3"))
            if int(meta.get("conflict_retries", 0)) > limit:
                return True
            try:
                primary, binding = _resolve_conflict_repository(_disp, cursor, row)
                if primary != repo_path.resolve(strict=True):
                    raise ValueError("PR was polled against a different repository than the bound primary")
                if polled_checkout == ():
                    raise ValueError("cannot establish the observed primary checkout")
                if not (polled_checkout and workspace_path and Path(workspace_path).exists()):
                    _require_missing_checkout_pr_repository(cursor, primary, binding, saved_pr_url)
                elif binding[2] is not None:
                    if _git_common_dir(Path(workspace_path)) != _git_common_dir(primary):
                        raise ValueError("task workspace belongs to a different Git repository")
            except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
                log_step_state("pr_conflict", task_id, "deferred", str(exc))
                return True
            if _persist_poll_metadata():
                conflict_task = row
                if voided_request or fix_round_closed:
                    conflict_task = cursor.execute(
                        "SELECT * FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()
                    conn.commit()  # Conflict orchestration owns its transaction.
                if conflict_task is None:
                    return True
                if cap_checkout and not _checkout_matches_poll():
                    return True
                fence.close()  # The conflict provisioner owns its own fence/transaction.
                _disp._handle_pr_conflict_from_github(
                    cursor, task_id, title, workspace_path, primary, tenant, db_path, board_slug, now,
                    expected_task=conflict_task, expected_repository=binding,
                    **(
                        {"expected_checkout": polled_checkout}
                        if cap_checkout or binding[2] is not None else {}
                    ),
                )
            return True

        if assignee not in ("zf-reviewer", "human") and (
            row["status"] in ("done", "blocked") or meta.get("awaiting_pr")
        ):
            if not _persist_poll_metadata():
                return True
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"assignee={assignee} owns task (status={row['status']}, awaiting_pr={bool(meta.get('awaiting_pr'))}); verdict routing deferred",
            )
            return False

        _check_package_snapshot(cursor, row)
        new_pr_comments = _unprocessed_feedback()
        # Recheck after comments, before any verdict can trigger external work.
        _fence_result()
        task_meta = dict(meta)
        processed_cmt_ids = set(task_meta.get("processed_review_comment_ids", []))

        # PR author lives in metadata (set at
        # packaging); titles carry no state.
        builder_author = normalize_assignee(
            task_meta.get("packaged_by") or "zf-builder"
        )

        actionable_comments = [
            c
            for c in new_pr_comments
            if _disp.is_actionable_review_comment(c, builder_assignee=builder_author)
        ]

        # Verdict routing is deterministic: GitHub
        # reviewDecision (human reviewers) or the
        # reviewer's canonical blocked_reason_type
        # code (`block --reason <code>`). Comments
        # are forwarded as content only; a reviewer
        # that crashes before signaling self-heals
        # via the worker retry budget.
        blocked_type = str(task_meta.get("blocked_reason_type") or "human-gate")
        # An approval park carries the dispatcher's own latest verdict: the
        # reviewer answered the fix commit. GitHub's aggregate reviewDecision
        # keeps reporting CHANGES_REQUESTED until that review is dismissed, so
        # on such a park it is stale state, not fresh feedback. Fresh feedback
        # still arrives as a new review or comment (an unprocessed id).
        approval_parked = blocked_type == "approved"
        has_actionable_feedback = (
            (decision == "CHANGES_REQUESTED" and not approval_parked)
            or blocked_type == "changes-requested"
            or bool(actionable_comments)
        )
        is_approved = (_pr_approval or approval_parked) and not has_actionable_feedback

        def _record_comments(*, record_activity: bool = True) -> None:
            for c in new_pr_comments:
                cursor.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, c["author"], _disp.format_task_comment_body(c), now),
                )
                if not record_activity:
                    continue
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, ?, 'review_comment', ?, ?)",
                    (
                        task_id,
                        c["author"],
                        f"PR review comment on {c.get('path') or 'PR'}: {c['body'][:80]}",
                        now,
                    ),
                )

        if has_actionable_feedback and (
            row["status"] in ("blocked", "todo")
            or (
                row["status"] == "running"
                and assignee == "zf-reviewer"
                and reviewer_orphan_recovered
            )
        ):
            def _record_feedback_memory() -> None:
                for c in new_pr_comments:
                    if not c.get("body"):
                        continue
                    try:
                        try:
                            from ..dashboard.plugin_api import (
                                extract_and_record_memory,
                                record_rejection_memory,
                            )
                        except (ImportError, ValueError):
                            from dashboard.plugin_api import (
                                extract_and_record_memory,
                                record_rejection_memory,
                            )
                        body = str(c["body"]).strip()
                        human_rejection = (
                            str(c.get("state") or "").upper() == "CHANGES_REQUESTED"
                            and not body.startswith("[AI:")
                        )
                        if human_rejection:
                            record_rejection_memory(
                                conn, board_slug=board_slug, feedback=body,
                                task_id=task_id, task_title=title,
                                author=c.get("author") or "human",
                            )
                        else:
                            extract_and_record_memory(
                                conn, board_slug=board_slug, text=body,
                                task_id=task_id, author=c.get("author") or "zf-reviewer",
                            )
                    except Exception as exc:
                        _log.debug("Auto-record memory from review comment failed: %s", exc)

            processed_cmt_ids.update(c["comment_id"] for c in new_pr_comments)

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)

            head_commit_sha = head
            if not head_commit_sha and repo_path:
                try:
                    rev_res = subprocess.run(
                        [
                            "git",
                            "rev-parse",
                            f"origin/task/{task_id}",
                        ],
                        cwd=str(repo_path),
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if rev_res.returncode == 0:
                        head_commit_sha = rev_res.stdout.strip()
                except Exception:
                    pass

            review_round = int(
                task_meta.get("review_round", task_meta.get("commit_review_count", 0))
            ) + 1
            task_meta.pop("reviewer_orphan_recovered", None)
            if head_commit_sha:
                task_meta["last_reviewed_commit"] = head_commit_sha
            task_meta["review_round"] = task_meta["commit_review_count"] = review_round
            _cap_arb.close_fix_round(task_meta, now)
            max_review_rounds = int(
                os.environ.get("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2")
            )
            if review_round >= max_review_rounds:
                # Teardown and publication run without a writer lock. The
                # park write rechecks this snapshot before applying the result.
                if not _checkout_matches_poll() or not _stop_owned_review_worker():
                    return True

                request = _request_review_cap_arbitration(
                    row=row,
                    task_meta=task_meta,
                    head_sha=head_commit_sha,
                    rounds=max_review_rounds,
                    now=now,
                    pr_url=current_pr_url,
                    repo_path=repo_path,
                )
                commit_tag = (
                    f" on commit {head_commit_sha[:7]}" if head_commit_sha else ""
                )
                cap_reason = (
                    f"Review cap reached ({max_review_rounds} rounds{commit_tag})"
                )
                cap_detail = (
                    f"Review cap reached ({max_review_rounds} review rounds on PR)"
                )
                task_meta["blocked_reason_type"] = "human-gate"
                task_meta["review_cap_reached"] = True
                if request is None:
                    task_meta["blocked_reason"] = (
                        f"{cap_reason}; escalating to human review."
                    )
                    cap_detail += "; escalating to human review and merge decision"
                else:
                    state, body = request
                    task_meta[_cap_arb.STATE_KEY] = state
                    delegation = (
                        f"merge decision delegated to {state['arbiter']} "
                        f"(arbitration attempt {state['attempts']}/{state['max_arbitrations']})"
                    )
                    task_meta["blocked_reason"] = f"{cap_reason}; {delegation}."
                    cap_detail += f"; {delegation}"

                def _record_cap_followup(_history_changed: bool) -> None:
                    _record_voided_request()
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_reached', ?, ?)",
                        (task_id, cap_detail, now),
                    )
                    _record_comments()
                    if request is not None:
                        cursor.execute(
                            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'zf-dispatcher', ?, ?)",
                            (task_id, body, now),
                        )
                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_requested', ?, ?)",
                            (
                                task_id,
                                f"Arbitration requested from {state['arbiter']} on PR {current_pr_url} "
                                f"(request {state['request_key']}, comment {state['comment_id']}"
                                f"{', adopted existing comment' if state.get('adopted') else ''})",
                                now,
                            ),
                        )

                if not _owns_polled_task() or not _checkout_matches_poll():
                    return True
                # Publish the park and audit atomically, keeping the checkout
                # pointer until cleanup succeeds. Terminal PR polls can still
                # handle that recorded checkout after a crash or an error.
                if row["workspace_path"]:
                    task_meta[_REVIEW_CAP_CHECKOUT] = _cap_checkout_fact(polled_checkout)
                with conn:
                    if _persist_review_park(
                        cursor, row, task_meta, now,
                        record_followup=_record_cap_followup,
                    ) is None:
                        return True
                    parked = (
                        cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                        if row["workspace_path"] else None
                    )
                if parked is not None and parked["workspace_path"] == row["workspace_path"]:
                    parked_where, parked_expected = _review_poll_snapshot(parked)
                    if (
                        _owns_committed_snapshot(conn, parked_where, parked_expected)
                        and not _has_registered_worker_for_db(task_id, owner_db)
                    ):
                        _check_package_snapshot(cursor, parked)
                        removed, remaining = _remove_polled_checkout()
                        replaced = (
                            removed is False and remaining is not None
                            and polled_checkout and remaining[:2] != polled_checkout[:2]
                        )
                        if (removed or replaced or remaining is not None) and (
                            _owns_committed_snapshot(conn, parked_where, parked_expected)
                            and not _has_registered_worker_for_db(task_id, owner_db)
                        ):
                            if removed or replaced:
                                task_meta.pop(_REVIEW_CAP_CHECKOUT, None)
                            else:
                                task_meta[_REVIEW_CAP_CHECKOUT] = _cap_checkout_fact(remaining)
                            with conn:
                                conn.execute("BEGIN IMMEDIATE")
                                _check_package_snapshot(cursor, parked)
                                cursor.execute(
                                    "UPDATE tasks SET metadata = ?, "
                                    "workspace_path = CASE WHEN ? THEN NULL ELSE workspace_path END "
                                    f"WHERE {parked_where}",
                                    (json.dumps(task_meta), bool(removed or replaced), *parked_expected),
                                )
                if new_pr_comments and board_slug:
                    _record_poll_memory(_record_feedback_memory)
                return True

            builder_author = (
                builder_author if builder_author in _disp.VALID_PROFILES else "zf-builder"
            )
            detail = (
                f"Review feedback received (Round {review_round}/{max_review_rounds}, {len(actionable_comments)} actionable comment(s)), routed back to {builder_author}"
                if actionable_comments
                else f"Changes requested by reviewer (Round {review_round}/{max_review_rounds}), routed back to {builder_author}"
            )
            task_meta.pop("blocked_reason", None)
            task_meta.pop("blocked_reason_type", None)

            def _record_builder_route(_history_changed: bool) -> None:
                _record_voided_request()
                _record_comments()
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'changes_requested', ?, ?)",
                    (task_id, detail, now),
                )

            if not _checkout_matches_poll() or not _stop_owned_review_worker():
                return True
            task_meta.pop(_REVIEW_CAP_CHECKOUT, None)
            with conn:
                # The baseline only has a write transaction during removal
                # when accepting comments. Preserve that distinction, and
                # validate all feedback audit writes before touching Git.
                if not new_pr_comments:
                    _disp._remove_worktree(workspace_path, repo_path)
                changed = _persist_review_park(
                    cursor,
                    row,
                    task_meta,
                    now,
                    status="todo",
                    assignee=builder_author,
                    record_followup=_record_builder_route,
                )
                if changed is None:
                    return True
                if new_pr_comments:
                    _disp._remove_worktree(workspace_path, repo_path)
                routed = cursor.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            if routed is not None:
                _setup_builder_worktree(builder_author, routed)
            if new_pr_comments and board_slug:
                _record_poll_memory(_record_feedback_memory)
            return True
        elif not is_approved and new_pr_comments:
            processed_cmt_ids.update(c["comment_id"] for c in new_pr_comments)
            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)

            def _record_late_comments(_history_changed: bool) -> None:
                _record_voided_request()
                _record_comments(record_activity=False)

            _persist_review_park(
                cursor, row, task_meta, now,
                metadata_only=True, record_followup=_record_late_comments,
            )
        elif is_approved and row["status"] in (
            "blocked",
            "todo",
            "running",
        ):
            processed_cmt_ids.update(c["comment_id"] for c in new_pr_comments)

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            task_meta.pop("reviewer_orphan_recovered", None)

            def _park_approval(
                reason: str, detail: str, *, changed_only: bool = False
            ) -> bool:
                task_meta["blocked_reason"] = reason
                task_meta["blocked_reason_type"] = "approved"

                def _record_approval(history_changed: bool) -> None:
                    _record_voided_request()
                    _record_comments()
                    if history_changed or not changed_only:
                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'approved', ?, ?)",
                            (task_id, detail, now),
                        )

                if not _stop_owned_review_worker():
                    return False
                retire_checkout = not approval_park and not cap_checkout
                if retire_checkout:
                    removed, _ = _remove_polled_checkout()
                    if removed is None:
                        return False
                if not _owns_polled_task():
                    return False
                with conn:
                    return _persist_review_park(
                        cursor, row, task_meta, now, replace_workspace=retire_checkout,
                        record_followup=_record_approval,
                    ) is not None

            # Check if Auto-Merge is enabled for this task
            board_dict = {}
            if board_slug:
                try:
                    cursor.execute(
                        "SELECT automerge FROM boards WHERE slug = ?",
                        (board_slug,),
                    )
                    board_row = cursor.fetchone()
                    if board_row:
                        try:
                            board_dict = {"automerge": board_row["automerge"]}
                        except (IndexError, KeyError):
                            board_dict = {"automerge": board_row[0]}
                except Exception:
                    board_dict = {}

            tags_val = []
            try:
                if "tags" in row.keys() and row["tags"]:
                    tags_val = row["tags"]
                elif "id" in row.keys() and row["id"]:
                    cursor.execute("SELECT tags FROM tasks WHERE id = ?", (row["id"],))
                    _tr = cursor.fetchone()
                    if _tr and _tr[0]:
                        tags_val = _tr[0]
            except Exception:
                tags_val = []

            task_dict = {"tags": tags_val, "metadata": task_meta}
            automerge_active = _disp.is_task_automerge_enabled(task_dict, board_dict)

            # GitHub's merge rules are never bypassed: while a review still
            # requests changes, an approval park does not auto-merge, and a
            # conflicting PR is not merged by a poll. The human merge clears both.
            should_automerge = (
                automerge_active
                and decision != "CHANGES_REQUESTED"
                and mergeable != "CONFLICTING"
            )
            if should_automerge:
                if current_pr_url != saved_pr_url or not _owns_polled_task():
                    return True
                # A confirmed approval on the saved PR can merge an existing
                # park without adopting its checkout. Teardown is fenced separately.
                if not (approval_park and _pr_approval) and not _checkout_matches_poll():
                    return True
                # PR replacement writes do not take the checkout fence.
                # Keep the writer from the exact recheck through the merge.
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    _check_package_snapshot(cursor, row)
                    if _has_registered_worker_for_db(task_id, owner_db):
                        return True
                    merged, merge_msg = _disp.attempt_pr_automerge(current_pr_url, repo_path)
                if merged:
                    # Even if the local audit fails, do not package a merged PR.
                    pr_state = "MERGED"
                    log_step_state(
                        "pr_poll",
                        task_id,
                        "automerged",
                        f"{current_pr_url} auto-merged ({merge_msg})",
                    )
                    task_meta.pop("blocked_reason", None)
                    task_meta.pop("blocked_reason_type", None)
                    task_meta.pop("close_pr", None)

                    def _record_automerge(_history_changed: bool) -> None:
                        _record_voided_request()
                        _record_comments()
                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'automerged', ?, ?)",
                            (
                                task_id,
                                f"PR automatically merged via Auto-Merge mode ({merge_msg})",
                                now,
                            ),
                        )

                    _complete_polled_pr(task_meta, _record_automerge)
                    return True
                else:
                    log_step_state(
                        "pr_poll",
                        task_id,
                        "automerge_failed",
                        f"Auto-merge failed: {merge_msg}; parking for human",
                    )
                    _park_approval(
                        f"Reviewer approved; auto-merge failed ({merge_msg[:80]}); awaiting human merge",
                        f"Reviewer approved PR; auto-merge failed ({merge_msg[:100]}); task assigned to human awaiting merge",
                        changed_only=True,
                    )
                    return True

            if approval_park:
                # Late feedback is bookkeeping, not a new park or reason change.
                if new_pr_comments or voided_request or fix_round_closed:

                    def _record_approved_poll(_history_changed: bool) -> None:
                        _record_voided_request()
                        _record_comments()

                    with conn:
                        _persist_review_park(
                            cursor,
                            row,
                            task_meta,
                            now,
                            metadata_only=True,
                            record_followup=_record_approved_poll,
                        )
                log_step_state(
                    "pr_poll",
                    task_id,
                    "already_parked",
                    f"approved awaiting human merge; new_comments={len(new_pr_comments)}",
                )
                return True

            if not _park_approval(
                "Reviewer approved; awaiting human merge",
                "Reviewer approved PR; task assigned to human awaiting merge",
            ):
                return True
            log_step_state(
                "pr_poll",
                task_id,
                "approved",
                f"verdict=APPROVED blocked_type={blocked_type}; parked for human merge",
            )
            return True
        elif not _persist_poll_metadata():
            return True
        log_step_state(
            "pr_poll",
            task_id,
            "no_verdict",
            f"state={pr_state} decision={decision or '-'} blocked_type={blocked_type} new_comments={len(new_pr_comments)}; no routing action",
        )
        return False
    except _PackageCheckoutChanged as exc:
        conn.rollback()
        log_step_state("pr_poll", task_id, "skip", str(exc))
        return True
    except Exception as exc:
        conn.rollback()
        log_step_state("pr_poll", task_id, "error", str(exc))
        _log.info("Reviewer PR check skipped for task %s: %s", task_id, exc)
        if fenced and not (pr_state == "OPEN" and assignee in ("zf-reviewer", "human")):
            return True
        try:
            _fence_result()
        except _PackageCheckoutChanged:
            return True
        return branch_conflict or pr_state in ("MERGED", "CLOSED")
    finally:
        fence.close()


def _lock_packaging_snapshot(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any]
) -> sqlite3.Row | tuple | None:
    """Read the original packaging snapshot under the caller's write lock."""
    started_transaction = not cursor.connection.in_transaction
    if started_transaction:
        cursor.execute("BEGIN IMMEDIATE")
    where, expected = _review_poll_snapshot(row)
    previous = cursor.execute(
        f"SELECT status, blocked_reason FROM tasks WHERE {where}", expected
    ).fetchone()
    if previous is None and started_transaction:
        cursor.connection.rollback()
    return previous


def _park_packaging_task(
    cursor: sqlite3.Cursor,
    task_id: str,
    now: int,
    meta: dict[str, Any],
    previous: sqlite3.Row | tuple,
) -> bool:
    return park_task_with_reason(
        cursor,
        task_id,
        actor="dispatcher",
        now=now,
        previous_status=previous[0],
        previous_reason=previous[1],
        reason=meta["blocked_reason"],
        metadata_json=json.dumps(meta),
    )


def _handle_packaging_failure(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    err_msg: str,
    now: int,
    meta: dict[str, Any],
) -> None:
    previous = _lock_packaging_snapshot(cursor, row)
    if previous is None:
        return
    task_id = str(row["id"])
    next_meta = dict(meta)
    max_retries = 3
    retries = int(next_meta.get("packaging_retries", 0)) + 1
    next_meta["packaging_retries"] = retries
    next_meta["last_packaging_error"] = err_msg[:2500]

    if retries >= max_retries:
        next_meta["blocked_reason"] = (
            f"PR packaging failed after {retries} attempts: {err_msg[:300]}"
        )
        next_meta["blocked_reason_type"] = "stuck"
        next_meta["permanently_blocked"] = True
        next_meta.pop("awaiting_pr", None)
        if not _park_packaging_task(cursor, task_id, now, next_meta, previous):
            return
        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'dispatcher', ?, ?)",
            (
                task_id,
                f"🚨 **PR Packaging Failed**: git/gh command failed after {retries} attempts:\n\n```\n{err_msg[:1000]}\n```\nMoved task to **blocked** for operator intervention.",
                now,
            ),
        )
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'packaging_failed', ?, ?)",
            (
                task_id,
                f"PR packaging failed after {retries} attempts: {err_msg[:200]}",
                now,
            ),
        )
    else:
        cursor.execute(
            "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(next_meta), now, task_id),
        )
    meta.clear()
    meta.update(next_meta)


_REVIEWER_HANDOFF_SNAPSHOT_COLUMNS = (
    "status, assignee, metadata, worker_pid, started_at, pr_url"
)


def _reviewer_handoff_metadata(
    expected: sqlite3.Row, current: sqlite3.Row | None, pr_url: str
) -> dict[str, Any] | None:
    """Allow metadata merges only while this builder's packaging still owns the row."""
    if (
        current is None
        or any(
            current[key] != expected[key]
            for key in ("status", "assignee", "worker_pid", "started_at")
        )
        or current["pr_url"] not in (expected["pr_url"], pr_url)
    ):
        return None
    try:
        previous = json.loads(expected["metadata"] or "{}")
        meta = json.loads(current["metadata"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(previous, dict) or not isinstance(meta, dict):
        return None
    if any(
        previous.get(key) != meta.get(key)
        for key in ("worker_execution_id", "worker_process_identity", "worker_pid")
    ):
        return None
    if current["status"] == "blocked" and previous.get("sessions") != meta.get("sessions"):
        return None
    if any(
        previous.get(key) and not meta.get(key)
        for key in ("awaiting_pr", "reviewer_handoff_pending")
    ) or (_has_pending_worker_outcome(previous) and not _has_pending_worker_outcome(meta)):
        return None
    return meta


def _defer_reviewer_handoff(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    task_id: str,
    pr_url: str,
    now: int,
    error: str,
    expected: sqlite3.Row,
    *,
    worker_stop_unconfirmed: bool | None = None,
) -> None:
    """Persist an accepted PR without overwriting a new verdict or task owner."""
    for _ in range(3):
        current = cursor.execute(
            f"SELECT {_REVIEWER_HANDOFF_SNAPSHOT_COLUMNS} FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        meta = _reviewer_handoff_metadata(expected, current, pr_url)
        if meta is None:
            break
        meta["awaiting_pr"] = True
        meta["reviewer_handoff_pending"] = True
        meta["last_reviewer_handoff_error"] = error[:2500]
        if not _has_pending_worker_outcome(meta):
            if worker_stop_unconfirmed is True:
                meta["reviewer_handoff_worker_stop_unconfirmed"] = True
            elif worker_stop_unconfirmed is False:
                meta.pop("reviewer_handoff_worker_stop_unconfirmed", None)
        cursor.execute(
            "UPDATE tasks SET pr_url = ?, metadata = ?, updated_at = ? "
            "WHERE id = ? AND status IS ? AND assignee IS ? AND metadata IS ? "
            "AND worker_pid IS ? AND started_at IS ? AND pr_url IS ?",
            (pr_url, json.dumps(meta), now, task_id, *tuple(current)),
        )
        if cursor.rowcount == 1:
            conn.commit()
            return
    log_step_state(
        "package.route_reviewer", task_id, "skip",
        "task changed before the accepted PR handoff could be recorded",
    )


def _stop_worker_for_cleanup(
    task_id: str,
    cursor: sqlite3.Cursor | None,
    phase: str,
    *,
    pid: int | None = None,
    identity: dict[str, Any] | None = None,
    db_path: Path | None = None,
    execution_id: str | None = None,
    require_target: bool = False,
    worker_teardown_snapshot: dict[str, Any] | None = None,
) -> bool:
    """Only let cleanup proceed after worker termination is confirmed."""
    import dispatcher as _disp

    stop_kwargs: dict[str, Any] = {}
    if pid is not None:
        stop_kwargs["pid"] = pid
    if identity is not None:
        stop_kwargs["identity"] = identity
    if db_path is not None:
        stop_kwargs["db_path"] = db_path
    if execution_id is not None:
        stop_kwargs["execution_id"] = execution_id
    if require_target:
        stop_kwargs["require_target"] = True
    if worker_teardown_snapshot is not None:
        stop_kwargs["worker_teardown_snapshot"] = worker_teardown_snapshot
    try:
        stopped = _disp.stop_task_worker(task_id, cursor, **stop_kwargs)
    except Exception as exc:
        if _is_stop_marker_error(exc):
            log_step_state(
                phase,
                task_id,
                "deferred",
                f"worker stop marker could not be written; preserving task/worktree: {exc}",
            )
            return False
        if _is_worker_teardown_unconfirmed(exc):
            log_step_state(
                phase,
                task_id,
                "deferred",
                f"worker teardown is unconfirmed; preserving task/worktree: {exc}",
            )
            return False
        raise
    if not stopped:
        log_step_state(
            phase,
            task_id,
            "deferred",
            "worker termination unconfirmed; preserving task/worktree",
        )
        return False
    return True


def _worker_stop_evidence(
    row: sqlite3.Row, meta: dict[str, Any]
) -> tuple[int | None, dict[str, Any] | None]:
    """Extract persisted stop evidence without consulting process liveness."""
    identity = meta.get("worker_process_identity")
    if not isinstance(identity, dict):
        identity = None
    pid = row["worker_pid"]
    if type(pid) is not int or pid <= 1:
        pid = meta.get("worker_pid")
    if type(pid) is not int or pid <= 1:
        pid = identity.get("pid") if identity is not None else None
    if type(pid) is not int or pid <= 1:
        sessions = meta.get("sessions")
        if isinstance(sessions, list):
            pid = next(
                (
                    session.get("pid")
                    for session in reversed(sessions)
                    if isinstance(session, dict)
                    and session.get("status") == "ongoing"
                    and type(session.get("pid")) is int
                    and session["pid"] > 1
                ),
                None,
            )
    return (pid if type(pid) is int and pid > 1 else None), identity


def _has_detached_worker_fields(row: sqlite3.Row, meta: dict[str, Any]) -> bool:
    return (
        row["worker_pid"] is None
        and meta.get("worker_pid") is None
        and meta.get("worker_process_identity") is None
        and meta.get("worker_execution_id") is None
        and meta.get("session_id") is None
        and meta.get("started_at") is None
        and meta.get("spawning_at") is None
        and meta.get("worker_teardown_unconfirmed") is not True
        and not meta.get("superseded_worker_stop_pending")
        and not _has_pending_worker_outcome(meta)
    )


def _has_finished_builder_session(
    row: sqlite3.Row, meta: dict[str, Any], *, allow_timed_out: bool = False
) -> bool:
    """Require reaper session history and no evidence of a current worker."""
    if not _has_detached_worker_fields(row, meta):
        return False

    sessions = meta.get("sessions")
    if not isinstance(sessions, list) or not sessions:
        return False
    session = sessions[-1]
    return (
        isinstance(session, dict)
        and (
            session.get("session_id") is None
            or (isinstance(session["session_id"], str) and bool(session["session_id"]))
        )
        and type(session.get("pid")) is int
        and session["pid"] > 1
        and (
            session.get("status") == "finished"
            or (allow_timed_out and session.get("status") == "timed_out")
        )
        and session.get("ended_at") is not None
        and not any(
            isinstance(previous, dict) and previous.get("status") == "ongoing"
            for previous in sessions
        )
    )


def _has_confirmed_reaped_builder(row: sqlite3.Row, meta: dict[str, Any]) -> bool:
    """Recognize a packaging worker whose teardown the reaper confirmed."""
    if meta.get("reviewer_handoff_worker_stop_unconfirmed") is True:
        return False
    if row["status"] == "blocked":
        return (
            row["assignee"] == "zf-builder"
            and row["started_at"] is None
            and meta.get("blocked_reason_type") == "changes-requested"
            and _has_finished_builder_session(row, meta)
            and meta["sessions"][-1].get("agent") == row["assignee"]
        )
    if row["status"] != "running" or meta.get("awaiting_pr") is not True:
        return False
    if meta.get("legacy_packaging_worker_detached") is not True:
        return _has_finished_builder_session(row, meta)
    if str(row["assignee"] or "").strip().lower() in {
        "human", "zf-reviewer", "zf-orchestrator"
    }:
        return False
    # Legacy workers can have no session history. Only their reaper's exact
    # detachment can substitute for a finalized session.
    sessions = meta.get("sessions")
    return (
        row["started_at"] is None
        and _has_detached_worker_fields(row, meta)
        and (
            sessions is None
            or (
                isinstance(sessions, list)
                and all(
                    isinstance(session, dict) and session.get("status") != "ongoing"
                    for session in sessions
                )
            )
        )
    )


def _clear_confirmed_worker_evidence(
    cursor: sqlite3.Cursor,
    task_id: str,
    *,
    expected_status: str,
    expected_assignee: str | None,
    expected_metadata: str | None,
    expected_worker_pid: int | None,
    now: int,
) -> dict[str, Any] | None:
    """Clear persisted worker evidence only for the exact row whose stop succeeded."""
    cursor.execute(
        "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
        (task_id,),
    )
    row = cursor.fetchone()
    if (
        row is None
        or row["status"] != expected_status
        or row["assignee"] != expected_assignee
        or row["metadata"] != expected_metadata
        or row["worker_pid"] != expected_worker_pid
    ):
        return None
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None

    pid, identity = _worker_stop_evidence(row, meta)
    new_worker_pid = (
        None
        if row["worker_pid"] is None or row["worker_pid"] == pid
        else expected_worker_pid
    )
    if pid is None or meta.get("worker_pid") == pid:
        meta.pop("worker_pid", None)
    if identity is None or identity.get("pid") == pid:
        meta.pop("worker_process_identity", None)
        meta.pop("worker_teardown_unconfirmed", None)
    meta.pop("reviewer_handoff_worker_stop_unconfirmed", None)
    sessions = meta.get("sessions")
    if isinstance(sessions, list):
        for session in sessions:
            if (
                isinstance(session, dict)
                and session.get("status") == "ongoing"
                and (
                    pid is None
                    or session.get("pid") is None
                    or session.get("pid") == pid
                )
            ):
                session["status"] = "finished"
                if not session.get("ended_at"):
                    session["ended_at"] = now
        if any(
            isinstance(session, dict) and session.get("status") == "ongoing"
            for session in sessions
        ):
            return None
    if (
        new_worker_pid is not None
        or "worker_pid" in meta
        or "worker_process_identity" in meta
        or "worker_teardown_unconfirmed" in meta
    ):
        return None
    cursor.execute(
        "UPDATE tasks SET metadata = ?, worker_pid = ?, "
        "started_at = CASE WHEN ? IS NULL THEN NULL ELSE started_at END "
        "WHERE id = ? AND status = ? AND assignee IS ? "
        "AND worker_pid IS ? AND metadata IS ?",
        (
            json.dumps(meta),
            new_worker_pid,
            new_worker_pid,
            task_id,
            expected_status,
            expected_assignee,
            expected_worker_pid,
            expected_metadata,
        ),
    )
    if cursor.rowcount != 1:
        return None
    return meta


def _stop_task_worker_and_clear_evidence(
    cursor: sqlite3.Cursor,
    task_id: str,
    phase: str,
    db_path: Path,
    now: int,
    *,
    expected_status: str,
    expected_assignee: str | None,
    expected_metadata: str | None,
    expected_worker_pid: int | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Stop using the row's persisted identity, then CAS-clear its evidence."""
    cursor.execute(
        "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
        (task_id,),
    )
    row = cursor.fetchone()
    if (
        row is None
        or row["status"] != expected_status
        or row["assignee"] != expected_assignee
        or row["metadata"] != expected_metadata
        or row["worker_pid"] != expected_worker_pid
    ):
        return False, None
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    if _has_pending_worker_outcome(meta):
        log_step_state(
            phase,
            task_id,
            "deferred",
            "waiting for the reaper to process the worker outcome",
        )
        return False, None
    pid, identity = _worker_stop_evidence(row, meta)
    if not _stop_worker_for_cleanup(
        task_id,
        cursor,
        phase,
        pid=pid,
        identity=identity,
        db_path=db_path,
        require_target=True,
    ):
        return False, None
    cleared = _clear_confirmed_worker_evidence(
        cursor,
        task_id,
        expected_status=expected_status,
        expected_assignee=expected_assignee,
        expected_metadata=expected_metadata,
        expected_worker_pid=expected_worker_pid,
        now=now,
    )
    return (cleared is not None), cleared




def _route_pr_to_reviewer(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    tenant: str | None,
    db_path: Path,
    now: int,
    pr_url: str,
    had_conflict: bool,
    steps: StepTracker,
) -> bool:
    """Stop the builder and complete the accepted-PR reviewer handoff."""
    import dispatcher as _disp

    task_id = str(row["id"])
    steps.start("package.route_reviewer")
    cursor.execute(
        f"SELECT {_REVIEWER_HANDOFF_SNAPSHOT_COLUMNS} FROM tasks WHERE id = ?",
        (task_id,),
    )
    current = cursor.fetchone()
    if (
        current
        and current["status"] == "blocked"
        and str(current["assignee"] or "").strip().lower() == "human"
    ):
        steps.end("skip", "manual hold blocks reviewer handoff")
        return False
    current_meta = _reviewer_handoff_metadata(row, current, pr_url)
    eligible_statuses = {"running", "blocked", "todo"}
    if (
        current_meta is None
        or current["status"] not in eligible_statuses
        or current["assignee"] != row["assignee"]
        or str(current["assignee"] or "").strip().lower()
        in {"human", "zf-reviewer", "zf-orchestrator"}
    ):
        steps.end("skip", "task state is no longer eligible for reviewer handoff")
        return False
    expected_status = str(current["status"])
    expected_assignee = current["assignee"]
    observed_pr_url = current["pr_url"]
    if _has_pending_worker_outcome(current_meta):
        reason = "waiting for the reaper to process the worker outcome"
        _defer_reviewer_handoff(conn, cursor, task_id, pr_url, now, reason, current)
        steps.end("skip", reason)
        return False
    confirmed_reaped = _has_confirmed_reaped_builder(current, current_meta)
    meta: dict[str, Any] | None = current_meta
    if confirmed_reaped:
        # The reaper already confirmed this exact builder session's exit. Keep
        # its row snapshot for the handoff CAS; do not treat missing identity
        # as proof or overwrite a concurrent worker/stop marker.
        stopped = True
    else:
        stopped, meta = _stop_task_worker_and_clear_evidence(
            cursor,
            task_id,
            "package.route_reviewer",
            db_path,
            now,
            expected_status=expected_status,
            expected_assignee=expected_assignee,
            expected_metadata=current["metadata"],
            expected_worker_pid=current["worker_pid"],
        )
    if not stopped or meta is None:
        _defer_reviewer_handoff(
            conn,
            cursor,
            task_id,
            pr_url,
            now,
            "builder termination was not confirmed",
            current,
            worker_stop_unconfirmed=True,
        )
        steps.end("skip", "builder termination unconfirmed; reviewer handoff deferred")
        return False
    if not confirmed_reaped:
        cursor.execute(
            f"SELECT {_REVIEWER_HANDOFF_SNAPSHOT_COLUMNS} FROM tasks WHERE id = ?",
            (task_id,),
        )
        current = cursor.fetchone()
        if (
            current is None
            or current["status"] != expected_status
            or current["assignee"] != expected_assignee
            or current["pr_url"] != observed_pr_url
            or current["metadata"] != json.dumps(meta)
            or current["worker_pid"] is not None
            or current["started_at"] is not None
        ):
            steps.end("skip", "task state changed while stopping builder")
            return False
    expected_metadata = current["metadata"]
    expected_worker_pid = current["worker_pid"]
    cursor.execute(
        "UPDATE tasks SET updated_at = ? "
        "WHERE id = ? AND status = ? AND assignee = ? "
        "AND metadata IS ? AND worker_pid IS ? AND started_at IS ? AND pr_url IS ?",
        (
            now,
            task_id,
            expected_status,
            expected_assignee,
            expected_metadata,
            expected_worker_pid,
            current["started_at"],
            current["pr_url"],
        ),
    )
    if cursor.rowcount != 1:
        _defer_reviewer_handoff(
            conn,
            cursor,
            task_id,
            pr_url,
            now,
            "task state changed while stopping builder; reviewer handoff deferred",
            current,
            worker_stop_unconfirmed=None if confirmed_reaped else False,
        )
        steps.end("skip", "task state changed while stopping builder")
        return False

    for key in (
        "conflict_retries",
        "worker_pid",
        "worker_process_identity",
        "worker_execution_id",
        "worker_teardown_unconfirmed",
        "session_id",
        "started_at",
        "last_worker_failure",
        "worker_failure_retries",
        "blocked_reason",
        "blocked_reason_type",
        "permanently_blocked",
        "awaiting_pr",
        "legacy_packaging_worker_detached",
        "packaging_retries",
        "last_packaging_error",
        "reviewer_handoff_pending",
        "reviewer_handoff_worker_stop_unconfirmed",
        "last_reviewer_handoff_error",
    ):
        meta.pop(key, None)

    meta["packaged_by"] = row["assignee"]

    ext_issue = meta.get("external_issue") or {}
    if ext_issue.get("source") == "github" and pr_url:
        try:
            if post_issue_pr_comment(
                task_id,
                ext_issue,
                pr_url,
                cursor=cursor,
                board_slug=board_slug,
            ):
                meta["issue_pr_comment_posted"] = True
        except Exception as cmt_err:
            _log.warning(
                "Issue PR reply failed for task %s (non-fatal): %s",
                task_id,
                cmt_err,
            )

    cursor.execute(
        "UPDATE tasks SET assignee = 'zf-reviewer', pr_url = ?, metadata = ?, "
        "worker_pid = NULL, started_at = NULL, status = 'todo', blocked_reason = NULL, updated_at = ? "
        "WHERE id = ? AND status = ? AND assignee = ? "
        "AND metadata IS ? AND worker_pid IS ? AND started_at IS ? AND pr_url IS ?",
        (
            pr_url,
            json.dumps(meta),
            now,
            task_id,
            expected_status,
            expected_assignee,
            expected_metadata,
            expected_worker_pid,
            current["started_at"],
            current["pr_url"],
        ),
    )
    if cursor.rowcount != 1:
        _defer_reviewer_handoff(
            conn,
            cursor,
            task_id,
            pr_url,
            now,
            "task state changed while stopping builder; reviewer handoff deferred",
            current,
            worker_stop_unconfirmed=None if confirmed_reaped else False,
        )
        steps.end("skip", "task state changed while stopping builder")
        return False
    _disp._remove_worktree(workspace_path, repo_path)
    repo_alias = (
        str(row["repo_alias"]).strip()
        if ("repo_alias" in row.keys() and row["repo_alias"])
        else None
    )
    if had_conflict:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_resolved', ?, ?)",
            (
                task_id,
                f"Merge conflicts resolved and verified cleanly with main branch. PR updated: {pr_url}",
                now,
            ),
        )
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'pr_opened', ?, ?)",
        (
            task_id,
            f"PR synced with main, routed to reviewer: {pr_url}",
            now,
        ),
    )
    routed = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.commit()
    if routed is not None:
        _disp.setup_worktree(
            cursor,
            task_id,
            row["title"],
            "zf-reviewer",
            tenant,
            db_path,
            board_slug=board_slug,
            repo_alias=repo_alias,
            expected_task=routed,
        )
    steps.end("ok", f"routed to reviewer: {pr_url}")
    return True


def _package_and_open_pr(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    tenant: str | None,
    db_path: Path,
    now: int,
) -> bool:
    """Deterministic packaging: precommit -> commit -> merge -> push -> PR.

    Returns True when a PR was opened/synced and the task was routed to the
    reviewer. On failure the task is left in place and the next cycle retries
    idempotently. "No commits between" completes the task as done.
    """
    import dispatcher as _disp

    task_id = str(row["id"])
    title = row["title"]
    assignee = row["assignee"]
    had_conflict = False
    steps = StepTracker(task_id)
    pr_url = str(row["pr_url"] or "")
    if "pending_checkout_add" in meta:
        steps.end("skip", "checkout provisioning is still pending")
        return False
    if _REVIEW_CAP_CHECKOUT in meta:
        steps.end("skip", "retained review-cap checkout cannot be packaged")
        return False
    if _has_pending_worker_outcome(meta):
        steps.end("skip", "waiting for the reaper to process the worker outcome")
        return False

    def _park_unverifiable_conflicts(reason: str, details: str) -> None:
        try:
            with conn:
                previous = _lock_packaging_snapshot(cursor, row)
                if previous is None:
                    return
                next_meta = dict(meta, blocked_reason=reason, blocked_reason_type="stuck")
                if _park_packaging_task(cursor, task_id, now, next_meta, previous):
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_unverifiable', ?, ?)",
                        (task_id, details, now),
                    )
        except sqlite3.Error as exc:
            _log.warning("Task %s could not record conflict park: %s", task_id, exc)

    try:
        if meta.get("reviewer_handoff_pending") and pr_url:
            return _route_pr_to_reviewer(
                conn,
                cursor,
                row,
                workspace_path,
                repo_path,
                board_slug,
                tenant,
                db_path,
                now,
                pr_url,
                bool(meta.get("conflict_retries")),
                steps,
            )
        steps.start("package.precheck", f"worktree={workspace_path}")
        _disp.clean_stale_git_locks(Path(workspace_path))
        git_dir = _disp.get_git_dir(Path(workspace_path))
        is_merging = bool(git_dir and (git_dir / "MERGE_HEAD").exists())
        # Conflict history lives in metadata
        # (conflict_retries set by the conflict handlers);
        # titles carry no state.
        had_conflict = bool(
            is_merging or int((meta or {}).get("conflict_retries") or 0) > 0
        )

        modified_files, unmerged_files = _disp.get_status_files(Path(workspace_path))
        if is_merging or unmerged_files:
            files_to_scan = unmerged_files if unmerged_files else modified_files
            markers = _disp.check_files_for_conflict_markers(
                Path(workspace_path), files_to_scan
            )
            if markers:
                _log.warning(
                    "Task %s has unresolved conflict markers in worktree: %s",
                    task_id,
                    markers,
                )
                steps.end("fail", f"unresolved conflict markers: {markers}")
                _disp._handle_local_merge_conflict(
                    cursor, task_id, markers, now, expected_row=row, db_path=db_path
                )
                return False
            try:
                subprocess.run(
                    ["git", "add", "."],
                    check=True,
                    cwd=workspace_path,
                    capture_output=True,
                    timeout=60,
                )
            except Exception as e:
                _log.warning(
                    "Task %s failed to stage resolved conflict files: %s", task_id, e
                )

        _initial_verified, initial_conflicts, _initial_err = (
            _disp.check_unresolved_conflicts_safe(Path(workspace_path))
        )
        if not _initial_verified:
            _log.warning(
                "Task %s worktree conflict state unverifiable; leaving blocked: %s",
                task_id,
                _initial_err,
            )
            steps.end("fail", f"conflict state unverifiable: {_initial_err}")
            _park_unverifiable_conflicts(
                f"Worktree conflict state unverifiable; manual resolution required: {_initial_err}",
                f"Worktree conflict state could not be verified; left in blocked state (fail-closed): {_initial_err}",
            )
            return False
        if initial_conflicts:
            _log.warning(
                "Task %s has unresolved conflicts in worktree: %s",
                task_id,
                initial_conflicts,
            )
            steps.end("fail", f"unresolved conflicts: {initial_conflicts}")
            _disp._handle_local_merge_conflict(
                cursor, task_id, initial_conflicts, now, expected_row=row, db_path=db_path
            )
            return False

        # Deterministic Precommit check
        steps.start("package.precommit")
        precommit_ok, precommit_out, precommit_code = _disp.run_deterministic_precommit(
            Path(workspace_path)
        )
        if not precommit_ok:
            _log.warning(
                "Task %s deterministic precommit check failed (code %s): %s",
                task_id,
                precommit_code,
                precommit_out,
            )
            steps.end("fail", f"precommit exit={precommit_code}")
            _disp._handle_precommit_failure(
                cursor,
                task_id,
                workspace_path,
                precommit_out,
                now,
                code=precommit_code,
                expected_row=row,
                db_path=db_path,
            )
            return False

        target_branch = ""
        repo_alias = str(dict(row).get("repo_alias") or "").strip()
        if board_slug:
            try:
                if repo_alias:
                    cursor.execute(
                        "SELECT target_branch FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
                        (board_slug, repo_alias),
                    )
                    br_row = cursor.fetchone()
                    if br_row and br_row[0]:
                        target_branch = str(br_row[0]).strip()
                if not target_branch:
                    cursor.execute(
                        "SELECT target_branch FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
                        (board_slug,),
                    )
                    br_row = cursor.fetchone()
                    if br_row and br_row[0]:
                        target_branch = str(br_row[0]).strip()
                if not target_branch:
                    cursor.execute(
                        "SELECT target_branch FROM boards WHERE slug = ?", (board_slug,)
                    )
                    b_row = cursor.fetchone()
                    if b_row and b_row[0]:
                        target_branch = str(b_row[0]).strip()
            except Exception:
                pass

        # Deterministic Anti-Slop Gate (0 LLM tokens)
        steps.start("package.slop_gate")
        row_dict = dict(row)
        spec_text = str(
            (meta or {}).get("specification") or row_dict.get("description") or ""
        )
        skip_untested = bool((meta or {}).get("skip_untested_check"))
        slop_ok, slop_out, slop_code = _disp.run_deterministic_slop_gate(
            Path(workspace_path),
            target_branch=target_branch or None,
            spec_text=spec_text,
            skip_untested_check=skip_untested,
        )
        if not slop_ok:
            _log.warning(
                "Task %s deterministic slop gate failed (code %s): %s",
                task_id,
                slop_code,
                slop_out,
            )
            steps.end("fail", f"slop_gate exit={slop_code}")
            _disp._handle_precommit_failure(
                cursor,
                task_id,
                workspace_path,
                slop_out,
                now,
                code=slop_code,
                expected_row=row,
                db_path=db_path,
            )
            return False

        if meta and ("precommit_retries" in meta or "last_precommit_error" in meta):
            next_meta = dict(meta)
            next_meta.pop("precommit_retries", None)
            next_meta.pop("last_precommit_error", None)
            metadata_json = json.dumps(next_meta)
            where, expected = _review_poll_snapshot(row)
            with conn:
                cursor.execute(
                    f"UPDATE tasks SET metadata = ?, updated_at = ? WHERE {where}",
                    (metadata_json, now, *expected),
                )
                if cursor.rowcount != 1:
                    steps.end("skip", "task changed during packaging")
                    return False
            meta = next_meta
            # Advance only the fields that this packaging attempt just changed.
            row = dict(row, metadata=metadata_json, updated_at=now)

        steps.start("package.commit")
        subject, commit_body = _disp.format_conventional_message(title, task_id)
        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if status_res.stdout.strip() or is_merging:
            subprocess.run(
                ["git", "add", "."],
                check=True,
                cwd=workspace_path,
                capture_output=True,
                timeout=60,
            )
            commit_cmd = ["git", "commit", "--no-verify"]
            if is_merging:
                commit_cmd.extend(
                    [
                        "-m",
                        "fix(merge): resolve merge conflicts with main",
                        "-m",
                        f"Task: {task_id}\n\n{title}",
                    ]
                )
            else:
                commit_cmd.extend(["-m", subject, "-m", commit_body])
            subprocess.run(
                commit_cmd,
                check=True,
                cwd=workspace_path,
                capture_output=True,
                text=True,
                timeout=60,
            )

        steps.start("package.merge", f"target={target_branch or 'default'}")
        merged_ok, conflict_files, merge_err = _disp.pull_and_merge_main(
            Path(workspace_path), repo_path, default_branch=target_branch or None
        )
        if not merged_ok:
            _log.warning(
                "Task %s merge conflict with main detected: %s (%s)",
                task_id,
                conflict_files,
                merge_err,
            )
            steps.end("fail", merge_err)
            _disp._handle_local_merge_conflict(
                cursor, task_id, conflict_files, now, expected_row=row, db_path=db_path
            )
            return False

        _leftover_verified, leftover_conflicts, _leftover_err = (
            _disp.check_unresolved_conflicts_safe(Path(workspace_path))
        )
        if not _leftover_verified:
            _log.warning(
                "Task %s post-merge conflict state unverifiable; not pushing: %s",
                task_id,
                _leftover_err,
            )
            steps.end("fail", f"post-merge conflict state unverifiable: {_leftover_err}")
            _park_unverifiable_conflicts(
                f"Post-merge conflict state unverifiable; manual resolution required: {_leftover_err}",
                f"Post-merge conflict state could not be verified; not pushing (fail-closed): {_leftover_err}",
            )
            return False
        if leftover_conflicts:
            steps.end("fail", f"leftover conflict markers: {leftover_conflicts}")
            _disp._handle_local_merge_conflict(
                cursor, task_id, leftover_conflicts, now, expected_row=row, db_path=db_path
            )
            return False

        steps.start("package.push")
        push_cmd = ["git", "push", "-u", "origin", f"task/{task_id}"]
        push_res = subprocess.run(
            push_cmd,
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=180,
            env=_disp.git_subprocess_env(),
        )
        if push_res.returncode != 0:
            push_err = (push_res.stderr or "").strip()
            # If rejected because GitHub OAuth token lacks workflow scope,
            # attempt fallback to SSH if the remote is an HTTPS GitHub URL.
            if (
                "without `workflow` scope" in push_err
                or "without workflow scope" in push_err
            ) and "github.com" in push_err:
                try:
                    rem_proc = subprocess.run(
                        ["git", "remote", "get-url", "origin"],
                        cwd=workspace_path,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    origin_url = (rem_proc.stdout or "").strip()
                    if origin_url.startswith("https://github.com/"):
                        path_part = origin_url[len("https://github.com/") :]
                        if not path_part.endswith(".git"):
                            path_part += ".git"
                        ssh_url = f"git@github.com:{path_part}"
                        _log.info(
                            "Task %s: HTTPS push rejected for workflow scope; attempting SSH fallback (%s)",
                            task_id,
                            ssh_url,
                        )
                        ssh_push_cmd = ["git", "push", "-u", ssh_url, f"task/{task_id}"]
                        ssh_push_env = _disp.git_subprocess_env()
                        _run_git = getattr(
                            fcntl, "run_git", None
                        )  # Windows port: tree-kill timeout
                        push_ssh = (
                            _run_git(
                                ssh_push_cmd,
                                cwd=workspace_path,
                                timeout=180,
                                env=ssh_push_env,
                            )
                            if _run_git is not None
                            else subprocess.run(
                                ssh_push_cmd,
                                cwd=workspace_path,
                                capture_output=True,
                                text=True,
                                timeout=180,
                                env=ssh_push_env,
                            )
                        )
                        if push_ssh.returncode == 0:
                            subprocess.run(
                                ["git", "remote", "set-url", "origin", ssh_url],
                                cwd=workspace_path,
                                capture_output=True,
                                timeout=15,
                            )
                            try:
                                r_alias = (
                                    str(row["repo_alias"]).strip()
                                    if (
                                        "repo_alias" in row.keys() and row["repo_alias"]
                                    )
                                    else None
                                )
                                if board_slug and r_alias:
                                    cursor.execute(
                                        "UPDATE board_repositories SET git_url = ? WHERE board_slug = ? AND repo_alias = ?",
                                        (ssh_url, board_slug, r_alias),
                                    )
                                elif board_slug:
                                    cursor.execute(
                                        "UPDATE board_repositories SET git_url = ? WHERE board_slug = ? AND git_url = ?",
                                        (ssh_url, board_slug, origin_url),
                                    )
                                if repo_path and repo_path.exists():
                                    subprocess.run(
                                        ["git", "remote", "set-url", "origin", ssh_url],
                                        cwd=str(repo_path),
                                        capture_output=True,
                                        timeout=15,
                                    )
                            except Exception as _sync_e:
                                _log.debug(
                                    "Could not sync SSH remote to DB/base repo: %s",
                                    _sync_e,
                                )
                            push_res = push_ssh
                except Exception as _fb_err:
                    _log.warning(
                        "SSH fallback attempt failed for task %s: %s",
                        task_id,
                        _fb_err,
                    )

            if push_res.returncode != 0:
                raise subprocess.CalledProcessError(
                    push_res.returncode,
                    push_cmd,
                    output=push_res.stdout,
                    stderr=push_res.stderr,
                )

        steps.start("package.pr")
        pr_url = row["pr_url"] or ""
        if not pr_url:
            gh_view = subprocess.run(
                ["gh", "pr", "view", f"task/{task_id}", "--json", "url"],
                cwd=workspace_path,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if gh_view.returncode == 0:
                try:
                    pr_url = json.loads(gh_view.stdout).get("url") or ""
                except Exception:
                    pr_url = ""
            else:
                pr_title = _disp.ai_prefix(subject, role=assignee or "zf-builder")
                ext_issue = (meta or {}).get("external_issue") or {}
                issue_ref = ""
                if ext_issue.get("source") == "github" and ext_issue.get("id"):
                    issue_ref = f"\n\nFixes #{ext_issue['id']}"
                elif ext_issue.get("source") == "jira" and ext_issue.get("key"):
                    j_key = ext_issue["key"]
                    j_url = ext_issue.get("url")
                    issue_ref = (
                        f"\n\nResolves: [{j_key}]({j_url})"
                        if j_url
                        else f"\n\nResolves: {j_key}"
                    )

                pr_body = _disp.ai_prefix(
                    f"{commit_body}\n\nAutomated PR for task {task_id}{issue_ref}\n\nCompleted by: @{assignee}",
                    role=assignee or "zf-builder",
                )
                pr_cmd = ["gh", "pr", "create", "--title", pr_title, "--body", pr_body]
                if target_branch:
                    pr_cmd.extend(["--base", target_branch])
                pr_res = subprocess.run(
                    pr_cmd,
                    check=True,
                    cwd=workspace_path,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                pr_url = pr_res.stdout.strip()

        return _route_pr_to_reviewer(
            conn,
            cursor,
            row,
            workspace_path,
            repo_path,
            board_slug,
            tenant,
            db_path,
            now,
            pr_url,
            had_conflict,
            steps,
        )
    except subprocess.CalledProcessError as e:
        raw_err = e.stderr or b""
        if isinstance(raw_err, bytes):
            err_msg = raw_err.decode("utf-8", errors="replace").strip()
        else:
            err_msg = str(raw_err).strip()
        err_msg = err_msg or str(e)
        if "No commits between" in err_msg:
            # Signal-interrupted workers exit 0 via the kanban handler
            # (#28181 path), so an empty branch can mean the worker was
            # killed mid-run rather than the task being genuinely satisfied.
            # Retry the builder once; a second empty pass completes as a no-op.
            phantom = int((meta or {}).get("no_commit_retries") or 0)
            if phantom < 1:
                _log.warning(
                    "Task %s packaged with zero commits (worker likely signal-interrupted); retrying builder",
                    task_id,
                )
            else:
                steps.end("skip", "no commits between branch and main")
                _log.info(
                    "Task %s has no commits between main and branch after retry; completing task without PR.",
                    task_id,
                )
            current = cursor.execute(
                "SELECT status, assignee, metadata, worker_pid, started_at "
                "FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if current is None:
                steps.end("skip", "task disappeared before confirmed worker stop")
                return False
            try:
                current_meta = json.loads(current["metadata"] or "{}")
            except (TypeError, ValueError):
                current_meta = {}
            confirmed_reaped = (
                isinstance(current_meta, dict)
                and _has_confirmed_reaped_builder(current, current_meta)
            )
            if confirmed_reaped:
                # The reaper proved this builder session exited; retain the
                # exact row snapshot and CAS it before reusing that proof.
                cleared_meta = current_meta
                cursor.execute(
                    "UPDATE tasks SET updated_at = ? WHERE id = ? AND status = ? "
                    "AND assignee IS ? AND metadata IS ? AND worker_pid IS ? "
                    "AND started_at IS ?",
                    (
                        now,
                        task_id,
                        current["status"],
                        current["assignee"],
                        current["metadata"],
                        current["worker_pid"],
                        current["started_at"],
                    ),
                )
                stopped = cursor.rowcount == 1
                if not stopped:
                    cleared_meta = None
            else:
                phase = (
                    "package.no_commit_retry"
                    if phantom < 1
                    else "package.no_commit_done"
                )
                stopped, cleared_meta = _stop_task_worker_and_clear_evidence(
                    cursor,
                    task_id,
                    phase,
                    db_path,
                    now,
                    expected_status=current["status"],
                    expected_assignee=current["assignee"],
                    expected_metadata=current["metadata"],
                    expected_worker_pid=current["worker_pid"],
                )
            if not stopped or cleared_meta is None:
                steps.end(
                    "skip",
                    "builder teardown unconfirmed or state changed; preserving worktree",
                )
                return False

            stopped_row = cursor.execute(
                "SELECT status, assignee, metadata, worker_pid FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            try:
                persisted_meta = (
                    json.loads(stopped_row["metadata"] or "{}")
                    if stopped_row is not None
                    else None
                )
            except (TypeError, ValueError):
                persisted_meta = None
            if (
                stopped_row is None
                or stopped_row["status"] != current["status"]
                or stopped_row["assignee"] != current["assignee"]
                or not isinstance(persisted_meta, dict)
                or persisted_meta != cleared_meta
                or _has_unresolved_worker_evidence(
                    stopped_row, persisted_meta, db_path
                )
            ):
                steps.end(
                    "skip",
                    "worker stop or outcome evidence remains unresolved; preserving worktree",
                )
                return False
            meta.clear()
            meta.update(persisted_meta)
            meta.pop("legacy_packaging_worker_detached", None)
            if confirmed_reaped and current["status"] == "blocked":
                meta.pop("blocked_reason", None)
                meta.pop("blocked_reason_type", None)
                meta.pop("awaiting_pr", None)

            if phantom < 1:
                steps.end(
                    "fail", "no commits between branch and main; retrying builder"
                )
                meta["no_commit_retries"] = phantom + 1
                _disp._remove_worktree(workspace_path, repo_path)
                cursor.execute(
                    "UPDATE tasks SET workspace_path = NULL, status = 'todo', assignee = 'zf-builder', "
                    "blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta), now, task_id),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'no_commits_retry', 'Worker exited with no commits on the task branch (possible signal interruption); re-dispatching builder once before completing as no-op.', ?)",
                    (task_id, now),
                )
                conn.commit()
                return False
            _disp._remove_worktree(workspace_path, repo_path)
            cursor.execute(
                "UPDATE tasks SET workspace_path = NULL, status = 'done', "
                "blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            if had_conflict:
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_resolved', 'Merge conflicts resolved cleanly with main branch', ?)",
                    (task_id, now),
                )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'completed_no_diff', 'No commits between branch and main; task marked done', ?)",
                (task_id, now),
            )
            return False
        steps.end("fail", f"git command failed: {err_msg[:200]}")
        _log.warning("Task %s commit/PR command failed: %s", task_id, err_msg)
    except subprocess.TimeoutExpired as e:
        steps.end("error", f"timeout after {e.timeout}s: {e.cmd}")
        err_msg = f"Timed out after {e.timeout}s executing: {e.cmd}"
        _log.warning(
            "Task %s commit/PR step timed out after %ss: %s",
            task_id,
            e.timeout,
            e.cmd,
        )
    except Exception as e:
        if _is_stop_marker_error(e) or _is_worker_teardown_unconfirmed(e):
            steps.end("skip", f"reviewer handoff deferred: {e}")
            _log.warning(
                "Task %s has an accepted PR but its builder stop was unconfirmed; "
                "deferring reviewer handoff: %s",
                task_id,
                e,
            )
            if pr_url:
                _defer_reviewer_handoff(
                    conn,
                    cursor,
                    task_id,
                    pr_url,
                    now,
                    str(e),
                    row,
                    worker_stop_unconfirmed=True,
                )
            return False
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.warning("Task %s commit/PR failed: %s", task_id, e)
        err_msg = str(e)

    # Commit the retry and its audit before another connection needs them.
    try:
        with conn:
            _handle_packaging_failure(cursor, row, err_msg, now, meta)
    except sqlite3.Error as exc:
        _log.warning("Task %s could not record packaging failure: %s", task_id, exc)
    return False


def _package_candidate_safely(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    tenant: str | None,
    db_path: Path,
    now: int,
) -> bool:
    """Keep a stop-marker storage failure local to its packaging candidate."""
    conn.commit()
    if not _owns_committed_snapshot(conn, *_review_poll_snapshot(row)):
        return False

    try:
        return _package_and_open_pr(
            conn,
            cursor,
            row,
            meta,
            workspace_path,
            repo_path,
            board_slug,
            tenant,
            db_path,
            now,
        )
    except Exception as exc:
        if not (
            _is_stop_marker_error(exc) or _is_worker_teardown_unconfirmed(exc)
        ):
            raise
        task_id = str(row["id"])
        pr_url = str(row["pr_url"] or "")
        if pr_url:
            _defer_reviewer_handoff(
                conn,
                cursor,
                task_id,
                pr_url,
                now,
                str(exc),
                row,
                worker_stop_unconfirmed=True,
            )
        _log.warning(
            "Task %s packaging deferred because stop-marker storage failed: %s",
            task_id,
            exc,
        )
        return False


def _finalize_terminal_done(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    db_path: Path,
    now: int,
) -> None:
    """Terminal-done cleanup: 'done' is strictly terminal.

    Never commit, push, open PRs, or route the task back to review — only clean
    up leftovers (stale worker / worktree / open PR & branch) and clear the
    workspace pointer.
    """
    import dispatcher as _disp

    if "pending_checkout_add" in meta:
        return

    task_id = str(row["id"])
    steps = StepTracker(task_id)
    steps.start("done.cleanup", f"pr={row['pr_url'] or '-'}")
    conn = cursor.connection
    preserve_workspace = _REVIEW_CAP_CHECKOUT in meta
    close_pr = meta.get("close_pr")
    if preserve_workspace and close_pr and not row["pr_url"]:
        steps.end("skip", "retained checkout has no saved PR to close")
        return
    try:
        with _package_checkout_fence(cursor, row, db_path):
            has_worktree = bool(
                not preserve_workspace and workspace_path and Path(workspace_path).exists()
            )
            if (has_worktree or close_pr) and not _stop_polled_review_worker(
                cursor, row, "done.cleanup"
            ):
                steps.end("skip", "worker termination unconfirmed; preserving task/worktree")
                return
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _check_package_snapshot(cursor, row)
                if _has_registered_worker_for_db(task_id, database_path_for_connection(conn)):
                    steps.end("skip", "terminal cleanup has new worker evidence")
                    return
                if has_worktree:
                    try:
                        _disp._remove_worktree(workspace_path, repo_path)
                    except Exception as cleanup_err:
                        _log.debug(
                            "Terminal-done cleanup failed for task %s: %s", task_id, cleanup_err
                        )
                if not preserve_workspace:
                    cursor.execute(
                        "UPDATE tasks SET workspace_path = NULL, updated_at = ? WHERE id = ?",
                        (now, task_id),
                    )
                archived = (
                    cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if close_pr else None
                )
            if archived is not None:
                # Keep the branch fenced, but leave SQLite idle for GitHub.
                _check_package_snapshot(cursor, archived)
                try:
                    result = subprocess.run(
                        [
                            "gh", "pr", "close", row["pr_url"] or f"task/{task_id}",
                            "--comment", "Task manually closed in Zero Factory; archiving this PR.",
                        ],
                        cwd=str(repo_path),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    closed = result.returncode == 0
                except Exception as close_err:
                    _log.debug("PR archive for manually-done task %s failed: %s", task_id, close_err)
                    closed = False
                if preserve_workspace and not closed:
                    steps.end("skip", "explicit PR close failed")
                    return
                _check_package_snapshot(cursor, archived)
                if not preserve_workspace:
                    try:
                        _disp._delete_remote_branch(task_id, repo_path)
                    except Exception:
                        pass
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    _check_package_snapshot(cursor, archived)
                    archived_meta = dict(meta)
                    archived_meta.pop("close_pr")
                    cursor.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps(archived_meta), task_id),
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'manual_done', ?, ?)",
                        (
                            task_id,
                            "Task manually closed by human; PR closed" if preserve_workspace
                            else "Task manually closed by human; PR closed and remote branch deleted",
                            now,
                        ),
                    )
    except (OSError, ValueError) as exc:
        steps.end("skip", str(exc))
        return
    steps.end("ok")


# Thread name shared by every dispatch loop so that all copies of this module
# loaded into one process (package import and top-level import) recognise each
# other's thread instead of each starting its own dispatcher.
DISPATCHER_THREAD_NAME = "ZeroFactoryKanbanDispatcher"

# Stop event of the loop started by THIS copy of the module. Each loop thread also
# carries its own event as ``_zf_stop_event`` so that any copy can stop a loop it
# did not start.
_dispatcher_stop_event = threading.Event()

# Handle of the dispatch loop started by THIS copy of the module. Kept for
# callers that inspect it; ``live_dispatcher_threads()`` is the process-wide view.
_dispatcher_thread: threading.Thread | None = None


def get_dispatcher_owner_lock_path() -> Path:
    """Path of the lock held for the whole life of the dispatch loop.

    Distinct from the per-cycle lock: it says *who owns the loop*, not merely
    that a cycle is executing right now.
    """
    return Path(f"{get_dispatcher_lock_path()}.owner")


def _acquire_dispatcher_owner_lock() -> tuple[int | None, bool]:
    """Try to become the dispatch-loop owner.

    Returns ``(fd, acquired)``. ``acquired`` is False only when another loop
    (a thread or a whole process) holds the lock; the fd must then not be used.
    Ownership is advisory: when the filesystem refuses ``flock`` outright we fail
    open, exactly like the per-cycle lock, rather than never dispatching again.
    """
    lock_path = get_dispatcher_owner_lock_path()
    lock_fd: int | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            lock_flags |= os.O_CLOEXEC
        lock_fd = os.open(str(lock_path), lock_flags, 0o666)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_fd, True
    except BlockingIOError:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except Exception:
                pass
        return None, False
    except OSError as e:
        _log.warning(
            "Could not lock dispatcher ownership file %s (%s); continuing without it",
            lock_path,
            e,
        )
        return lock_fd, True


def dispatcher_owned_elsewhere() -> bool:
    """True when a dispatch loop owned by someone else is running.

    "Someone else" is any other open file description: a loop thread in this
    process (started by another copy of the module) or a loop in another process.
    """
    lock_fd, acquired = _acquire_dispatcher_owner_lock()
    if lock_fd is not None:
        try:
            os.close(lock_fd)
        except Exception:
            pass
    return not acquired


def _thread_is_stopping(thread: threading.Thread) -> bool:
    event = getattr(thread, "_zf_stop_event", None)
    return bool(event is not None and event.is_set())


def live_dispatcher_threads() -> list[threading.Thread]:
    """Dispatch-loop threads alive in this process, whichever module copy started them."""
    return [
        t
        for t in threading.enumerate()
        if t.name == DISPATCHER_THREAD_NAME
        and t.is_alive()
        and t is not threading.current_thread()
    ]


def _dispatcher_loop(
    stop_event: threading.Event | None = None, owner_fd: int | None = None
):
    """Background polling daemon thread for Kanban dispatch.

    Holds the ownership lock (``owner_fd``) until the loop exits, so that other
    processes loading this plugin do not start a second dispatcher.
    """
    stop_event = stop_event if stop_event is not None else _dispatcher_stop_event
    try:
        while not stop_event.is_set():
            try:
                run_dispatch_cycle()
            except Exception as e:
                _log.error("Unexpected error in background dispatcher loop: %s", e)

            if stop_event.wait(DISPATCH_INTERVAL_SECONDS):
                break
    finally:
        if owner_fd is not None:
            try:
                os.close(owner_fd)
            except Exception:
                pass


def start_background_dispatcher() -> bool:
    """Start the background dispatcher daemon thread unless a loop already exists.

    There is exactly one dispatch loop per machine. A second call - from this
    copy of the module, from another copy loaded into the same process, or from
    another process - adopts the running loop or declines, and returns False.

    Returns True if a new thread was started, False if already running or skipped.
    """
    if is_worker_or_child_process():
        _log.debug(
            "Skipping background dispatcher in worker/child process (profile=%s)",
            os.environ.get("HERMES_PROFILE"),
        )
        return False
    global _dispatcher_thread
    with _dispatcher_lock:
        for thread in live_dispatcher_threads():
            if _thread_is_stopping(thread):
                # A loop that was told to stop still owns the lock until it exits.
                thread.join(timeout=2.0)
        running = [t for t in live_dispatcher_threads() if not _thread_is_stopping(t)]
        if running:
            _dispatcher_thread = running[0]
            return False
        owner_fd, acquired = _acquire_dispatcher_owner_lock()
        if not acquired:
            _log.info(
                "Zero Factory Kanban background dispatcher not started here: "
                "another process owns the dispatch loop"
            )
            return False
        _dispatcher_stop_event.clear()
        thread = threading.Thread(
            target=_dispatcher_loop,
            args=(_dispatcher_stop_event, owner_fd),
            name=DISPATCHER_THREAD_NAME,
            daemon=True,
        )
        thread._zf_stop_event = _dispatcher_stop_event  # type: ignore[attr-defined]
        thread.start()
        _dispatcher_thread = thread
        _log.info(
            "Zero Factory Kanban background dispatcher started (interval: %ss)",
            DISPATCH_INTERVAL_SECONDS,
        )
        return True


def stop_background_dispatcher(timeout: float = 2.0) -> bool:
    """Signal the in-process background dispatcher daemon thread to stop.

    Stops every dispatch loop alive in this process, including one started by
    another copy of the module. A loop owned by another process cannot be
    stopped from here (see ``dispatcher_owned_elsewhere``).

    Returns True if a running thread was signalled to stop, False if none was running.
    """
    global _dispatcher_thread
    threads = live_dispatcher_threads()
    if not threads:
        with _dispatcher_lock:
            _dispatcher_thread = None
        return False
    for thread in threads:
        event = getattr(thread, "_zf_stop_event", None)
        (event if event is not None else _dispatcher_stop_event).set()
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    with _dispatcher_lock:
        if _dispatcher_thread is None or not _dispatcher_thread.is_alive():
            _dispatcher_thread = None
    _log.info("Zero Factory Kanban background dispatcher stopped")
    return True
