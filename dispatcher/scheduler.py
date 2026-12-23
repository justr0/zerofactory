"""Core dispatch loop, task claiming, scheduling, and background thread management."""

from __future__ import annotations

import json
import errno
import os
import re
import sys
from pathlib import Path
import sqlite3
from contextlib import ExitStack, closing, contextmanager, nullcontext
from contextvars import copy_context
from functools import partial
from importlib import import_module

if os.name == "nt":
    if __package__ == "dispatcher":
        import zf_wincompat as fcntl
    else:
        from .. import zf_wincompat as fcntl
else:
    import fcntl
import subprocess
import threading
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

if __package__ == "dispatcher":
    from git_url import parse_git_url
    from paths import (
        derive_task_stage,
        resolve_local_git_checkout,
        validate_zerofactory_db_path,
    )
else:
    from ..git_url import parse_git_url
    from ..paths import (
        derive_task_stage,
        resolve_local_git_checkout,
        validate_zerofactory_db_path,
    )

from . import legacy_checkout_fence as _legacy_fence
from .block_reason import (
    _LEGACY_REVIEW_CAP_CHECKOUT,
    _OPERATOR_PR_REVIEW,
    _legacy_operator_review_hold,
    _legacy_review_checkout_retired,
    park_task_with_reason,
    record_block_reason_change,
    resolve_block_reason,
    retire_review_park_cleanup,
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
    _d,
    _dispatcher_lock,
    _is_dispatch_worker,
    _last_idle_scan_times,
    _log,
    _paths,
    _runtime_state,
    get_dispatcher_lock_path,
    is_worker_or_child_process,
    load_settings,
    StepTracker,
    log_step_state,
    normalize_assignee,
)
from .git_ops import git_subprocess_env
from .native_db_identity import (
    NativeDatabaseWatchUnavailable,
    native_dispatch_enabled,
    open_bound_db,
)
from .native_lane import native_owned, tick_native_lane
from . import pipeline_observation as _pipeline
from .process_manager import (
    _active_worker_db_identity,
    _cleanup_worker_process_state,
    _identity_is_valid,
    _kernel_boot_id,
    _windows_boot_identity,
    _worker_process_group_gone,
    WorkerTeardownUnconfirmed,
    database_path_for_connection,
    get_worker_process_identity,
    is_pid_alive as is_pid_alive,
    is_process_group_alive,
    is_signal_safe_target,
)
from .reaper import _legacy_pid_evidence_agrees
from .worker_spawner import WorkerSpawnRejected
from . import review_cap_arbitration as _cap_arb
from .github_pr import _AUTOMERGE_QUEUED, NATIVE_REVIEW_VERDICTS
from .state_machine import transition_task
from .worktree import (
    _CHECKOUT_OWNER_MATCH,
    _PENDING_CHECKOUT_ADD,
    _PENDING_PRECOMMIT_FAILURE,
    _CheckoutRepositoryBinding,
    _checkout_file_lock,
    _checkout_owner,
    _checkout_owner_snapshot,
    _checkout_repository_link,
    _checkout_setup_assignee,
    _matches_validated_checkout,
    _native_review_publication,
    _require_native_review_checkout,
    _task_checkout_lock_path,
    owns_native_review_snapshot,
)
from .worktree_provision import supports_durable_checkout_add


class _DisplayQueueProbeBudget:
    # Optional synchronous GitHub reads must not scale with the number of parks.
    MAX_PER_CYCLE = 2

    def __init__(self, waiting: list[str] | None) -> None:
        self._remaining = self.MAX_PER_CYCLE
        self._waiting = waiting or ()
        # Reserve turns in wait order without reordering the routing scan.
        self._reserved = set(self._waiting[: self.MAX_PER_CYCLE])
        self._deferred: dict[str, None] = {}

    def try_consume(self, task_id: str) -> bool:
        if task_id in self._reserved:
            self._reserved.remove(task_id)
        elif self._remaining <= len(self._reserved):
            self._deferred[task_id] = None
            return False
        self._remaining -= 1
        return True

    def next_waiting(self) -> list[str]:
        # Keep still-eligible waiters ahead of newcomers and tasks that just
        # had a turn. Drop tasks that no longer reached the optional probe.
        waiting = []
        for task_id in self._waiting:
            if task_id in self._deferred:
                del self._deferred[task_id]
                waiting.append(task_id)
        waiting.extend(self._deferred)
        return waiting


# Display-only scheduling state, isolated per database and guarded by _dispatcher_lock.
_display_queue_probe_waiting = _runtime_state.display_queue_probe_waiting


def _apply_child_free_spawn_failure(
    conn: sqlite3.Connection,
    task_id: str,
    assignee: str,
    execution_id: str,
    original_status: str,
    error: BaseException,
    db_path: Path,
    now: int,
    *,
    fenced_claim=None,
) -> bool:
    """Release the child-free reservation and update only its own dispatch claim."""
    _disp = _d()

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

        cursor = conn.execute(
            "DELETE FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ? AND state = 'reserved'",
            (task_id, execution_id),
        )
        if cursor.rowcount != 1:
            return False
        if not _spawn_claim_matches(row, assignee, execution_id) or (
            fenced_claim is not None
            and not owns_native_review_snapshot(cursor, *fenced_claim)
        ):
            return True

        revert_status = "triage" if original_status == "triage" else "todo"
        metadata_patch: dict[str, Any] = {"spawning_at": None}
        reason = None
        if _legacy_fence.active():
            reason = _legacy_fence.REFUSAL
            metadata_patch.update(blocked_reason=reason, blocked_reason_type="stuck")
        elif isinstance(error, OSError) and error.errno in (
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
    return any(
        key in meta
        for key in (
            "pending_worker_transition",
            "pending_worker_timeout",
            _PENDING_PRECOMMIT_FAILURE,
        )
    )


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


def _occupies_llm_worker_slot(
    row: sqlite3.Row,
    db_path: Path | None,
    previous_worker_pending: Callable[[sqlite3.Row, dict[str, Any]], bool]
    | None = None,
) -> bool:
    running = row["status"] == "running"
    if (
        running
        and derive_task_stage(
            row["status"], row["assignee"], row["pr_url"], row["metadata"]
        )
        != "packaging"
    ):
        return True
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    if (
        previous_worker_pending is not None
        and row["status"] in ("todo", "triage")
        and meta.get("last_recovered_at") is not None
        and previous_worker_pending(row, meta)
    ):
        return True
    return (
        (running or bool(meta.get("reviewer_handoff_pending")))
        # Quarantines are counted separately by execution.
        and _has_unresolved_worker_evidence(
            row, meta, db_path, include_quarantine=False
        )
    )


def _count_running_agent_tasks(
    cursor: sqlite3.Cursor,
    excluded_task_ids: set[str] | frozenset[str] = frozenset(),
    db_path: Path | None = None,
    *,
    previous_worker_pending: Callable[[sqlite3.Row, dict[str, Any]], bool]
    | None = None,
    native_reviews: frozenset[str] | None = None,
) -> int:
    """Count running agent stages and unresolved workers outside those stages."""
    rows = cursor.execute(
        "SELECT id, status, assignee, pr_url, metadata, worker_pid "
        "FROM tasks WHERE status IN ('running', 'blocked', 'todo', 'triage')"
    ).fetchall()

    return sum(
        _occupies_llm_worker_slot(row, db_path, previous_worker_pending)
        for row in rows
        if str(row["id"]) not in excluded_task_ids
        and (native_reviews is None or row["id"] in native_reviews)
        and not native_owned(cursor, str(row["id"]))
    )


def _legacy_running_counts(
    cursor: sqlite3.Cursor,
    native_reviews: frozenset[str] | None = None,
) -> tuple[dict[str, int], int]:
    """Return per-board running counts and the count of running triage workers."""
    running_per_board: dict[str, int] = {}
    running_triage_workers = 0
    rows = cursor.execute(
        "SELECT id, board_slug, assignee FROM tasks WHERE status = 'running'"
    ).fetchall()
    for row in rows:
        if (
            native_reviews is not None and row["id"] not in native_reviews
        ) or native_owned(cursor, str(row["id"])):
            continue
        board = str(row["board_slug"] or "")
        running_per_board[board] = running_per_board.get(board, 0) + 1
        if row["assignee"] in ("zf-orchestrator", "zf-goldfish"):
            running_triage_workers += 1
    return running_per_board, running_triage_workers


def _review_comment_identity_ids(comment: dict[str, Any]) -> set[str]:
    """Return a fetched comment's canonical and legacy source identities."""
    comment_id = comment.get("comment_id")
    identities = {str(comment_id)} if comment_id else set()
    aliases = comment.get("legacy_comment_ids") or ()
    if isinstance(aliases, (list, tuple, set)):
        identities.update(str(alias) for alias in aliases if alias)
    return identities


def _learn_review_comment_aliases(
    comments: list[dict], processed: set[str], meta: dict[str, Any]
) -> bool:
    """Retain typed pairs from the fetcher, even if no new mirror is written."""
    saved = meta.get("review_comment_id_aliases", {})
    aliases = dict(saved)
    for comment in comments:
        numeric = str(comment.get("comment_id") or "")
        kind, _, suffix = numeric.partition("_")
        if kind in ("review", "issue") and suffix.isdecimal():
            for node in _review_comment_identity_ids(comment) - {numeric}:
                prefix, _, node_id = node.partition("_")
                if prefix == kind and node_id and not node_id.isdecimal():
                    aliases[numeric] = node
    for numeric, node in aliases.items():
        if numeric in processed or node in processed:
            processed.update((numeric, node))
    if aliases == saved:
        return False
    meta["review_comment_id_aliases"] = aliases
    return True


def _is_new_review_comment(
    comment: dict, processed: set[str], aliases: dict[str, str]
) -> bool:
    identities = _review_comment_identity_ids(comment)
    if not identities or not processed.isdisjoint(identities):
        return False
    if comment.get("unresolved_comment_identity"):
        # Only an unpaired numeric ID could belong to this unmatched node.
        prefix = comment["comment_id"].split("_", 1)[0] + "_"
        if any(
            cid not in aliases
            and cid.startswith(prefix)
            and cid[len(prefix) :].isdecimal()
            for cid in processed
        ):
            return False
    return True


def _task_worktree_boundary(
    board_slug: str | None, task_id: str, repo_path: Path | None
) -> tuple[Path, Path]:
    """Return the canonical worktree base and lexical per-task root."""
    from .worktree import _validate_worktree_component

    safe_task_id = _validate_worktree_component(task_id, "task_id")
    if board_slug:
        worktree_base = _paths.get_board_worktrees_dir(board_slug)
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


def _remove_packaging_worktrees(
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    task_id: str,
    *,
    park_fence_fd: int | None = None,
) -> bool:
    """Remove only the checkout within the validated workspace boundary."""
    if _legacy_fence.active():
        return False
    _disp = _d()
    from .worktree import _validate_worktree_destination

    if not workspace_path:
        return True
    workspace = Path(workspace_path)
    if not workspace.is_absolute() or workspace.is_symlink():
        return False
    try:
        worktree_base, task_root = _task_worktree_boundary(
            board_slug, task_id, repo_path
        )
        resolved = workspace.resolve()
        if workspace.is_relative_to(worktree_base) or resolved.is_relative_to(
            worktree_base
        ):
            checked = _validate_worktree_destination(
                workspace, task_root, worktree_base
            )
        else:
            # A legacy absolute checkout outside the managed layout owns no siblings.
            if workspace != resolved:
                return False
            checked, task_root = workspace, None
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        log_step_state("package", task_id, "failed", f"unsafe task workspace: {exc}")
        return False
    if park_fence_fd is not None:
        return (
            _disp._remove_worktree(str(checked), repo_path, park_fence_fd=park_fence_fd)
            is True
        )
    if task_root is not None:
        return (
            _disp._remove_worktree(str(checked), repo_path, task_root=task_root)
            is not False
        )
    return _disp._remove_worktree(str(checked), repo_path) is not False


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
        cwd=checkout,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
    )
    common = Path(result.stdout.strip())
    if result.returncode or not common.is_absolute():
        raise ValueError("cannot establish Git checkout repository")
    return common.resolve(strict=True)


def _repository_origin_url(repo: Path) -> str:
    origin = subprocess.run(
        ["git", "config", "--local", "--get", "remote.origin.url"],
        cwd=repo,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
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


def _resolve_conflict_repository(
    dispatcher: Any,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
) -> tuple[Path, _CheckoutRepositoryBinding]:
    board_slug = row["board_slug"]
    repo_alias = (row["repo_alias"] or "").strip() or None
    link = _checkout_repository_link(cursor, board_slug, repo_alias)
    repo, failed = _resolve_task_repo(
        dispatcher, cursor, row, repo_alias, "pr_conflict"
    )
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
    cursor: sqlite3.Cursor,
    primary: Path,
    binding: tuple,
    pr_url: str,
) -> None:
    board_slug, _, link = binding
    board_url = (
        str(link[2] or "").strip() if link else _zf_board_git_url(cursor, board_slug)
    )
    if board_url and link is None:
        _require_resolved_repository_url(primary, board_url)

    pr = urlsplit(pr_url)
    reference = re.fullmatch(
        r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/[0-9]+",
        pr.path.rstrip("/"),
    )
    origin_result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=primary,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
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
        repo = (
            destination[0]
            if isinstance(destination, list) and len(destination) == 3
            else None
        )
    else:
        key = "plan" if phase == "preparing" else "intent"
        record = pending.get(key)
        repo = record.get("repo") if isinstance(record, dict) else None
    if phase not in ("claimed", "preparing", "adding", "published") or not isinstance(
        repo, str
    ):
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
    if _legacy_fence.active():
        return None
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
        resumed = _checkout_setup_snapshot(
            cursor, row, meta, workspace, row["assignee"]
        )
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
    latest = cursor.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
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
        if key not in ("pending_checkout_add", _LEGACY_REVIEW_CAP_CHECKOUT)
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
    latest = cursor.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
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

    if _legacy_fence.active():
        return None, row, False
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
                checkout = _validate_worktree_destination(
                    candidate, task_root, worktree_base
                )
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
                raise ValueError(
                    "primary workspace belongs to a different Git repository"
                )
            workspace = str(checkout)
            if meta.get("operator_pr_hold") is True:
                return workspace, row, False

            conn = cursor.connection
            if conn.in_transaction:
                raise ValueError("workspace adoption requires an idle connection")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if _checkout_repository_link(cursor, board_slug, repo_alias) != link:
                    raise ValueError(
                        "board repository link changed during workspace adoption"
                    )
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


def _checkout_common_repo(workspace_path: str | None) -> Path | None:
    try:
        if not workspace_path or not Path(workspace_path).is_dir():
            return None
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            common_git = Path(result.stdout.strip())
            if common_git.is_absolute():
                return common_git.parent if common_git.name == ".git" else common_git
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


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


@contextmanager
def _native_review_launch(
    cursor,
    db_path,
    task_id,
    execution_id,
    workspace,
    repo,
    publication,
):
    """Keep the checkout fence across the final proof and call to the worker launcher."""
    if publication is None:
        yield
        return
    with ExitStack() as fences:
        try:
            lock = _task_checkout_lock_path(cursor.connection, db_path, task_id)
            if fences.enter_context(_checkout_file_lock(lock)) is None:
                raise ValueError("native review checkout is busy")
            pr_data = _read_pr_response(_view_pr(publication.pr_url, repo))
            if not _matches_native_pr(pr_data, publication, require_open=True):
                raise ValueError("PR is not open at the approved native publication")
            _require_native_review_checkout(repo, Path(workspace), publication)
            row = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if (
                not _spawn_claim_matches(row, "zf-reviewer", execution_id)
                or native_owned(cursor, task_id)
                or _native_review_publication(cursor, row) != publication
                or not _matches_validated_checkout(row["workspace_path"], workspace)
            ):
                raise ValueError("native review checkout claim changed before launch")
        except (
            OSError,
            RuntimeError,
            sqlite3.Error,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            raise WorkerSpawnRejected(str(exc)) from exc
        yield


def _spawn_claim_retry_status(assignee: str, meta: dict[str, Any]) -> str:
    # Only autonomous recovery dispatches an orchestrator from todo. Ordinary
    # orchestrator claims come from triage, including elephant drafting.
    if assignee == "zf-orchestrator" and meta.get("triage_phase") != "recovery":
        return "triage"
    return "todo"


def _park_fenced_native_review(cursor, row, publication, now, detail=None):
    """Park an exact, child-free review attempt without touching its checkout."""
    reason = _legacy_fence.REFUSAL
    if detail and detail != reason:
        reason = f"{reason} {detail}"
    conn = cursor.connection
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not owns_native_review_snapshot(cursor, row, publication):
            return False
        meta = json.loads(row["metadata"] or "{}")
        if row["status"] == "running":
            meta.pop("spawning_at", None)
            meta.pop("worker_execution_id", None)
        meta.update(blocked_reason=reason, blocked_reason_type="stuck")
        task_id = row["id"]
        cursor.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'human', "
            "blocked_reason = ?, metadata = ?, updated_at = ? WHERE id = ?",
            (reason, json.dumps(meta), now, task_id),
        )
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'dispatcher', 'dispatch_refused', ?, ?)",
            (task_id, reason, now),
        )
    return True


def _release_stale_claim(
    cursor,
    task_id,
    now,
    execution_id,
    expected_assignee,
    revert_status="todo",
    allow_assignee_change=False,
    *,
    fenced_claim=None,
    detail=None,
):
    """Release only the exact dispatch claim whose worker was discarded."""
    if fenced_claim is not None:
        return _park_fenced_native_review(cursor, *fenced_claim, now, detail)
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
    reason = _legacy_fence.REFUSAL if _legacy_fence.active() else None
    if reason:
        revert_status = "blocked"
        meta.update(blocked_reason=reason, blocked_reason_type="stuck")
    new_hold = ", assignee = 'human', blocked_reason = ?" if reason else ""
    cursor.execute(
        f"UPDATE tasks SET status = ?, metadata = ?, updated_at = ?{new_hold} "
        "WHERE id = ? AND status = 'running' AND assignee IS ? AND metadata IS ?",
        (
            revert_status,
            json.dumps(meta),
            now,
            *((reason,) if reason else ()),
            task_id,
            row["assignee"],
            row["metadata"],
        ),
    )
    if cursor.rowcount != 1:
        return False
    if reason:
        record_block_reason_change(
            cursor,
            task_id,
            actor="dispatcher",
            now=now,
            previous_status="running",
            previous_reason=None,
            next_status="blocked",
            next_reason=reason,
            action="dispatch_refused",
        )
    return True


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
    *,
    recovered_only=False,
):
    _ensure_superseded_worker_stop_table(cursor)
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        )
        row = cursor.fetchone()
        recovered = _recovered_spawn_matches(row, execution_id)
        if not recovered and (
            recovered_only or not _spawn_claim_matches(row, assignee, execution_id)
        ):
            conn.rollback()
            return False

        meta = json.loads(row["metadata"] or "{}")
        if recovered:
            # Preserve process evidence, not authority to finish the old claim.
            meta.pop("recovered_worker_execution_id", None)
            meta.pop("worker_execution_id", None)
            pending_stop = meta.get("superseded_worker_stop_pending")
            if (
                isinstance(pending_stop, dict)
                and pending_stop.get("worker_execution_id") == execution_id
            ):
                meta.pop("superseded_worker_stop_pending", None)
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
                "updated_at = ? WHERE id = ? AND status IS ? "
                "AND assignee IS ? AND metadata IS ?",
                (
                    pid,
                    now,
                    json.dumps(meta),
                    now,
                    task_id,
                    row["status"],
                    row["assignee"],
                    row["metadata"],
                ),
            )
        except sqlite3.OperationalError:
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? "
                "WHERE id = ? AND status IS ? AND assignee IS ? "
                "AND metadata IS ?",
                (
                    json.dumps(meta),
                    now,
                    task_id,
                    row["status"],
                    row["assignee"],
                    row["metadata"],
                ),
            )
        if cursor.rowcount != 1:
            conn.rollback()
            return False
        cursor.execute(
            "DELETE FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ? AND (state = 'reserved' OR ?)",
            (task_id, execution_id, recovered),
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
        if identity != db_identity or native_owned(cursor, task_id):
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
        original_board if isinstance(original_board, str) and original_board else None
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
    return row["status"] in (
        "running",
        "blocked",
        "todo",
    ) and _occupies_llm_worker_slot(row, db_path)


# A worker spawned for a task that was re-routed before attachment must not be
# interpreted by the normal reaper as the new assignee's worker.
_superseded_worker_quarantine = _runtime_state.superseded_worker_quarantine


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
        for db_identity, quarantined_task_id, _execution_id in _superseded_worker_quarantine
    )


