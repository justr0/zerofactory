"""Core dispatch loop, task claiming, scheduling, and background thread management."""

from __future__ import annotations

import json
import errno
import os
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
from pathlib import Path
from typing import Any

try:
    from ..git_url import parse_git_url
except (ImportError, ValueError):
    from git_url import parse_git_url

try:
    from ..paths import derive_task_stage
except (ImportError, ValueError):
    from paths import derive_task_stage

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
from . import review_cap_arbitration as _cap_arb
from .process_manager import is_process_group_alive, is_signal_safe_target
from .reaper import _current_worker_handle
from .state_machine import transition_task


def _begin_spawn_failure_update(
    conn: sqlite3.Connection, task_id: str, assignee: str, execution_id: str
) -> dict[str, Any] | None:
    """Lock and verify the failed spawn still owns its running task claim."""
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        conn.rollback()
        return None
    status, current_assignee, raw_meta = row
    try:
        current_meta = json.loads(raw_meta or "{}")
    except (TypeError, ValueError):
        current_meta = {}
    if (
        status != "running"
        or current_assignee != assignee
        or current_meta.get("worker_execution_id") != execution_id
    ):
        conn.rollback()
        return None
    return current_meta


def _count_running_agent_tasks(cursor: sqlite3.Cursor) -> int:
    """Count running tasks in agent stages, excluding deterministic packaging."""
    rows = cursor.execute(
        "SELECT status, assignee, pr_url, metadata FROM tasks WHERE status = 'running'"
    ).fetchall()
    return sum(
        derive_task_stage(
            row["status"], row["assignee"], row["pr_url"], row["metadata"]
        )
        != "packaging"
        for row in rows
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


def _spawned_worker_is_stale(cursor, task_id, assignee):
    """True when the task no longer awaits the worker just spawned for it.

    A re-route can land between this cycle's row read and the end of the spawn
    (claim -> spawn is about 12 s). The claim guards only ``status``, so the
    operator's new assignee may already be on the row while this worker was
    built for the old role. An unreadable row keeps the previous behaviour.
    """
    try:
        cursor.execute("SELECT status, assignee FROM tasks WHERE id = ?", (task_id,))
        row = cursor.fetchone()
    except sqlite3.Error:
        return False
    if row is None or "status" not in row.keys():
        return True
    return row["status"] != "running" or (
        normalize_assignee(row["assignee"] or "zf-builder") != assignee
    )


def _release_stale_claim(cursor, task_id, now):
    """Return a row still marked running by a stale claim to the todo queue."""
    cursor.execute("SELECT status, metadata FROM tasks WHERE id = ?", (task_id,))
    row = cursor.fetchone()
    if row is None or row["status"] != "running":
        return
    try:
        meta = json.loads(row["metadata"] or "{}")
    except Exception:
        meta = {}
    if isinstance(meta, dict):
        meta.pop("spawning_at", None)
        cursor.execute(
            "UPDATE tasks SET status = 'todo', metadata = ?, updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (json.dumps(meta), now, task_id),
        )
    else:
        cursor.execute(
            "UPDATE tasks SET status = 'todo', updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            (now, task_id),
        )


def _previous_worker_group_is_alive(
    task_id: str, metadata: dict[str, Any], worker_pid: int | None
) -> bool:
    """Reap a tracked child, then probe its validated group once before takeover."""
    worker_meta = dict(metadata)
    worker_meta["worker_pid"] = metadata.get("worker_pid") or worker_pid
    proc, pid = _current_worker_handle(task_id, worker_meta)
    if proc is not None and proc.poll() is not None:
        if _active_workers.get(task_id) is proc:
            _active_workers.pop(task_id, None)
    if pid is None:
        return False
    if not is_signal_safe_target(pid):
        return True
    return is_process_group_alive(pid)


def _recovered_spawn_metadata(cursor, task_id: str, execution_id: str):
    """Return metadata when Recover re-queued this exact in-flight spawn."""
    try:
        cursor.execute("SELECT status, metadata FROM tasks WHERE id = ?", (task_id,))
        row = cursor.fetchone()
        if row is None or row["status"] != "todo":
            return None
        recovered_meta = json.loads(row["metadata"] or "{}")
    except (sqlite3.Error, TypeError, ValueError):
        return None
    if (
        isinstance(recovered_meta, dict)
        and recovered_meta.get("recovered_worker_execution_id") == execution_id
    ):
        return recovered_meta
    return None


# Parks that wait on a person or the arbiter rather than on a parent task.
_DECISION_WAIT_PARK_TYPES = frozenset({"approved", "human-gate", "stuck"})


def _waits_on_a_decision(task_meta: Any, *, status: Any, assignee: Any) -> bool:
    """A blocked task that waits on a decision, not on its parents.

    Step 1 releases a blocked child once its parents are done; a decision-wait
    park had its parents done before it was parked, so that is no release
    signal. The review-cap park, an open fix round and the typed parks
    ``approved``, ``human-gate`` and ``stuck`` all hold.
    """
    if not isinstance(task_meta, dict):
        return False
    if _cap_arb.is_review_cap_park(task_meta, status=status, assignee=assignee):
        return True
    if _cap_arb.fix_round_brief(task_meta):
        return True
    park_type = str(task_meta.get("blocked_reason_type") or "").strip().lower()
    return park_type in _DECISION_WAIT_PARK_TYPES


def run_dispatch_cycle(db_path: Path | None = None) -> dict[str, Any]:
    """Execute one full dispatch cycle."""
    import dispatcher as _disp

    _subprocess = getattr(_disp, "subprocess", subprocess)

    if db_path is None:
        db_path = _disp.get_db_path()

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

                # 0. Load global settings
                try:
                    settings = load_settings(cursor)
                except Exception:
                    settings = {}

                # 1. Unblock tasks whose parent dependencies are all done
                cursor.execute("""
                    SELECT id, title, status, assignee, metadata FROM tasks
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
                    if _waits_on_a_decision(
                        row_meta, status=row["status"], assignee=row["assignee"]
                    ):
                        # A decision-wait park (review cap, human HOLD, approval
                        # awaiting merge, stuck worker, open fix round) does not
                        # wait on its parents. Unblocking it here dispatched a
                        # builder with no verdict, voided the open request, lifted
                        # human HOLDs and restarted stuck workers every cycle.
                        continue
                    transition_task(conn, row["id"], "todo", actor="dispatcher")
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'unblock', 'All parent dependencies satisfied; moved to todo', ?)",
                        (row["id"], now),
                    )
                    unblocked += 1

                # 2. Reap finished workers and dispatch Todo tasks to Running
                reaped = _disp.reap_active_workers(cursor, now)
                _disp.reap_active_scanners()

                max_active_tasks = int(
                    settings.get("max_active_tasks", DEFAULT_MAX_ACTIVE_TASKS)
                )
                max_llm_workers = int(
                    settings.get(
                        "max_concurrent_llm_workers", DEFAULT_MAX_CONCURRENT_LLM_WORKERS
                    )
                )

                cursor.execute("SELECT COUNT(*) FROM tasks WHERE status = 'running'")
                active_count = cursor.fetchone()[0]
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(cursor)
                )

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

                if active_count < max_active_tasks and llm_workers < max_llm_workers:
                    cursor.execute(
                        "SELECT COUNT(*) FROM tasks WHERE status = 'running' AND assignee IN ('zf-orchestrator', 'zf-goldfish')"
                    )
                    running_triage_workers = cursor.fetchone()[0]

                    try:
                        cursor.execute("""
                            SELECT id, title, description, priority, workspace_path, assignee, tenant, branch_name, metadata, board_slug, status, repo_alias, worker_pid FROM tasks
                            WHERE status = 'todo' OR (status = 'triage' AND assignee = 'zf-orchestrator')
                            ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, created_at ASC
                        """)
                    except sqlite3.OperationalError:
                        cursor.execute("""
                            SELECT id, title, description, priority, workspace_path, assignee, tenant, branch_name, metadata, board_slug, status, NULL as repo_alias, NULL as worker_pid FROM tasks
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
                        cand_meta = {}
                        try:
                            cand_meta = json.loads(row["metadata"] or "{}")
                        except Exception:
                            pass
                        sessions = cand_meta.get("sessions")
                        has_ongoing_session = isinstance(sessions, list) and any(
                            isinstance(session, dict)
                            and session.get("status") == "ongoing"
                            for session in sessions
                        )
                        has_previous_worker = (
                            _active_workers.get(task_id) is not None
                            or has_ongoing_session
                            or cand_meta.get("worker_pid") is not None
                            or row["worker_pid"] is not None
                        )
                        if has_previous_worker:
                            if _previous_worker_group_is_alive(
                                task_id, cand_meta, row["worker_pid"]
                            ):
                                log_step_state(
                                    "dispatch",
                                    task_id,
                                    "deferred",
                                    "previous worker process group is still alive",
                                )
                                continue
                            _disp._mark_task_session_ended(cand_meta, now, "lost")
                            for key in (
                                "worker_pid",
                                "session_id",
                                "started_at",
                                "worker_execution_id",
                            ):
                                cand_meta.pop(key, None)
                        assignee = normalize_assignee(row["assignee"] or "zf-builder")
                        if (
                            row["status"] == "todo"
                            and assignee not in VALID_TODO_ASSIGNEES
                            and not (
                                assignee == "zf-orchestrator"
                                and cand_meta.get("triage_phase") == "recovery"
                            )
                        ):
                            assignee = "zf-builder"
                            cursor.execute(
                                "UPDATE tasks SET assignee = ?, updated_at = ? WHERE id = ?",
                                (assignee, now, task_id),
                            )
                            conn.commit()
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

                        if not workspace_path or not Path(workspace_path).exists():
                            wt = _disp.setup_worktree(
                                cursor,
                                task_id,
                                title,
                                assignee,
                                tenant,
                                db_path,
                                board_slug=board_slug,
                                repo_alias=repo_alias,
                            )
                            if wt:
                                workspace_path = wt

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
                        meta["worker_execution_id"] = uuid.uuid4().hex

                        claim_params = (
                            target_dispatch_status,
                            now,
                            json.dumps({**meta, "spawning_at": now}),
                            task_id,
                        )
                        claim_where = """
                            WHERE id = ?
                            AND (status = 'todo' OR (status = 'triage' AND assignee = 'zf-orchestrator'))
                            AND NOT EXISTS (
                                SELECT 1 FROM task_links tl
                                JOIN tasks parent ON parent.id = tl.parent_id
                                WHERE tl.child_id = tasks.id
                                AND (tl.link_type = 'blocks' OR tl.link_type IS NULL)
                                AND parent.status != 'done'
                            )
                        """
                        try:
                            cursor.execute(
                                "UPDATE tasks SET status = ?, updated_at = ?, metadata = ?, "
                                "worker_pid = NULL, started_at = NULL " + claim_where,
                                claim_params,
                            )
                        except sqlite3.OperationalError:
                            cursor.execute(
                                "UPDATE tasks SET status = ?, updated_at = ?, metadata = ? "
                                + claim_where,
                                claim_params,
                            )
                        if cursor.rowcount == 0:
                            continue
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
                            )
                        except Exception as e:
                            current_meta = _begin_spawn_failure_update(
                                conn,
                                task_id,
                                assignee,
                                str(meta["worker_execution_id"]),
                            )
                            if current_meta is None:
                                continue
                            meta = current_meta
                            if isinstance(e, OSError) and e.errno in (
                                errno.E2BIG,
                                errno.EINVAL,
                                errno.EACCES,
                                errno.ENOEXEC,
                                errno.ENOENT,
                                errno.EIO,
                            ):
                                retries = int(meta.get("spawn_failure_retries", 0)) + 1
                                if retries == 1:
                                    meta["spawn_failure_origin"] = {
                                        "status": task_orig_status,
                                        "assignee": assignee,
                                        "triage_phase": meta.get("triage_phase"),
                                    }
                                max_retries = max(1, _disp.get_max_worker_retries())
                                meta["spawn_failure_retries"] = retries
                                meta["last_spawn_failure"] = {
                                    "errno": e.errno,
                                    "error": str(e)[:500],
                                    "failed_at": now,
                                }
                                meta["spawning_at"] = None
                                if retries >= max_retries:
                                    reason = (
                                        "Deterministic worker spawn failure after "
                                        f"{retries} attempts (limit {max_retries}): {e}"
                                    )
                                    meta["blocked_reason"] = reason
                                    meta["blocked_reason_type"] = "stuck"
                                    meta["permanently_blocked"] = True
                                    transition_task(
                                        conn,
                                        task_id,
                                        "blocked",
                                        target_assignee="human",
                                        blocked_reason=reason,
                                        metadata_patch=meta,
                                        actor="dispatcher",
                                        comment=f"Blocked: {reason}",
                                    )
                                else:
                                    _log.warning(
                                        "Deterministic worker spawn failure for task %s "
                                        "(%d/%d); retrying: %s",
                                        task_id,
                                        retries,
                                        max_retries,
                                        e,
                                    )
                                    transition_task(
                                        conn,
                                        task_id,
                                        "triage"
                                        if task_orig_status == "triage"
                                        else "todo",
                                        metadata_patch=meta,
                                        actor="dispatcher",
                                    )
                            else:
                                _log.error(
                                    "Failed to spawn agent worker for %s: %s",
                                    task_id,
                                    e,
                                )
                                revert_status = (
                                    "triage" if task_orig_status == "triage" else "todo"
                                )
                                transition_task(
                                    conn,
                                    task_id,
                                    revert_status,
                                    metadata_patch={"spawning_at": None},
                                    actor="dispatcher",
                                )
                            continue

                        if pid and _spawned_worker_is_stale(cursor, task_id, assignee):
                            recovered_meta = _recovered_spawn_metadata(
                                cursor, task_id, str(meta["worker_execution_id"])
                            )
                            if recovered_meta is not None:
                                # Recover won during startup. Keep this worker
                                # attached so the queued task defers on its group.
                                meta = recovered_meta
                            else:
                                # The row was re-routed while this worker was starting.
                                # Attached anyway, its exit report is judged by the new
                                # role: a builder parked as "Reviewer exited without
                                # recording a verdict". Stop it and hand the row back.
                                _log.warning(
                                    "Task %s was re-routed while a %s worker was spawning; stopping worker PID %s",
                                    task_id,
                                    assignee,
                                    pid,
                                )
                                _disp.stop_task_worker(task_id, cursor, pid=pid)
                                _release_stale_claim(cursor, task_id, now)
                                cursor.execute(
                                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'spawn_superseded', ?, ?)",
                                    (
                                        task_id,
                                        f"Task re-routed during spawn; {assignee} worker PID {pid} was stopped and not attached",
                                        now,
                                    ),
                                )
                                conn.commit()
                                continue
                        if pid:
                            meta.pop("recovered_worker_execution_id", None)

                        if pid:
                            for key in (
                                "spawn_failure_retries",
                                "last_spawn_failure",
                                "spawn_failure_origin",
                            ):
                                meta.pop(key, None)
                        sessions_list = meta.get("sessions")
                        if not isinstance(sessions_list, list):
                            sessions_list = []
                        for s in sessions_list:
                            if isinstance(s, dict) and s.get("status") == "ongoing":
                                s["status"] = "finished"
                                if not s.get("ended_at"):
                                    s["ended_at"] = now
                        sessions_list.append(
                            {
                                "session_id": session_id,
                                "agent": assignee,
                                "status": "ongoing",
                                "started_at": now,
                                "ended_at": None,
                                "pid": pid,
                            }
                        )
                        meta["sessions"] = sessions_list
                        if pid:
                            meta["worker_pid"] = pid
                        if session_id:
                            meta["session_id"] = session_id
                        meta["started_at"] = now
                        meta.pop("spawning_at", None)

                        try:
                            cursor.execute(
                                "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ?, updated_at = ? WHERE id = ?",
                                (pid, now, json.dumps(meta), now, task_id),
                            )
                        except sqlite3.OperationalError:
                            cursor.execute(
                                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                                (json.dumps(meta), now, task_id),
                            )
                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'start', ?, ?)",
                            (
                                task_id,
                                f"Agent {assignee} dispatched to work on task (PID: {pid or 'skipped'}, Session: {session_id or 'auto'})",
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
                        running_per_board[board_key] = board_active + 1
                        active_count += 1
                        llm_workers += 1
                        if is_triage_worker:
                            running_triage_workers += 1
                        dispatched += 1
                        promoted += 1

                # 3. Handle Blocked / Completed Tasks (PR generation & Reviewer handoff)
                if not os.environ.get("ZEROFACTORY_SKIP_GIT"):
                    try:
                        cursor.execute("""
                            SELECT id, title, workspace_path, assignee, tenant, branch_name, pr_url, board_slug, status, metadata, repo_alias, tags, description FROM tasks
                            WHERE (status != 'done' AND pr_url IS NOT NULL AND pr_url != '')
                               OR (status = 'blocked' AND assignee NOT IN ('zf-reviewer', 'human', 'zf-orchestrator'))
                               OR (status = 'running' AND metadata LIKE '%"awaiting_pr": true%')
                               OR (status = 'done' AND (workspace_path IS NOT NULL OR metadata LIKE '%"close_pr": true%'))
                        """)
                    except sqlite3.OperationalError:
                        cursor.execute("""
                            SELECT id, title, workspace_path, assignee, tenant, branch_name, pr_url, board_slug, status, metadata, NULL as repo_alias, NULL as tags, description FROM tasks
                            WHERE (status != 'done' AND pr_url IS NOT NULL AND pr_url != '')
                               OR (status = 'blocked' AND assignee NOT IN ('zf-reviewer', 'human', 'zf-orchestrator'))
                               OR (status = 'running' AND metadata LIKE '%"awaiting_pr": true%')
                               OR (status = 'done' AND (workspace_path IS NOT NULL OR metadata LIKE '%"close_pr": true%'))
                        """)
                    for row in cursor.fetchall():
                        task_id = str(row["id"])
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

                        repo_for_task: Path | None = None
                        if not workspace_path or not Path(workspace_path).exists():
                            repo_for_task, failed = _resolve_task_repo(
                                _disp, cursor, row, repo_alias, "package"
                            )
                            if failed:
                                continue
                            if repo_for_task:
                                target_name = repo_alias or repo_for_task.name
                                try:
                                    from .worktree import (
                                        _validate_worktree_component,
                                        _validate_worktree_destination,
                                    )

                                    target_name = _validate_worktree_component(
                                        target_name, "repo_alias"
                                    )
                                    worktree_base, task_root = _task_worktree_boundary(
                                        board_slug, task_id, repo_for_task
                                    )
                                except (OSError, TypeError, ValueError) as exc:
                                    log_step_state(
                                        "package",
                                        task_id,
                                        "failed",
                                        f"invalid worktree boundary: {exc}",
                                    )
                                    continue

                                cand_wt = getattr(
                                    _disp,
                                    "_find_checked_out_worktree",
                                    lambda r, b: None,
                                )(repo_for_task, f"task/{task_id}")
                                if cand_wt:
                                    try:
                                        cand_wt = _validate_worktree_destination(
                                            Path(cand_wt), task_root, worktree_base
                                        )
                                    except (OSError, ValueError) as exc:
                                        _log.warning(
                                            "Ignoring unsafe recovered checkout for task %s: %s",
                                            task_id,
                                            exc,
                                        )
                                        cand_wt = None
                                if not cand_wt or not cand_wt.exists():
                                    cand_dirs = [
                                        task_root / target_name,
                                        task_root / repo_for_task.name,
                                        task_root,
                                    ]
                                    if task_root.exists():
                                        try:
                                            for sub in task_root.iterdir():
                                                if (
                                                    sub.is_dir()
                                                    and sub not in cand_dirs
                                                ):
                                                    cand_dirs.append(sub)
                                        except Exception:
                                            pass
                                    for cand in cand_dirs:
                                        try:
                                            cand = _validate_worktree_destination(
                                                cand, task_root, worktree_base
                                            )
                                        except (OSError, ValueError) as exc:
                                            _log.debug(
                                                "Ignoring unsafe recovered checkout candidate for task %s: %s",
                                                task_id,
                                                exc,
                                            )
                                            continue
                                        if cand.exists() and (
                                            (cand / ".git").is_file()
                                            or (cand / ".git").is_dir()
                                        ):
                                            cand_wt = cand
                                            break

                                if cand_wt and cand_wt.exists():
                                    try:
                                        cand_wt = _validate_worktree_destination(
                                            cand_wt, task_root, worktree_base
                                        )
                                    except (OSError, ValueError) as exc:
                                        log_step_state(
                                            "package",
                                            task_id,
                                            "failed",
                                            f"unsafe recovered worktree: {exc}",
                                        )
                                        continue
                                    workspace_path = str(cand_wt)
                                    cursor.execute(
                                        "UPDATE tasks SET workspace_path = ? WHERE id = ?",
                                        (workspace_path, task_id),
                                    )

                        if workspace_path and Path(workspace_path).exists():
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
                        if workspace_path and Path(workspace_path).exists():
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
                            _finalize_terminal_done(
                                cursor, row, meta, workspace_path, repo_path, now
                            )
                            continue

                        if row["pr_url"]:
                            if (row["status"] in ("done", "triage")) and (
                                assignee
                                in (
                                    "zf-reviewer",
                                    "zf-orchestrator",
                                    "human",
                                )
                                or not workspace_path
                                or not Path(workspace_path).exists()
                            ):
                                continue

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
                        if (
                            assignee
                            not in (
                                "zf-reviewer",
                                "human",
                                "zf-orchestrator",
                            )
                            and row["status"] != "triage"
                            and (
                                not row["pr_url"]
                                or row["status"] in ("done", "blocked")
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
                                wt = _disp.setup_worktree(
                                    cursor,
                                    task_id,
                                    title,
                                    assignee,
                                    tenant,
                                    db_path,
                                    board_slug=board_slug,
                                    repo_path=repo_path,
                                    repo_alias=repo_alias,
                                )
                                if wt and Path(wt).exists():
                                    workspace_path = wt
                                else:
                                    log_step_state(
                                        "package",
                                        task_id,
                                        "skip",
                                        "worktree missing and re-provisioning failed",
                                    )
                                    continue
                            if _package_and_open_pr(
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
                _disp.reap_active_scanners()
                llm_workers = _disp._global_llm_occupancy(
                    _count_running_agent_tasks(cursor)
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

                    cron_cfg = _disp.get_scanner_cron_config(board_slug)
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
                            _disp.get_active_scanner_pids()
                            if hasattr(_disp, "get_active_scanner_pids")
                            else _active_scanners
                        )
                        if board_slug not in active_scanners:
                            last_scan = max(
                                _last_idle_scan_times.get(board_slug, 0),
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
                                    board_slug, repo_for_task
                                )
                                if pid is not None:
                                    _last_idle_scan_times[board_slug] = now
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
                                    _log.warning(
                                        "Idle improvement scan spawn failed for board '%s'; cooldown NOT consumed, will retry next cycle",
                                        board_slug,
                                    )

                conn.commit()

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


def _apply_review_cap_arbitration_decision(
    *,
    cursor,
    row,
    task_meta,
    state,
    decision,
    builder_author,
    now,
    workspace_path,
    repo_path,
    tenant,
    db_path,
    board_slug,
):
    """Record an arbiter verdict on a task parked at the review cap.

    Only called for a verdict already bound to ``state``'s request key and
    head. MERGE keeps the task parked while the arbiter merges under its own
    sweep rules; FIX re-opens the task for one bounded fix round whose brief
    is the verdict body, with a fresh review budget; ESCALATE leaves it parked
    for the human.
    """
    import dispatcher as _disp

    task_id = row["id"]
    title = row["title"]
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
            "review_round",
            "commit_review_count",
            "blocked_reason",
            "blocked_reason_type",
        ):
            task_meta.pop(key, None)
        _disp.stop_task_worker(task_id, cursor)
        _disp._remove_worktree(workspace_path, repo_path)
        cursor.execute(
            "UPDATE tasks SET assignee = ?, status = 'todo', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
            (builder_author, json.dumps(task_meta), now, task_id),
        )
        repo_alias = (
            str(row["repo_alias"]).strip()
            if ("repo_alias" in row.keys() and row["repo_alias"])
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
        )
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
    cursor.execute(
        "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
        (json.dumps(task_meta), now, task_id),
    )
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration', ?, ?)",
        (task_id, f"Arbiter verdict {verdict}: {short}", now),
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
    new_pr_comments,
    processed_cmt_ids,
    builder_author,
    now,
    workspace_path,
    repo_path,
    tenant,
    db_path,
    board_slug,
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
    dirty = False

    def _activity(action: str, details: str) -> None:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', ?, ?, ?)",
            (task_id, action, details, now),
        )

    def _record(comment: dict) -> None:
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
        processed_cmt_ids.add(comment["comment_id"])

    def _hold() -> bool:
        task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
        if dirty:
            # Parked stays parked: never let a stray status/assignee move it on.
            cursor.execute(
                "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(task_meta), now, task_id),
            )
        return True

    # Comments while parked are recorded for visibility only - except the
    # dispatcher's own requests, which the cap branch already put on the task
    # (an earlier attempt's request included: it asks for a decision, it is
    # not feedback).
    own_request_id = state.get("comment_id")
    for comment in new_pr_comments:
        if comment.get("comment_id") == own_request_id:
            continue
        first_line = str(comment.get("body") or "").strip().splitlines()[:1]
        if first_line and first_line[0].strip() == _cap_arb.REQUEST_PREFIX:
            continue
        _record(comment)
        dirty = True

    if state.get("status") != _cap_arb.STATUS_REQUESTED:
        # MERGE / ESCALATE / expired / void: parked until the PR is merged or
        # closed, or an operator recovers the task. Never re-arbitrated.
        return _hold()

    cfg = _cap_arb.arbitration_settings()
    disabled = not cfg["enabled"]
    if disabled or _cap_arb.is_human_review_task(
        task_meta, row["tags"] if "tags" in row.keys() else None
    ):
        # Consumption-time guard: the request was opened under settings that
        # changed since. Void it and leave a plain park for the human.
        reason = (
            "arbitration disabled" if disabled else "task reserved for human review"
        )
        task_meta[_cap_arb.STATE_KEY] = _cap_arb.voided(state, reason, now)
        task_meta["blocked_reason"] = (
            "Review cap reached; arbitration request voided "
            f"({reason}); human review and merge decision required."
        )
        task_meta["blocked_reason_type"] = "human-gate"
        _activity(
            "review_cap_arbitration_void",
            f"Arbitration request voided ({reason}); task stays parked for human review",
        )
        _log.info("Task %s: arbitration request voided (%s)", task_id, reason)
        dirty = True
        return _hold()

    if state.get("timestamp_pending"):
        # The request was posted without a readable thread, so its comment time
        # was never verified. Resolve it by id before anything else: a verdict
        # is consumed, and the deadline measured, from GitHub's time only.
        created = _cap_arb.fetch_issue_comment_created_at(
            repo_path=repo_path,
            pr_url=current_pr_url,
            comment_id=state.get("comment_id"),
        )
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
        _activity(
            "review_cap_arbitration_timestamp_verified",
            (
                f"Arbitration request {state.get('request_key')} timestamp verified "
                f"from GitHub comment {state.get('comment_id')}"
            ),
        )
        dirty = True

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
        allowed_logins=_cap_arb.arbiter_github_logins(current_pr_url, repo_path),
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
        _activity(
            "review_cap_arbitration_ignored",
            (
                f"Arbitration verdict comment {rejected.get('comment_id')} by "
                f"{rejected.get('author')} ignored: {rejected.get('reason')}"
            ),
        )
        dirty = True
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
        if (
            decision.get("comment_id")
            and decision.get("comment_id") not in processed_cmt_ids
        ):
            _record(verdict_comment)
        # The FIX branch below persists the whole task_meta; carry the recorded
        # comment ids into it either way.
        task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
        return _apply_review_cap_arbitration_decision(
            cursor=cursor,
            row=row,
            task_meta=task_meta,
            state=state,
            decision=decision,
            builder_author=builder_author,
            now=now,
            workspace_path=workspace_path,
            repo_path=repo_path,
            tenant=tenant,
            db_path=db_path,
            board_slug=board_slug,
        )

    if _cap_arb.arbitration_is_stale(state, now, cfg["timeout_hours"]):
        state["status"] = _cap_arb.STATUS_EXPIRED
        state["expired_at"] = int(now)
        task_meta[_cap_arb.STATE_KEY] = state
        task_meta["blocked_reason"] = (
            f"{(task_meta.get('blocked_reason') or 'Review cap reached').rstrip('. ')}; "
            f"arbiter did not answer within {cfg['timeout_hours']}h; "
            "human decision required."
        )
        task_meta["blocked_reason_type"] = "human-gate"
        _activity(
            "review_cap_arbitration_expired",
            "Arbitration request unanswered; task stays parked for human review",
        )
        dirty = True
    return _hold()


def _poll_pr_and_route_review(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    board_slug: str | None,
    tenant: str | None,
    db_path: Path,
    now: int,
) -> bool:
    """Poll the task's PR and route on its state and review verdicts.

    Returns True when the row is fully handled (the caller moves on); False
    means fall through to the packaging flow. Handles MERGED/CLOSED
    finalization, GitHub CONFLICTING -> builder conflict flow, and deterministic
    verdict routing (blocked_reason_type code or GitHub reviewDecision).
    """
    import dispatcher as _disp

    task_id = str(row["id"])
    title = row["title"]
    assignee = row["assignee"]
    reviewer_orphan_recovered = (
        bool(meta.get("reviewer_orphan_recovered"))
        and row["status"] == "todo"
        and assignee == "zf-reviewer"
    )
    try:
        res = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                f"task/{task_id}",
                "--json",
                "reviewDecision,state,url,mergeable,headRefOid,reviews",
            ],
            capture_output=True,
            text=True,
            cwd=str(repo_path),
            timeout=10,
        )
        if res.returncode != 0 and row["pr_url"]:
            res = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    row["pr_url"],
                    "--json",
                    "reviewDecision,state,url,mergeable,headRefOid,reviews",
                ],
                capture_output=True,
                text=True,
                cwd=str(repo_path),
                timeout=10,
            )
        if res.returncode != 0:
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"gh pr view failed (rc={res.returncode}); falling through to packaging",
            )
            return False
        pr_data = json.loads(res.stdout)
        pr_state = pr_data.get("state")
        decision = pr_data.get("reviewDecision")
        mergeable = pr_data.get("mergeable")
        current_pr_url = pr_data.get("url") or row["pr_url"] or ""
        if pr_state == "MERGED":
            log_step_state(
                "pr_poll", task_id, "merged", f"{current_pr_url} merged; completing"
            )
            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)
            _disp._delete_remote_branch(task_id, repo_path)
            _merged_arb = _cap_arb.state_of(meta)
            if _merged_arb.get("status") == _cap_arb.STATUS_REQUESTED:
                # Merged before the arbiter answered (or by them after MERGE):
                # nothing is left to arbitrate.
                meta[_cap_arb.STATE_KEY] = _cap_arb.voided(
                    _merged_arb, "pr-merged", now
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                    (task_id, "Arbitration request voided (pr-merged)", now),
                )
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
            cursor.execute(
                "UPDATE tasks SET status = 'done', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                (
                    json.dumps(meta),
                    now,
                    task_id,
                ),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'merged', 'PR merged by human, task completed', ?)",
                (task_id, now),
            )
            if board_slug:
                try:
                    desc_text = (
                        row["description"]
                        if ("description" in row.keys() and row["description"])
                        else ""
                    )
                    title_text = (
                        row["title"] if ("title" in row.keys() and row["title"]) else ""
                    )
                    task_text = f"{title_text}\n{desc_text}".strip()
                    if task_text:
                        try:
                            from ..dashboard.plugin_api import (
                                extract_and_record_memory,
                            )
                        except (ImportError, ValueError):
                            from dashboard.plugin_api import (
                                extract_and_record_memory,
                            )
                        extract_and_record_memory(
                            conn,
                            board_slug=board_slug,
                            text=task_text,
                            task_id=task_id,
                            author="task-done",
                        )
                except Exception as e:
                    _log.debug(
                        "Auto-record memory on PR merge failed for task %s: %s",
                        task_id,
                        e,
                    )
            return True
        elif pr_state == "CLOSED":
            log_step_state(
                "pr_poll", task_id, "closed", f"{current_pr_url} closed; archiving"
            )
            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)
            _disp._delete_remote_branch(task_id, repo_path)
            _closed_arb = _cap_arb.state_of(meta)
            if _closed_arb.get("status") == _cap_arb.STATUS_REQUESTED:
                # A closed PR has nothing left to arbitrate.
                meta[_cap_arb.STATE_KEY] = _cap_arb.voided(
                    _closed_arb, "pr-closed", now
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                    (task_id, "Arbitration request voided (pr-closed)", now),
                )
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
            cursor.execute(
                "UPDATE tasks SET status = 'done', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                (
                    json.dumps(meta),
                    now,
                    task_id,
                ),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'closed', 'PR closed on GitHub, task archived', ?)",
                (task_id, now),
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
        if not _arb_parked and _arb_state.get("status") == _cap_arb.STATUS_REQUESTED:
            # The task left its park without a verdict (operator recover,
            # dashboard move): the open request no longer applies to anything.
            meta[_cap_arb.STATE_KEY] = _cap_arb.voided(
                _arb_state, "task-left-park", now
            )
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_void', ?, ?)",
                (task_id, "Arbitration request voided (task-left-park)", now),
            )
        if _arb_parked:
            _park_processed = set(meta.get("processed_review_comment_ids", []))
            _park_all_comments = _disp.fetch_pr_review_comments(
                repo_path=repo_path,
                pr_url=current_pr_url,
                task_id=task_id,
                pr_data=pr_data,
                additional_reviewer_usernames=_board_additional_reviewers(
                    cursor, row, board_slug
                ),
            )
            return _poll_arbitration_park(
                cursor=cursor,
                row=row,
                task_meta=meta,
                state=_arb_state,
                pr_data=pr_data,
                current_pr_url=current_pr_url,
                new_pr_comments=[
                    c
                    for c in _park_all_comments
                    if c["comment_id"] not in _park_processed
                ],
                processed_cmt_ids=_park_processed,
                builder_author=normalize_assignee(
                    meta.get("packaged_by") or "zf-builder"
                ),
                now=now,
                workspace_path=workspace_path,
                repo_path=repo_path,
                tenant=tenant,
                db_path=db_path,
                board_slug=board_slug,
            )

        if meta.get("permanently_blocked") or (
            row["status"] in ("running", "todo")
            and not meta.get("awaiting_pr")
            and not reviewer_orphan_recovered
        ):
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"worker in flight (status={row['status']}, awaiting_pr={bool(meta.get('awaiting_pr'))}, permanently_blocked={bool(meta.get('permanently_blocked'))})",
            )
            return True

        # A reviewer's approval answers the commit an arbitration FIX round
        # produced, whatever the PR's merge state: close the round before any
        # routing, or conflict routing requeues a builder and the open brief
        # comes back as its mandatory work - a second fix round after approval.
        # While the round is open, only an approval of the current head is
        # that answer, once the builder has packaged the fix: until then
        # (awaiting_pr) - and after the push, until GitHub dismisses the stale
        # review - reviewDecision keeps reporting the approval the pre-fix head
        # earned, which would retire a fix no reviewer has seen.
        _approved_park = (
            row["status"] == "blocked"
            and str(meta.get("blocked_reason_type") or "") == "approved"
        )
        _pr_approval = decision == "APPROVED" and (
            _cap_arb.fix_round_brief(meta) is None
            or (
                not meta.get("awaiting_pr")
                and _cap_arb.approval_on_head(
                    pr_data.get("reviews"), pr_data.get("headRefOid")
                )
            )
        )
        if (_pr_approval or _approved_park) and _cap_arb.close_fix_round(
            meta, now, by="approval"
        ):
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )

        def _unprocessed_feedback() -> list[dict]:
            """PR comments this task has not processed, minus the arbitration
            protocol's own records: requests and verdicts are not feedback."""
            processed = set(meta.get("processed_review_comment_ids", []))
            return [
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
            # PR is conflicted on GitHub: route to
            # the builder's conflict flow (bounded
            # by ZEROFACTORY_MAX_CONFLICT_RETRIES).
            task_meta = {}
            try:
                cursor.execute(
                    "SELECT metadata FROM tasks WHERE id = ?",
                    (task_id,),
                )
                m_res = cursor.fetchone()
                if m_res and m_res[0]:
                    task_meta = json.loads(m_res[0])
            except Exception:
                pass
            max_conflict_retries = int(
                os.environ.get(
                    "ZEROFACTORY_MAX_CONFLICT_RETRIES",
                    "3",
                )
            )
            if int(task_meta.get("conflict_retries", 0)) > max_conflict_retries:
                _log.debug(
                    "Task %s is blocked and already exceeded conflict retries (%d > %d); skipping PR conflict handling",
                    task_id,
                    int(task_meta.get("conflict_retries", 0)),
                    max_conflict_retries,
                )
            else:
                _disp._handle_pr_conflict_from_github(
                    cursor,
                    task_id,
                    title,
                    workspace_path,
                    repo_path,
                    tenant,
                    db_path,
                    board_slug,
                    now,
                )
            return True

        if assignee not in ("zf-reviewer", "human") and (
            row["status"] in ("done", "blocked") or meta.get("awaiting_pr")
        ):
            log_step_state(
                "pr_poll",
                task_id,
                "skip",
                f"assignee={assignee} owns task (status={row['status']}, awaiting_pr={bool(meta.get('awaiting_pr'))}); verdict routing deferred",
            )
            return False

        task_meta = {}
        try:
            cursor.execute(
                "SELECT metadata FROM tasks WHERE id = ?",
                (task_id,),
            )
            m_res = cursor.fetchone()
            if m_res and m_res[0]:
                task_meta = json.loads(m_res[0])
        except Exception:
            pass

        processed_cmt_ids = set(task_meta.get("processed_review_comment_ids", []))
        new_pr_comments = _unprocessed_feedback()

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
        is_approved = (
            _pr_approval or blocked_type == "approved"
        ) and not has_actionable_feedback

        if has_actionable_feedback and (
            row["status"] in ("blocked", "todo")
            or (
                row["status"] == "running"
                and assignee == "zf-reviewer"
                and reviewer_orphan_recovered
            )
        ):
            for c in new_pr_comments:
                cmt_body = _disp.format_task_comment_body(c)
                cursor.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        c["author"],
                        cmt_body,
                        now,
                    ),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, ?, 'review_comment', ?, ?)",
                    (
                        task_id,
                        c["author"],
                        f"PR review comment on {c.get('path') or 'PR'}: {c['body'][:80]}",
                        now,
                    ),
                )
                processed_cmt_ids.add(c["comment_id"])

                if board_slug and c.get("body"):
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
                        body_str = str(c["body"]).strip()
                        is_human_changes_req = str(
                            c.get("state") or ""
                        ).upper() == "CHANGES_REQUESTED" and not body_str.startswith(
                            "[AI:"
                        )
                        if is_human_changes_req:
                            record_rejection_memory(
                                conn,
                                board_slug=board_slug,
                                feedback=body_str,
                                task_id=task_id,
                                task_title=title,
                                author=c.get("author") or "human",
                            )
                        else:
                            extract_and_record_memory(
                                conn,
                                board_slug=board_slug,
                                text=body_str,
                                task_id=task_id,
                                author=c.get("author") or "zf-reviewer",
                            )
                    except Exception as _mem_e:
                        _log.debug(
                            "Auto-record memory from review comment failed: %s",
                            _mem_e,
                        )

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            task_meta.pop("reviewer_orphan_recovered", None)

            head_commit_sha = (pr_data.get("headRefOid") or "").strip()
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
            if head_commit_sha:
                task_meta["last_reviewed_commit"] = head_commit_sha

            task_meta["review_round"] = review_round
            task_meta["commit_review_count"] = review_round
            # A reviewer round on the commit an arbitration FIX round produced
            # ends that round: its verdict is no longer the builder's brief.
            _cap_arb.close_fix_round(task_meta, now)

            max_review_rounds = int(
                os.environ.get("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2")
            )

            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)

            if review_round >= max_review_rounds:
                commit_tag = (
                    f" on commit {head_commit_sha[:7]}" if head_commit_sha else ""
                )
                _arb_request = _request_review_cap_arbitration(
                    row=row,
                    task_meta=task_meta,
                    head_sha=head_commit_sha,
                    rounds=max_review_rounds,
                    now=now,
                    pr_url=current_pr_url,
                    repo_path=repo_path,
                )
                _arb_state: dict[str, Any] = {}
                _arb_body = ""
                if _arb_request is None:
                    task_meta["blocked_reason"] = (
                        f"Review cap reached ({max_review_rounds} rounds{commit_tag}); escalating to human review."
                    )
                    _arb_detail = (
                        "Review cap reached "
                        f"({max_review_rounds} review rounds on PR); escalating to human review and merge decision"
                    )
                else:
                    _arb_state, _arb_body = _arb_request
                    task_meta[_cap_arb.STATE_KEY] = _arb_state
                    task_meta["blocked_reason"] = (
                        f"Review cap reached ({max_review_rounds} rounds{commit_tag}); "
                        f"merge decision delegated to {_arb_state['arbiter']} "
                        f"(arbitration attempt {_arb_state['attempts']}/"
                        f"{_arb_state['max_arbitrations']})."
                    )
                    _arb_detail = (
                        f"Review cap reached ({max_review_rounds} review rounds on PR); "
                        f"merge decision delegated to {_arb_state['arbiter']} "
                        f"(arbitration attempt {_arb_state['attempts']}/"
                        f"{_arb_state['max_arbitrations']})"
                    )
                task_meta["blocked_reason_type"] = "human-gate"
                task_meta["review_cap_reached"] = True
                cursor.execute(
                    "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                    (
                        json.dumps(task_meta),
                        now,
                        task_id,
                    ),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_reached', ?, ?)",
                    (task_id, _arb_detail, now),
                )
                if _arb_request is not None:
                    cursor.execute(
                        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'zf-dispatcher', ?, ?)",
                        (task_id, _arb_body, now),
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'review_cap_arbitration_requested', ?, ?)",
                        (
                            task_id,
                            (
                                f"Arbitration requested from {_arb_state['arbiter']} on PR {current_pr_url} "
                                f"(request {_arb_state['request_key']}, comment {_arb_state.get('comment_id')}"
                                f"{', adopted existing comment' if _arb_state.get('adopted') else ''})"
                            ),
                            now,
                        ),
                    )
                return True

            task_meta.pop("blocked_reason", None)
            task_meta.pop("blocked_reason_type", None)
            cursor.execute(
                "UPDATE tasks SET assignee = ?, status = 'todo', metadata = ?, updated_at = ? WHERE id = ?",
                (
                    builder_author,
                    json.dumps(task_meta),
                    now,
                    task_id,
                ),
            )
            repo_alias = (
                str(row["repo_alias"]).strip()
                if ("repo_alias" in row.keys() and row["repo_alias"])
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
            )
            reason_text = (
                f"Review feedback received (Round {review_round}/{max_review_rounds}, {len(actionable_comments)} actionable comment(s)), routed back to {builder_author}"
                if actionable_comments
                else f"Changes requested by reviewer (Round {review_round}/{max_review_rounds}), routed back to {builder_author}"
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'changes_requested', ?, ?)",
                (task_id, reason_text, now),
            )
            return True
        elif not is_approved and new_pr_comments:
            for c in new_pr_comments:
                cmt_body = _disp.format_task_comment_body(c)
                cursor.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        c["author"],
                        cmt_body,
                        now,
                    ),
                )
                processed_cmt_ids.add(c["comment_id"])
            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(task_meta),
                    now,
                    task_id,
                ),
            )
        elif is_approved and row["status"] in (
            "blocked",
            "todo",
            "running",
        ):
            for c in new_pr_comments:
                cmt_body = _disp.format_task_comment_body(c)
                cursor.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        c["author"],
                        cmt_body,
                        now,
                    ),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, ?, 'review_comment', ?, ?)",
                    (
                        task_id,
                        c["author"],
                        f"PR review comment on {c.get('path') or 'PR'}: {c['body'][:80]}",
                        now,
                    ),
                )
                processed_cmt_ids.add(c["comment_id"])

            task_meta["processed_review_comment_ids"] = list(processed_cmt_ids)
            task_meta.pop("reviewer_orphan_recovered", None)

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
            if (
                automerge_active
                and decision != "CHANGES_REQUESTED"
                and mergeable != "CONFLICTING"
            ):
                merged, merge_msg = _disp.attempt_pr_automerge(
                    current_pr_url, repo_path
                )
                if merged:
                    log_step_state(
                        "pr_poll",
                        task_id,
                        "automerged",
                        f"{current_pr_url} auto-merged ({merge_msg})",
                    )
                    _disp.stop_task_worker(task_id, cursor)
                    _disp._remove_worktree(workspace_path, repo_path)
                    _disp._delete_remote_branch(task_id, repo_path)
                    task_meta.pop("blocked_reason", None)
                    task_meta.pop("blocked_reason_type", None)
                    cursor.execute(
                        "UPDATE tasks SET status = 'done', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                        (
                            json.dumps(task_meta),
                            now,
                            task_id,
                        ),
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'automerged', ?, ?)",
                        (
                            task_id,
                            f"PR automatically merged via Auto-Merge mode ({merge_msg})",
                            now,
                        ),
                    )
                    return True
                else:
                    log_step_state(
                        "pr_poll",
                        task_id,
                        "automerge_failed",
                        f"Auto-merge failed: {merge_msg}; parking for human",
                    )
                    task_meta["blocked_reason"] = (
                        f"Reviewer approved; auto-merge failed ({merge_msg[:80]}); awaiting human merge"
                    )
                    task_meta["blocked_reason_type"] = "approved"

                    _disp.stop_task_worker(task_id, cursor)
                    _disp._remove_worktree(workspace_path, repo_path)
                    cursor.execute(
                        "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                        (
                            json.dumps(task_meta),
                            now,
                            task_id,
                        ),
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'approved', ?, ?)",
                        (
                            task_id,
                            f"Reviewer approved PR; auto-merge failed ({merge_msg[:100]}); task assigned to human awaiting merge",
                            now,
                        ),
                    )
                    return True

            already_parked = (
                row["status"] == "blocked"
                and assignee == "human"
                and str(task_meta.get("blocked_reason_type") or "") == "approved"
            )
            if already_parked:
                # Idempotent park gate: the task already sits at the
                # approved-for-human-merge gate. Re-running the park side effects
                # every cycle stamped one `approved` activity row per pass (450x
                # on zf-hdz-4dc03cee) and re-ran worker/worktree teardown every
                # 30s. Only newly-arrived comments are worth persisting here.
                if new_pr_comments:
                    cursor.execute(
                        "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(task_meta), now, task_id),
                    )
                log_step_state(
                    "pr_poll",
                    task_id,
                    "already_parked",
                    f"approved awaiting human merge; new_comments={len(new_pr_comments)}",
                )
                return True

            task_meta["blocked_reason"] = "Reviewer approved; awaiting human merge"
            task_meta["blocked_reason_type"] = "approved"

            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)
            # Awaiting-human-merge state lives in
            # assignee/status only (assignee=human
            # + blocked); titles carry no state.
            cursor.execute(
                "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, workspace_path = NULL, updated_at = ? WHERE id = ?",
                (
                    json.dumps(task_meta),
                    now,
                    task_id,
                ),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'approved', 'Reviewer approved PR; task assigned to human awaiting merge', ?)",
                (task_id, now),
            )
            log_step_state(
                "pr_poll",
                task_id,
                "approved",
                f"verdict=APPROVED blocked_type={blocked_type}; parked for human merge",
            )
            return True
        log_step_state(
            "pr_poll",
            task_id,
            "no_verdict",
            f"state={pr_state} decision={decision or '-'} blocked_type={blocked_type} new_comments={len(new_pr_comments)}; no routing action",
        )
        return False
    except Exception as e:
        log_step_state("pr_poll", task_id, "error", str(e))
        _log.info("Reviewer PR check skipped for task %s: %s", task_id, e)
        return False