def _workerless_pending_handoff_tasks(
    cursor: sqlite3.Cursor, pending_handoff_ids: set[str], db_path: Path
) -> dict[str, tuple[str, str]]:
    """Return pending running handoffs with no persisted worker evidence."""
    workerless: dict[str, tuple[str, str]] = {}
    for task_id in pending_handoff_ids:
        if native_owned(cursor, task_id):
            continue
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
        task_id = str(row["id"])
        if native_owned(cursor, task_id):
            continue
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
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
                    isinstance(session, dict) and session.get("status") == "ongoing"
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
                    or _has_pending_worker_outcome(meta)
                ):
                    return abort()
                released_meta = dict(meta)
                released_meta.pop("spawning_at", None)
                released_meta.pop("worker_execution_id", None)

                if _legacy_fence.active():
                    return abort()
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
        cursor.execute("ALTER TABLE superseded_worker_stops ADD COLUMN board_slug TEXT")
    if "state" not in columns:
        cursor.execute(
            "ALTER TABLE superseded_worker_stops "
            "ADD COLUMN state TEXT NOT NULL DEFAULT 'quarantined'"
        )
    if "boot_id" not in columns:
        cursor.execute("ALTER TABLE superseded_worker_stops ADD COLUMN boot_id TEXT")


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
        if native_owned(cursor, task_id):
            continue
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
        task_id = str(row["task_id"])
        if native_owned(cursor, task_id):
            continue
        execution_id = row["worker_execution_id"]
        if not isinstance(execution_id, str) or not execution_id:
            uncertain_task_ids.add(task_id)
            continue
        key = (db_identity, task_id, execution_id)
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
        if meta.get(
            "worker_execution_id"
        ) == execution_id and _has_pending_worker_outcome(meta):
            # A worker may record its verdict before its PID has been attached.
            # Hand the exact target back to the reaper, not to a new execution.
            if (
                not current_claim_matches
                or _PENDING_PRECOMMIT_FAILURE in meta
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
            if _legacy_fence.active():
                return False, False
            new_status = (
                _spawn_claim_retry_status(original_assignee, meta)
                if original_assignee is not None
                and normalize_assignee(raw_assignee or "zf-builder")
                == original_assignee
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
        if db_scope != db_identity or native_owned(cursor, task_id):
            continue
        row = cursor.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if _recovered_spawn_matches(row, execution_id):
            if is_signal_safe_target(pid) and _attach_spawned_worker(
                cursor.connection,
                cursor,
                task_id,
                original_assignee,
                execution_id,
                pid,
                None,
                worker_identity,
                now,
                recovered_only=True,
            ):
                _superseded_worker_quarantine.pop(key, None)
            continue  # Recover does not authorize stopping this execution.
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
    _disp = _d()

    reaper_handoff_exclusions = pending_handoff_ids.copy()
    if reaper_handoff_exclusions:
        # Pending outcomes and attached, tokenless legacy packaging workers
        # need the reaper's proof; the handoff cannot stop them itself.
        cursor.execute(
            "SELECT id, status, assignee, worker_pid, metadata FROM tasks "
            "WHERE status IN ('running', 'triage') "
            "AND (metadata LIKE '%pending_worker_transition%' "
            "OR metadata LIKE '%pending_worker_timeout%' "
            f"OR metadata LIKE '%{_PENDING_PRECOMMIT_FAILURE}%' "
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

    reaper_exclusions = reaper_handoff_exclusions | quarantined_task_ids
    rows = cursor.execute(
        "SELECT id FROM tasks WHERE status IN ('running', 'triage')"
    ).fetchall()
    for (row_id,) in rows:
        task_id = str(row_id)
        if native_owned(cursor, task_id):
            reaper_exclusions.add(task_id)

    return _disp.reap_active_workers(
        cursor,
        now,
        db_path=db_path,
        excluded_task_ids=reaper_exclusions,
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


def _previous_worker_group_is_alive(
    task_id: str, metadata: dict[str, Any], worker_pid: int | None, db_path: Path
) -> bool:
    """Reap local children and defer unless all previous worker groups are gone."""
    metadata_pid = metadata.get("worker_pid")
    if any(
        pid is not None and not is_signal_safe_target(pid)
        for pid in (metadata_pid, worker_pid)
    ):
        return True
    if (
        metadata_pid is not None
        and worker_pid is not None
        and metadata_pid != worker_pid
    ):
        return True
    pid = metadata_pid if metadata_pid is not None else worker_pid
    raw_identity = metadata.get("worker_process_identity")
    if pid is None and isinstance(raw_identity, dict):
        pid = raw_identity.get("pid")

    def group_pending(proc, pid, raw_identity):
        if raw_identity is not None:
            identity = _validated_spawn_worker_identity(pid, raw_identity, db_path)
            if identity is None or not _worker_process_group_gone(proc, pid, identity):
                return True
            return not _cleanup_worker_process_state(
                task_id, pid, db_path=db_path, identity=identity
            )
        if pid is None:
            return proc is not None
        if not is_signal_safe_target(pid) or is_process_group_alive(pid):
            return True
        if proc is not None:
            if _active_workers.get(task_id) is not proc:
                return True
            _active_workers.pop(task_id, None)
        return False

    proc = _active_workers.get(task_id)
    if proc is not None:
        if _active_worker_db_identity(proc) not in (None, db_path.resolve()):
            return True
        handle_pid = getattr(proc, "pid", None)
        if not is_signal_safe_target(handle_pid) or proc.poll() is None:
            return True
        registered_identity = get_worker_process_identity(task_id, db_path=db_path)
        if pid is not None and handle_pid != pid:
            if group_pending(proc, handle_pid, registered_identity):
                return True
            proc = None
        else:
            pid = handle_pid
            if raw_identity is None:
                raw_identity = registered_identity
    return group_pending(proc, pid, raw_identity)


def _recovered_spawn_matches(row, execution_id: str | None) -> bool:
    """Check whether Recover re-queued this exact in-flight spawn."""
    if not execution_id or row is None or row["status"] not in ("todo", "triage"):
        return False
    try:
        recovered_meta = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    return (
        isinstance(recovered_meta, dict)
        and recovered_meta.get("recovered_worker_execution_id") == execution_id
    )


# Parks that wait on a person or the arbiter rather than on a parent task.
_DECISION_WAIT_PARK_TYPES = frozenset({"approved", "human-gate", "no-commits", "stuck"})


def _waits_on_a_decision(task_meta: Any, *, status: Any, assignee: Any) -> bool:
    """A blocked task that waits on a decision, not on its parents.

    Step 1 releases a blocked child once its parents are done; a decision-wait
    park had its parents done before it was parked, so that is no release
    signal. The review-cap park, an open fix round and typed decision parks hold.
    """
    if status == "blocked" and str(assignee or "").strip().lower() == "human":
        return True
    if not isinstance(task_meta, dict):
        return False
    if task_meta.get("operator_pr_hold") is True or _OPERATOR_PR_REVIEW in task_meta:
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
    if _legacy_fence.active():
        return set(), set(), 0
    _disp = _d()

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
        if native_owned(cursor, task_id):
            continue
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict) or not meta.get("reviewer_handoff_pending"):
            continue
        if _OPERATOR_PR_REVIEW in meta or meta.get("operator_pr_hold") is True:
            continue  # The PR poll can reconcile a terminal PR, not replay handoff.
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
                            current,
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


def _capture_dispatch_paths() -> _paths._DispatchPaths | None:
    try:
        return _paths._snapshot_dispatch_paths()
    except (OSError, RuntimeError):
        return None


def run_dispatch_cycle(
    db_path: Path | None = None, *, prepare: Callable[[], None] | None = None
) -> dict[str, Any]:
    """Execute a dispatch cycle, preparing the validated board if requested."""
    if (snapshot := _capture_dispatch_paths()) is None:
        return {"ok": False, "message": _HOME_CHANGED}
    worker_on_board = db_path is None
    if db_path is not None:
        try:
            requested_db = snapshot.anchor(db_path)
            resolved_db = requested_db.resolve()
        except (OSError, RuntimeError):
            return {"ok": False, "message": _HOME_CHANGED}
        if not snapshot.home_matches():
            return {"ok": False, "message": _HOME_CHANGED}
        # Profile-local worker locks cannot protect either shared board alias.
        worker_on_board = resolved_db in (snapshot.shared_db, snapshot.database)
        snapshot = snapshot._replace(
            requested_database=requested_db, database=resolved_db
        )
    with _paths._use_dispatch_paths(snapshot):
        if worker_on_board and _is_dispatch_worker():
            return {"ok": True, "skipped": True, "reason": "dispatcher_disabled"}
        if not _runtime_home_matches(snapshot.home):
            return {"ok": False, "message": _HOME_CHANGED}
        validate_zerofactory_db_path(
            snapshot.requested_database, resolved_db=snapshot.database
        )
        if prepare is not None:
            prepare()
        return _run_dispatch_cycle(snapshot.database)


def _run_dispatch_cycle(db_path: Path) -> dict[str, Any]:
    _disp = _d()

    if not db_path.exists():
        return {"ok": False, "message": f"Database not found: {db_path}"}

    unblocked = 0
    promoted = 0
    dispatched = 0
    native_claimed = 0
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
            with ExitStack() as stack:
                pin = None
                if lock_fd is not None and native_dispatch_enabled():
                    connect_existing = partial(
                        sqlite3.connect,
                        f"{db_path.as_uri()}?mode=rw",
                        uri=True,
                        timeout=15.0,
                    )
                    bound_db = open_bound_db(db_path, connect_existing)
                    try:
                        conn, pin = stack.enter_context(bound_db)
                    except NativeDatabaseWatchUnavailable as error:
                        _log.warning(
                            "Skipping native dispatch this cycle; continuing fenced "
                            "dispatch without database watches: %s",
                            error,
                        )
                        conn = stack.enter_context(closing(connect_existing()))
                else:
                    conn = sqlite3.connect(str(db_path), timeout=15.0)
                conn = stack.enter_context(conn)
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.row_factory = sqlite3.Row
                if pin is not None and not conn.in_transaction:
                    native_claimed = tick_native_lane(conn, db_path, pin)
                cursor = conn.cursor()
                legacy_fenced = _legacy_fence.active()
                native_reviews = (
                    _legacy_fence.native_review_tasks(cursor) if legacy_fenced else None
                )
                _load_superseded_worker_stops(cursor, db_path)
                quarantined_verdicts_ready = (
                    set()
                    if legacy_fenced
                    else _retry_superseded_worker_stops(cursor, now, db_path)
                )
                quarantined_task_ids = _quarantined_task_ids(db_path)
                checked_previous_workers: dict[tuple[str, str, int | None], bool] = {}

                def previous_worker_pending(row, meta):
                    task_id = str(row["id"])
                    pid = row["worker_pid"] if "worker_pid" in row.keys() else None
                    snapshot = (task_id, row["metadata"], pid)
                    if snapshot not in checked_previous_workers:
                        checked_previous_workers[snapshot] = (
                            _previous_worker_group_is_alive(task_id, meta, pid, db_path)
                        )
                    return checked_previous_workers[snapshot]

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
                    ) = _recover_pending_reviewer_handoffs(conn, cursor, db_path, now)
                    prs_opened += recovered_handoffs

                # 1. Release satisfied dependencies without invalidating a pending checkout's source.
                cursor.execute("""
                    SELECT * FROM tasks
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
                    task_id = str(row["id"])
                    if legacy_fenced or native_owned(cursor, task_id):
                        continue
                    try:
                        row_meta = json.loads(row["metadata"] or "{}")
                    except (TypeError, ValueError):
                        row_meta = {}
                    if _has_unresolved_worker_evidence(row, row_meta, db_path):
                        continue
                    if (
                        isinstance(row_meta, dict)
                        and "pending_checkout_add" in row_meta
                    ):
                        # Keep the provisioning status binding until its lane can resume it.
                        continue
                    if (
                        _waits_on_a_decision(
                            row_meta, status=row["status"], assignee=row["assignee"]
                        )
                        or _pending_review_builder_route(row, row_meta) is not None
                    ):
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
                    if not _recover_review_checkout_fence(conn, task_id, db_path):
                        continue
                    owns_unblock_transaction = not conn.in_transaction
                    if owns_unblock_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    # Enrollment takes the same writer lock but not the scheduler flock.
                    if native_owned(cursor, task_id):
                        if owns_unblock_transaction:
                            conn.rollback()
                        continue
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
                        if _is_worker_teardown_unconfirmed(exc) or (
                            isinstance(exc, sqlite3.IntegrityError)
                            and str(exc) == _CHECKOUT_FENCE_ERROR
                        ):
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
                pending_handoff_workers = (
                    {}
                    if legacy_fenced
                    else _pending_handoff_workers_outside_running(cursor, db_path)
                )
                running_per_board, running_triage_workers = _legacy_running_counts(
                    cursor, native_reviews
                )
                active_count = max(
                    0,
                    sum(running_per_board.values())
                    - len(workerless_handoffs)
                    + len(pending_handoff_workers),
                )
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(
                        cursor,
                        excluded_task_ids=workerless_handoffs,
                        db_path=db_path,
                        previous_worker_pending=previous_worker_pending,
                        native_reviews=native_reviews,
                    ),
                    db_path=db_path,
                )

                quarantined_rows = _quarantined_worker_rows(cursor, db_path)
                if native_reviews is not None:
                    quarantined_rows = {
                        key: entry
                        for key, entry in quarantined_rows.items()
                        if entry[0] in native_reviews
                    }
                for (
                    _quarantine_key,
                    (
                        quarantined_id,
                        execution_id,
                        quarantined_row,
                        _quarantined_assignee,
                    ),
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
                    (
                        quarantined_id,
                        execution_id,
                        quarantined_row,
                        _quarantined_assignee,
                    ),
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
                    running_triage_workers = (
                        running_triage_workers
                        - sum(
                            assignee in ("zf-orchestrator", "zf-goldfish")
                            for _board_slug, assignee in workerless_handoffs.values()
                        )
                        + sum(
                            assignee in ("zf-orchestrator", "zf-goldfish")
                            for _board_slug, assignee in pending_handoff_workers.values()
                        )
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
                            if quarantined_row[
                                "status"
                            ] == "running" and current_assignee in (
                                "zf-orchestrator",
                                "zf-goldfish",
                            ):
                                running_triage_workers -= 1
                            pending_handoff = pending_handoff_workers.get(
                                quarantined_id
                            )
                            if pending_handoff is not None and pending_handoff[1] in (
                                "zf-orchestrator",
                                "zf-goldfish",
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
                        if native_owned(cursor, task_id):
                            continue
                        if native_reviews is not None and (
                            task_id not in native_reviews
                            or row["assignee"] != "zf-reviewer"
                        ):
                            log_step_state(
                                "dispatch", task_id, "deferred", _legacy_fence.REFUSAL
                            )
                            continue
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
                        if (
                            not legacy_fenced
                            and row["pr_url"]
                            and not _recover_review_checkout_fence(
                                conn, task_id, db_path
                            )
                        ):
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "checkout refresh in progress",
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
                        try:
                            cand_meta = json.loads(row["metadata"] or "{}")
                        except (TypeError, ValueError):
                            continue
                        if (
                            not isinstance(cand_meta, dict)
                            or cand_meta.get("operator_pr_hold") is True
                            or _OPERATOR_PR_REVIEW in cand_meta
                            or _has_pending_worker_outcome(cand_meta)
                        ):
                            continue
                        pending_checkout = cand_meta.get("pending_checkout_add")
                        if (
                            isinstance(pending_checkout, dict)
                            and pending_checkout.get("purpose") == "pr_conflict"
                        ):
                            continue  # Only the PR conflict handler owns this attempt.
                        if _pending_review_builder_route(row, cand_meta) is not None:
                            continue
                        if legacy_fenced and (
                            row["worker_pid"] is not None
                            or row["started_at"] is not None
                            or _has_unresolved_worker_evidence(row, cand_meta, db_path)
                            or _has_registered_worker_for_db(task_id, db_path)
                        ):
                            continue
                        if previous_worker_pending(row, cand_meta):
                            log_step_state(
                                "dispatch",
                                task_id,
                                "deferred",
                                "previous worker process group is not confirmed gone",
                            )
                            continue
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

                        native_review = None
                        if assignee == "zf-reviewer":
                            try:
                                native_review = _native_review_publication(cursor, row)
                            except (sqlite3.Error, ValueError) as exc:
                                log_step_state(
                                    "dispatch", task_id, "deferred", str(exc)
                                )
                                continue
                        fresh_review = None
                        if legacy_fenced:
                            if native_review is None:
                                continue
                            fresh_review = _legacy_fence.FreshNativeReview(
                                task_id, native_review
                            )
                        fresh_review_arg = (
                            {"_fresh_review": fresh_review}
                            if fresh_review is not None
                            else {}
                        )
                        needs_fresh_checkout = _LEGACY_REVIEW_CAP_CHECKOUT in cand_meta
                        if fresh_review is None and _PENDING_CHECKOUT_ADD in cand_meta:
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
                            fresh_review is not None
                            or needs_fresh_checkout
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
                                **fresh_review_arg,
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
                            elif needs_fresh_checkout or native_review is not None:
                                detail = fresh_review.refusal if fresh_review else None
                                if detail:
                                    _park_fenced_native_review(
                                        cursor, row, native_review, now, detail
                                    )
                                continue
                            else:
                                # A failed add can still create the old path. Only
                                # a successful setup can make that path usable.
                                workspace_path = None

                        repo_for_task = None
                        if (
                            workspace_path
                            and Path(workspace_path).exists()
                            and (
                                native_review is not None
                                or not os.environ.get("ZEROFACTORY_SKIP_GIT")
                            )
                        ):
                            repo_for_task, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "dispatch"
                            )
                            if failed and fresh_review is None:
                                continue
                            workspace_path = _safe_task_workspace_path(
                                workspace_path,
                                board_slug,
                                task_id,
                                repo_for_task,
                                "dispatch",
                            )
                            if not workspace_path and fresh_review is None:
                                continue
                        if native_review is not None:
                            try:
                                if repo_for_task is None or not workspace_path:
                                    raise ValueError(
                                        "native publication has no reviewer checkout"
                                    )
                                _require_native_review_checkout(
                                    repo_for_task, Path(workspace_path), native_review
                                )
                            except (
                                OSError,
                                RuntimeError,
                                subprocess.SubprocessError,
                                ValueError,
                            ) as exc:
                                if fresh_review is not None:
                                    _park_fenced_native_review(
                                        cursor,
                                        row,
                                        native_review,
                                        now,
                                        "Cannot verify the exact fresh native checkout",
                                    )
                                else:
                                    log_step_state(
                                        "dispatch", task_id, "deferred", str(exc)
                                    )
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

                        # Snapshot the same row whose previous worker we checked.
                        if (
                            meta.get("last_recovered_at") is not None
                            or meta.get("worker_pid") is not None
                            or (
                                "worker_pid" in row.keys()
                                and row["worker_pid"] is not None
                            )
                        ):
                            _disp._mark_task_session_ended(meta, now, "lost")
                            for key in (
                                "worker_pid",
                                "worker_process_identity",
                                "session_id",
                                "started_at",
                                "spawning_at",
                                "recovered_worker_execution_id",
                            ):
                                meta.pop(key, None)

                        # Atomic claim to prevent double-dispatch across processes
                        task_orig_status = (
                            str(row["status"]) if "status" in row.keys() else "todo"
                        )
                        target_dispatch_status = "running"
                        if (
                            task_orig_status == "triage"
                            and assignee == "zf-orchestrator"
                            and meta.get("triage_phase") != "recovery"
                        ):
                            if _paths.should_draft_egm(meta):
                                meta["egm"] = True
                                meta["triage_phase"] = "elephant_drafting"
                                meta.pop("egm_draft_saved", None)
                            else:
                                meta["egm"] = False
                                meta.pop("triage_phase", None)
                        elif assignee == "zf-goldfish":
                            meta["egm"] = True
                            meta["triage_phase"] = "goldfish_auditing"
                        meta.pop("legacy_packaging_worker_detached", None)
                        if assignee == "zf-reviewer":
                            meta.pop("pending_review_builder_route", None)
                        execution_id = uuid.uuid4().hex
                        meta["worker_execution_id"] = execution_id

                        where, expected = _review_poll_snapshot(row)
                        clear_worker_columns = "".join(
                            f", {column} = NULL"
                            for column in ("worker_pid", "started_at")
                            if column in row.keys()
                        )
                        if fresh_review is not None:
                            conn.execute("BEGIN IMMEDIATE")
                            if not owns_native_review_snapshot(
                                cursor, row, native_review
                            ):
                                conn.rollback()
                                continue
                        returning = "RETURNING *" if fresh_review is not None else ""
                        cursor.execute(
                            f"""
                            UPDATE tasks
                            SET status = ?, updated_at = ?, metadata = ?{clear_worker_columns}
                            WHERE {where}
                            AND NOT EXISTS (
                                SELECT 1 FROM task_links tl
                                JOIN tasks parent ON parent.id = tl.parent_id
                                WHERE tl.child_id = tasks.id
                                AND (tl.link_type = 'blocks' OR tl.link_type IS NULL)
                                AND parent.status != 'done'
                            )
                            {returning}
                            """,
                            (
                                target_dispatch_status,
                                now,
                                json.dumps({**meta, "spawning_at": now}),
                                *expected,
                            ),
                        )
                        fenced_claim = (
                            (cursor.fetchone(), native_review) if returning else None
                        )
                        if cursor.rowcount == 0:
                            if fresh_review is not None:
                                conn.rollback()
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
                            if fresh_review is not None:
                                _park_fenced_native_review(
                                    cursor,
                                    row,
                                    native_review,
                                    now,
                                    "Cannot reserve the exact native reviewer dispatch claim",
                                )
                            continue
                        _superseded_worker_quarantine[
                            (_database_identity(db_path), task_id, execution_id)
                        ] = (0, None, execution_id, assignee, original_board)

                        conn.commit()

                        try:
                            with _native_review_launch(
                                cursor,
                                db_path,
                                task_id,
                                execution_id,
                                workspace_path,
                                repo_for_task,
                                native_review,
                            ):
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
                                    **(
                                        {"native_review": native_review}
                                        if native_review is not None
                                        else {}
                                    ),
                                    **fresh_review_arg,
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
                                        and Path(proc_db_path).expanduser().resolve()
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
                                    (
                                        _database_identity(db_path),
                                        task_id,
                                        execution_id,
                                    ),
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
                                fenced_claim=fenced_claim,
                                detail=str(e) if fenced_claim is not None else None,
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
                                        Path(identity["db_path"]).expanduser().resolve()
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
                                        fenced_claim=fenced_claim,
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
                                    (
                                        _database_identity(db_path),
                                        task_id,
                                        execution_id,
                                    ),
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
                                        (
                                            _database_identity(db_path),
                                            task_id,
                                            execution_id,
                                        ),
                                        None,
                                    )
                                else:
                                    count_quarantined_worker(
                                        board_key, is_triage_worker
                                    )
                            else:
                                _remove_superseded_worker_stop_ledger(
                                    cursor, task_id, execution_id
                                )
                                _superseded_worker_quarantine.pop(
                                    (
                                        _database_identity(db_path),
                                        task_id,
                                        execution_id,
                                    ),
                                    None,
                                )
                                _release_stale_claim(
                                    cursor,
                                    task_id,
                                    now,
                                    execution_id,
                                    assignee,
                                    allow_assignee_change=True,
                                    fenced_claim=fenced_claim,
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
                    display_db_identity = _database_identity(db_path)
                    display_queue_budget = _DisplayQueueProbeBudget(
                        _display_queue_probe_waiting.get(display_db_identity)
                    )
                    cursor.execute("""
                        SELECT * FROM tasks
                        WHERE (status != 'done' AND pr_url IS NOT NULL AND pr_url != '')
                           OR (status = 'blocked' AND assignee NOT IN ('zf-reviewer', 'human', 'zf-orchestrator'))
                           OR (status = 'running' AND metadata LIKE '%"awaiting_pr": true%')
                           OR (status = 'done' AND (workspace_path IS NOT NULL
                               OR metadata LIKE '%"close_pr": true%'
                               OR metadata LIKE '%"close_pr": {%'
                               OR metadata LIKE '%"terminal_pr_cleanup": {%'
                               OR metadata LIKE '%"pending_checkout_add"%'))
                    """)
                    for row in cursor.fetchall():
                        # A preceding candidate may have recorded a local
                        # outcome. Close that writer before the next poll.
                        if conn.in_transaction:
                            conn.commit()
                        task_id = str(row["id"])
                        if native_owned(cursor, task_id):
                            continue
                        if legacy_fenced:
                            _observe_fenced_pr(cursor, row, db_path, now)
                            continue
                        if task_id in pending_handoff_attempted:
                            continue
                        if (
                            task_id in quarantined_task_ids
                            or task_id in _quarantined_task_ids(db_path)
                        ):
                            quarantined_task_ids.add(task_id)
                            log_step_state(
                                "package",
                                task_id,
                                "deferred",
                                "a superseded worker stop is still unconfirmed",
                            )
                            continue
                        conn.commit()
                        if not _owns_committed_snapshot(
                            conn, *_review_poll_snapshot(row)
                        ):
                            continue

                        title = row["title"]
                        assignee = row["assignee"]
                        status = row["status"]
                        # Triage and orchestrator tasks must never be routed to reviewer or PR generation
                        if (
                            (
                                assignee
                                in (
                                    "zf-reviewer",
                                    "human",
                                    "zf-orchestrator",
                                )
                                or status == "triage"
                            )
                            and status != "done"
                            and not row["pr_url"]
                        ):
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
                        if (
                            status in ("todo", "triage")
                            and isinstance(meta, dict)
                            and meta.get("last_recovered_at") is not None
                            and previous_worker_pending(row, meta)
                        ):
                            continue  # PR reconciliation must not stop the recovered worker.
                        # An interrupted checkout refresh can leave a replacement
                        # on disk before its path is published. Recover its fence
                        # before discovery attempts to repair the task row.
                        if not _recover_review_checkout_fence(conn, task_id, db_path):
                            log_step_state(
                                "package",
                                task_id,
                                "deferred",
                                "checkout refresh in progress",
                            )
                            continue
                        if (
                            "pending_review_park_cleanup" in meta
                            and "pending_checkout_add" not in meta
                        ):
                            # The old intent had no stable PR node or exact
                            # worktree inventory. Do not upgrade its authority
                            # by discovering or inventorying today's checkout.
                            conn.commit()
                            terminal_intent = meta.get("terminal_pr_cleanup")
                            meta = dict(meta, terminal_pr_cleanup=False)
                            legacy = meta["pending_review_park_cleanup"]
                            owner = (
                                legacy.get("owner")
                                if isinstance(legacy, dict)
                                else None
                            )
                            legacy_pr = (
                                owner.get("pr_url") if isinstance(owner, dict) else None
                            )
                            legacy_task = (
                                owner.get("task") if isinstance(owner, dict) else None
                            )
                            legacy_park_pr = None
                            if (
                                status == "blocked"
                                and assignee == "human"
                                and _github_pr_identity(legacy_pr) is not None
                                and isinstance(legacy_task, dict)
                                and legacy_task.get("pr_url") == row["pr_url"]
                            ):
                                legacy_park_pr = legacy_pr
                            if (
                                meta.get("close_pr") is True
                                and isinstance(terminal_intent, dict)
                                and terminal_intent.get("manual") is True
                            ):
                                owner = terminal_intent.get("owner")
                                meta["close_pr"] = {
                                    "pr_url": owner.get("pr_url")
                                    if isinstance(owner, dict)
                                    else None,
                                }
                            with conn:
                                retired = _persist_review_park(
                                    cursor,
                                    row,
                                    meta,
                                    now,
                                    metadata_only=True,
                                    retire_park_cleanup=True,
                                    legacy_park_binding={
                                        "pr_url": legacy_park_pr,
                                        "row_pr_url": row["pr_url"],
                                    },
                                )
                            if retired is None:
                                continue
                            row = dict(row, metadata=json.dumps(meta), updated_at=now)
                        if status == "done" and "pending_checkout_add" not in meta:
                            conn.commit()
                            _finalize_terminal_done(cursor, row, meta, repo_alias, now)
                            continue

                        operator_hold = meta.get(
                            "operator_pr_hold"
                        ) is True or _legacy_operator_review_hold(
                            cursor, task_id, row, meta
                        )
                        operator_review = _OPERATOR_PR_REVIEW in meta
                        if isinstance(meta, dict) and "pending_checkout_add" in meta:
                            pending_checkout = meta["pending_checkout_add"]
                            if (
                                isinstance(pending_checkout, dict)
                                and pending_checkout.get("purpose") == "pr_conflict"
                            ):
                                if operator_hold:
                                    continue
                                try:
                                    repo_path, binding = _resolve_conflict_repository(
                                        _disp, cursor, row
                                    )
                                    if _journaled_conflict_repository(
                                        pending_checkout
                                    ) != str(repo_path):
                                        raise ValueError(
                                            "journaled repository does not match the bound primary"
                                        )
                                except (
                                    OSError,
                                    sqlite3.Error,
                                    subprocess.SubprocessError,
                                    ValueError,
                                ) as exc:
                                    log_step_state(
                                        "pr_conflict", task_id, "deferred", str(exc)
                                    )
                                    continue
                                validated_workspace = None
                                if workspace_path and Path(workspace_path).exists():
                                    validated_workspace = _safe_task_workspace_path(
                                        workspace_path,
                                        board_slug,
                                        task_id,
                                        repo_path,
                                        "package",
                                    )
                                _disp._handle_pr_conflict_from_github(
                                    cursor,
                                    task_id,
                                    title,
                                    validated_workspace,
                                    repo_path,
                                    tenant,
                                    db_path,
                                    board_slug,
                                    now,
                                    expected_task=row,
                                    expected_repository=binding,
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
                        # Only the fenced review handoff may publish a replacement.
                        review_checkout_pinned = (
                            operator_hold
                            or operator_review
                            or _pending_arbitration_fix(row, meta) is not None
                            or _pending_review_builder_route(row, meta) is not None
                            or _LEGACY_REVIEW_CAP_CHECKOUT in meta
                            or "pr_conflict_checkout_journal" in meta
                            or "review_fix_checkout_journal" in meta
                            or _cap_arb.is_arbitration_park(
                                meta, status=status, assignee=assignee
                            )
                            or (
                                status == "blocked"
                                and assignee == "human"
                                and (
                                    isinstance(meta.get("review_park_cleanup"), dict)
                                    or meta.get("terminal_pr_cleanup") is False
                                    or meta.get("blocked_reason_type") == "approved"
                                    or (
                                        not workspace_path
                                        and meta.get("review_cap_reached")
                                    )
                                )
                            )
                        )
                        if not review_checkout_pinned and (
                            not workspace_path or not Path(workspace_path).exists()
                        ):
                            repo_for_task, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "package"
                            )
                            if failed:
                                continue
                            try:
                                workspace_path, row, siblings_remain = (
                                    _recover_package_workspace(
                                        _disp,
                                        cursor,
                                        row,
                                        meta,
                                        db_path,
                                        repo_for_task,
                                        repo_alias,
                                    )
                                )
                            except (
                                OSError,
                                sqlite3.Error,
                                subprocess.SubprocessError,
                                ValueError,
                            ) as exc:
                                log_step_state("package", task_id, "deferred", str(exc))
                                continue
                        else:
                            # A path from an older row can become visible while
                            # another scheduler is still provisioning it.
                            try:
                                fence = _task_checkout_lock_path(conn, db_path, task_id)
                                with _checkout_file_lock(fence) as fd:
                                    if fd is None:
                                        raise ValueError(
                                            "task checkout setup is in progress"
                                        )
                                    _require_package_checkout_owner(cursor, row)
                            except (OSError, ValueError) as exc:
                                log_step_state("package", task_id, "deferred", str(exc))
                                continue

                        if workspace_path and (
                            review_checkout_pinned or Path(workspace_path).exists()
                        ):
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
                            if not workspace_path and not review_checkout_pinned:
                                continue

                        repo_path = (
                            None
                            if _LEGACY_REVIEW_CAP_CHECKOUT in meta
                            else _checkout_common_repo(workspace_path)
                        )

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

                        if (
                            isinstance(meta.get("pr_conflict_checkout_journal"), dict)
                            and workspace_path
                            and not os.path.lexists(workspace_path)
                            and not operator_hold
                            and not operator_review
                        ):
                            repaired = _repair_conflict_checkout_path(
                                cursor,
                                row,
                                meta,
                                repo_path,
                                db_path,
                            )
                            if repaired is not None:
                                row, meta = repaired
                                workspace_path = row["workspace_path"]

                        # Siblings cannot authorize routing or packaging for a missing primary.
                        if (
                            siblings_remain
                            or operator_hold
                            or _LEGACY_REVIEW_CAP_CHECKOUT in meta
                            or (
                                status == "blocked"
                                and assignee == "human"
                                and meta.get("reviewer_handoff_pending")
                            )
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
                                    display_queue_budget=display_queue_budget,
                                )
                            continue

                        if (
                            not operator_review
                            and meta.get("reviewer_handoff_pending")
                            and row["pr_url"]
                        ):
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
                                display_queue_budget=display_queue_budget,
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

                            # The reaper guard sits at this worktree-mutating
                            # packaging entry, not before the linked-PR poll
                            # above: a running reviewer or builder on an
                            # existing PR must still reconcile an externally
                            # merged or closed PR while its worker is active.
                            # Recover deliberately leaves
                            # reviewer_handoff_worker_stop_unconfirmed for
                            # packaging to consume, so that state does not
                            # defer here.
                            if (
                                status == "running"
                                and meta.get("reviewer_handoff_worker_stop_unconfirmed")
                                is not True
                                and _has_unresolved_worker_evidence(row, meta, db_path)
                            ):
                                log_step_state(
                                    "package",
                                    task_id,
                                    "deferred",
                                    "waiting for the reaper to reconcile the active worker before packaging",
                                )
                                continue

                            if not workspace_path or not Path(workspace_path).exists():
                                if _has_unresolved_worker_evidence(row, meta, db_path):
                                    log_step_state(
                                        "package",
                                        task_id,
                                        "deferred",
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

                    if waiting := display_queue_budget.next_waiting():
                        _display_queue_probe_waiting[display_db_identity] = waiting
                    else:
                        _display_queue_probe_waiting.pop(display_db_identity, None)

                # 4. Capacity-driven / Idle Improvement Scanner Check
                _disp.reap_active_scanners(db_path=db_path)
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(
                        cursor,
                        db_path=db_path,
                        previous_worker_pending=previous_worker_pending,
                    ),
                    db_path=db_path,
                )
                scanner_pending_handoff_workers = (
                    _pending_handoff_workers_outside_running(cursor, db_path)
                )
                scanner_quarantined_rows = _quarantined_worker_rows(cursor, db_path)
                for (
                    _quarantine_key,
                    (
                        quarantined_id,
                        execution_id,
                        quarantined_row,
                        _quarantined_assignee,
                    ),
                ) in scanner_quarantined_rows.items():
                    if not _quarantined_worker_is_counted_for_llm(
                        quarantined_row,
                        db_path,
                        execution_id,
                    ):
                        llm_workers += 1

                running_per_board, _ = _legacy_running_counts(cursor)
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
                    (
                        quarantined_id,
                        execution_id,
                        quarantined_row,
                        _quarantined_assignee,
                    ),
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
                    if legacy_fenced or not todo_count_query_succeeded:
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
                                            if hasattr(_disp, "get_active_scanner_pids")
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

            result = {
                "ok": True,
                "unblocked": unblocked,
                "promoted": promoted,
                "dispatched": dispatched,
                "reaped": reaped,
                "prs_opened": prs_opened,
                "scans_triggered": scans_triggered,
                "message": f"Dispatch cycle complete: {cycle_summary}.",
            }
            if native_claimed:
                result["native_claimed"] = native_claimed
            return result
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
            _pipeline.sweep_retired_packaging_pointers()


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
    if _github_pr_identity(pr_url) is None:
        return None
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
    state["request_pr_url"] = pr_url
    state["request_row_pr_url"] = row["pr_url"]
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


def _review_builder_route_source(row: sqlite3.Row | dict[str, Any]) -> list:
    columns = (
        "status",
        "assignee",
        "pr_url",
        "blocked_reason",
        "workspace_path",
        "workspace_kind",
        "branch_name",
        "board_slug",
        "repo_alias",
        "tenant",
        "created_at",
    )
    return [row[column] if column in row.keys() else None for column in columns]


def _pending_review_builder_route(row, meta: dict[str, Any]) -> dict[str, Any] | None:
    pending = meta.get("pending_review_builder_route")
    if isinstance(pending, dict) and pending.get(
        "source"
    ) == _review_builder_route_source(row):
        return pending
    return None


def _pending_arbitration_fix(row, meta: dict[str, Any]) -> dict[str, Any] | None:
    state = _cap_arb.state_of(meta)
    if (
        state.get("status") == _cap_arb.STATUS_FIX_REQUESTED
        and "decision_pr_url" in state
        and not state.get("fix_round_closed_at")
        and _cap_arb.is_review_cap_park(
            meta, status=row["status"], assignee=row["assignee"]
        )
    ):
        return state
    return None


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


_CHECKOUT_FENCE_ERROR = "task checkout refresh in progress"


@contextmanager
def _review_checkout_fence(
    conn: sqlite3.Connection,
    task_id: str,
    db_path: Path,
    snapshot: tuple[str, tuple] | None,
    *,
    native_runner_locked: bool = False,
):
    """Exclude task updates while Git runs, without retaining a SQLite writer.

    A committed row protects against writers that don't know about this
    protocol. Its stable file lock permits recovery after a dispatcher dies;
    a removing Git process retains that lock until it stops touching files.
    Native publication must also hold the native runner lock before recovering
    or acquiring its fence. A null snapshot means recover without acquiring.
    """
    from .worktree import _checkout_file_lock, _task_checkout_lock_path

    if conn.in_transaction:
        yield None
        return

    with _checkout_file_lock(_task_checkout_lock_path(conn, db_path, task_id)) as fd:
        if fd is None:
            yield None
            return

        conn.execute("BEGIN IMMEDIATE")
        with conn:
            matches_owner = native_owned(conn.cursor(), task_id) == native_runner_locked
            acquired = False
            if matches_owner:
                if snapshot is not None:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS zf_checkout_fences (task_id TEXT PRIMARY KEY)"
                    )
                    for event, predicate in (
                        ("update", "task_id IN (OLD.id, NEW.id)"),
                        ("delete", "task_id = OLD.id"),
                        ("insert", "task_id = NEW.id"),
                    ):
                        conn.execute(
                            f"CREATE TRIGGER IF NOT EXISTS zf_checkout_fence_{event} "
                            f"BEFORE {event} ON tasks WHEN EXISTS "
                            f"(SELECT 1 FROM zf_checkout_fences WHERE {predicate}) "
                            f"BEGIN SELECT RAISE(ABORT, '{_CHECKOUT_FENCE_ERROR}'); END"
                        )
                conn.execute(
                    "DELETE FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
                )
                if snapshot is not None:
                    where, expected = snapshot
                    acquired = (
                        conn.execute(
                            "INSERT INTO zf_checkout_fences (task_id) "
                            f"SELECT id FROM tasks WHERE id = ? AND ({where})",
                            (task_id, *expected),
                        ).rowcount
                        == 1
                    )
        if not matches_owner:
            yield None
            return
        try:
            yield fd if acquired or snapshot is None else None
        finally:
            if acquired:
                if conn.in_transaction:
                    raise RuntimeError(
                        "checkout fence release requires a committed connection"
                    )
                with conn:
                    if native_runner_locked:
                        # A committed native handoff already removed its fence.
                        # Leave any successor legacy fence alone.
                        conn.execute(
                            "DELETE FROM zf_checkout_fences WHERE task_id = ? "
                            "AND EXISTS (SELECT 1 FROM main.native_jobs WHERE task_id = ?)",
                            (task_id, task_id),
                        )
                    else:
                        conn.execute(
                            "DELETE FROM zf_checkout_fences WHERE task_id = ?",
                            (task_id,),
                        )


def _recover_review_checkout_fence(
    conn: sqlite3.Connection, task_id: str, db_path: Path
) -> bool:
    try:
        outstanding = conn.execute(
            "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: zf_checkout_fences":
            raise
        return True
    if outstanding is None:
        return True
    with _review_checkout_fence(conn, task_id, db_path, None) as fd:
        return fd is not None


def _repair_conflict_checkout_path(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    repo_path: Path,
    db_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Publish a proven replacement for an absent legacy path without routing it."""
    if _legacy_fence.active():
        return None
    from .worktree import _active_review_journal_binding, _active_review_journal_source
    from .worktree_provision import CheckoutAddIntent, load_checkout_add

    conn = cursor.connection
    task_id = str(row["id"])
    previous = row["workspace_path"]
    where, expected = _review_poll_snapshot(row)
    with _review_checkout_fence(conn, task_id, db_path, (where, expected)) as fd:
        if (
            fd is None
            or not previous
            or os.path.lexists(previous)
            or _has_unresolved_worker_evidence(row, meta, db_path)
            or _has_registered_worker_for_db(task_id, db_path.resolve())
        ):
            return None
        source = _active_review_journal_source(cursor, row, meta, repo_path, fix=False)
        if source is None or source.get("workspace") != previous:
            return None
        try:
            intent = CheckoutAddIntent(**source["checkout_add"])
        except (KeyError, TypeError):
            return None
        if (
            intent.repo != str(repo_path.resolve())
            or intent.branch_ref != f"refs/heads/task/{task_id}"
            or _safe_task_workspace_path(
                intent.checkout, row["board_slug"], task_id, repo_path, "package"
            )
            != intent.checkout
        ):
            return None
        proof = load_checkout_add(intent)
        if proof is None or proof.locked or os.path.lexists(previous):
            return None
        repaired_row = dict(row, workspace_path=intent.checkout)
        key = "pr_conflict_checkout_journal"
        repaired_meta = dict(meta)
        repaired_meta[key] = dict(
            meta[key], binding=_active_review_journal_binding(repaired_row)
        )
        encoded = json.dumps(repaired_meta)
        # Keep the same file lock and SQLite writer while exchanging the fenced
        # row's path and journal binding. The old inventory remains unchanged.
        with conn:
            cursor.execute(
                "DELETE FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
            )
            changed = cursor.execute(
                f"UPDATE tasks SET workspace_path = ?, metadata = ? WHERE {where}",
                (intent.checkout, encoded, *expected),
            ).rowcount
            if changed != 1:
                conn.rollback()
                return None
            cursor.execute(
                "INSERT INTO zf_checkout_fences (task_id) VALUES (?)", (task_id,)
            )
        return dict(repaired_row, metadata=encoded), repaired_meta


def _terminal_checkout_owner(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Persist ownership, not the row revision, across cleanup attempts."""
    return {
        key: row[key]
        for key in (
            "pr_url",
            "workspace_path",
            "assignee",
            "branch_name",
            "board_slug",
            "repo_alias",
            "tenant",
            "created_at",
        )
        if key in row.keys()
    }


def _owns_terminal_pr_checkout(
    row: sqlite3.Row | dict[str, Any], pending: object
) -> bool:
    return isinstance(pending, dict) and pending.get(
        "owner"
    ) == _terminal_checkout_owner(row)


def _github_pr_identity(pr_url: object) -> tuple[str, str, int] | None:
    if not isinstance(pr_url, str):
        return None
    match = re.fullmatch(
        r"(?i:https://github\.com)/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)"
        r"(?:/checks|/commits(?:/[0-9a-fA-F]{7,40})?"
        r"|/(?:files|changes)(?:/[0-9a-fA-F]{7,40}(?:\.\.(?:[0-9a-fA-F]{7,40}|HEAD))?)?)?"
        r"/?(?:\?[^\x00-\x20\x7f\\#]*)?(?:#[^\x00-\x20\x7f\\#]*)?",
        pr_url,
        flags=re.ASCII,
    )
    if match is None:
        return None
    owner, repo, number = match.groups()
    if repo in (".", ".."):
        return None
    try:
        pr_number = int(number)
    except ValueError:
        return None
    return (owner.lower(), repo.lower(), pr_number) if pr_number > 0 else None


def _matches_renamed_pr(
    requested: tuple[str, str, int],
    observed: tuple[str, str, int] | None,
    pr_id: object,
    repo_path: Path | None,
) -> bool:
    """Prove a changed pin URL by resolving the original PR on GitHub."""
    owner, repo, number = requested
    if (
        observed is None
        or observed[2] != number
        or not isinstance(pr_id, str)
        or not pr_id
    ):
        return False
    query = """
        query($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo, followRenames: true) {
            pullRequest(number: $number) { id url }
          }
        }
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                "graphql",
                "--hostname",
                "github.com",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
                "-F",
                f"number={number}",
            ],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return False
        response = json.loads(result.stdout)
        if "errors" in response:
            return False
        pr = response["data"]["repository"]["pullRequest"]
        return pr["id"] == pr_id and _github_pr_identity(pr["url"]) == observed
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        _log.debug("Unable to verify renamed PR pin: %s", exc)
        return False


def _terminal_branch_lease(
    task_id: str, pr_url: object, pr_data: dict
) -> dict[str, str] | None:
    """Read a same-repository task ref from the exact PR's GitHub response."""
    identity = _github_pr_identity(pr_url)
    if identity is None or identity != _github_pr_identity(pr_data.get("url")):
        return None
    head = pr_data.get("headRefOid")
    head_repo = pr_data.get("headRepository")
    repo_id = head_repo.get("id") if isinstance(head_repo, dict) else None
    if (
        pr_data.get("isCrossRepository") is not False
        or pr_data.get("headRefName") != f"task/{task_id}"
        or not isinstance(repo_id, str)
        or not repo_id.strip()
        or not isinstance(head, str)
        or not re.fullmatch(r"[0-9a-f]{40}", head)
    ):
        return None
    owner, repo, _ = identity
    return {
        "remote": f"https://github.com/{owner}/{repo}.git",
        "head": head,
        "repo_id": repo_id,
    }


def _view_pr(ref: str, repo_path: Path | None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "gh",
            "pr",
            "view",
            ref,
            "--json",
            "id,reviewDecision,state,url,mergeable,headRefOid,headRefName,baseRefName,"
            "isCrossRepository,headRepository,reviews,updatedAt,mergeStateStatus,isDraft",
        ],
        capture_output=True,
        text=True,
        cwd=str(repo_path) if repo_path is not None else None,
        timeout=10,
    )


def _read_pr_response(result: subprocess.CompletedProcess[str]) -> dict | None:
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return None
        if isinstance(data, dict):
            return data
    return None


def _matches_native_pr(pr_data, publication, *, require_open: bool = False) -> bool:
    return (
        pr_data is not None
        and pr_data.get("state")
        in (("OPEN",) if require_open else ("OPEN", "MERGED", "CLOSED"))
        and pr_data.get("url") == publication.pr_url
        and pr_data.get("headRefOid") == publication.head
        and pr_data.get("headRefName") == publication.branch
        and pr_data.get("baseRefName") == publication.target
        and pr_data.get("isCrossRepository") is False
    )


def _read_pr_for_branch_cleanup(pr_url: str, repo_path: Path | None) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--json",
                "url,state,headRefOid,headRefName,isCrossRepository,headRepository,id",
            ],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _log.debug("Unable to read PR head for terminal branch cleanup: %s", exc)
    return {}