def _handle_packaging_failure(
    cursor: sqlite3.Cursor,
    conn: sqlite3.Connection,
    task_id: str,
    err_msg: str,
    now: int,
    meta: dict[str, Any],
) -> None:
    max_retries = 3
    retries = int(meta.get("packaging_retries", 0)) + 1
    meta["packaging_retries"] = retries
    meta["last_packaging_error"] = err_msg[:2500]

    if retries >= max_retries:
        meta["blocked_reason"] = (
            f"PR packaging failed after {retries} attempts: {err_msg[:300]}"
        )
        meta["blocked_reason_type"] = "stuck"
        meta["permanently_blocked"] = True
        meta.pop("awaiting_pr", None)
        cursor.execute(
            "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(meta), now, task_id),
        )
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
            (json.dumps(meta), now, task_id),
        )
    try:
        conn.commit()
    except Exception:
        pass


def _package_and_open_pr(
    conn: sqlite3.Connection,
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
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
    try:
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
                    cursor,
                    task_id,
                    markers,
                    now,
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
            meta["blocked_reason"] = (
                f"Worktree conflict state unverifiable; manual resolution required: {_initial_err}"
            )
            meta["blocked_reason_type"] = "stuck"
            cursor.execute(
                "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_unverifiable', ?, ?)",
                (
                    task_id,
                    f"Worktree conflict state could not be verified; left in blocked state (fail-closed): {_initial_err}",
                    now,
                ),
            )
            conn.commit()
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
            )
            conn.commit()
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
            )
            conn.commit()
            return False

        if meta and ("precommit_retries" in meta or "last_precommit_error" in meta):
            meta.pop("precommit_retries", None)
            meta.pop("last_precommit_error", None)
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            conn.commit()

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
                cursor,
                task_id,
                conflict_files,
                now,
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
            meta["blocked_reason"] = (
                f"Post-merge conflict state unverifiable; manual resolution required: {_leftover_err}"
            )
            meta["blocked_reason_type"] = "stuck"
            cursor.execute(
                "UPDATE tasks SET assignee = 'human', status = 'blocked', metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'conflict_unverifiable', ?, ?)",
                (
                    task_id,
                    f"Post-merge conflict state could not be verified; not pushing (fail-closed): {_leftover_err}",
                    now,
                ),
            )
            conn.commit()
            return False
        if leftover_conflicts:
            steps.end("fail", f"leftover conflict markers: {leftover_conflicts}")
            _disp._handle_local_merge_conflict(
                cursor,
                task_id,
                leftover_conflicts,
                now,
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

        steps.start("package.route_reviewer")
        _disp.stop_task_worker(task_id, cursor)
        _disp._remove_worktree(workspace_path, repo_path)

        meta = {}
        try:
            cursor.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
            m_row = cursor.fetchone()
            if m_row and m_row[0]:
                meta = json.loads(m_row[0])
                meta.pop("conflict_retries", None)
        except Exception:
            pass

        for key in (
            "worker_pid",
            "session_id",
            "started_at",
            "last_worker_failure",
            "worker_failure_retries",
            "blocked_reason",
            "blocked_reason_type",
            "permanently_blocked",
            "awaiting_pr",
            "packaging_retries",
            "last_packaging_error",
        ):
            meta.pop(key, None)

        # PR author is tracked in metadata; titles carry
        # no state.
        meta["packaged_by"] = assignee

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
            except Exception as _cmt_err:
                _log.warning(
                    "Issue PR reply failed for task %s (non-fatal): %s",
                    task_id,
                    _cmt_err,
                )

        cursor.execute(
            "UPDATE tasks SET assignee = 'zf-reviewer', pr_url = ?, metadata = ?, status = 'todo', updated_at = ? WHERE id = ?",
            (pr_url, json.dumps(meta), now, task_id),
        )
        repo_alias = (
            str(row["repo_alias"]).strip()
            if ("repo_alias" in row.keys() and row["repo_alias"])
            else None
        )
        _disp.setup_worktree(
            cursor,
            task_id,
            title,
            "zf-reviewer",
            tenant,
            db_path,
            board_slug=board_slug,
            repo_alias=repo_alias,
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
        steps.end("ok", f"routed to reviewer: {pr_url}")
        return True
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
                meta["no_commit_retries"] = phantom + 1
                steps.end(
                    "fail", "no commits between branch and main; retrying builder"
                )
                _log.warning(
                    "Task %s packaged with zero commits (worker likely signal-interrupted); retrying builder",
                    task_id,
                )
                _disp.stop_task_worker(task_id, cursor)
                _disp._remove_worktree(workspace_path, repo_path)
                cursor.execute(
                    "UPDATE tasks SET workspace_path = NULL, status = 'todo', assignee = 'zf-builder', metadata = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta), now, task_id),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'no_commits_retry', 'Worker exited with no commits on the task branch (possible signal interruption); re-dispatching builder once before completing as no-op.', ?)",
                    (task_id, now),
                )
                conn.commit()
                return False
            steps.end("skip", "no commits between branch and main")
            _log.info(
                "Task %s has no commits between main and branch after retry; completing task without PR.",
                task_id,
            )
            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)
            cursor.execute(
                "UPDATE tasks SET workspace_path = NULL, status = 'done', updated_at = ? WHERE id = ?",
                (now, task_id),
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
        else:
            steps.end("fail", f"git command failed: {err_msg[:200]}")
            _log.warning("Task %s commit/PR command failed: %s", task_id, err_msg)
            _handle_packaging_failure(cursor, conn, task_id, err_msg, now, meta)
        return False
    except subprocess.TimeoutExpired as e:
        steps.end("error", f"timeout after {e.timeout}s: {e.cmd}")
        err_msg = f"Timed out after {e.timeout}s executing: {e.cmd}"
        _log.warning(
            "Task %s commit/PR step timed out after %ss: %s",
            task_id,
            e.timeout,
            e.cmd,
        )
        _handle_packaging_failure(cursor, conn, task_id, err_msg, now, meta)
        return False
    except Exception as e:
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.warning("Task %s commit/PR failed: %s", task_id, e)
        _handle_packaging_failure(cursor, conn, task_id, str(e), now, meta)
        return False


def _finalize_terminal_done(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    meta: dict[str, Any],
    workspace_path: str | None,
    repo_path: Path,
    now: int,
) -> None:
    """Terminal-done cleanup: 'done' is strictly terminal.

    Never commit, push, open PRs, or route the task back to review — only clean
    up leftovers (stale worker / worktree / open PR & branch) and clear the
    workspace pointer.
    """
    import dispatcher as _disp

    task_id = str(row["id"])
    steps = StepTracker(task_id)
    steps.start("done.cleanup", f"pr={row['pr_url'] or '-'}")
    if workspace_path and Path(workspace_path).exists():
        try:
            _disp.stop_task_worker(task_id, cursor)
            _disp._remove_worktree(workspace_path, repo_path)
        except Exception as cleanup_err:
            _log.debug(
                "Terminal-done cleanup failed for task %s: %s", task_id, cleanup_err
            )
    if meta.pop("close_pr", None):
        # Human closed the task with an open PR: archive it (close PR + delete
        # remote branch) so GitHub matches the board instead of lingering open.
        try:
            subprocess.run(
                [
                    "gh",
                    "pr",
                    "close",
                    row["pr_url"] or f"task/{task_id}",
                    "--comment",
                    "Task manually closed in Zero Factory; archiving this PR.",
                ],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as close_err:
            _log.debug(
                "PR archive for manually-done task %s failed: %s", task_id, close_err
            )
        try:
            _disp._delete_remote_branch(task_id, repo_path)
        except Exception:
            pass
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'manual_done', 'Task manually closed by human; PR closed and remote branch deleted', ?)",
            (task_id, now),
        )
    cursor.execute(
        "UPDATE tasks SET workspace_path = NULL, metadata = ?, updated_at = ? WHERE id = ?",
        (json.dumps(meta), now, task_id),
    )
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