def _delete_terminal_pr_branch(
    task_id: str,
    pr_url: object,
    lease: object,
    repo_path: Path | None,
    fd: int,
) -> bool:
    """Return whether the original lease can be retired without another attempt."""
    from .github_pr import _terminal_branch_unused
    from .git_ops import _push_terminal_pr_branch_deletion, _terminal_pr_push_url

    if not isinstance(lease, dict):
        return True
    identity = _github_pr_identity(pr_url)
    if identity is None:
        return True
    owner, repo, _ = identity
    canonical, head = lease.get("remote"), lease.get("head")
    repo_id = lease.get("repo_id")
    if not isinstance(repo_id, str) or not repo_id.strip():
        # A legacy lease cannot acquire the identity of today's slug occupant.
        return True
    if canonical != f"https://github.com/{owner}/{repo}.git" or not isinstance(
        head, str
    ):
        return True
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return True
    if repo_path is None or not repo_path.is_dir():
        return False
    ref = f"refs/heads/task/{task_id}"
    env = git_subprocess_env()
    remote = _terminal_pr_push_url(owner, repo, canonical, repo_path, env)
    unused = _terminal_branch_unused(owner, repo, repo_id, ref, head, repo_path)
    if unused is False:
        log_step_state(
            "done.cleanup",
            task_id,
            "skip",
            "repository changed or PR head is absent, stale, or in use",
        )
        return True
    if unused is True and _push_terminal_pr_branch_deletion(
        remote, ref, head, repo_path, fd, env
    ):
        return True
    log_step_state(
        "done.cleanup", task_id, "deferred", "Leased branch deletion not confirmed"
    )
    return False


def _capture_terminal_worktrees(
    workspace_path: str,
    repo_path: Path,
    board_slug: str | None,
    task_id: str,
) -> dict[str, Any]:
    from .worktree import _TerminalInventoryInconclusive, _terminal_worktree_inventory

    try:
        inventory = _terminal_worktree_inventory(
            workspace_path, repo_path, board_slug, task_id
        )
    except _TerminalInventoryInconclusive as exc:
        log_step_state("done.cleanup", task_id, "deferred", str(exc))
        if exc.candidates is not None:
            return {"worktree_candidates": exc.candidates}
        return {"worktree_capture_lost": True}
    return {"worktree_inventory": inventory}


def _resume_terminal_worktree_capture(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    db_path: Path,
    key: str,
    workspace_path: str,
    repo_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Complete the original inventory before authorizing any checkout removal."""
    from .worktree import _TerminalInventoryInconclusive, _terminal_worktree_inventory

    pending = meta[key]
    snapshot = _review_poll_snapshot(row)
    with _review_checkout_fence(
        cursor.connection, str(row["id"]), db_path, snapshot
    ) as fd:
        if fd is None:
            return None
        try:
            inventory = _terminal_worktree_inventory(
                workspace_path,
                repo_path,
                pending["owner"].get("board_slug"),
                str(row["id"]),
                expected_candidates=pending["worktree_candidates"],
            )
        except _TerminalInventoryInconclusive as exc:
            log_step_state("done.cleanup", str(row["id"]), "deferred", str(exc))
            return None
    updated = dict(pending)
    # A displaced park must not let a later FIX rediscover the candidates
    # it had already pinned. Terminal cleanup is retired on either loss.
    if inventory is not None or key != "review_park_cleanup":
        del updated["worktree_candidates"]
    if inventory is None:
        log_step_state(
            "done.cleanup",
            str(row["id"]),
            "skip",
            "original checkout inventory could not be verified",
        )
        updated["worktree_capture_lost"] = True
    else:
        updated["worktree_inventory"] = inventory
    updated_meta = dict(meta, **{key: updated})
    where, expected = snapshot
    with cursor.connection:
        cursor.execute(
            f"UPDATE tasks SET metadata = ? WHERE {where}",
            (json.dumps(updated_meta), *expected),
        )
        if cursor.rowcount != 1:
            return None
    return dict(row, metadata=json.dumps(updated_meta)), updated_meta


def _terminal_worktree_capture(pending: dict[str, Any]) -> dict[str, Any]:
    return {
        key: pending[key]
        for key in (
            "worktree_inventory",
            "worktree_candidates",
            "worktree_capture_lost",
        )
        if key in pending
    }


def _checkout_revision(workspace_path: str | None) -> tuple[int, int, int] | None:
    if not workspace_path:
        return None
    try:
        entry = Path(workspace_path).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return entry.st_dev, entry.st_ino, entry.st_ctime_ns


@contextmanager
def _pin_checkout_inode(workspace_path: str, revision: tuple[int, int, int] | None):
    """Keep the observed inode allocated through removal and its post-check."""
    if revision is None or not hasattr(os, "O_PATH"):
        yield revision == _checkout_revision(workspace_path)
        return
    fd = os.open(workspace_path, os.O_PATH | os.O_NOFOLLOW)
    try:
        entry = os.fstat(fd)
        yield (entry.st_dev, entry.st_ino, entry.st_ctime_ns) == revision
    finally:
        os.close(fd)


_TERMINAL_CHECKOUT_JOURNAL_KEYS = frozenset(
    {
        "pr_conflict_checkout_journal",
        "review_fix_checkout_journal",
        _LEGACY_REVIEW_CAP_CHECKOUT,
    }
)


def _cleanup_terminal_pr_checkout(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    db_path: Path,
    *,
    stop_worker: bool = False,
    now: int | None = None,
    branch_repo_path: Path | None = None,
) -> bool:
    """Clean only the checkout left by this committed terminal transition."""
    if _legacy_fence.active():
        return False
    from .worktree import _remove_terminal_task_checkout, _terminal_worktree_identity

    pending = meta["terminal_pr_cleanup"]
    if not _owns_terminal_pr_checkout(row, pending):
        return False
    conn = cursor.connection
    snapshot = _review_poll_snapshot(row)
    if not _owns_committed_snapshot(conn, *snapshot):
        return False
    task_id = str(row["id"])
    workspace_path = pending.get("checkout_anchor", row["workspace_path"])
    has_checkout_journal = not _TERMINAL_CHECKOUT_JOURNAL_KEYS.isdisjoint(meta)
    preserve_workspace = (
        has_checkout_journal
        or pending.get("preserve_workspace") is True
        or pending.get("worktree_capture_lost") is True
    )
    archive_pr = pending.get("manual") is True and bool(meta.get("close_pr"))
    if (
        stop_worker
        and (archive_pr or (workspace_path and not preserve_workspace))
        and not _stop_polled_review_worker(cursor, row, "done.cleanup")
    ):
        return False
    repo_path = (
        Path(pending["repo_path"])
        if isinstance(pending.get("repo_path"), str)
        else None
    )
    if archive_pr:
        archived = _archive_manual_terminal_pr(
            cursor, row, meta, db_path, repo_path, now
        )
        if archived is None:
            return True
        row, meta = archived
        pending = meta["terminal_pr_cleanup"]
        snapshot = _review_poll_snapshot(row)
    if (
        not has_checkout_journal
        and "worktree_candidates" in pending
        and workspace_path
        and repo_path is not None
    ):
        completed = _resume_terminal_worktree_capture(
            cursor,
            row,
            meta,
            db_path,
            "terminal_pr_cleanup",
            workspace_path,
            repo_path,
        )
        if completed is None:
            return True
        row, meta = completed
        pending = meta["terminal_pr_cleanup"]
        snapshot = _review_poll_snapshot(row)
        preserve_workspace |= pending.get("worktree_capture_lost") is True
    lease = pending.get("branch_lease")
    branch_deferred = False
    deferred = False
    with _review_checkout_fence(conn, task_id, db_path, snapshot) as fd:
        if fd is None or _has_registered_worker_for_db(task_id, db_path.resolve()):
            return False
        try:
            if workspace_path and not preserve_workspace:
                # Removal may have succeeded before intent retirement.
                revision = _checkout_revision(workspace_path)
                inventory = pending.get("worktree_inventory")
                identity = (
                    inventory.get(str(Path(workspace_path).resolve()))
                    if isinstance(inventory, dict)
                    else None
                )
                if revision is not None and (
                    repo_path is None
                    or not identity
                    or _terminal_worktree_identity(workspace_path, strict=True)
                    != identity
                ):
                    preserve_workspace = True
                    log_step_state(
                        "done.cleanup",
                        task_id,
                        "skip",
                        "checkout ownership no longer verified",
                    )
                elif (
                    revision is not None
                    and "checkout_revision" in pending
                    and list(revision) != pending["checkout_revision"]
                    and identity.get("workspace_inode")
                    != f"{revision[0]}:{revision[1]}"
                ):
                    # Relax ctime only for an exact linked checkout. Its saved
                    # inode and Git registration are already verified above;
                    # the non-forced remover still requires a clean checkout.
                    deferred = True
                elif revision != _checkout_revision(workspace_path):
                    # A change during the ownership probe did not come from removal.
                    deferred = True
                elif (
                    isinstance(inventory, dict) and inventory and repo_path is not None
                ):
                    with _pin_checkout_inode(workspace_path, revision) as matches:
                        if not matches:
                            deferred = True
                        else:
                            try:
                                deferred = not _remove_terminal_task_checkout(
                                    workspace_path,
                                    repo_path,
                                    pending["owner"].get("board_slug"),
                                    task_id,
                                    fd,
                                    expected_inventory=inventory,
                                )
                            except (
                                OSError,
                                RuntimeError,
                                ValueError,
                                subprocess.SubprocessError,
                            ) as exc:
                                deferred = True
                                log_step_state(
                                    "done.cleanup", task_id, "deferred", str(exc)
                                )
                            remaining = _checkout_revision(workspace_path)
                            if remaining is not None:
                                deferred = True
                                if (
                                    revision is None
                                    or remaining[:2] != revision[:2]
                                    or _terminal_worktree_identity(
                                        workspace_path, strict=True
                                    )
                                    != identity
                                ):
                                    preserve_workspace = True
                                    log_step_state(
                                        "done.cleanup",
                                        task_id,
                                        "skip",
                                        "checkout replaced during cleanup",
                                    )
                                elif (
                                    remaining != revision
                                    and "checkout_revision" in pending
                                ):
                                    # Only this fenced attempt can advance the saved
                                    # revision, and only for the same Git incarnation.
                                    pending = dict(
                                        pending, checkout_revision=list(remaining)
                                    )
        except (OSError, subprocess.SubprocessError) as exc:
            deferred = True
            log_step_state("done.cleanup", task_id, "deferred", str(exc))
        if lease is not None and (
            pending.get("manual") is True or not (preserve_workspace or deferred)
        ):
            pr_url = pending.get("pr_url", row["pr_url"])
            branch_deferred = not _delete_terminal_pr_branch(
                task_id,
                pr_url,
                lease,
                branch_repo_path if branch_repo_path is not None else repo_path,
                fd,
            )
    cleared_meta = dict(meta)
    cleared_workspace = not (preserve_workspace or deferred)
    if branch_deferred:
        remaining = dict(pending)
        if cleared_workspace:
            for key in (*_terminal_worktree_capture(pending), "checkout_anchor"):
                remaining.pop(key, None)
            remaining["owner"] = _terminal_checkout_owner(
                dict(row, workspace_path=None)
            )
        elif preserve_workspace:
            remaining["preserve_workspace"] = True
        cleared_meta["terminal_pr_cleanup"] = remaining
    elif preserve_workspace:
        # A lost checkout must not be adopted by generic Done cleanup.
        cleared_meta["terminal_pr_cleanup"] = False
    elif deferred:
        if lease is not None and pending.get("manual") is True:
            cleared_meta["terminal_pr_cleanup"] = dict(pending, branch_lease=None)
        else:
            cleared_meta["terminal_pr_cleanup"] = pending
    else:
        del cleared_meta["terminal_pr_cleanup"]
    if cleared_meta == meta and (
        not cleared_workspace or row["workspace_path"] is None
    ):
        return True
    workspace_update = "workspace_path = NULL, " if cleared_workspace else ""
    where, expected = snapshot
    with conn:
        cursor.execute(
            f"UPDATE tasks SET {workspace_update}metadata = ?, updated_at = COALESCE(?, updated_at) WHERE {where}",
            (json.dumps(cleared_meta), now, *expected),
        )
        return cursor.rowcount == 1


def _has_registered_worker_for_db(task_id: str, db_path: Path | None) -> bool:
    proc = _active_workers.get(task_id)
    return (
        db_path is not None
        and proc is not None
        and _active_worker_db_identity(proc) == db_path
    )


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
    workspace_path: str | None = None,
    status: str = "blocked",
    assignee: str | None = None,
    metadata_only: bool = False,
    record_followup: Callable[[bool], None] | None = None,
    match_full_row: bool = False,
    retire_park_cleanup: bool = False,
    legacy_park_binding: dict[str, str | None] | None = None,
    validate: Callable[[], bool] | None = None,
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
        if validate is not None and not validate():
            return None
        columns = "*" if match_full_row else "blocked_reason"
        previous = cursor.execute(
            f"SELECT {columns} FROM tasks WHERE {where}", expected
        ).fetchone()
        if previous is None or (
            match_full_row and any(previous[key] != row[key] for key in row.keys())
        ):
            return None
        previous_reason = previous["blocked_reason"] if match_full_row else previous[0]
        cursor.execute("SAVEPOINT zf_review_park")
        savepoint_open = True
        if retire_park_cleanup:
            retire_review_park_cleanup(
                cursor, row["id"], task_meta, actor="dispatcher", now=now
            )
            if legacy_park_binding is not None:
                # The record fences routing even without an authenticated PR selector.
                task_meta["legacy_review_park_pr"] = legacy_park_binding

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
                "metadata = ?, workspace_path = CASE WHEN ? THEN ? ELSE workspace_path END, "
                f"updated_at = ? WHERE {where}",
                (
                    assignee,
                    status,
                    reason,
                    json.dumps(task_meta),
                    replace_workspace,
                    workspace_path,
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
    current_pr_url,
    current_pr_id,
    capture_fix_source: Callable[[], dict[str, Any] | None],
    finish_fix_round: Callable[[dict[str, Any], dict[str, Any]], None],
    record_staged: Callable[[bool], None],
):
    """Record an arbiter verdict on a task parked at the review cap.

    Only called for a verdict already bound to ``state``'s request key and
    head. MERGE keeps the task parked while the arbiter merges under its own
    sweep rules; FIX re-opens the task for one bounded fix round whose brief
    is the verdict body, with a fresh review budget; ESCALATE leaves it parked
    for the human.
    """
    if _legacy_fence.active():
        return True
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
        # Commit the accepted verdict and its audit before teardown. A rejected
        # audit must not touch the checkout. The checkpoint is still parked:
        # only a successful fenced refresh and routing CAS can open the round.
        source = capture_fix_source()
        if source is None:
            return True
        state["decision_checkout_source"] = source
        state["decision_pr_url"] = current_pr_url
        state["decision_pr_id"] = current_pr_id
        state["decision_builder"] = builder_author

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
                    f"Arbiter verdict FIX (attempt {attempts}/{max_attempts}) accepted for {builder_author}, pending checkout refresh: {short}",
                    now,
                ),
            )

        with cursor.connection:
            changed = _persist_review_park(
                cursor,
                row,
                task_meta,
                now,
                metadata_only=True,
                record_followup=_record_fix,
            )
        if changed is not None:
            finish_fix_round(
                dict(row, metadata=json.dumps(task_meta), updated_at=now), task_meta
            )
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


def _authenticate_legacy_arbitration_request(
    saved_pr_url: object,
    state: dict[str, Any],
    pr_data: dict[str, Any],
    repo_path: Path,
    renamed_from: tuple[str, str, int] | None = None,
) -> tuple[str, list[dict]] | None:
    """Use the original posted comment, not branch discovery, to prove the thread."""
    _disp = _d()

    saved_identity = _github_pr_identity(saved_pr_url)
    live_url = pr_data.get("url")
    live_identity = _github_pr_identity(live_url)
    request_head = state.get("request_head")
    request_id = state.get("comment_id")
    request_key = state.get("request_key")
    if (
        saved_identity is None
        or live_identity is None
        or not request_id
        or not request_key
        or not request_head
    ):
        return None
    request_url = live_url
    if saved_identity[:2] != live_identity[:2]:
        # The legacy row only records the old repository, not the request's
        # PR number. Require its redirect to resolve to this exact node.
        old_identity = (*saved_identity[:2], live_identity[2])
        if old_identity != renamed_from and not _matches_renamed_pr(
            old_identity,
            live_identity,
            pr_data.get("id"),
            repo_path,
        ):
            return None
        owner, repo, number = old_identity
        request_url = f"https://github.com/{owner}/{repo}/pull/{number}"
    conversation = _disp.fetch_pr_conversation_comments(
        repo_path=repo_path, pr_url=live_url
    )
    if conversation is None:
        return None
    requests = [
        comment
        for item in conversation
        if isinstance(item, dict)
        and (comment := _cap_arb.normalize_conversation_comment(item))["comment_id"]
        == request_id
    ]
    author = state.get("posted_by")
    if not _cap_arb.find_request_comment(
        requests,
        key=request_key,
        head_sha=request_head,
        authors={author} if author else None,
    ):
        return None
    return request_url, conversation


def _poll_arbitration_park(
    *,
    cursor,
    row,
    task_meta,
    state,
    pr_data,
    current_pr_url,
    renamed_from: tuple[str, str, int] | None,
    builder_author,
    now,
    repo_path,
    board_slug,
    check_poll_owner: Callable[[], None],
    capture_fix_source: Callable[[], dict[str, Any] | None],
    finish_fix_round: Callable[[dict[str, Any], dict[str, Any]], None],
    legacy_request: tuple[str, list[dict]] | None = None,
) -> bool:
    """Hold a task parked on an arbitration request; consume only a bound verdict.

    Called instead of every other routing for a parked task (see
    ``is_arbitration_park``). For an open request it re-checks the settings the
    request was created under, then looks for a verdict bound to this request
    key and head (``find_arbitration_verdict`` fails closed on anything else)
    and finally the deadline. Any other outcome keeps the task parked until the
    PR is merged/closed or an operator recovers it.
    """
    if _legacy_fence.active():
        return True
    _disp = _d()

    task_id = str(row["id"])
    processed_cmt_ids = set(task_meta.get("processed_review_comment_ids", []))
    saved_cmt_ids = processed_cmt_ids.copy()
    # Gather comments and audit events without holding a write lock during
    # GitHub reads. Publish them only if the polled park still owns the row.
    staged_comments: list[dict] = []
    staged_activity: list[tuple[str, str]] = []
    bound_legacy_request = False
    alias_backfill = False

    def _activity(action: str, details: str) -> None:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', ?, ?, ?)",
            (task_id, action, details, now),
        )

    def _stage_comment(comment: dict) -> None:
        if _is_new_review_comment(
            comment, processed_cmt_ids, task_meta.get("review_comment_id_aliases", {})
        ):
            staged_comments.append(comment)
            processed_cmt_ids.update(_review_comment_identity_ids(comment))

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
        if (
            replacement_reason is not None
            or processed_cmt_ids != saved_cmt_ids
            or alias_backfill
            or staged_activity
            or bound_legacy_request
        ):
            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            check_poll_owner()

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
    fetched_comments = _disp.fetch_pr_review_comments(
        repo_path=repo_path,
        pr_url=current_pr_url,
        task_id=task_id,
        pr_data=pr_data,
        additional_reviewer_usernames=_board_additional_reviewers(
            cursor, row, board_slug
        ),
    )
    alias_backfill = _learn_review_comment_aliases(
        fetched_comments, processed_cmt_ids, task_meta
    )
    for comment in fetched_comments:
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

    if not requested:
        # MERGE / ESCALATE / expired / void: parked until the PR is merged or
        # closed, or an operator recovers the task. Never re-arbitrated.
        return _hold()

    if disabled or reserved:
        # Consumption-time guard: the request was opened under settings that
        # changed since. Void it and leave a plain park for the human.
        reason = (
            "arbitration disabled" if disabled else "task reserved for human review"
        )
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

    live_identity = _github_pr_identity(pr_data.get("url"))
    request_url = state.get("request_pr_url")
    request_identity = _github_pr_identity(request_url)
    conversation = None
    if "request_pr_url" not in state and "request_row_pr_url" not in state:
        if legacy_request is None:
            legacy_request = _authenticate_legacy_arbitration_request(
                row["pr_url"],
                state,
                pr_data,
                repo_path,
                renamed_from,
            )
        if legacy_request is None:
            return _hold()
        # The request comment proves the thread, not whether its head is
        # still current. The verdict validator below checks head freshness.
        request_url, conversation = legacy_request
        request_identity = _github_pr_identity(request_url)
        state["request_pr_url"] = request_url
        state["request_row_pr_url"] = row["pr_url"]
        task_meta[_cap_arb.STATE_KEY] = state
        bound_legacy_request = True
    elif (
        request_identity is None
        or live_identity is None
        or "request_row_pr_url" not in state
        or row["pr_url"] != state["request_row_pr_url"]
        or (
            request_identity != live_identity
            and request_identity != renamed_from
            and not _matches_renamed_pr(
                request_identity, live_identity, pr_data.get("id"), repo_path
            )
        )
    ):
        # The saved row URL is a separate ownership fence, not the thread URL.
        return _hold()

    if state.get("timestamp_pending"):
        created = _cap_arb.fetch_issue_comment_created_at(
            repo_path=repo_path,
            pr_url=current_pr_url,
            comment_id=state.get("comment_id"),
        )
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
        conversation = _disp.fetch_pr_conversation_comments(
            repo_path=repo_path, pr_url=current_pr_url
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
        # A repository redirect does not by itself authorize new verdict authors.
        allowed_logins=_cap_arb.arbiter_github_logins(
            request_url or current_pr_url, repo_path
        ),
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
        current_pr_id = pr_data.get("id")
        if decision["verdict"] == _cap_arb.VERDICT_FIX and (
            not isinstance(current_pr_id, str) or not current_pr_id
        ):
            return _hold()
        if decision["verdict"] == _cap_arb.VERDICT_FIX and request_identity not in (
            None,
            live_identity,
        ):
            # Bind the FIX checkpoint to the verified canonical thread, while
            # keeping the original saved-row URL fence for checkout refresh.
            state["request_pr_url"] = current_pr_url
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
        check_poll_owner()
        return _apply_review_cap_arbitration_decision(
            cursor=cursor,
            row=row,
            task_meta=task_meta,
            state=state,
            decision=decision,
            builder_author=builder_author,
            now=now,
            current_pr_url=current_pr_url,
            current_pr_id=current_pr_id,
            capture_fix_source=capture_fix_source,
            finish_fix_round=finish_fix_round,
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


def _complete_fenced_native_review(cursor, row, meta, data, db_path, now) -> None:
    """Settle a previously verified native review without granting cleanup."""
    conn = cursor.connection
    task_id = str(row["id"])
    if (
        conn.in_transaction
        or row["status"] != "blocked"
        or row["assignee"] not in ("human", "zf-reviewer")
        or meta.get("operator_pr_hold") is True
        or meta.get("blocked_reason_type") not in NATIVE_REVIEW_VERDICTS
        or _has_unresolved_worker_evidence(row, meta, db_path)
    ):
        return

    def current_publication():
        try:
            return _native_review_publication(cursor, row)
        except ValueError:
            return None

    publication = current_publication()
    if (
        publication is None
        or not isinstance(data.get("id"), str)
        or not data["id"]
        or not _matches_native_pr(data, publication)
        or _legacy_operator_review_hold(cursor, task_id, row, meta)
    ):
        return

    def bound_verdict() -> bool:
        # The dashboard records a move with the exact verified publication
        # only after authenticating the worker and GitHub review.
        event = cursor.execute(
            "SELECT actor, details FROM task_activity WHERE task_id = ? AND action = 'move' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return (
            event is not None
            and event[0] == "zf-reviewer"
            and re.fullmatch(
                r"(?:Moved from running to blocked|Block verdict recorded pending worker teardown)"
                r"; verified GitHub review [1-9][0-9]* at " + publication.head,
                event[1] or "",
            )
            is not None
        )

    settled = dict(meta, terminal_pr_cleanup=False)
    for key in ("close_pr", "blocked_reason", "blocked_reason_type"):
        settled.pop(key, None)

    def record_completion(_history_changed: bool) -> None:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'dispatcher', 'native_review_terminal', ?, ?)",
            (
                task_id,
                f"Native PR {data['state']} at {publication.head}; checkout retained",
                now,
            ),
        )

    with conn:
        _persist_review_park(
            cursor,
            row,
            settled,
            now,
            status="done",
            match_full_row=True,
            record_followup=record_completion,
            validate=lambda: (
                not native_owned(cursor, task_id)
                and current_publication() == publication
                and not _has_registered_worker_for_db(task_id, db_path)
                and bound_verdict()
            ),
        )


def _observe_fenced_pr(
    cursor, row, db_path, now, *, observation: dict | None = None
) -> None:
    """Observe the saved PR without resolving, inspecting or mutating any checkout."""
    identity = _github_pr_identity(row["pr_url"])
    if identity is None:
        return
    fence = (
        _pipeline.begin_pr_observation(row, db_path) if observation is None else None
    )
    owner, repo, number = identity
    url = f"https://github.com/{owner}/{repo}/pull/{number}"
    try:
        data = _read_pr_response(_view_pr(url, None))
    except (OSError, subprocess.SubprocessError, ValueError):
        data = None
    fact = {"result": "unknown"}
    if data is not None:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = None
        if isinstance(meta, dict):
            if (
                data.get("state") in ("MERGED", "CLOSED")
                and row["pr_url"].casefold() == url
            ):
                _complete_fenced_native_review(cursor, row, meta, data, db_path, now)
            if fence is not None or observation is not None:
                fact = _pipeline.pr_observation(
                    row,
                    meta,
                    data,
                    head_approved=_cap_arb.approval_on_head(
                        data.get("reviews"), data.get("headRefOid")
                    ),
                )
    if observation is not None:
        observation.update(fact)
    if fence is not None:
        _pipeline.publish_pr_observation(row["id"], db_path, fence, fact)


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
    display_queue_budget: _DisplayQueueProbeBudget | None = None,
) -> bool:
    fence = (
        None
        if terminal_only or conn.in_transaction
        else _pipeline.begin_pr_observation(row, db_path)
    )
    observation = {"result": "unknown"} if fence is not None else None
    try:
        return _poll_pr_and_route_review_impl(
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
            terminal_only,
            siblings_remain=siblings_remain,
            observation=observation,
            display_queue_budget=display_queue_budget,
        )
    finally:
        if fence is not None and observation is not None:
            _pipeline.publish_pr_observation(row["id"], db_path, fence, observation)


def _poll_pr_and_route_review_impl(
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
    observation: dict | None = None,
    display_queue_budget: _DisplayQueueProbeBudget | None = None,
) -> bool:
    """Poll the task's PR and route on its state and review verdicts.

    Returns True when the row is fully handled (the caller moves on); False
    means fall through to the packaging flow. Handles MERGED/CLOSED
    finalization, GitHub CONFLICTING -> builder conflict flow, and deterministic
    verdict routing (blocked_reason_type code or GitHub reviewDecision).
    """
    if _legacy_fence.active():
        _observe_fenced_pr(cursor, row, db_path, now, observation=observation)
        return True
    _disp = _d()

    if "pending_checkout_add" in meta:
        return True  # Only the owning provisioning lane may consume this row.

    task_id = str(row["id"])
    if not _recover_review_checkout_fence(conn, task_id, db_path):
        log_step_state("pr_poll", task_id, "deferred", "checkout refresh in progress")
        return True
    try:
        native_review = _native_review_publication(cursor, row)
    except (sqlite3.Error, ValueError) as exc:
        log_step_state("pr_poll", task_id, "deferred", str(exc))
        return True
    title = row["title"]
    assignee = row["assignee"]
    reviewer_orphan_recovered = (
        bool(meta.get("reviewer_orphan_recovered"))
        and row["status"] == "todo"
        and assignee == "zf-reviewer"
    )
    operator_hold = meta.get(
        "operator_pr_hold"
    ) is True or _legacy_operator_review_hold(cursor, task_id, row, meta)
    released_review = None if operator_hold else meta.get(_OPERATOR_PR_REVIEW)
    pr_state = None
    owner_db = database_path_for_connection(conn)

    def _check_poll_owner() -> None:
        # GitHub calls run unfenced. Recheck the exact row and exclude checkout
        # provisioning before consuming their results.
        with _package_checkout_fence(cursor, row, db_path):
            pass

    def _record_poll_memory(record: Callable[[], None]) -> None:
        # Memory recording interleaves its inserts with remote calls.
        isolation_level = conn.isolation_level
        conn.isolation_level = None
        try:
            record()
        finally:
            conn.isolation_level = isolation_level

    branch_pr_conflicts = False
    park_attempted = False

    def _commit_review_park(
        task_meta: dict[str, Any],
        record_followup: Callable[[bool], None],
        *,
        status: str,
        retained_workspace: str | None = None,
        retire_park_cleanup: bool = False,
        validate: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        # Never commit unrelated caller writes to make cleanup possible.
        if conn.in_transaction:
            return None
        with _package_checkout_fence(cursor, row, db_path), conn:
            changed = _persist_review_park(
                cursor,
                row,
                task_meta,
                now,
                replace_workspace=True,
                workspace_path=retained_workspace,
                status=status,
                record_followup=record_followup,
                match_full_row=operator_hold,
                retire_park_cleanup=retire_park_cleanup,
                validate=lambda: (
                    not _has_registered_worker_for_db(task_id, owner_db)
                    and (validate is None or validate())
                ),
            )
        if changed is None:
            return None

        return dict(
            row,
            status=status,
            assignee="human" if status == "blocked" else assignee,
            metadata=json.dumps(task_meta),
            blocked_reason=(
                task_meta.get("blocked_reason") if status == "blocked" else None
            ),
            workspace_path=retained_workspace,
            updated_at=now,
        )

    def _park_cleanup_owner(
        owned_row: sqlite3.Row | dict[str, Any],
        owned_meta: dict[str, Any],
    ) -> dict[str, Any]:
        return dict(
            _terminal_checkout_owner(owned_row),
            worker={
                key: owned_row[key]
                for key in ("worker_pid", "started_at")
                if key in owned_row.keys()
            },
            worker_execution_id=owned_meta.get("worker_execution_id"),
            worker_process_identity=owned_meta.get("worker_process_identity"),
            worker_metadata_pid=owned_meta.get("worker_pid"),
        )

    def _cleanup_park_checkout(
        owned_row: dict[str, Any] | sqlite3.Row,
        owned_meta: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if owned_meta.get("terminal_pr_cleanup") is False:
            return None
        pending = owned_meta["review_park_cleanup"]
        if not workspace_path or (
            pending.get("owner") != _park_cleanup_owner(owned_row, owned_meta)
            or not _matches_validated_checkout(
                owned_row["workspace_path"], workspace_path
            )
            or pending.get("repo_path") != str(repo_path.resolve())
        ):
            return None
        if pending.get("checkout_anchor") or pending.get("worktree_capture_lost"):
            return None
        if "worktree_candidates" in pending and workspace_path:
            completed = _resume_terminal_worktree_capture(
                cursor,
                owned_row,
                owned_meta,
                db_path,
                "review_park_cleanup",
                workspace_path,
                repo_path,
            )
            if completed is None:
                return None
            owned_row, owned_meta = completed
            pending = owned_meta["review_park_cleanup"]
            if pending.get("worktree_capture_lost"):
                return None
        fix = _pending_arbitration_fix(owned_row, owned_meta)
        source = fix.get("decision_checkout_source") if fix is not None else None
        if fix is not None and (
            not isinstance(source, dict) or source.get("workspace") != workspace_path
        ):
            return None
        snapshot = _review_poll_snapshot(owned_row)
        try:
            with _review_checkout_fence(conn, task_id, db_path, snapshot) as fd:
                if fd is None or _has_registered_worker_for_db(
                    task_id, db_path.resolve()
                ):
                    return None
                revision = _checkout_revision(workspace_path)
                if revision is not None:
                    # Force cleanup may remove only the primary that this park
                    # and, when present, the accepted FIX already own.
                    inventory = pending.get("worktree_inventory")
                    fix_inventory = (
                        source.get("inventory") if source is not None else None
                    )
                    if isinstance(inventory, dict) or source is not None:
                        from .worktree import _terminal_worktree_identity

                        current = _terminal_worktree_identity(workspace_path)
                        if (
                            current is None
                            or (
                                isinstance(inventory, dict)
                                and inventory.get(workspace_path) != current
                            )
                            or (
                                source is not None
                                and (
                                    not isinstance(fix_inventory, dict)
                                    or fix_inventory.get(workspace_path) != current
                                )
                            )
                        ):
                            return None
                if revision is not None and (
                    list(revision) != pending.get("checkout_revision")
                    or not _remove_packaging_worktrees(
                        workspace_path,
                        repo_path,
                        board_slug,
                        task_id,
                        park_fence_fd=fd,
                    )
                ):
                    return None
                if _checkout_revision(
                    workspace_path
                ) is not None or _has_registered_worker_for_db(
                    task_id, db_path.resolve()
                ):
                    return None
        except Exception as exc:
            log_step_state(
                "pr_poll", task_id, "error", f"review park cleanup deferred: {exc}"
            )
            return None
        cleared_meta = dict(owned_meta)
        # Retain the original pin even if the removed primary was the only
        # entry: a later occupant cannot acquire terminal cleanup authority.
        cleared_meta["review_park_cleanup"] = dict(
            pending,
            owner=_park_cleanup_owner(dict(owned_row, workspace_path=None), owned_meta),
            checkout_anchor=workspace_path,
        )
        if source is not None and workspace_path:
            cleared_meta[_cap_arb.STATE_KEY] = dict(
                fix,
                decision_checkout_source=dict(source, workspace_cleared=True),
            )
        where, expected = snapshot
        with conn:
            cursor.execute(
                f"UPDATE tasks SET workspace_path = NULL, metadata = ?, updated_at = ? WHERE {where}",
                (json.dumps(cleared_meta), now, *expected),
            )
            if cursor.rowcount != 1:
                return None
        return dict(
            owned_row,
            workspace_path=None,
            metadata=json.dumps(cleared_meta),
            updated_at=now,
        ), cleared_meta

    pending_park = meta.get("review_park_cleanup")
    if row["status"] != "blocked" or assignee != "human":
        pending_park = None
    pending_park_owned = isinstance(pending_park, dict) and pending_park.get(
        "owner"
    ) == _park_cleanup_owner(row, meta)
    queued_approval = meta.get("review_queued_approval")
    if not (
        isinstance(queued_approval, dict)
        and row["status"] == "blocked"
        and assignee == "human"
        and meta.get("blocked_reason_type") == "approved"
        and isinstance(queued_approval.get("pr_id"), str)
        and queued_approval["pr_id"]
        and isinstance(queued_approval.get("head"), str)
        and queued_approval["head"]
        and _github_pr_identity(queued_approval.get("pr_url")) is not None
        and (
            not row["pr_url"]
            or _github_pr_identity(queued_approval["pr_url"])
            == _github_pr_identity(row["pr_url"])
        )
    ):
        queued_approval = None
    park_binding_owned = park_checkout_owned = False
    pending_fix = None if operator_hold else _pending_arbitration_fix(row, meta)
    pending_refresh = (
        None if operator_hold else _pending_review_builder_route(row, meta)
    )
    arbitration = _cap_arb.state_of(meta)
    bound_request_url = (
        arbitration.get("request_pr_url")
        if not operator_hold
        and _cap_arb.is_arbitration_park(meta, status=row["status"], assignee=assignee)
        and "request_row_pr_url" in arbitration
        and arbitration["request_row_pr_url"] == row["pr_url"]
        and _github_pr_identity(arbitration.get("request_pr_url")) is not None
        else None
    )
    pinned_poll = (
        native_review is not None
        or operator_hold
        or released_review is not None
        or pending_fix is not None
        or pending_refresh is not None
        or isinstance(pending_park, dict)
        or bound_request_url is not None
        or queued_approval is not None
        or "pr_conflict_checkout_journal" in meta
        or "review_fix_checkout_journal" in meta
        or _LEGACY_REVIEW_CAP_CHECKOUT in meta
    )

    def _complete_polled_pr(
        task_meta: dict[str, Any],
        record_followup: Callable[[bool], None],
        pr_data: dict,
        *,
        expected_head: str | None = None,
    ) -> bool:
        # Even if the path is missing, a later occupant is not part of the
        # checkout inventory observed before the poll.
        parked = isinstance(pending_park, dict)
        # This PR is already terminal. A stale manual-close request cannot
        # authorize further GitHub mutations after the polled transition.
        task_meta.pop("review_queued_approval", None)
        task_meta.pop("close_pr", None)
        # A verified redirect identifies the terminal PR, not today's checkout.
        checkout_unbound = branch_pr_conflicts or (
            saved_pr_fallback and renamed_from is not None
        )
        retained_workspace = (
            row["workspace_path"] if pinned_poll or checkout_unbound else workspace_path
        )

        def _operator_workspace_is_missing() -> bool:
            try:
                return _checkout_revision(workspace_path) is None
            except OSError:
                return False

        missing_operator_workspace = (
            (operator_hold or released_review is not None)
            and workspace_path is not None
            and _matches_validated_checkout(row["workspace_path"], workspace_path)
            and _operator_workspace_is_missing()
        )
        if siblings_remain or missing_operator_workspace:
            # Drop a dangling primary without giving a sibling or a later
            # occupant any terminal cleanup authority.
            retained_workspace = None
        checkout_anchor = retained_workspace
        terminal_capture = polled_worktree_capture
        had_fix_journal = "review_fix_checkout_journal" in task_meta
        task_meta.pop("review_fix_checkout_journal", None)
        if parked:
            # The original park, not the terminal observation, owns checkouts.
            checkout_anchor = pending_park.get("checkout_anchor", retained_workspace)
            pr_id = pending_park.get("pr_id")
            terminal_capture = (
                _terminal_worktree_capture(pending_park)
                if park_checkout_owned
                and isinstance(pr_id, str)
                and pr_id
                and pr_id == pr_data.get("id")
                else {}
            )
        elif pending_refresh is not None and _github_pr_identity(
            pending_refresh["verdict"]["pr_url"]
        ) not in (_github_pr_identity(pr_data.get("url")), renamed_from):
            terminal_capture = {"worktree_capture_lost": True}
        elif bound_request_url is not None and pending_fix is None:
            # Older parks might have dropped their only checkout anchor.
            # The request can settle its PR, not a newly discovered checkout.
            terminal_capture = {"worktree_capture_lost": True}
        if (
            had_fix_journal
            and polled_worktree_capture.get("worktree_capture_lost") is True
        ):
            terminal_capture = polled_worktree_capture
        if "pr_conflict_checkout_journal" in task_meta:
            ref = task_meta.pop("pr_conflict_checkout_journal")
            conflict_pr = (
                _github_pr_identity(ref.get("pr_url"))
                if isinstance(ref, dict)
                else None
            )
            if (
                parked
                or pending_fix is not None
                or conflict_pr is None
                or conflict_pr
                not in (_github_pr_identity(pr_data.get("url")), renamed_from)
                or (ref.get("pr_id") is not None and ref["pr_id"] != pr_data.get("id"))
            ):
                terminal_capture = {"worktree_capture_lost": True}
        queued_lease = pending_park.get("branch_lease") if parked else None
        preserve_checkout = (
            operator_hold
            or siblings_remain
            or missing_operator_workspace
            or checkout_unbound
            or checkout_probe_failed
            or task_meta.get("terminal_pr_cleanup") is False
            or (queued_approval is not None and not parked)
            or _LEGACY_REVIEW_CAP_CHECKOUT in task_meta
            or terminal_capture.get("worktree_capture_lost") is True
            or (
                parked
                and not (
                    terminal_capture.get("worktree_inventory")
                    or terminal_capture.get("worktree_candidates")
                    or (queued_lease is not None and not checkout_anchor)
                )
            )
        )
        if preserve_checkout:
            # A terminal verdict can settle the task without acquiring
            # checkout or remote branch cleanup authority.
            task_meta["terminal_pr_cleanup"] = False
        else:
            task_meta.pop("terminal_pr_cleanup", None)
        polled_pr_url = pr_data.get("url")
        branch_lease = (
            None
            if renamed_from is not None or preserve_checkout
            else _terminal_branch_lease(task_id, polled_pr_url, pr_data)
        )
        branch_only_park_owned = (
            pending_park_owned
            and not (row["workspace_path"] or workspace_path or checkout_anchor)
            and pending_park.get("checkout_revision") is None
            and all(
                value is None
                for value in _terminal_worktree_capture(pending_park).values()
            )
            and _github_pr_identity(pending_park.get("pr_url"))
            == _github_pr_identity(polled_pr_url)
        )
        if parked and not (
            (branch_only_park_owned or (checkout_anchor and park_binding_owned))
            and isinstance(pending_park.get("pr_id"), str)
            and pending_park["pr_id"]
            and pending_park["pr_id"] == pr_data.get("id")
            and pr_data.get("state") in ("MERGED", "CLOSED")
            and queued_lease == branch_lease
        ):
            branch_lease = None
        if branch_lease is not None and pr_data.get("state") == "OPEN":
            # An immediate automerge follows an OPEN poll. Lease the head
            # actually merged, not the head observed before invoking merge.
            terminal = _read_pr_for_branch_cleanup(polled_pr_url, repo_path)
            merged_lease = _terminal_branch_lease(task_id, polled_pr_url, terminal)
            original_node = pr_data.get("id")
            if (
                terminal.get("state") == "MERGED"
                and isinstance(original_node, str)
                and original_node
                and terminal.get("id") == original_node
                and merged_lease is not None
                and merged_lease["repo_id"] == branch_lease["repo_id"]
                and (expected_head is None or merged_lease["head"] == expected_head)
            ):
                branch_lease = merged_lease
            else:
                branch_lease = None
        if not preserve_checkout and (checkout_anchor or branch_lease is not None):
            task_meta["terminal_pr_cleanup"] = {
                "owner": dict(
                    _terminal_checkout_owner(row), workspace_path=retained_workspace
                ),
                # The row URL fences ownership; branch discovery can resolve
                # a different PR, whose identity must survive cleanup retries.
                "pr_url": polled_pr_url,
                "repo_path": str(repo_path.resolve()),
                "checkout_anchor": checkout_anchor,
                "worktree_inventory": None,
                **terminal_capture,
                "branch_lease": branch_lease,
            }
            if (
                parked
                and "checkout_anchor" not in pending_park
                and "checkout_revision" in pending_park
            ):
                task_meta["terminal_pr_cleanup"]["checkout_revision"] = pending_park[
                    "checkout_revision"
                ]
        if not _stop_owned_review_worker(row):
            return False
        committed = _commit_review_park(
            task_meta,
            record_followup,
            status="done",
            retained_workspace=retained_workspace,
            retire_park_cleanup=True,
            validate=_operator_workspace_is_missing
            if missing_operator_workspace
            else None,
        )
        if committed is None:
            return False
        if isinstance(task_meta.get("terminal_pr_cleanup"), dict):
            return _cleanup_terminal_pr_checkout(cursor, committed, task_meta, db_path)
        return _owns_committed_snapshot(conn, *_review_poll_snapshot(committed))

    def _stop_owned_review_worker(
        owned_row: sqlite3.Row | dict[str, Any],
        phase: str = "pr_poll",
        *,
        require_target: bool = False,
    ) -> bool:
        with _package_checkout_fence(cursor, owned_row, db_path):
            return (
                not conn.in_transaction
                and _stop_polled_review_worker(
                    cursor, owned_row, phase, require_target=require_target
                )
                and _owns_committed_snapshot(conn, *_review_poll_snapshot(owned_row))
                and not _has_registered_worker_for_db(task_id, owner_db)
            )

    def _hold_native_review(
        review_meta: dict[str, Any],
        reason: str,
        *,
        record_followup=None,
    ) -> bool:
        if (
            row["status"] == "done"
            or _has_pending_worker_outcome(review_meta)
            or review_meta.get("superseded_worker_stop_pending")
            or not _stop_owned_review_worker(
                row,
                require_target=(
                    row["started_at"] is not None
                    or not _has_detached_worker_fields(row, review_meta)
                    or _has_unresolved_worker_evidence(row, review_meta, owner_db)
                ),
            )
        ):
            return True
        held = dict(
            review_meta,
            operator_pr_hold=True,
            terminal_pr_cleanup=False,
            blocked_reason=f"Native publication: {reason}; operator review required",
            blocked_reason_type="human-gate",
        )
        with _package_checkout_fence(cursor, row, db_path), conn:
            if _lock_packaging_snapshot(cursor, row) is None:
                return True
            detached = _clear_confirmed_worker_evidence(
                cursor,
                task_id,
                expected_status=row["status"],
                expected_assignee=row["assignee"],
                expected_metadata=row["metadata"],
                expected_worker_pid=row["worker_pid"],
                now=now,
            )
            if detached is None:
                conn.rollback()
                return True
            if "sessions" in detached:
                held["sessions"] = detached["sessions"]
            for key in (
                "worker_pid",
                "worker_process_identity",
                "worker_teardown_unconfirmed",
                "reviewer_handoff_worker_stop_unconfirmed",
                "worker_execution_id",
                "session_id",
                "started_at",
                "spawning_at",
            ):
                held.pop(key, None)
            detached_row = dict(
                row, metadata=json.dumps(detached), worker_pid=None, started_at=None
            )
            if (
                _persist_review_park(
                    cursor,
                    detached_row,
                    held,
                    now,
                    record_followup=record_followup,
                    validate=lambda: (
                        not _has_registered_worker_for_db(task_id, owner_db)
                    ),
                )
                is None
            ):
                # Failed park CAS must not publish the preceding detachment.
                conn.rollback()
        return True

    def _refresh_builder_worktree(
        owned_row: sqlite3.Row | dict[str, Any],
        builder_author: str,
        phase: str,
        *,
        intent: tuple,
        verify_head: Callable[[], bool] | None = None,
    ) -> tuple[str, dict[str, dict[str, str]], sqlite3.Row | dict[str, Any]] | None:
        from .worktree import (
            _accept_active_review_journal,
            _active_review_journal_source,
            _refresh_review_checkout,
            _review_refresh_owner,
        )

        if not supports_durable_checkout_add(repo_path):
            return None

        if intent[0] == "arbitration_fix":
            owned_meta = json.loads(owned_row["metadata"] or "{}")
            if "review_fix_checkout_journal" in owned_meta:
                owner = _review_refresh_owner(
                    owned_row, db_path, board_slug, tenant, builder_author, intent
                )
                source = _active_review_journal_source(
                    cursor, owned_row, owned_meta, repo_path, fix=True, owner=owner
                )
                if (
                    source is None
                    or source.get("capture_lost")
                    or _has_registered_worker_for_db(
                        task_id,
                        db_path.resolve(),
                    )
                ):
                    return None
        if not _stop_owned_review_worker(owned_row, phase):
            return None

        with _review_checkout_fence(
            conn, task_id, db_path, _review_poll_snapshot(owned_row)
        ) as fd:
            if (
                fd is None
                or _has_registered_worker_for_db(task_id, db_path.resolve())
                or (verify_head is not None and not verify_head())
            ):
                return None
            if intent[0] == "arbitration_fix":
                accepted = _accept_active_review_journal(
                    cursor,
                    owned_row,
                    repo_path,
                    board_slug,
                    tenant,
                    db_path,
                    builder_author,
                    intent,
                )
                if accepted is None:
                    return None
                owned_row = accepted
            provisioned: dict[str, dict[str, str]] = {}
            review_feedback = intent[0] == "review_feedback"
            checkout = _refresh_review_checkout(
                cursor,
                owned_row,
                repo_path,
                workspace_path,
                tenant,
                db_path,
                board_slug,
                builder_author,
                fd,
                intent=intent,
                provisioned=provisioned,
                retain_review_artifacts=review_feedback,
                verify_before_retirement=verify_head if review_feedback else None,
            )
            if checkout and (verify_head is None or verify_head()):
                return checkout, provisioned, owned_row
            return None

    def _record_builder_checkout(
        owned_row: sqlite3.Row | dict[str, Any],
        checkout: str,
        provisioned: dict[str, dict[str, str]],
    ) -> None:
        from .worktree import _record_review_checkout_provision

        cursor.execute(
            "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, branch_name = ? WHERE id = ?",
            (checkout, f"task/{task_id}", task_id),
        )
        _record_review_checkout_provision(cursor, owned_row, checkout, provisioned, now)

    def _capture_fix_source() -> dict[str, Any] | None:
        from .worktree import (
            _capture_reauthorized_review_source,
            _capture_review_refresh_source,
        )

        if not supports_durable_checkout_add(repo_path):
            return None

        with _review_checkout_fence(
            conn, task_id, db_path, _review_poll_snapshot(row)
        ) as fd:
            if fd is None:
                return None
            if "pr_conflict_checkout_journal" in meta:
                return None  # A deferred conflict still owns the original checkout.
            park = meta.get("review_park_cleanup")
            if isinstance(park, dict) and park_checkout_owned:
                anchor = park.get("checkout_anchor")
                inventory = park.get("worktree_inventory")
                if anchor and not row["workspace_path"]:
                    # First park already retired the primary and may own siblings.
                    return {
                        "workspace": anchor,
                        "inventory": inventory or {},
                        "workspace_cleared": True,
                    }
                candidates = park.get("worktree_candidates")
                pinned = candidates if isinstance(candidates, dict) else inventory
                path = row["workspace_path"]
                primary = pinned.get(path) if isinstance(pinned, dict) else None
                if primary is not None:
                    if primary.get("branch") != f"refs/heads/task/{task_id}":
                        return None
                    ordered = {
                        name: proof for name, proof in pinned.items() if name != path
                    }
                    ordered[path] = primary
                    key = "candidates" if pinned is candidates else "inventory"
                    return {"workspace": path, key: ordered}
            elif isinstance(park, dict):
                return None
            if _legacy_review_checkout_retired(meta):
                return _capture_reauthorized_review_source(
                    cursor,
                    row["workspace_path"],
                    repo_path,
                    board_slug,
                    task_id,
                )
            return _capture_review_refresh_source(
                row["workspace_path"], repo_path, board_slug, task_id
            )

    def _fix_refresh_intent(state: dict[str, Any]) -> tuple:
        return (
            "arbitration_fix",
            state.get("decision_pr_url"),
            state.get("decision_head"),
            state.get("request_key"),
            state.get("decision_comment_id"),
        )

    def _finish_arbitration_fix(
        owned_row: dict[str, Any], task_meta: dict[str, Any]
    ) -> None:
        from .worktree import (
            _TerminalInventoryInconclusive,
            _terminal_worktree_inventory,
        )

        state = _cap_arb.state_of(task_meta)
        builder = state.get("decision_builder")
        decision_url = state.get("decision_pr_url")
        identity = _github_pr_identity(decision_url)
        node_id = state.get("decision_pr_id")
        head = state.get("decision_head")

        def _matches_decision(
            data: object,
            *,
            verified_rename: tuple[str, str, int] | None = None,
        ) -> bool:
            if (
                not isinstance(data, dict)
                or identity is None
                or data.get("state") != "OPEN"
                or not head
                or head != state.get("request_head")
                or str(data.get("headRefOid") or "").lower() != head
                or not isinstance(node_id, str)
                or not node_id
                or data.get("id") != node_id
            ):
                return False
            observed = _github_pr_identity(data.get("url"))
            return (
                observed == identity
                or identity == verified_rename
                or _matches_renamed_pr(identity, observed, data.get("id"), repo_path)
            )

        park = task_meta.get("review_park_cleanup")
        source = state.get("decision_checkout_source")
        park_retired_primary = (
            isinstance(park, dict)
            and park_checkout_owned
            and not owned_row["workspace_path"]
            and isinstance(source, dict)
            and source.get("workspace_cleared") is True
            and park.get("checkout_anchor") == source.get("workspace")
        )
        fix_owns_remaining_checkout = (
            isinstance(park, dict)
            and park_binding_owned
            and isinstance(source, dict)
            and source.get("workspace") == owned_row["workspace_path"]
            and (
                # A lost park proof never authorizes forced removal. The FIX
                # uses its own accepted, non-forced source under the fence.
                (
                    park.get("worktree_capture_lost") is True
                    and isinstance(source.get("inventory"), dict)
                )
                or isinstance(source.get("candidates"), dict)
            )
        )
        if (
            not isinstance(builder, str)
            or not builder
            or not isinstance(decision_url, str)
            or "request_row_pr_url" not in state
            or owned_row["pr_url"] != state["request_row_pr_url"]
            or identity != _github_pr_identity(state.get("request_pr_url"))
            or (
                isinstance(park, dict)
                and not (park_retired_primary or fix_owns_remaining_checkout)
            )
            or not _matches_decision(pr_data, verified_rename=renamed_from)
        ):
            return

        def _verify_head() -> bool:
            try:
                result = _view_pr(decision_url, repo_path)
                return result.returncode == 0 and _matches_decision(
                    json.loads(result.stdout)
                )
            except (OSError, subprocess.SubprocessError, ValueError):
                return False

        refreshed = _refresh_builder_worktree(
            owned_row,
            builder,
            "review_cap",
            intent=_fix_refresh_intent(state),
            verify_head=_verify_head,
        )
        if refreshed is None:
            return
        checkout, provisioned, owned_row = refreshed
        routed_meta = dict(task_meta)
        routed_meta.pop("review_fix_checkout_journal", None)
        state.pop("decision_pr_url")
        state.pop("decision_builder")
        state.pop("decision_checkout_source", None)
        routed_meta.pop("legacy_review_park_pr", None)
        routed_meta.pop("review_park_cleanup", None)
        routed_meta[_cap_arb.STATE_KEY] = state
        for key in (
            "review_cap_reached",
            "review_round",
            "commit_review_count",
            "blocked_reason",
            "blocked_reason_type",
        ):
            routed_meta.pop(key, None)

        def _replacement_is_current() -> bool:
            if checkout not in provisioned or _has_registered_worker_for_db(
                task_id, db_path.resolve()
            ):
                return False
            try:
                return (
                    _terminal_worktree_inventory(
                        checkout,
                        repo_path,
                        board_slug,
                        task_id,
                        expected_candidates=provisioned,
                    )
                    == provisioned
                )
            except _TerminalInventoryInconclusive:
                return False

        with _package_checkout_fence(cursor, owned_row, db_path), conn:
            _persist_review_park(
                cursor,
                owned_row,
                routed_meta,
                now,
                status="todo",
                assignee=builder,
                validate=_replacement_is_current,
                record_followup=lambda _changed: _record_builder_checkout(
                    owned_row, checkout, provisioned
                ),
            )

    def _finish_builder_route(
        owned_row: sqlite3.Row | dict[str, Any],
        accepted_meta: dict[str, Any],
        pending: dict[str, Any],
    ) -> None:
        from .worktree import _review_feedback_refresh_intent

        builder_author = pending["builder"]
        verdict = pending["verdict"]
        pr_url = verdict["pr_url"]
        identity = _github_pr_identity(pr_url)
        pr_id = verdict.get("pr_id", pr_data.get("id"))
        reviewed_head = pending["head"]

        def _verify_head() -> bool:
            if identity is None or not reviewed_head:
                return False
            try:
                result = _view_pr(pr_url, repo_path)
                observed = json.loads(result.stdout) if result.returncode == 0 else None
            except (OSError, subprocess.SubprocessError, ValueError):
                return False
            return (
                isinstance(observed, dict)
                and observed.get("state") == "OPEN"
                and _github_pr_identity(observed.get("url")) == identity
                and observed.get("id") == pr_id
                and observed.get("headRefOid") == reviewed_head
            )

        refreshed = _refresh_builder_worktree(
            owned_row,
            builder_author,
            "pr_poll",
            intent=_review_feedback_refresh_intent(pending),
            verify_head=_verify_head,
        )
        if refreshed is None:
            return
        checkout, provisioned, owned_row = refreshed

        _publish_builder_route(
            owned_row,
            accepted_meta,
            pending,
            record_feedback=lambda _changed: _record_builder_checkout(
                owned_row, checkout, provisioned
            ),
        )

    def _publish_builder_route(
        owned_row: sqlite3.Row | dict[str, Any],
        accepted_meta: dict[str, Any],
        pending: dict[str, Any],
        *,
        record_feedback: Callable[[bool], None],
        validate: Callable[[], bool] | None = None,
    ) -> bool:
        routed_meta = dict(accepted_meta)
        for key in (
            "blocked_reason",
            "blocked_reason_type",
            "pending_review_builder_route",
            "conflict_review_feedback",
            "reviewer_orphan_recovered",
            _OPERATOR_PR_REVIEW,
        ):
            routed_meta.pop(key, None)
        routed_meta["review_round"] = routed_meta["commit_review_count"] = pending[
            "round"
        ]
        if pending["head"]:
            routed_meta["last_reviewed_commit"] = pending["head"]
        _cap_arb.close_fix_round(routed_meta, now)

        def _record_builder_route(history_changed: bool) -> None:
            record_feedback(history_changed)
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'changes_requested', ?, ?)",
                (task_id, pending["detail"], now),
            )

        with _package_checkout_fence(cursor, owned_row, db_path), conn:
            return (
                _persist_review_park(
                    cursor,
                    owned_row,
                    routed_meta,
                    now,
                    status="todo",
                    assignee=pending["builder"],
                    record_followup=_record_builder_route,
                    validate=lambda: (
                        not _has_registered_worker_for_db(task_id, owner_db)
                        and (validate is None or validate())
                    ),
                )
                is not None
            )

    def _github_merge_pending(pr_data: dict) -> bool | None:
        # gh pr view does not expose mergeQueueEntry. Read both routes on the
        # exact node; an incomplete or superseded read cannot prove cancellation.
        query = """query($id: ID!) {
            node(id: $id) { ... on PullRequest {
                id url state headRefOid autoMergeRequest { enabledAt } mergeQueueEntry { id }
            } }
        }"""
        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "--hostname",
                    "github.com",
                    "-f",
                    f"query={query}",
                    "-f",
                    f"id={pr_data['id']}",
                ],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return None
            response = json.loads(result.stdout)
            node = response["data"]["node"]
            if (
                "errors" in response
                or node["state"] != "OPEN"
                or node["id"] != pr_data["id"]
                or _github_pr_identity(node["url"])
                != _github_pr_identity(pr_data["url"])
                or node["headRefOid"] != pr_data["headRefOid"]
            ):
                return None
            auto = node["autoMergeRequest"]
            queue = node["mergeQueueEntry"]
            if auto is None and queue is None:
                return False
            if (
                isinstance(auto, dict)
                and isinstance(auto.get("enabledAt"), str)
                and auto["enabledAt"]
                or isinstance(queue, dict)
                and isinstance(queue.get("id"), str)
                and queue["id"]
            ):
                return True
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            pass
        return None

    if conn.in_transaction:
        log_step_state(
            "pr_poll", task_id, "skip", "PR polling requires an idle connection"
        )
        return True
    try:
        checkout_probe_failed = False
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
            # A failed probe prevents cleanup, not terminal reconciliation.
            checkout_probe_failed = True
            polled_checkout = None
        refresh_source = None
        journal_workspace = (
            workspace_path
            if _matches_validated_checkout(row["workspace_path"], workspace_path)
            else None
        )
        if _LEGACY_REVIEW_CAP_CHECKOUT in meta:
            polled_worktree_capture = {"worktree_capture_lost": True}
        elif "pr_conflict_checkout_journal" in meta:
            from .worktree import (
                _active_review_journal_source,
                _review_refresh_terminal_capture,
            )

            conflict_source = _active_review_journal_source(
                cursor, row, meta, repo_path, fix=False
            )
            polled_worktree_capture = _review_refresh_terminal_capture(
                conflict_source, journal_workspace
            )
        elif "review_fix_checkout_journal" in meta and pending_fix is None:
            polled_worktree_capture = {"worktree_capture_lost": True}
        elif not operator_hold and isinstance(
            meta.get("pending_review_builder_route"), dict
        ):
            from .worktree import (
                _review_refresh_source_for_pending,
                _review_refresh_terminal_capture,
            )

            if pending_refresh is not None:
                refresh_source = _review_refresh_source_for_pending(
                    cursor,
                    row,
                    repo_path,
                    db_path,
                    board_slug,
                    tenant,
                    meta,
                    pending_refresh,
                )
            if refresh_source is None and released_review is None:
                # Do not replay the standing verdict on a new checkout owner
                # or recreate an acceptance journal that no longer exists.
                retired_meta = dict(
                    meta, operator_pr_hold=True, terminal_pr_cleanup=False
                )
                retired_meta.pop("pending_review_builder_route")
                if not conn.in_transaction:
                    with conn:
                        _persist_review_park(
                            cursor, row, retired_meta, now, metadata_only=True
                        )
                return True
            polled_worktree_capture = _review_refresh_terminal_capture(
                refresh_source, journal_workspace
            )
        else:
            polled_worktree_capture = (
                _capture_terminal_worktrees(
                    workspace_path, repo_path, board_slug, task_id
                )
                if not checkout_probe_failed
                and not operator_hold
                and workspace_path
                and not isinstance(pending_park, dict)
                and pending_fix is None
                and bound_request_url is None
                and meta.get("terminal_pr_cleanup") is not False
                else {}
            )
            candidates = polled_worktree_capture.get(
                "worktree_inventory"
            ) or polled_worktree_capture.get("worktree_candidates")
            if candidates:
                primary = candidates.get(str(Path(workspace_path)), {})
                try:
                    same_revision = polled_checkout == _checkout_revision(
                        workspace_path
                    )
                except OSError:
                    same_revision = False
                if (
                    not same_revision
                    or polled_checkout is None
                    or primary.get("workspace_inode")
                    != (f"{polled_checkout[0]}:{polled_checkout[1]}")
                ):
                    polled_worktree_capture = {"worktree_capture_lost": True}
        # Fresh conflicts must use the teardown set observed before the first
        # GitHub read. Reuse the terminal probe when it already captured that
        # set; authenticated conflict and feedback journals need no new source.
        polled_conflict_source = None
        retired_legacy_park = "legacy_review_park_pr" in meta
        if (
            not checkout_probe_failed
            and not (operator_hold or terminal_only)
            and released_review is None
            and row["status"] in ("blocked", "done")
            and pending_fix is None
            and bound_request_url is None
            and not retired_legacy_park
            and not meta.get("permanently_blocked")
            and not _cap_arb.is_arbitration_park(
                meta, status=row["status"], assignee=assignee
            )
            and not any(
                key in meta
                for key in (
                    _LEGACY_REVIEW_CAP_CHECKOUT,
                    "pr_conflict_checkout_journal",
                    "review_fix_checkout_journal",
                    "pending_review_builder_route",
                    "review_checkout_journal_retired_at",
                )
            )
            and _matches_validated_checkout(row["workspace_path"], workspace_path)
        ):
            if polled_checkout is not None:
                capture = polled_worktree_capture or _capture_terminal_worktrees(
                    workspace_path,
                    repo_path,
                    board_slug,
                    task_id,
                )
                source_key = (
                    "candidates" if "worktree_candidates" in capture else "inventory"
                )
                proof = capture.get(f"worktree_{source_key}")
                primary = proof.get(workspace_path) if isinstance(proof, dict) else None
                polled_conflict_source = {
                    "workspace": workspace_path,
                    "capture_lost": True,
                }
                if (
                    primary
                    and primary.get("branch") == f"refs/heads/task/{task_id}"
                    and primary.get("workspace_inode")
                    == f"{polled_checkout[0]}:{polled_checkout[1]}"
                ):
                    ordered = {
                        path: item
                        for path, item in proof.items()
                        if path != workspace_path
                    }
                    ordered[workspace_path] = primary
                    polled_conflict_source = {
                        "workspace": workspace_path,
                        source_key: ordered,
                    }
            else:
                from .worktree import _capture_review_refresh_source

                polled_conflict_source = _capture_review_refresh_source(
                    workspace_path, repo_path, board_slug, task_id
                )
                try:
                    same_revision = polled_checkout == _checkout_revision(
                        workspace_path
                    )
                except OSError:
                    same_revision = False
                if not same_revision:
                    polled_conflict_source = {
                        "workspace": workspace_path,
                        "capture_lost": True,
                    }
        legacy_park_pr = meta.get("legacy_review_park_pr")
        # A pending FIX owns its accepted PR, not the task's saved URL or
        # the task branch. An unowned park intent cannot override either pin.
        if native_review is not None:
            requested_pr_url = native_review.pr_url
        elif operator_hold or released_review is not None:
            requested_pr_url = row["pr_url"]
        elif pending_fix is not None:
            requested_pr_url = pending_fix.get("decision_pr_url")
            if _github_pr_identity(requested_pr_url) is None:
                return True
        elif bound_request_url is not None:
            # A newer PR for the same branch cannot settle or consume this request.
            requested_pr_url = bound_request_url
        elif (
            not operator_hold
            and row["status"] == "blocked"
            and assignee == "human"
            and isinstance(legacy_park_pr, dict)
            and legacy_park_pr.get("row_pr_url") == row["pr_url"]
            and _github_pr_identity(legacy_park_pr.get("pr_url")) is not None
        ):
            requested_pr_url = legacy_park_pr["pr_url"]
        elif queued_approval is not None and not operator_hold:
            requested_pr_url = queued_approval["pr_url"]
        elif (isinstance(pending_park, dict) and not pending_park_owned) or (
            row["status"] == "blocked"
            and assignee == "human"
            and meta.get("terminal_pr_cleanup") is False
        ):
            requested_pr_url = row["pr_url"]
        elif pending_park_owned:
            requested_pr_url = pending_park.get("pr_url")
        else:
            requested_pr_url = None
        saved_pr_identity = _github_pr_identity(row["pr_url"])
        saved_pr_fallback = False
        legacy_request = None
        res = _view_pr(requested_pr_url or f"task/{task_id}", repo_path)
        pr_data = _read_pr_response(res)
        if requested_pr_url is None and row["pr_url"]:
            if saved_pr_identity is None:
                log_step_state("pr_poll", task_id, "skip", "Invalid saved PR URL")
                return True
            observed = (
                _github_pr_identity(pr_data.get("url")) if pr_data is not None else None
            )
            # Branch discovery cannot replace the task's saved PR. Check an
            # exact URL separately before accepting any terminal result.
            branch_pr_conflicts = res.returncode == 0 and observed != saved_pr_identity
            if (
                branch_pr_conflicts
                and pr_data is not None
                and pr_data.get("state") == "OPEN"
                and not (terminal_only or operator_hold)
                and arbitration.get("status") == _cap_arb.STATUS_REQUESTED
                and "request_pr_url" not in arbitration
                and "request_row_pr_url" not in arbitration
                and _cap_arb.is_arbitration_park(
                    meta, status=row["status"], assignee=assignee
                )
            ):
                legacy_request = _authenticate_legacy_arbitration_request(
                    row["pr_url"],
                    arbitration,
                    pr_data,
                    repo_path,
                )
            if res.returncode != 0 or (branch_pr_conflicts and legacy_request is None):
                saved_pr_fallback = True
                owner, repo, number = saved_pr_identity
                requested_pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"
                res = _view_pr(requested_pr_url, repo_path)
                pr_data = _read_pr_response(res)
        if res.returncode != 0:
            if pinned_poll or branch_pr_conflicts:
                return True
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"gh pr view failed (rc={res.returncode})",
            )
            _check_poll_owner()
            return _has_registered_worker_for_db(task_id, owner_db)
        if pr_data is None:
            log_step_state("pr_poll", task_id, "skip", "Invalid PR response")
            return requested_pr_url is not None or pinned_poll
        if native_review is not None and not _matches_native_pr(pr_data, native_review):
            log_step_state(
                "pr_poll",
                task_id,
                "deferred",
                "PR no longer matches the approved native publication",
            )
            return True
        renamed_from = None
        if requested_pr_url is not None:
            requested_identity = _github_pr_identity(requested_pr_url)
            observed_identity = _github_pr_identity(pr_data.get("url"))
            if requested_identity is None or (
                observed_identity != requested_identity
                and (
                    (
                        saved_pr_fallback
                        and pr_data.get("state") not in ("MERGED", "CLOSED")
                    )
                    or not _matches_renamed_pr(
                        requested_identity,
                        observed_identity,
                        pr_data.get("id"),
                        repo_path,
                    )
                )
            ):
                if not (
                    pending_park_owned
                    and pending_fix is None
                    and bound_request_url is None
                    and not (operator_hold or terminal_only)
                    and requested_identity is not None
                    and observed_identity is not None
                    and requested_identity
                    == _github_pr_identity(pending_park.get("pr_url"))
                    and observed_identity[:2] == requested_identity[:2]
                    and (not row["pr_url"] or observed_identity == saved_pr_identity)
                    and isinstance(replacement_id := pr_data.get("id"), str)
                    and replacement_id
                    and replacement_id != pending_park.get("pr_id")
                    and pr_data.get("state") in ("MERGED", "CLOSED")
                ):
                    log_step_state(
                        "pr_poll",
                        task_id,
                        "skip",
                        "PR response does not match requested URL",
                    )
                    return True
                # A replacement may finish the task, but the mismatched
                # pinned response cannot prove it is today's task-branch PR.
                task_branch = f"task/{task_id}"
                replacement = _view_pr(task_branch, repo_path)
                if replacement.returncode != 0:
                    return True
                pr_data = json.loads(replacement.stdout)
                if (
                    not isinstance(pr_data, dict)
                    or _github_pr_identity(pr_data.get("url")) != observed_identity
                    or pr_data.get("id") != replacement_id
                    or pr_data.get("headRefName") != task_branch
                    or pr_data.get("isCrossRepository") is not False
                    or pr_data.get("state") not in ("MERGED", "CLOSED")
                ):
                    return True
            elif observed_identity != requested_identity:
                renamed_from = requested_identity
        pr_state = pr_data.get("state")
        decision = pr_data.get("reviewDecision")
        mergeable = pr_data.get("mergeable")
        current_pr_url = pr_data.get("url") or row["pr_url"] or ""

        def _polled_conflict_repository(
            *, replay: bool = False
        ) -> tuple[Path, _CheckoutRepositoryBinding] | None:
            try:
                primary, binding = _resolve_conflict_repository(_disp, cursor, row)
                if primary != repo_path.resolve(strict=True):
                    raise ValueError(
                        "PR was polled against a different repository than the bound primary"
                    )
                if replay:
                    from .worktree import _active_review_journal_source

                    if (
                        _active_review_journal_source(
                            cursor, row, meta, primary, fix=False
                        )
                        is None
                    ):
                        raise ValueError(
                            "cannot validate the existing PR conflict checkout journal"
                        )
                    return primary, binding
                # The pre-poll source pins the teardown set. These probes
                # only reject routing against the wrong Git repository.
                if checkout_probe_failed:
                    raise ValueError("cannot establish the observed primary checkout")
                if not (
                    polled_checkout and workspace_path and Path(workspace_path).exists()
                ):
                    saved_pr_url = row["pr_url"]
                    if _github_pr_identity(saved_pr_url) is None:
                        raise ValueError("cannot identify the saved PR repository")
                    _require_missing_checkout_pr_repository(
                        cursor, primary, binding, saved_pr_url
                    )
                elif binding[2] is not None and _git_common_dir(
                    Path(workspace_path)
                ) != _git_common_dir(primary):
                    raise ValueError(
                        "task workspace belongs to a different Git repository"
                    )
            except (
                OSError,
                sqlite3.Error,
                subprocess.SubprocessError,
                ValueError,
            ) as exc:
                log_step_state("pr_conflict", task_id, "deferred", str(exc))
                return None
            return primary, binding

        def _dispatch_polled_conflict(
            owned_row: sqlite3.Row | dict[str, Any],
            repository: tuple[Path, _CheckoutRepositoryBinding],
        ) -> None:
            primary, binding = repository
            _disp._handle_pr_conflict_from_github(
                cursor,
                task_id,
                title,
                workspace_path,
                primary,
                tenant,
                db_path,
                board_slug,
                now,
                expected_snapshot=_review_poll_snapshot(owned_row),
                expected_repository=binding,
                expected_checkout=polled_checkout,
                expected_source=polled_conflict_source,
                pr_url=current_pr_url,
                pr_head=(pr_data.get("headRefOid") or "").strip() or None,
                pr_id=pr_data.get("id"),
            )

        if (
            branch_pr_conflicts
            and legacy_request is None
            and pr_state not in ("MERGED", "CLOSED")
        ):
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                "Saved PR is not terminal after conflicting branch discovery",
            )
            return True
        _check_poll_owner()
        if released_review is not None and (
            released_review.get("pr_url") != row["pr_url"]
            or (
                released_review.get("pr_id")
                and released_review["pr_id"] != pr_data.get("id")
            )
        ):
            return True

        if (
            native_review is not None
            and pr_state == "OPEN"
            and not (terminal_only or operator_hold)
        ):
            if mergeable == "CONFLICTING":
                return _hold_native_review(meta, "PR has merge conflicts")
            if (
                pending_fix is not None
                or pending_refresh is not None
                or "pr_conflict_checkout_journal" in meta
                or "review_fix_checkout_journal" in meta
                or _cap_arb.is_arbitration_park(
                    meta, status=row["status"], assignee=assignee
                )
            ):
                return _hold_native_review(meta, "automatic revision is not authorized")

        stale_fix_checkout = False
        if pending_fix is not None:
            node_id = pr_data.get("id")
            legacy_request = (
                "decision_pr_id" not in pending_fix
                and "request_pr_url" not in pending_fix
                and "request_row_pr_url" not in pending_fix
                and requested_pr_url == row["pr_url"]
            )
            if (
                not isinstance(node_id, str)
                or not node_id
                or pending_fix.get("decision_head") != pending_fix.get("request_head")
                or not pending_fix.get("decision_head")
            ):
                return True
            stale_fix_checkout = not legacy_request and (
                "request_row_pr_url" not in pending_fix
                or row["pr_url"] != pending_fix["request_row_pr_url"]
                or requested_identity
                != _github_pr_identity(pending_fix.get("request_pr_url"))
            )
            if stale_fix_checkout and (
                pr_state not in ("MERGED", "CLOSED")
                or _github_pr_identity(row["pr_url"])
                not in (requested_identity, observed_identity)
            ):
                return True
            if "decision_pr_id" in pending_fix:
                if pending_fix["decision_pr_id"] != node_id:
                    return True
            else:
                # A matching URL and head do not prove an old PR still owns
                # the FIX. Find the exact accepted comment on this thread.
                comment_id = pending_fix.get("decision_comment_id")
                author = pending_fix.get("decision_author")
                created = pending_fix.get("decision_created_at")
                body = pending_fix.get("decision_body")
                if conn.in_transaction or not all((comment_id, author, created, body)):
                    return True
                comments = _disp.fetch_pr_conversation_comments(
                    repo_path=repo_path,
                    pr_url=current_pr_url,
                )
                if not any(
                    comment["comment_id"] == comment_id
                    and comment["author"] == author
                    and _cap_arb.parse_github_timestamp(comment["created_at"])
                    == created
                    and comment["body"].strip()[:4000] == body
                    for item in comments or ()
                    if isinstance(item, dict)
                    for comment in (_cap_arb.normalize_conversation_comment(item),)
                ):
                    return True
                pending_fix["decision_pr_id"] = node_id
                if legacy_request:
                    pending_fix["request_pr_url"] = requested_pr_url
                    pending_fix["request_row_pr_url"] = row["pr_url"]
                meta = dict(meta, **{_cap_arb.STATE_KEY: pending_fix})
                with conn:
                    if (
                        _persist_review_park(cursor, row, meta, now, metadata_only=True)
                        is None
                    ):
                        return True
                row = dict(row, metadata=json.dumps(meta), updated_at=now)

        automerge_canceled = False
        merge_pending = None
        if queued_approval is not None and pr_state not in ("OPEN", "MERGED", "CLOSED"):
            return True
        if isinstance(pending_park, dict):
            pinned = _github_pr_identity(pending_park.get("pr_url"))
            observed = _github_pr_identity(pr_data.get("url"))
            pr_id = pr_data.get("id")
            park_binding_owned = (
                pending_park_owned
                and pinned is not None
                and observed is not None
                and (not pending_park.get("pr_id") or pending_park["pr_id"] == pr_id)
                and (
                    pinned == observed
                    or pinned == renamed_from
                    or _matches_renamed_pr(pinned, observed, pr_id, repo_path)
                )
                and pending_park.get("repo_path") == str(repo_path.resolve())
            )
            park_checkout_owned = (
                park_binding_owned
                and not checkout_probe_failed
                and (
                    polled_checkout is None
                    or list(polled_checkout) == pending_park.get("checkout_revision")
                )
            )
            if pr_state not in ("MERGED", "CLOSED"):
                if pr_state != "OPEN":
                    return True
                if (
                    park_checkout_owned
                    and not pending_park.get("checkout_anchor")
                    and not (terminal_only or operator_hold)
                ):
                    cleaned = _cleanup_park_checkout(row, meta)
                    if cleaned is not None:
                        row, meta = cleaned
                        workspace_path = None
        if pr_state == "OPEN":
            legacy_queue = isinstance(pending_park, dict) and (
                pending_park.get("automerge_queued") is True
                or pending_park.get("branch_lease") is not None
            )
            if queued_approval is not None:
                # Check cancellation for this PR at its current head, not
                # the head that originally received approval.
                automerge_canceled = queued_approval.get("canceled") is True
                queue_matches = _github_pr_identity(
                    queued_approval["pr_url"]
                ) == _github_pr_identity(pr_data.get("url")) and queued_approval[
                    "pr_id"
                ] == pr_data.get("id")
            else:
                queue_matches = (
                    legacy_queue
                    and pending_park_owned
                    and pinned == observed
                    and pr_id
                    and pending_park.get("pr_id") == pr_id
                )
                automerge_canceled = (
                    isinstance(pending_park, dict)
                    and pending_park.get("automerge_canceled") is True
                )
            if not automerge_canceled and (queued_approval is not None or legacy_queue):
                if terminal_only or operator_hold or not queue_matches:
                    return True
                merge_pending = _github_merge_pending(pr_data)
                if merge_pending is not False:
                    if (
                        observation is not None
                        and merge_pending is True
                        and renamed_from is None
                        and not branch_pr_conflicts
                        and not checkout_probe_failed
                    ):
                        observation.update(
                            _pipeline.pr_observation(
                                row,
                                meta,
                                pr_data,
                                head_approved=_cap_arb.approval_on_head(
                                    pr_data.get("reviews"), pr_data.get("headRefOid")
                                ),
                                probe_queue=lambda: merge_pending,
                            )
                        )
                    return True
                # Retire the lease, not the original checkout pin. A standing
                # approval cannot silently re-enable auto-merge.
                meta = dict(
                    meta,
                    blocked_reason="Reviewer approved; GitHub auto-merge canceled; awaiting human merge",
                )
                if queued_approval is not None:
                    meta["review_queued_approval"] = dict(
                        queued_approval, canceled=True
                    )
                if isinstance(pending_park, dict):
                    pending_park = dict(meta["review_park_cleanup"])
                    pending_park.pop("branch_lease", None)
                    pending_park.pop("automerge_queued", None)
                    if queued_approval is None:
                        pending_park["automerge_canceled"] = True
                    meta["review_park_cleanup"] = pending_park
                with _package_checkout_fence(cursor, row, db_path), conn:
                    if _persist_review_park(cursor, row, meta, now) is None:
                        return True
                row = dict(
                    row,
                    metadata=json.dumps(meta),
                    blocked_reason=meta["blocked_reason"],
                    updated_at=now,
                )
                automerge_canceled = True
            if (
                isinstance(pending_park, dict)
                and (not pending_park.get("checkout_anchor") or not park_checkout_owned)
                and not (
                    automerge_canceled
                    and pending_park_owned
                    and (
                        park_checkout_owned
                        or (not row["workspace_path"] and not workspace_path)
                    )
                )
                and pending_fix is None
                and not _cap_arb.is_arbitration_park(
                    meta,
                    status=row["status"],
                    assignee=assignee,
                )
            ):
                return True

        def _poll_snapshot_matches() -> bool:
            where, expected = _review_poll_snapshot(row)
            return (
                cursor.execute(
                    f"SELECT 1 FROM tasks WHERE {where}", expected
                ).fetchone()
                is not None
            )

        if (operator_hold or released_review is not None) and pr_state in (
            "MERGED",
            "CLOSED",
        ):
            # The GitHub result belongs to the hold we polled, not to a task
            # the operator has since released, reassigned, or paired to another PR.
            latest = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            latest_values = dict(latest) if latest is not None else {}
            if not latest_values or any(
                latest_values.get(key) != row[key] for key in row.keys()
            ):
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
            meta = dict(meta)
            if stale_fix_checkout:
                # The pinned PR is terminal and now belongs to this row, but
                # the accepted checkout handoff cannot run on a different row.
                meta["terminal_pr_cleanup"] = False
                meta.pop("close_pr", None)
            if pending_fix is not None:
                from .worktree import (
                    _active_review_journal_source,
                    _review_refresh_owner,
                    _review_refresh_terminal_capture,
                )

                if "review_fix_checkout_journal" in meta:
                    owner = _review_refresh_owner(
                        row,
                        db_path,
                        board_slug,
                        tenant,
                        pending_fix.get("decision_builder"),
                        _fix_refresh_intent(pending_fix),
                    )
                    source = _active_review_journal_source(
                        cursor, row, meta, repo_path, fix=True, owner=owner
                    )
                else:
                    source = pending_fix.get("decision_checkout_source")
                polled_worktree_capture = _review_refresh_terminal_capture(
                    source, journal_workspace
                )
                _cap_arb.close_fix_round(meta, now, by=f"pr-{action}")
                state = _cap_arb.state_of(meta)
                state.pop("decision_pr_url", None)
                state.pop("decision_builder", None)
                state.pop("decision_checkout_source", None)
                meta[_cap_arb.STATE_KEY] = state
            arb_state = _cap_arb.state_of(meta)
            voided = arb_state.get("status") == _cap_arb.STATUS_REQUESTED
            if voided:
                meta[_cap_arb.STATE_KEY] = _cap_arb.voided(
                    arb_state, f"pr-{action}", now
                )
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
            meta.pop("operator_pr_hold", None)
            meta.pop(_OPERATOR_PR_REVIEW, None)
            meta.pop("legacy_review_park_pr", None)
            meta.pop("pending_review_builder_route", None)
            meta.pop("conflict_review_feedback", None)
            meta.pop("review_approval_requires_head", None)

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

            if not _complete_polled_pr(meta, _record_terminal_poll, pr_data):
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
        if (
            terminal_only
            or operator_hold
            or retired_legacy_park
            or _LEGACY_REVIEW_CAP_CHECKOUT in meta
        ):
            return True
        if "pr_conflict_checkout_journal" in meta:
            if pr_state == "OPEN" and mergeable == "CONFLICTING":
                repository = _polled_conflict_repository(replay=True)
                if repository is not None:
                    _dispatch_polled_conflict(row, repository)
            return True
        if pending_fix is not None:
            _finish_arbitration_fix(dict(row), meta)
            return True
        if "review_fix_checkout_journal" in meta:
            return True  # A stale FIX checkpoint cannot authorize a new capture.
        voided_request = (
            not _arb_parked and _arb_state.get("status") == _cap_arb.STATUS_REQUESTED
        )
        if voided_request:
            # The old request no longer applies. Stage this change until the
            # routing outcome is known, without writing across GitHub calls.
            meta = dict(meta)
            meta[_cap_arb.STATE_KEY] = _cap_arb.voided(
                _arb_state, "task-left-park", now
            )

        def _record_voided_request() -> None:
            if voided_request:
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                    (task_id, "Arbitration request voided (task-left-park)", now),
                )

        discard_pending = fix_round_closed = alias_backfill = False

        def _persist_poll_metadata() -> bool:
            _check_poll_owner()
            if not (
                voided_request or fix_round_closed or discard_pending or alias_backfill
            ):
                return True
            return (
                _persist_review_park(
                    cursor,
                    row,
                    meta,
                    now,
                    metadata_only=True,
                    record_followup=lambda _changed: _record_voided_request(),
                )
                is not None
            )

        if _arb_parked:
            return _poll_arbitration_park(
                cursor=cursor,
                row=row,
                task_meta=meta,
                state=_arb_state,
                pr_data=pr_data,
                current_pr_url=current_pr_url,
                renamed_from=renamed_from,
                builder_author=normalize_assignee(
                    meta.get("packaged_by") or "zf-builder"
                ),
                now=now,
                repo_path=repo_path,
                board_slug=board_slug,
                check_poll_owner=_check_poll_owner,
                capture_fix_source=_capture_fix_source,
                finish_fix_round=_finish_arbitration_fix,
                legacy_request=legacy_request,
            )

        if meta.get("permanently_blocked") or (
            row["status"] in ("running", "todo")
            and not meta.get("awaiting_pr")
            and not reviewer_orphan_recovered
            and released_review is None
        ):
            _persist_poll_metadata()
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"worker in flight (status={row['status']}, awaiting_pr={bool(meta.get('awaiting_pr'))}, permanently_blocked={bool(meta.get('permanently_blocked'))})",
            )
            return True
        pending = _pending_review_builder_route(row, meta)
        observed_head = pr_data.get("headRefOid")
        head = observed_head.strip() if isinstance(observed_head, str) else ""

        def _retire_released_review(reason: str) -> None:
            # Relinquish the pin without applying its verdict. A regular
            # reviewer may claim this row on the next dispatch cycle.
            requeued = dict(meta)
            requeued.pop(_OPERATOR_PR_REVIEW)
            requeued.pop("pending_review_builder_route", None)

            def _record_retirement(_changed: bool) -> None:
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'dispatcher', 'operator_pr_review_retired', ?, ?)",
                    (
                        task_id,
                        f"Released PR review retired: {reason}; awaiting a fresh review",
                        now,
                    ),
                )

            with _package_checkout_fence(cursor, row, db_path), conn:
                _persist_review_park(
                    cursor,
                    row,
                    requeued,
                    now,
                    metadata_only=True,
                    match_full_row=True,
                    record_followup=_record_retirement,
                )

        def _released_checkout_is_current() -> bool:
            if checkout_probe_failed:
                return False
            original_checkout = released_review.get("checkout")
            if row["workspace_path"] is None:
                return workspace_path is None and original_checkout is None
            if (
                not workspace_path
                or polled_checkout is None
                or not _matches_validated_checkout(
                    row["workspace_path"], workspace_path
                )
                or _checkout_revision(workspace_path) != polled_checkout
            ):
                return False
            if original_checkout is not None and original_checkout != list(
                polled_checkout[:2]
            ):
                _retire_released_review("checkout changed (directory identity)")
                return False

            from .worktree import _review_git_output

            try:
                local_head = _review_git_output(
                    Path(workspace_path), "rev-parse", "--verify", "HEAD"
                )
            except (OSError, subprocess.SubprocessError):
                return False
            if (
                re.fullmatch(r"[0-9a-f]{40}", local_head) is None
                or _checkout_revision(workspace_path) != polled_checkout
            ):
                return False
            if local_head != head:
                _retire_released_review(
                    f"checkout changed (HEAD is {local_head}, PR head is {head})"
                )
                return False
            if original_checkout is None or "head" not in released_review:
                # A successful read permits a new reviewer, but cannot
                # retroactively bind the release to this checkout.
                _retire_released_review("original checkout proof missing")
                return False
            return True

        if released_review is not None:
            if (
                row["status"] != "todo"
                or assignee != "zf-reviewer"
                or pr_state != "OPEN"
                or renamed_from is not None
                or not isinstance(pr_data.get("id"), str)
                or not pr_data["id"]
                or re.fullmatch(r"[0-9a-f]{40}", head) is None
            ):
                return True
            released_head = released_review.get("head")
            if released_head is not None and released_head != head:
                _retire_released_review(
                    f"PR head changed from {released_head} to {head}"
                )
                return True
            if not _released_checkout_is_current():
                return True
            if isinstance(meta.get("pending_review_builder_route"), dict) and (
                refresh_source is None
            ):
                # Inconclusive journal evidence cannot authorize a handoff.
                # A later verified PR or checkout change can still retire it.
                return True
        journal_retired_at = meta.get("review_checkout_journal_retired_at")
        if _legacy_review_checkout_retired(meta):
            journal_retired_at = journal_retired_at["at"]

        def _fresh_after_journal_retirement(timestamp: object) -> bool:
            if not isinstance(journal_retired_at, int):
                return True
            submitted_at = _cap_arb.parse_github_timestamp(timestamp)
            return submitted_at is not None and submitted_at > journal_retired_at

        if pending is not None:
            # An incomplete poll cannot retire accepted feedback or authorize
            # checkout replacement. Only a different PR or head can do that.
            if pr_state != "OPEN" or not head or not pr_data.get("url"):
                return True
            # The source row can still name the PR that the branch lookup replaced.
            pending_pr_url = pending["verdict"]["pr_url"]
            pending_pr_id = pending["verdict"].get("pr_id")
            if pending_pr_id and not pr_data.get("id"):
                return True
            if (
                current_pr_url != pending_pr_url
                or (pending.get("head") and pending["head"] != head)
                or (pending_pr_id and pending_pr_id != pr_data.get("id"))
            ):
                discard_pending = True
                meta = dict(meta)
                meta.pop("pending_review_builder_route")
                if refresh_source is not None and (
                    refresh_source.get("refresh_started")
                    or "checkout_add" in refresh_source
                    or "add_token" in refresh_source
                ):
                    meta["terminal_pr_cleanup"] = False
                if current_pr_url == pending_pr_url:
                    # Retire the checkout, not the requirement for fresh
                    # approval. GitHub can retain APPROVED across many polls.
                    last_block_id = cursor.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM task_activity "
                        "WHERE task_id = ? AND action = 'blocked'",
                        (task_id,),
                    ).fetchone()[0]
                    meta["review_approval_requires_head"] = {
                        "pr_url": current_pr_url,
                        "block_id": last_block_id,
                    }
                if meta.get("blocked_reason_type") == "changes-requested":
                    meta.pop("blocked_reason_type")
                pending = None

        reviews = pr_data.get("reviews")
        approval = next(
            (
                r
                for r in reversed(reviews if isinstance(reviews, list) else ())
                if isinstance(r, dict) and r.get("state") == "APPROVED"
            ),
            {},
        )
        approval_id = approval.get("id")
        approval_at = (approval.get("submittedAt") or "") if approval else None
        conflict_feedback = meta.get("conflict_review_feedback")
        if "conflict_review_feedback" in meta and (
            not isinstance(conflict_feedback, dict)
            or conflict_feedback.get("pr_url") != current_pr_url
            or "decision" not in conflict_feedback
            or "approval_at" not in conflict_feedback
        ):
            discard_pending = True
            meta = dict(meta)
            meta.pop("conflict_review_feedback")
            conflict_feedback = None
        checkpoint = (
            pending.get("feedback_verdict", pending["verdict"])
            if pending is not None
            else conflict_feedback
        )
        standing_approval = checkpoint is not None and (
            conflict_feedback is not None
            or checkpoint["approval_at"] is not None
            or checkpoint["decision"] == "APPROVED"
        )
        approval_allowed = not standing_approval
        if standing_approval and decision == "APPROVED":
            previous_id = checkpoint.get("approval_id")
            submitted = _cap_arb.parse_github_timestamp(approval_at)
            previous = _cap_arb.parse_github_timestamp(checkpoint["approval_at"])
            if not previous_id or previous is None:
                # Incomplete review evidence needs the original GitHub PR clock.
                updated = _cap_arb.parse_github_timestamp(checkpoint.get("updated_at"))
                previous = (
                    max(previous or updated, updated) if updated is not None else None
                )
            approval_allowed = bool(approval_id and approval_id != previous_id) and (
                submitted is not None and previous is not None and submitted > previous
            )
        fence = meta.get("review_approval_requires_head")
        approval_fence = fence if isinstance(fence, dict) else {}
        approval_pr_identity = _github_pr_identity(current_pr_url)
        require_head_approval = (
            approval_pr_identity is not None
            and _github_pr_identity(approval_fence.get("pr_url", fence))
            == approval_pr_identity
        )
        local_head_known = (
            pr_state == "OPEN"
            and bool(pr_data.get("url"))
            and re.fullmatch(r"[0-9a-f]{40}", head) is not None
        )
        block_floor = approval_fence.get("block_id")
        head_approved = _cap_arb.approval_on_head(reviews, head)
        approval_commit = approval.get("commit")
        approval_oid = (
            approval_commit.get("oid")
            if isinstance(approval_commit, dict)
            else approval_commit
        )
        stale_pending_approval = (
            pending is not None and bool(approval_oid) and not head_approved
        )
        _approved_park = pending is None and (
            row["status"] == "blocked" and meta.get("blocked_reason_type") == "approved"
        )

        def _latest_local_approval() -> int | None:
            # Skip explicit same-reason replays and demonstrably unrelated
            # edits. Older or ambiguous update records can hide an ownership
            # change, even if the task now looks identical again.
            reason = row["blocked_reason"]
            # Close the read cursor even when we stop before the oldest row:
            # the checkout fence must not hold a SQLite read lock during GitHub I/O.
            with closing(
                conn.execute(
                    "SELECT id, actor, action, details FROM task_activity "
                    "WHERE task_id = ? AND id > ? AND (action IN ('blocked', 'status_change', 'update') "
                    "OR (action = 'move' AND NOT (actor = 'zf-reviewer' "
                    "AND details LIKE 'Moved from % to blocked'))) ORDER BY id DESC",
                    (task_id, block_floor),
                )
            ) as activity:
                for block_id, actor, action, detail in activity:
                    if action == "update" and detail in (
                        "title updated; checkout ownership unchanged",
                        "description updated; checkout ownership unchanged",
                        "title updated; description updated; checkout ownership unchanged",
                    ):
                        continue
                    if action != "blocked" or detail != reason:
                        break
                    if actor == "zf-reviewer":
                        return block_id
                    if (
                        not isinstance(actor, str)
                        or actor.startswith("zf-")
                        or actor in ("dispatcher", "system")
                    ):
                        break
            return None

        def _checkout_matches_approval_head() -> bool:
            if not workspace_path or not _matches_validated_checkout(
                row["workspace_path"], workspace_path
            ):
                return False
            try:
                checkout_head = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=workspace_path,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            return (
                checkout_head.returncode == 0 and checkout_head.stdout.strip() == head
            )

        fresh_local_block_id = None
        if (
            require_head_approval
            and not head_approved
            and approval_fence.get("approved_head") != head
            and _approved_park
            and assignee == "human"
            and local_head_known
            and isinstance(block_floor, int)
            and workspace_path
            and _github_pr_identity(row["pr_url"]) == approval_pr_identity
            and not conn.in_transaction
            and (row["blocked_reason"] or "").strip().lower() == "approved"
        ):
            local_block_id = _latest_local_approval()
            if local_block_id is not None and _checkout_matches_approval_head():
                fresh_local_block_id = local_block_id

        def _local_approval_is_current() -> bool:
            return _latest_local_approval() == fresh_local_block_id

        # Recheck a newly selected local proof in the same write transaction
        # that would make it durable, including after the merge fence releases.
        validate_local_approval = (
            _local_approval_is_current if fresh_local_block_id is not None else None
        )
        parked_approval_allowed = (
            not require_head_approval
            or head_approved
            or fresh_local_block_id is not None
            or (local_head_known and approval_fence.get("approved_head") == head)
        )
        _pr_approval = decision == "APPROVED" and (
            (
                not require_head_approval
                and not standing_approval
                and not stale_pending_approval
                and _cap_arb.fix_round_brief(meta) is None
            )
            or (approval_allowed and not meta.get("awaiting_pr") and head_approved)
        )
        if released_review is not None:
            _pr_approval = _pr_approval and head_approved
        if isinstance(journal_retired_at, int):
            _pr_approval = (
                _pr_approval
                and approval_oid == head
                and _fresh_after_journal_retirement(approval_at)
            )
        if _pr_approval or (_approved_park and parked_approval_allowed):
            if not voided_request:
                meta = dict(meta)
            fix_round_closed = _cap_arb.close_fix_round(meta, now, by="approval")

        feedback: list[dict] | None = None

        def _unprocessed_feedback() -> list[dict]:
            """PR comments this task has not processed, minus the arbitration
            protocol's own records: requests and verdicts are not feedback."""
            nonlocal feedback, alias_backfill
            if feedback is not None:
                return feedback
            saved_ids = set(meta.get("processed_review_comment_ids", []))
            processed = saved_ids.copy()
            fetched_comments = _disp.fetch_pr_review_comments(
                repo_path=repo_path,
                pr_url=current_pr_url,
                task_id=task_id,
                pr_data=pr_data,
                additional_reviewer_usernames=_board_additional_reviewers(
                    cursor, row, board_slug
                ),
            )
            alias_backfill = _learn_review_comment_aliases(
                fetched_comments, processed, meta
            )
            if processed != saved_ids:
                meta["processed_review_comment_ids"] = sorted(processed)
                alias_backfill = True
            aliases = meta.get("review_comment_id_aliases", {})
            feedback = []
            for c in fetched_comments:
                if _cap_arb.is_protocol_comment(c):
                    continue
                if _fresh_after_journal_retirement(
                    c.get("created_at")
                ) and _is_new_review_comment(c, processed, aliases):
                    processed.update(_review_comment_identity_ids(c))
                    feedback.append(c)
            return feedback

        # A park waits on a person, whatever GitHub reports about the PR. On a
        # quiet poll - no unprocessed comment that is feedback - a plain
        # review-cap park (arbitration off, spent or unavailable) and a stuck
        # park hold before any routing: a standing approval would auto-merge
        # them, a conflict would hand them to a builder, a stale
        # CHANGES_REQUESTED would burn a review round on nothing new. New
        # feedback routes exactly as before.
        _park_type = str(meta.get("blocked_reason_type") or "").strip().lower()
        if pending is None and (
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
        _approval_answered = (
            _pr_approval or (_approved_park and parked_approval_allowed)
        ) and _cap_arb.fix_round_closed_by(meta) == "approval"

        def _within_conflict_retry_limit() -> bool:
            limit = int(os.environ.get("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3"))
            return int(meta.get("conflict_retries", 0)) <= limit

        def _route_conflict() -> bool:
            if (
                observation is not None
                and renamed_from is None
                and not branch_pr_conflicts
            ):
                fact = _pipeline.pr_observation(row, meta, pr_data, head_approved=False)
                if fact["result"] == "blocked":
                    observation.update(fact)
            if not _within_conflict_retry_limit():
                return True
            repository = _polled_conflict_repository()
            if repository is None or not _persist_poll_metadata():
                return True
            owned_row = row
            if voided_request or fix_round_closed or discard_pending or alias_backfill:
                owned_row = dict(row, metadata=json.dumps(meta), updated_at=now)
                conn.commit()  # Conflict orchestration owns its transaction.
            _dispatch_polled_conflict(owned_row, repository)
            return True

        if (
            mergeable == "CONFLICTING"
            and pending is None
            and released_review is None
            and not isinstance(journal_retired_at, int)
            and row["status"] in ("blocked", "done")
            and not _approval_answered
            and not (conflict_feedback and _pr_approval)
        ):
            return _route_conflict()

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
            return native_review is not None

        _check_package_snapshot(cursor, row)
        new_pr_comments = _unprocessed_feedback()
        # Recheck after comments, before any verdict can trigger external work.
        _check_poll_owner()
        if released_review is not None and not _released_checkout_is_current():
            return True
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
        approval_parked = pending is None and blocked_type == "approved"
        has_actionable_feedback = (
            (
                decision == "CHANGES_REQUESTED"
                and not approval_parked
                and not isinstance(journal_retired_at, int)
                and (checkpoint is None or checkpoint.get("decision") != decision)
            )
            or (
                pending is None
                and (
                    blocked_type == "changes-requested"
                    or (
                        released_review is not None
                        and released_review.get("changes_requested") is True
                    )
                )
            )
            or bool(actionable_comments)
        )
        is_approved = (
            _pr_approval or (approval_parked and parked_approval_allowed)
        ) and not has_actionable_feedback
        checkout_ready = pr_state == "OPEN" and mergeable == "MERGEABLE"
        if (
            pending is not None
            and not is_approved
            and not checkout_ready
            and not has_actionable_feedback
        ):
            return _route_conflict() if mergeable == "CONFLICTING" else True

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

        def _checkpoint_feedback(
            *,
            initial: bool = False,
            checkout_source: dict[str, Any] | None = None,
        ) -> dict[str, Any] | None:
            # Commit accepted feedback before touching Git, without committing caller writes.
            if conn.in_transaction:
                return None
            if checkout_source is not None and not supports_durable_checkout_add(
                repo_path
            ):
                return None

            def _record_feedback(_changed: bool) -> None:
                _record_voided_request()
                _record_comments(record_activity=initial)

            with _package_checkout_fence(cursor, row, db_path), conn:
                if checkout_source is not None:
                    from .worktree import (
                        _record_review_refresh_source,
                        _review_feedback_refresh_intent,
                        _review_refresh_owner,
                    )

                    conn.execute("BEGIN IMMEDIATE")
                    if not _poll_snapshot_matches():
                        return None
                    handoff = task_meta["pending_review_builder_route"]
                    owner = _review_refresh_owner(
                        row,
                        db_path,
                        board_slug,
                        tenant,
                        handoff["builder"],
                        _review_feedback_refresh_intent(handoff),
                    )
                    handoff["checkout_journal_id"], _ = _record_review_refresh_source(
                        cursor,
                        task_id,
                        owner,
                        checkout_source,
                        fix=False,
                    )
                accepted = _persist_review_park(
                    cursor,
                    row,
                    task_meta,
                    now,
                    metadata_only=True,
                    record_followup=_record_feedback,
                )
                if accepted is None:
                    conn.rollback()
            return (
                dict(row, metadata=json.dumps(task_meta), updated_at=now)
                if accepted is not None
                else None
            )

        def _park_review(
            record_followup: Callable[[bool], None],
            *,
            stop_worker: bool,
            record_memory: Callable[[], None] | None = None,
            validate: Callable[[], bool] | None = None,
            branch_lease: dict[str, str] | None = None,
        ) -> bool:
            nonlocal park_attempted
            park_attempted = True
            if conn.in_transaction or (
                stop_worker and not _stop_owned_review_worker(row)
            ):
                return False
            if (
                checkout_probe_failed
                or _checkout_revision(workspace_path) != polled_checkout
                or _has_registered_worker_for_db(task_id, db_path.resolve())
            ):
                return False
            task_meta.pop(_OPERATOR_PR_REVIEW, None)
            anchored_park = isinstance(pending_park, dict) and pending_park.get(
                "checkout_anchor"
            )
            if not anchored_park:
                task_meta.pop("review_park_cleanup", None)
            task_meta.pop("legacy_review_park_pr", None)
            retained_workspace = (
                row["workspace_path"]
                if anchored_park or task_meta.get("terminal_pr_cleanup") is False
                else workspace_path
                if polled_checkout is not None
                else None
            )
            if (
                not anchored_park
                and (retained_workspace or branch_lease is not None)
                and (task_meta.get("terminal_pr_cleanup") is not False)
            ):
                # Commit the verdict and audit before Git. The pending intent
                # keeps the original PR and checkout pinned across quiet polls.
                owner = dict(row, assignee="human", workspace_path=retained_workspace)
                task_meta["review_park_cleanup"] = {
                    "owner": _park_cleanup_owner(owner, task_meta),
                    "pr_url": current_pr_url,
                    "pr_id": pr_data.get("id"),
                    "repo_path": str(repo_path.resolve()),
                    "checkout_revision": list(polled_checkout)
                    if polled_checkout is not None
                    else None,
                    **polled_worktree_capture,
                }
                if branch_lease is not None:
                    task_meta["review_park_cleanup"]["branch_lease"] = branch_lease
            elif (
                anchored_park
                and branch_lease is not None
                and park_binding_owned
                and pending_park.get("pr_id") == pr_data.get("id")
                and task_meta.get("terminal_pr_cleanup") is not False
            ):
                task_meta["review_park_cleanup"] = dict(
                    pending_park, branch_lease=branch_lease
                )
            committed = _commit_review_park(
                task_meta,
                record_followup,
                status="blocked",
                retained_workspace=retained_workspace,
                validate=validate,
            )
            if committed is None:
                return False
            if "review_park_cleanup" in task_meta:
                _cleanup_park_checkout(committed, task_meta)
            if record_memory is not None:
                record_memory()
            return True

        if has_actionable_feedback and (
            row["status"] in ("blocked", "todo")
            or (
                row["status"] == "running"
                and assignee == "zf-reviewer"
                and reviewer_orphan_recovered
            )
        ):
            if native_review is not None:
                return _hold_native_review(
                    task_meta,
                    "review changes requested",
                    record_followup=lambda _changed: _record_comments(),
                )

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
                        human_rejection = str(
                            c.get("state") or ""
                        ).upper() == "CHANGES_REQUESTED" and not body.startswith("[AI:")
                        if human_rejection:
                            record_rejection_memory(
                                conn,
                                board_slug=board_slug,
                                feedback=body,
                                task_id=task_id,
                                task_title=title,
                                author=c.get("author") or "human",
                            )
                        else:
                            extract_and_record_memory(
                                conn,
                                board_slug=board_slug,
                                text=body,
                                task_id=task_id,
                                author=c.get("author") or "zf-reviewer",
                            )
                    except Exception as exc:
                        _log.debug(
                            "Auto-record memory from review comment failed: %s", exc
                        )

            for c in new_pr_comments:
                processed_cmt_ids.update(_review_comment_identity_ids(c))

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)

            verdict = dict(
                pr_url=current_pr_url,
                pr_id=pr_data.get("id"),
                decision=decision,
                approval_id=approval_id,
                approval_at=approval_at,
                updated_at=pr_data.get("updatedAt"),
            )
            if pending is not None:
                conflict_repository = None
                if mergeable == "CONFLICTING":
                    conflict_repository = _polled_conflict_repository()
                    if conflict_repository is None:
                        return True
                # Later feedback belongs in the same builder handoff, not in
                # the verdict that owns the checkout's interrupted merge.
                if checkpoint["decision"] == "CHANGES_REQUESTED":
                    verdict["decision"] = "CHANGES_REQUESTED"
                if approval_at is None and (
                    checkpoint["approval_at"] is not None
                    or checkpoint["decision"] == "APPROVED"
                ):
                    verdict["approval_id"] = checkpoint.get("approval_id")
                    verdict["approval_at"] = checkpoint["approval_at"] or ""
                pending = dict(pending, feedback_verdict=verdict)
                task_meta["pending_review_builder_route"] = pending
                accepted = _checkpoint_feedback(initial=True)
                if accepted is None:
                    return True
                if new_pr_comments and board_slug:
                    _record_poll_memory(_record_feedback_memory)
                if checkout_ready:
                    _finish_builder_route(accepted, task_meta, pending)
                elif conflict_repository is not None and _within_conflict_retry_limit():
                    _dispatch_polled_conflict(accepted, conflict_repository)
                return True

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

            review_round = (
                int(
                    task_meta.get(
                        "review_round", task_meta.get("commit_review_count", 0)
                    )
                )
                + 1
            )
            max_review_rounds = int(
                os.environ.get("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2")
            )
            if review_round >= max_review_rounds:
                task_meta.pop("pending_review_builder_route", None)
                task_meta.pop("conflict_review_feedback", None)
                task_meta.pop("reviewer_orphan_recovered", None)
                if head_commit_sha:
                    task_meta["last_reviewed_commit"] = head_commit_sha
                task_meta["review_round"] = review_round
                task_meta["commit_review_count"] = review_round
                # This reviewer verdict closes the arbitration FIX brief.
                _cap_arb.close_fix_round(task_meta, now)
                # Teardown and publication run without a writer lock. The
                # park write rechecks this snapshot before applying the result.
                if (
                    checkout_probe_failed
                    or _checkout_revision(workspace_path) != polled_checkout
                    or not _stop_owned_review_worker(row)
                ):
                    return True

                cap_fence = (
                    _review_checkout_fence(
                        conn, task_id, db_path, _review_poll_snapshot(row)
                    )
                    if released_review is not None
                    else nullcontext(True)
                )
                with cap_fence as fd:
                    if fd is None:
                        return True
                    if released_review is not None:
                        observed = _read_pr_response(
                            _view_pr(current_pr_url, repo_path)
                        )
                        if (
                            observed is None
                            or observed.get("state") != "OPEN"
                            or _github_pr_identity(observed.get("url"))
                            != _github_pr_identity(current_pr_url)
                            or observed.get("id") != pr_data.get("id")
                            or observed.get("headRefOid") != head
                        ):
                            return True
                    request = _request_review_cap_arbitration(
                        row=row,
                        task_meta=task_meta,
                        head_sha=head_commit_sha,
                        rounds=max_review_rounds,
                        now=now,
                        pr_url=pr_data.get("url"),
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

                _park_review(
                    _record_cap_followup,
                    stop_worker=False,
                    record_memory=(
                        _record_feedback_memory
                        if new_pr_comments and board_slug
                        else None
                    ),
                )
                return True

            builder_author = (
                builder_author
                if builder_author in _disp.VALID_PROFILES
                else "zf-builder"
            )
            detail = (
                f"Review feedback received (Round {review_round}/{max_review_rounds}, {len(actionable_comments)} actionable comment(s)), routed back to {builder_author}"
                if actionable_comments
                else f"Changes requested by reviewer (Round {review_round}/{max_review_rounds}), routed back to {builder_author}"
            )
            pending = {
                "source": _review_builder_route_source(row),
                "repo_path": str(repo_path.resolve()),
                "builder": builder_author,
                "round": review_round,
                "head": head_commit_sha,
                "detail": detail,
                "verdict": verdict,
            }
            task_meta["pending_review_builder_route"] = pending

            from .worktree import (
                _capture_reauthorized_review_source,
                _capture_review_refresh_source,
            )

            with _review_checkout_fence(
                conn, task_id, db_path, _review_poll_snapshot(row)
            ) as fd:
                if fd is None:
                    return True
                saved_workspace = row["workspace_path"]
                if (
                    checkout_probe_failed
                    or not _matches_validated_checkout(saved_workspace, workspace_path)
                    or _checkout_revision(workspace_path) != polled_checkout
                ):
                    checkout_source = {
                        "workspace": saved_workspace,
                        "capture_lost": True,
                    }
                elif _legacy_review_checkout_retired(meta):
                    checkout_source = _capture_reauthorized_review_source(
                        cursor,
                        saved_workspace,
                        repo_path,
                        board_slug,
                        task_id,
                    )
                else:
                    checkout_source = _capture_review_refresh_source(
                        saved_workspace,
                        repo_path,
                        board_slug,
                        task_id,
                    )

            if _legacy_review_checkout_retired(meta) and checkout_source.get(
                "capture_lost"
            ):
                from .worktree import _review_checkout_identity

                # A recovered builder may have packaged from the retained checkout.
                # Reassign that workspace without treating it as a removal source.
                # Record the verdict only with the successful reassignment.
                if (
                    not workspace_path
                    or not head_commit_sha
                    or pr_state != "OPEN"
                    or mergeable not in ("MERGEABLE", "CONFLICTING")
                    or checkout_probe_failed
                    or not _matches_validated_checkout(saved_workspace, workspace_path)
                    or _checkout_revision(workspace_path) != polled_checkout
                    or _review_checkout_identity(
                        Path(workspace_path),
                        repo_path,
                        f"refs/heads/task/{task_id}",
                    )
                    is None
                    or not _stop_owned_review_worker(row)
                ):
                    return True

                def _record_preserved_feedback(_changed: bool) -> None:
                    _record_voided_request()
                    _record_comments()

                routed = _publish_builder_route(
                    row,
                    task_meta,
                    pending,
                    record_feedback=_record_preserved_feedback,
                    validate=lambda: (
                        _checkout_revision(workspace_path) == polled_checkout
                    ),
                )
                if routed and new_pr_comments and board_slug:
                    _record_poll_memory(_record_feedback_memory)
                return True

            if released_review is not None and checkout_source.get("capture_lost"):
                return True
            accepted = _checkpoint_feedback(
                initial=True, checkout_source=checkout_source
            )
            if accepted is None:
                return True
            if new_pr_comments and board_slug:
                _record_poll_memory(_record_feedback_memory)
            if checkout_ready and head_commit_sha:
                _finish_builder_route(accepted, task_meta, pending)
            elif released_review is not None and mergeable == "CONFLICTING":
                repository = _polled_conflict_repository()
                if repository is not None and _within_conflict_retry_limit():
                    _dispatch_polled_conflict(accepted, repository)
            return True
        elif released_review is not None and not is_approved and pending is None:
            if checkout_ready and _checkout_revision(workspace_path) == polled_checkout:
                task_meta.pop(_OPERATOR_PR_REVIEW)
                for c in new_pr_comments:
                    processed_cmt_ids.update(_review_comment_identity_ids(c))
                task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
                with conn:
                    _persist_review_park(
                        cursor,
                        row,
                        task_meta,
                        now,
                        metadata_only=True,
                        record_followup=lambda _changed: _record_comments(),
                    )
            elif (
                mergeable == "CONFLICTING"
                and _checkout_revision(workspace_path) == polled_checkout
            ):
                _retire_released_review("PR is conflicting; nothing deferred")
            return True
        elif not is_approved and (new_pr_comments or pending is not None):
            accepted = row
            if new_pr_comments or voided_request or alias_backfill:
                for c in new_pr_comments:
                    processed_cmt_ids.update(_review_comment_identity_ids(c))
                task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
                accepted = _checkpoint_feedback()
                if accepted is None:
                    return True
            if pending is not None:
                _finish_builder_route(accepted, task_meta, pending)
                return True
        elif is_approved and row["status"] in (
            "blocked",
            "todo",
            "running",
        ):
            for c in new_pr_comments:
                processed_cmt_ids.update(_review_comment_identity_ids(c))

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            task_meta.pop("reviewer_orphan_recovered", None)
            task_meta.pop("pending_review_builder_route", None)
            task_meta.pop("conflict_review_feedback", None)
            if fresh_local_block_id is not None:
                # Keep this approval usable on a retry, but not if the PR
                # advances without another verdict.
                task_meta["review_approval_requires_head"] = dict(
                    approval_fence,
                    block_id=fresh_local_block_id,
                    approved_head=head,
                )

            def _park_approval(
                reason: str,
                detail: str,
                *,
                changed_only: bool = False,
                branch_lease: dict[str, str] | None = None,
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

                return _park_review(
                    _record_approval,
                    stop_worker=True,
                    validate=validate_local_approval,
                    branch_lease=branch_lease,
                )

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
            automerge_active = (
                native_review is None
                and _disp.is_task_automerge_enabled(task_dict, board_dict)
            )

            # GitHub's merge rules are never bypassed: while a review still
            # requests changes, an approval park does not auto-merge, and a
            # conflicting PR is not merged by a poll. The human merge clears both.
            if (
                automerge_active
                and not automerge_canceled
                and decision != "CHANGES_REQUESTED"
                and mergeable != "CONFLICTING"
            ):
                if (
                    branch_pr_conflicts
                    or checkout_probe_failed
                    or not _owns_committed_snapshot(conn, *_review_poll_snapshot(row))
                    or _has_registered_worker_for_db(task_id, db_path.resolve())
                    or not _matches_validated_checkout(
                        row["workspace_path"], workspace_path
                    )
                    or _checkout_revision(workspace_path) != polled_checkout
                ):
                    return True
                # The row can be restored in the same second after the first
                # verdict read. Fence ownership, then recheck the exact audit.
                with _review_checkout_fence(
                    conn, task_id, db_path, _review_poll_snapshot(row)
                ) as fd:
                    if (
                        fd is None
                        or _has_registered_worker_for_db(task_id, db_path.resolve())
                        or _checkout_revision(workspace_path) != polled_checkout
                        or (
                            fresh_local_block_id is not None
                            and (
                                not _checkout_matches_approval_head()
                                or not _local_approval_is_current()
                            )
                        )
                    ):
                        return True
                    expected_head = (
                        head
                        if (
                            released_review is not None
                            or require_head_approval
                            and (
                                head_approved
                                or fresh_local_block_id is not None
                                or approval_fence.get("approved_head") == head
                            )
                        )
                        else None
                    )
                    if expected_head is not None:
                        merged, merge_msg = _disp.attempt_pr_automerge(
                            current_pr_url,
                            repo_path,
                            expected_head=expected_head,
                        )
                    else:
                        merged, merge_msg = _disp.attempt_pr_automerge(
                            current_pr_url, repo_path
                        )
                if merged and merge_msg == _AUTOMERGE_QUEUED:
                    # GitHub still needs this branch until its queued merge completes.
                    branch_lease = None
                    node_id = pr_data.get("id")
                    if (
                        isinstance(node_id, str)
                        and node_id
                        and head
                        and _github_pr_identity(pr_data.get("url")) is not None
                    ):
                        task_meta["review_queued_approval"] = {
                            "pr_url": current_pr_url,
                            "pr_id": node_id,
                            "head": head,
                        }
                        if (
                            renamed_from is None
                            and task_meta.get("terminal_pr_cleanup") is not False
                        ):
                            lease = _terminal_branch_lease(
                                task_id, current_pr_url, pr_data
                            )
                            if (
                                lease is not None
                                and _github_merge_pending(pr_data) is True
                            ):
                                branch_lease = lease
                    _park_approval(
                        "Reviewer approved; waiting for GitHub auto-merge",
                        "Reviewer approved PR; waiting for GitHub auto-merge",
                        changed_only=True,
                        branch_lease=branch_lease,
                    )
                    return True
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
                    task_meta.pop("review_approval_requires_head", None)
                    task_meta.pop(_OPERATOR_PR_REVIEW, None)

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

                    _complete_polled_pr(
                        task_meta,
                        _record_automerge,
                        pr_data,
                        expected_head=expected_head,
                    )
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

            if row["status"] == "blocked" and assignee == "human" and approval_parked:
                # The reviewer already parked this task. Record the head and
                # any late feedback without changing the reason or checkout.
                if (
                    fresh_local_block_id is not None
                    or new_pr_comments
                    or voided_request
                    or fix_round_closed
                    or discard_pending
                    or alias_backfill
                ):

                    def _record_approved_poll(_history_changed: bool) -> None:
                        _record_voided_request()
                        _record_comments()

                    _persist_review_park(
                        cursor,
                        row,
                        task_meta,
                        now,
                        metadata_only=True,
                        record_followup=_record_approved_poll,
                        validate=validate_local_approval,
                    )
                elif (
                    observation is not None
                    and renamed_from is None
                    and not branch_pr_conflicts
                    and not checkout_probe_failed
                ):

                    def _probe_display_queue() -> bool | None:
                        # Reuse the routing result; only optional reads spend the budget.
                        if merge_pending is not None:
                            return merge_pending
                        if (
                            display_queue_budget is not None
                            and not display_queue_budget.try_consume(task_id)
                        ):
                            return None
                        return _github_merge_pending(pr_data)

                    observation.update(
                        _pipeline.pr_observation(
                            row,
                            meta,
                            pr_data,
                            head_approved=head_approved,
                            probe_queue=_probe_display_queue,
                        )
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
        return native_review is not None
    except _PackageCheckoutChanged as exc:
        conn.rollback()
        log_step_state("pr_poll", task_id, "skip", str(exc))
        return True
    except Exception as exc:
        conn.rollback()
        log_step_state("pr_poll", task_id, "error", str(exc))
        _log.info("Reviewer PR check skipped for task %s: %s", task_id, exc)
        if (
            park_attempted
            or pinned_poll
            or branch_pr_conflicts
            or pr_state in ("MERGED", "CLOSED")
        ):
            return True
        try:
            _check_poll_owner()
        except (OSError, ValueError):
            return True
        return _has_registered_worker_for_db(task_id, owner_db)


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


def _worker_log_tail(task_id: str, max_chars: int = 4000) -> str:
    """Return a bounded tail of the worker log for blocked-task context."""
    try:
        import dispatcher as _disp

        log_path = _disp._worker_log_path(task_id)
        if not log_path.is_file():
            return "(worker log unavailable)"
        with log_path.open("rb") as log_file:
            log_file.seek(max(0, log_path.stat().st_size - max_chars * 4))
            output = log_file.read().decode("utf-8", errors="replace").strip()
        return output[-max_chars:] or "(worker log was empty)"
    except OSError as exc:
        return f"(could not read worker log: {exc})"


def _handle_packaging_failure(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    err_msg: str,
    now: int,
    meta: dict[str, Any],
) -> None:
    if _legacy_fence.active():
        return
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
        if cursor.rowcount == 1:
            _pipeline.record_packaging_retry(cursor, row, next_meta, now)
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
    if current["status"] == "blocked" and previous.get("sessions") != meta.get(
        "sessions"
    ):
        return None
    if any(
        previous.get(key) and not meta.get(key)
        for key in ("awaiting_pr", "reviewer_handoff_pending")
    ) or (
        _has_pending_worker_outcome(previous) and not _has_pending_worker_outcome(meta)
    ):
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
    if _legacy_fence.active():
        return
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
        "package.route_reviewer",
        task_id,
        "skip",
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
    _disp = _d()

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
    row: sqlite3.Row | dict[str, Any], meta: dict[str, Any]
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


def _has_detached_worker_fields(
    row: sqlite3.Row | dict[str, Any], meta: dict[str, Any]
) -> bool:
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
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    *,
    allow_timed_out: bool = False,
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


def _has_confirmed_reaped_builder(
    row: sqlite3.Row | dict[str, Any], meta: dict[str, Any]
) -> bool:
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
        "human",
        "zf-reviewer",
        "zf-orchestrator",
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
    row: sqlite3.Row | dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    """Stop under the writer lock only while the observed handoff still owns the row."""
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
    conn = cursor.connection
    started_transaction = not conn.in_transaction
    if _lock_packaging_snapshot(cursor, {"id": task_id, **dict(row)}) is None:
        return False, None
    if not _stop_worker_for_cleanup(
        task_id,
        cursor,
        phase,
        pid=pid,
        identity=identity,
        db_path=db_path,
        require_target=True,
    ):
        if started_transaction:
            conn.rollback()
        return False, None
    cleared = _clear_confirmed_worker_evidence(
        cursor,
        task_id,
        expected_status=row["status"],
        expected_assignee=row["assignee"],
        expected_metadata=row["metadata"],
        expected_worker_pid=row["worker_pid"],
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
    if _legacy_fence.active():
        return False
    _disp = _d()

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
            current,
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
        "pending_review_builder_route",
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
    if meta.get(
        "terminal_pr_cleanup"
    ) is not False and not _legacy_review_checkout_retired(meta):
        _remove_packaging_worktrees(workspace_path, repo_path, board_slug, task_id)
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
    idempotently. A branch with no commits is retried once, then blocked for
    human review rather than treated as successful completion.
    """
    if _legacy_fence.active():
        log_step_state("package", str(row["id"]), "deferred", _legacy_fence.REFUSAL)
        return False
    _disp = _d()

    task_id = str(row["id"])
    title = row["title"]
    assignee = row["assignee"]
    had_conflict = False
    steps = StepTracker(task_id)
    pr_url = str(row["pr_url"] or "")
    if "pending_checkout_add" in meta:
        steps.end("skip", "checkout provisioning is still pending")
        return False
    if _LEGACY_REVIEW_CAP_CHECKOUT in meta:
        steps.end("skip", "retained review-cap checkout cannot be packaged")
        return False
    if _has_pending_worker_outcome(meta):
        steps.end("skip", "waiting for the reaper to process the worker outcome")
        return False

    finish_observation = None

    def _park_unverifiable_conflicts(reason: str, details: str) -> None:
        try:
            with conn:
                previous = _lock_packaging_snapshot(cursor, row)
                if previous is None:
                    return
                next_meta = dict(
                    meta, blocked_reason=reason, blocked_reason_type="stuck"
                )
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
        finish_observation = _pipeline.begin_packaging(row, db_path, conn)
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
                cursor,
                task_id,
                initial_conflicts,
                now,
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

        # Deterministic Precommit check
        steps.start("package.precommit")
        precommit_ok, precommit_out, precommit_code = _disp.run_deterministic_precommit(
            Path(workspace_path), target_branch=target_branch or None
        )
        if not precommit_ok:
            if finish_observation is not None:
                finish_observation()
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
            db_path=db_path,
        )
        if not slop_ok:
            if finish_observation is not None:
                finish_observation()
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
            replacement = _pipeline.begin_packaging(row, db_path, conn)
            if finish_observation is not None:
                finish_observation()
            finish_observation = replacement

        steps.start("package.commit")
        subject, commit_body = _disp.format_conventional_message(title, task_id)
        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        # Compare the committed row, including any retry metadata cleared above.
        if not _owns_committed_snapshot(conn, *_review_poll_snapshot(row)):
            steps.end("skip", "task changed during packaging")
            return False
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
            steps.end(
                "fail", f"post-merge conflict state unverifiable: {_leftover_err}"
            )
            _park_unverifiable_conflicts(
                f"Post-merge conflict state unverifiable; manual resolution required: {_leftover_err}",
                f"Post-merge conflict state could not be verified; not pushing (fail-closed): {_leftover_err}",
            )
            return False
        if leftover_conflicts:
            steps.end("fail", f"leftover conflict markers: {leftover_conflicts}")
            _disp._handle_local_merge_conflict(
                cursor,
                task_id,
                leftover_conflicts,
                now,
                expected_row=row,
                db_path=db_path,
            )
            return False

        if not _owns_committed_snapshot(conn, *_review_poll_snapshot(row)):
            steps.end("skip", "task changed during packaging")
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

        if finish_observation is not None:
            finish_observation()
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
        if finish_observation is not None:
            finish_observation()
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
            # Retry once, then preserve the checkout and let a human decide.
            no_commit_retries = int(meta.get("no_commit_retries") or 0)
            where, expected = _review_poll_snapshot(row)
            current = cursor.execute(
                "SELECT status, assignee, metadata, worker_pid, started_at "
                f"FROM tasks WHERE {where}",
                expected,
            ).fetchone()
            if current is None:
                steps.end("skip", "task changed during packaging; preserving worktree")
                return False
            try:
                original_meta = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                original_meta = {}
            confirmed_reaped = isinstance(
                original_meta, dict
            ) and _has_confirmed_reaped_builder(row, original_meta)
            # Both paths must lock the original packaging snapshot. A fresh
            # row can retain worker evidence after Recover revokes stop authority.
            if confirmed_reaped:
                stopped = _lock_packaging_snapshot(cursor, row) is not None
                cleared_meta = original_meta
            else:
                phase = (
                    "package.no_commit_retry"
                    if no_commit_retries < 1
                    else "package.no_commit_blocked"
                )
                stopped, cleared_meta = _stop_task_worker_and_clear_evidence(
                    cursor,
                    task_id,
                    phase,
                    db_path,
                    now,
                    row,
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
                or stopped_row["status"] != row["status"]
                or stopped_row["assignee"] != row["assignee"]
                or not isinstance(persisted_meta, dict)
                or persisted_meta != cleared_meta
                or _has_unresolved_worker_evidence(stopped_row, persisted_meta, db_path)
            ):
                steps.end(
                    "skip",
                    "worker stop or outcome evidence remains unresolved; preserving worktree",
                )
                return False
            meta.clear()
            meta.update(persisted_meta)
            for key in (
                "awaiting_pr",
                "packaging_retries",
                "last_packaging_error",
                "legacy_packaging_worker_detached",
                "reviewer_handoff_pending",
                "reviewer_handoff_worker_stop_unconfirmed",
                "last_reviewer_handoff_error",
            ):
                meta.pop(key, None)

            if no_commit_retries < 1:
                steps.end(
                    "fail", "no commits between branch and main; retrying builder"
                )
                meta["no_commit_retries"] = no_commit_retries + 1
                meta.pop("blocked_reason", None)
                meta.pop("blocked_reason_type", None)
                cursor.execute(
                    "UPDATE tasks SET status = 'todo', assignee = 'zf-builder', worker_pid = NULL, "
                    "started_at = NULL, blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta), now, task_id),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'no_commits_retry', 'Worker exited with no commits on the task branch; re-dispatching builder once with packaging state cleared.', ?)",
                    (task_id, now),
                )
                conn.commit()
                return False
            steps.end("skip", "no commits between branch and main")
            reason = "No commits between branch and main after the builder retry."
            meta["blocked_reason"] = reason
            meta["blocked_reason_type"] = "no-commits"

            worker_output = _worker_log_tail(task_id)
            comment = (
                f"{reason} Task moved to blocked for human review; the worktree was retained.\n\n"
                f"Last worker output:\n{worker_output}"
            )
            _log.warning(
                "Task %s blocked after retrying packaging with no commits", task_id
            )
            cursor.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', worker_pid = NULL, started_at = NULL, blocked_reason = ?, metadata = ?, updated_at = ? WHERE id = ?",
                (reason, json.dumps(meta), now, task_id),
            )
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'dispatcher', ?, ?)",
                (task_id, comment, now),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'no_commits_blocked', ?, ?)",
                (task_id, reason, now),
            )
            conn.commit()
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
    finally:
        if finish_observation is not None:
            finish_observation()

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
    if _legacy_fence.active():
        return False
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
        if not (_is_stop_marker_error(exc) or _is_worker_teardown_unconfirmed(exc)):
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


def _authorize_manual_pr_close(task_id: str, pr_url: str) -> dict[str, Any] | None:
    """Resolve an explicit Done action to a GitHub node before taking a DB writer."""
    identity = _github_pr_identity(pr_url)
    if identity is None:
        return None
    owner, repo, number = identity
    canonical_url = f"https://github.com/{owner}/{repo}/pull/{number}"
    data = _read_pr_for_branch_cleanup(canonical_url, None)
    node, state = data.get("id"), data.get("state")
    if (
        not isinstance(node, str)
        or not node.strip()
        or state not in ("OPEN", "CLOSED", "MERGED")
        or _github_pr_identity(data.get("url")) != identity
    ):
        return None
    return {
        "pr_url": pr_url,
        "manual_pr_id": node,
        "branch_lease": _terminal_branch_lease(task_id, canonical_url, data)
        if state == "OPEN"
        else None,
    }


def _close_terminal_pr(
    task_id: str,
    pr_id: str,
    repo_path: Path | None,
    fd: int,
) -> bool:
    if _legacy_fence.active():
        return False
    from .worktree import _inherit_checkout_lock

    # The URL can be reused between preflight and mutation. Close and comment
    # on the pinned node itself, never on a repository/number lookup.
    query = """
        mutation($id: ID!, $comment: String!) {
          closePullRequest(input: {pullRequestId: $id}) { pullRequest { id state } }
          addComment(input: {subjectId: $id, body: $comment}) { __typename }
        }
    """
    try:
        with _inherit_checkout_lock(fd) as options:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "--hostname",
                    "github.com",
                    "-f",
                    f"query={query}",
                    "-f",
                    f"id={pr_id}",
                    "-f",
                    "comment=Task manually closed in Zero Factory; archiving this PR.",
                ],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=30,
                **options,
            )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if not data.get("errors"):
                pr = data["data"]["closePullRequest"]["pullRequest"]
                if pr["id"] == pr_id and pr["state"] == "CLOSED":
                    return True
        log_step_state(
            "done.cleanup", task_id, "deferred", "GitHub did not confirm the PR close"
        )
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        log_step_state("done.cleanup", task_id, "deferred", str(exc))
    return False


def _archive_manual_terminal_pr(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    db_path: Path,
    repo_path: Path | None,
    now: int | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Archive only the authorized node, then commit the audit."""
    if _legacy_fence.active():
        return None
    task_id = str(row["id"])
    pending = meta["terminal_pr_cleanup"]
    pinned = pending.get("manual_pr_id")
    if not isinstance(pinned, str) or not pinned.strip():
        return None
    identity = _github_pr_identity(row["pr_url"])
    if identity is None:
        log_step_state("done.cleanup", task_id, "skip", "missing GitHub PR identity")
        return None
    owner, repo, number = identity
    canonical_url = f"https://github.com/{owner}/{repo}/pull/{number}"
    cwd = repo_path if repo_path and repo_path.is_dir() else None
    pr_data = _read_pr_for_branch_cleanup(canonical_url, cwd)
    state = pr_data.get("state")
    node = pr_data.get("id")
    terminal = state in ("MERGED", "CLOSED")
    observed = _github_pr_identity(pr_data.get("url"))
    if (
        pinned != node
        or (not terminal and state != "OPEN")
        or (
            observed != identity
            and not (terminal and _matches_renamed_pr(identity, observed, pinned, cwd))
        )
    ):
        log_step_state(
            "done.cleanup",
            task_id,
            "deferred",
            "PR response does not match the archived PR pin",
        )
        return None
    snapshot = _review_poll_snapshot(row)
    with _review_checkout_fence(cursor.connection, task_id, db_path, snapshot) as fd:
        if (
            fd is None
            or _has_registered_worker_for_db(task_id, db_path.resolve())
            or (not terminal and not _close_terminal_pr(task_id, pinned, cwd, fd))
        ):
            return None
    updated_meta = dict(meta)
    del updated_meta["close_pr"]
    if observed != identity:
        updated_meta["terminal_pr_cleanup"] = dict(
            meta["terminal_pr_cleanup"], branch_lease=None
        )
    where, expected = snapshot
    with cursor.connection:
        cursor.execute(
            f"UPDATE tasks SET metadata = ?, updated_at = COALESCE(?, updated_at) WHERE {where}",
            (json.dumps(updated_meta), now, *expected),
        )
        if cursor.rowcount != 1:
            return None
        _record_manual_pr_close(cursor, task_id, now)
    updated_row = dict(row, metadata=json.dumps(updated_meta))
    if now is not None:
        updated_row["updated_at"] = now
    return updated_row, updated_meta


def _record_manual_pr_close(
    cursor: sqlite3.Cursor, task_id: str, now: int | None
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'manual_done', 'Task manually closed by human; PR archived', ?)",
        (task_id, now),
    )


def _finalize_terminal_done(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    repo_alias: str | None,
    now: int,
) -> None:
    """Clean committed Done tasks without authorizing a different checkout."""
    if _legacy_fence.active():
        return
    _disp = _d()
    from .worktree import _provisioned_terminal_inventory

    if "pending_checkout_add" in meta:
        return

    conn = cursor.connection
    db_path = database_path_for_connection(conn)
    if db_path is None:
        return
    task_id = str(row["id"])
    pending = meta.get("terminal_pr_cleanup")
    # An unresolved journal, including a stale journal after relinking,
    # never grants permission to capture whoever now occupies its paths.
    has_checkout_journal = not _TERMINAL_CHECKOUT_JOURNAL_KEYS.isdisjoint(meta)
    preserve_workspace = (
        has_checkout_journal
        or "terminal_pr_cleanup" in meta
        or "review_park_cleanup" in meta
    )
    close_request = meta.get("close_pr")
    close_pr = bool(close_request)
    manual_pending = isinstance(pending, dict) and pending.get("manual") is True
    authorization = pending if manual_pending else close_request
    pin = authorization.get("manual_pr_id") if isinstance(authorization, dict) else None
    if not close_pr:
        retirement = None
    elif (
        isinstance(close_request, dict) and close_request.get("pr_url") != row["pr_url"]
    ) or (manual_pending and not _owns_terminal_pr_checkout(row, pending)):
        retirement = (
            "manual_close_retired",
            "PR or checkout changed before manual close completed",
        )
    elif _github_pr_identity(row["pr_url"]) is None:
        retirement = (
            "manual_close_retired",
            "The linked PR is not a valid GitHub pull request. Correct the link, reopen the task, then move to Done.",
        )
    elif not isinstance(pin, str) or not pin.strip():
        retirement = (
            "manual_close_unverified",
            "No verified GitHub PR was authorized. Verify the linked PR and move to Done again to authorize its archival.",
        )
    else:
        retirement = None
    if retirement is not None:
        # No old request may acquire a new PR or checkout owner during polling.
        action, details = retirement
        updated_meta = dict(meta, terminal_pr_cleanup=False)
        del updated_meta["close_pr"]
        if action == "manual_close_unverified":
            # This only enables a new operator action; the dispatcher cannot
            # infer a node or cleanup authority from the original URL.
            updated_meta["manual_close_renewal_pr"] = row["pr_url"]
        else:
            updated_meta.pop("manual_close_renewal_pr", None)

        def _record_retired_close(_changed: bool) -> None:
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'dispatcher', ?, ?, ?)",
                (task_id, action, details, now),
            )

        with conn:
            _persist_review_park(
                cursor,
                row,
                updated_meta,
                now,
                metadata_only=True,
                retire_park_cleanup=True,
                record_followup=_record_retired_close,
            )
        return
    if _owns_terminal_pr_checkout(row, pending) and (
        pending.get("manual") is True or not close_pr
    ):
        branch_repo_path = None
        saved_repo = pending.get("repo_path")
        if (
            not close_pr
            and pending.get("branch_lease")
            and (not isinstance(saved_repo, str) or not Path(saved_repo).is_dir())
            and (
                not pending.get("checkout_anchor", row["workspace_path"])
                or pending.get("preserve_workspace") is True
            )
        ):
            # The lease fixes the remote target. Resolve only a local
            # execution directory, without acquiring checkout ownership.
            branch_repo_path, _ = _resolve_task_repo(
                _disp, cursor, row, repo_alias, "done.cleanup"
            )
        _cleanup_terminal_pr_checkout(
            cursor,
            row,
            meta,
            db_path,
            stop_worker=True,
            now=now if pending.get("manual") is True else None,
            branch_repo_path=branch_repo_path,
        )
        return
    workspace_path = row["workspace_path"]
    provisioned = None
    if pending is False and workspace_path and not has_checkout_journal:
        # A dispatcher terminal poll preserves retired ownership; only a
        # fresh manual Done action can renew it with exact provisioning proof.
        latest = cursor.execute(
            "SELECT action, actor, details FROM task_activity WHERE task_id = ? "
            "AND action IN ('move', 'merged', 'closed', 'manual_done', 'manual_close_retired', 'manual_close_unverified') "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if close_pr or (
            latest is not None
            and latest[0] == "move"
            and latest[1] != "dispatcher"
            and not (latest[1] or "").startswith("zf-")
            and (latest[2] or "").startswith("Moved from ")
            and latest[2].endswith(" to done")
        ):
            provisioned = _provisioned_terminal_inventory(
                cursor, task_id, workspace_path
            )
    repo_path = None
    if close_pr or (workspace_path and (not preserve_workspace or provisioned)):
        # Done never rediscovers a checkout. Capture its repository once;
        # an archived PR lease may separately resolve a missing execution path.
        if _LEGACY_REVIEW_CAP_CHECKOUT not in meta:
            repo_path = _checkout_common_repo(workspace_path)
        if repo_path is None or not repo_path.is_dir():
            repo_path, _ = _resolve_task_repo(
                _disp, cursor, row, repo_alias, "done.cleanup"
            )
    if close_pr or (workspace_path and (not preserve_workspace or provisioned)):
        # Capture once, before teardown or any GitHub mutation, including a
        # close without a checkout. Retries must retain the original PR pin.
        capture_workspace = workspace_path and (not preserve_workspace or provisioned)
        if provisioned:
            # Provisioning already recorded the exact linked checkouts.
            capture = (
                {"worktree_inventory": provisioned}
                if workspace_path in provisioned
                else {}
            )
        elif capture_workspace and repo_path is not None:
            capture = _capture_terminal_worktrees(
                workspace_path, repo_path, row["board_slug"], task_id
            )
        else:
            capture = {}
        if close_pr or not preserve_workspace or capture:
            updated_meta = dict(
                meta,
                terminal_pr_cleanup={
                    "owner": _terminal_checkout_owner(row),
                    "manual": True,
                    "repo_path": str(repo_path.resolve())
                    if repo_path is not None
                    else None,
                    **capture,
                    "preserve_workspace": preserve_workspace and not capture,
                },
            )
            if close_pr:
                updated_meta["terminal_pr_cleanup"].update(
                    manual_pr_id=pin,
                    branch_lease=close_request.get("branch_lease"),
                )
            with conn:
                changed = _persist_review_park(
                    cursor,
                    row,
                    updated_meta,
                    now,
                    metadata_only=True,
                    retire_park_cleanup=True,
                )
            if changed is not None:
                owned = dict(row, metadata=json.dumps(updated_meta), updated_at=now)
                _cleanup_terminal_pr_checkout(
                    cursor,
                    owned,
                    updated_meta,
                    db_path,
                    stop_worker=True,
                    now=now,
                )
            return
    if not preserve_workspace or pending is False:
        return
    snapshot = _review_poll_snapshot(row)
    with _review_checkout_fence(conn, task_id, db_path, snapshot) as fd:
        if fd is None:
            return
    updated_meta = dict(meta)
    # A stale poll intent never authorizes generic Done cleanup.
    updated_meta["terminal_pr_cleanup"] = False
    with conn:
        _persist_review_park(
            cursor,
            row,
            updated_meta,
            now,
            metadata_only=True,
            retire_park_cleanup=True,
        )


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

# Allocated only if this qualified CLI generation launches a loop.
_dispatcher_generation: str | None = None
_HOME_CHANGED = _paths._HOME_CHANGED


def get_dispatcher_owner_lock_path() -> Path:
    """Path of the lock held for the whole life of the dispatch loop.

    Distinct from the per-cycle lock: it says *who owns the loop*, not merely
    that a cycle is executing right now.
    """
    return Path(f"{get_dispatcher_lock_path()}.owner")


def _acquire_dispatcher_owner_lock(
    lock_path: Path, *, create: bool = True
) -> tuple[int | None, bool]:
    """Try to become the dispatch-loop owner.

    Returns ``(fd, acquired)``. ``acquired`` is False only when another loop
    (a thread or a whole process) holds the lock; the fd must then not be used.
    Ownership is advisory: when the filesystem refuses ``flock`` outright we fail
    open, exactly like the per-cycle lock, rather than never dispatching again.
    """
    lock_fd: int | None = None
    try:
        if create:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_flags = os.O_RDWR | (os.O_CREAT if create else 0)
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
        if not create and isinstance(e, FileNotFoundError):
            return None, True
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
    Probing an unused path must not create a lock file.
    """
    lock_fd, acquired = _acquire_dispatcher_owner_lock(
        get_dispatcher_owner_lock_path(), create=False
    )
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
    stop_event: threading.Event | None = None,
    owner_fd: int | None = None,
    run_cycle: Callable[[], dict[str, Any]] | None = None,
    owner_paths: _paths._DispatchPaths | None = None,
):
    """Background polling daemon thread for Kanban dispatch.

    Holds the ownership lock (``owner_fd``) until the loop exits, so that other
    processes loading this plugin do not start a second dispatcher.
    """
    stop_event = stop_event if stop_event is not None else _dispatcher_stop_event
    try:
        while not stop_event.is_set():
            try:
                # Refuse fresh work after the launcher's lexical home moves;
                # the cycle itself uses the paths that preparation validated.
                if owner_paths is not None and not owner_paths.home_matches():
                    _log.warning(_HOME_CHANGED)
                    break
                result = (run_cycle or run_dispatch_cycle)()
                if isinstance(result, dict) and result.get("message") == _HOME_CHANGED:
                    _log.warning(_HOME_CHANGED)
                    break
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


def _runtime_home_matches(home: Path) -> bool:
    if __package__ == "dispatcher":
        return True  # Standalone callers and cycles share the same import graph.
    return os.path.normcase(home) == _runtime_state.hermes_scope


def _bind_background_cycle(
    snapshot: _paths._DispatchPaths,
) -> Callable[[], dict[str, Any]]:
    def tick() -> dict[str, Any]:
        with _paths._use_dispatch_paths(snapshot):
            return run_dispatch_cycle()

    return tick


def _background_cycle() -> Callable[[], dict[str, Any]]:
    snapshot = _paths._dispatch_paths.get()
    assert snapshot is not None
    if __package__ != "dispatcher":
        root = sys.modules[__package__.rpartition(".")[0]]
        if getattr(root, "_zerofactory_hermes_scope", None) is None:
            from ..dashboard.plugin_api import _stable_package_name

            # Use a private graph whose siblings survive Hermes' CLI eviction.
            global _dispatcher_generation
            if _dispatcher_generation is None:
                _dispatcher_generation = uuid.uuid4().hex
            package = _stable_package_name(
                dispatcher_generation=_dispatcher_generation,
                scope=_runtime_state.hermes_scope,
            )
            scheduler = import_module(f"{package}.dispatcher.scheduler")
            return scheduler._bind_background_cycle(snapshot)
    return _bind_background_cycle(snapshot)


def start_background_dispatcher(
    *,
    on_home_change: Callable[[str], None] | None = None,
    before_start: Callable[[], None] | None = None,
) -> bool:
    """Start the background dispatcher daemon thread unless a loop already exists.

    There is exactly one dispatch loop per machine. A second call - from this
    copy of the module, from another copy loaded into the same process, or from
    another process - adopts the running loop or declines, and returns False.

    Returns True if a new thread was started, False if already running or skipped.
    Optionally report a stale home or prepare the validated scope before starting.
    """
    # Preserve the launcher's lexical Hermes context, not this start snapshot.
    launch_context = copy_context()
    snapshot = _capture_dispatch_paths()
    if snapshot is None or not _runtime_home_matches(snapshot.home):
        _log.warning(_HOME_CHANGED)
        if on_home_change is not None:
            on_home_change(_HOME_CHANGED)
        return False
    global _dispatcher_thread
    with _paths._use_dispatch_paths(snapshot):
        validate_zerofactory_db_path(
            snapshot.requested_database, resolved_db=snapshot.database
        )
        if before_start is not None:
            before_start()
        if is_worker_or_child_process():
            _log.debug("Skipping background dispatcher in worker/child process")
            return False
        owner_lock_path = get_dispatcher_owner_lock_path()
        with _dispatcher_lock:
            for thread in live_dispatcher_threads():
                if _thread_is_stopping(thread):
                    # A loop that was told to stop still owns the lock until it exits.
                    thread.join(timeout=2.0)
            for thread in live_dispatcher_threads():
                if not _thread_is_stopping(thread):
                    _dispatcher_thread = thread
                    return False
            owner_fd, acquired = _acquire_dispatcher_owner_lock(owner_lock_path)
            if not acquired:
                _log.info(
                    "Zero Factory Kanban background dispatcher not started here: "
                    "another process owns the dispatch loop"
                )
                return False
            try:
                run_cycle = _background_cycle()
                _dispatcher_stop_event.clear()
                thread = threading.Thread(
                    target=launch_context.run,
                    args=(
                        _dispatcher_loop,
                        _dispatcher_stop_event,
                        owner_fd,
                        run_cycle,
                        snapshot,
                    ),
                    name=DISPATCHER_THREAD_NAME,
                    daemon=True,
                )
                thread._zf_stop_event = _dispatcher_stop_event  # type: ignore[attr-defined]
                thread.start()
            except Exception:
                if owner_fd is not None:
                    os.close(owner_fd)
                raise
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
