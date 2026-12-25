"""Zero Factory Dashboard — Task management routes (/tasks)."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import ExitStack, closing
from contextvars import copy_context
from hashlib import sha256
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError
from threading import Thread
from typing import Annotated, Any

_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)
_DASHBOARD_ROOT = str(Path(__file__).resolve().parent.parent)
if _DASHBOARD_ROOT not in sys.path:
    sys.path.insert(0, _DASHBOARD_ROOT)

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BeforeValidator

try:
    from ...dispatcher import legacy_checkout_fence as _legacy_fence
    from ...dispatcher.github_pr import NATIVE_REVIEW_VERDICTS, verify_native_review
    from ...dispatcher.native_lane import native_owned
    from ...dispatcher.worktree import _native_review_publication, _review_git_output
    from ...dispatcher.process_manager import (
        WorkerTeardownUnconfirmed,
        database_path_for_connection,
    )
    from ..pipeline_status import apply_status, read_facts, worker_active
except ImportError:
    from dispatcher import legacy_checkout_fence as _legacy_fence
    from dispatcher.github_pr import NATIVE_REVIEW_VERDICTS, verify_native_review
    from dispatcher.native_lane import native_owned
    from dispatcher.worktree import _native_review_publication, _review_git_output
    from dispatcher.process_manager import (  # type: ignore
        WorkerTeardownUnconfirmed,
        database_path_for_connection,
    )
    from dashboard.pipeline_status import apply_status, read_facts, worker_active

try:
    from ...paths import (
        AGENT_ROLES,
        INTERVIEW_QUESTION_PREFIX,
        _PENDING_PRECOMMIT_FAILURE,
        get_active_profile,
        is_egm_spec,
        normalize_assignee,
        resolve_profile_state_db,
        should_draft_egm,
        spec_approval_open,
        spec_worker_pending,
    )
except (ImportError, ValueError):
    from paths import (  # type: ignore
        AGENT_ROLES,
        INTERVIEW_QUESTION_PREFIX,
        _PENDING_PRECOMMIT_FAILURE,
        get_active_profile,
        is_egm_spec,
        normalize_assignee,
        resolve_profile_state_db,
        should_draft_egm,
        spec_approval_open,
        spec_worker_pending,
    )

try:
    from ...dispatcher.block_reason import (
        _LEGACY_REVIEW_CAP_CHECKOUT,
        _OPERATOR_PR_REVIEW,
        _legacy_operator_review_hold,
        _legacy_review_checkout_retired,
        _take_legacy_review_cap_checkout,
        keeps_block_reason,
        park_task_with_reason,
        record_block_reason_change,
        record_terminal_checkout_cleanup_retirement,
        resolve_block_reason,
        retire_review_park,
        take_terminal_checkout_cleanup,
    )
except (ImportError, ValueError):
    from dispatcher.block_reason import (  # type: ignore
        _LEGACY_REVIEW_CAP_CHECKOUT,
        _OPERATOR_PR_REVIEW,
        _legacy_operator_review_hold,
        _legacy_review_checkout_retired,
        _take_legacy_review_cap_checkout,
        keeps_block_reason,
        park_task_with_reason,
        record_block_reason_change,
        record_terminal_checkout_cleanup_retirement,
        resolve_block_reason,
        retire_review_park,
        take_terminal_checkout_cleanup,
    )

try:
    from ...dispatcher import transition_task
except (ImportError, ValueError):
    try:
        from dispatcher import transition_task  # type: ignore
    except (ImportError, ValueError):
        transition_task = None

try:
    from ...dispatcher.worker_handoff import (
        HEADER_INSTRUCTION,
        resolve_worker_execution_id,
        token_from_prompt,
    )
except (ImportError, ValueError):
    try:
        from dispatcher.worker_handoff import (  # type: ignore
            HEADER_INSTRUCTION,
            resolve_worker_execution_id,
            token_from_prompt,
        )
    except (ImportError, ValueError):
        resolve_worker_execution_id = None
        HEADER_INSTRUCTION = None
        token_from_prompt = None

try:
    from ..db import (
        _mark_scanner_task_created,
        _validated_db_path,
        generate_task_id,
        get_db_conn,
        get_db_path,
        init_db,
        log_activity,
        row_to_dict,
    )
    from ..memory_service import (
        compute_dedup_key,
        extract_and_record_memory,
        normalize_file_path,
        record_rejection_memory,
    )
    from ..models import (
        VALID_PRIORITIES,
        VALID_STATUSES,
        CommentCreate,
        DependencyLink,
        InterviewReply,
        TaskApproveRequest,
        TaskCreate,
        TaskMove,
        TaskRecoverRequest,
        TaskRejectRequest,
        TaskReportBugRequest,
        TaskSplitRequest,
        TaskTriageRequest,
        TaskUpdate,
        _validate_path_component,
        normalize_blocked_reason_type,
        resolve_status_assignee,
    )
    from ..session_service import resolve_task_session_progress
except (ImportError, ValueError):
    from db import (  # type: ignore
        _mark_scanner_task_created,
        _validated_db_path,
        generate_task_id,
        get_db_conn,
        get_db_path,
        init_db,
        log_activity,
        row_to_dict,
    )
    from memory_service import (  # type: ignore
        compute_dedup_key,
        extract_and_record_memory,
        normalize_file_path,
        record_rejection_memory,
    )
    from models import (  # type: ignore
        VALID_PRIORITIES,
        VALID_STATUSES,
        CommentCreate,
        DependencyLink,
        InterviewReply,
        TaskApproveRequest,
        TaskCreate,
        TaskMove,
        TaskRecoverRequest,
        TaskRejectRequest,
        TaskReportBugRequest,
        TaskSplitRequest,
        TaskTriageRequest,
        TaskUpdate,
        _validate_path_component,
        normalize_blocked_reason_type,
        resolve_status_assignee,
    )
    from session_service import resolve_task_session_progress  # type: ignore

try:
    from ...settings import DEFAULT_IDLE_SCAN_MAX_TODO, load_settings  # type: ignore
except (ImportError, ValueError):
    from settings import DEFAULT_IDLE_SCAN_MAX_TODO, load_settings  # type: ignore

try:
    from paths import ZEROFACTORY_REPO
except (ImportError, ValueError):
    ZEROFACTORY_REPO = "hotcode-dev/zerofactory"

_log = logging.getLogger(__name__)

router = APIRouter()

_NATIVE_PATCH_FIELDS = (
    "assignee",
    "board_slug",
    "branch_name",
    "metadata",
    "pr_url",
    "repo_alias",
    "specification",
    "status",
    "tags",
    "target_repos",
    "tenant",
    "workspace_kind",
    "workspace_path",
)

_TASK_INTENT_METADATA = frozenset(
    {
        "builder_completion_reported",
        "close_pr",
        "conflict_review_feedback",
        "legacy_review_park_pr",
        "manual_close_renewal_pr",
        "operator_pr_hold",
        _OPERATOR_PR_REVIEW,
        _PENDING_PRECOMMIT_FAILURE,
        "pending_review_builder_route",
        "pending_review_park_cleanup",
        "pr_conflict_checkout_journal",
        "recovered_worker_execution_id",
        "review_approval_requires_head",
        "review_cap_arbitration",
        "review_cap_checkout",
        "review_checkout_journal_retired_at",
        "review_fix_checkout_journal",
        "review_park_cleanup",
        "terminal_pr_cleanup",
        "worker_execution_id",
        "worker_pid",
        "worker_process_identity",
        "egm",
        "triage_mode",
        "awaiting_approval",
        "approved_at",
        "approved_by",
        "egm_audit_saved",
        "egm_draft_saved",
        "egm_question_saved",
        "egm_interview_question_id",
        "egm_interview_reply",
        "egm_revision_clarification_ids",
        "revision_count",
        "spec_approval_gate_id",
        "spec_revision_comment_id",
    }
)


def _validate_task_intent_metadata(metadata: dict[str, Any] | None) -> None:
    # Generic create/update (including CLI callers) never grant or revoke
    # dispatcher authority. Only lifecycle code writes these snapshots.
    if metadata is not None and "pending_checkout_add" in metadata:
        raise HTTPException(
            status_code=400, detail="Checkout provisioning metadata is reserved."
        )
    protected = _TASK_INTENT_METADATA.intersection(metadata or {})
    if (metadata or {}).get("triage_phase") in (
        "elephant_drafting",
        "goldfish_auditing",
        "human_approval",
        "approved",
    ):
        protected = protected | {"triage_phase"}
    if protected:
        raise HTTPException(
            status_code=400,
            detail=f"Task transitions manage metadata: {', '.join(sorted(protected))}.",
        )


def _require_legacy_task(cursor: sqlite3.Cursor, task_id: str) -> None:
    if native_owned(cursor, task_id):
        raise HTTPException(
            status_code=409, detail="This task is managed by the native pipeline."
        )


def _require_legacy_retry_allowed() -> None:
    if _legacy_fence.active():
        raise HTTPException(409, _legacy_fence.REFUSAL)


def _require_precommit_failure_settled(metadata: dict[str, Any]) -> None:
    if _PENDING_PRECOMMIT_FAILURE in metadata:
        raise HTTPException(
            status_code=409,
            detail="The current worker's outcome or teardown is pending.",
        )


def _require_checkout_provisioned(metadata: dict[str, Any], action: str) -> None:
    if "pending_checkout_add" in metadata:
        raise HTTPException(
            status_code=409,
            detail=f"Resolve pending checkout provisioning before {action}.",
        )
    _require_precommit_failure_settled(metadata)


def _automation_actor(actor: str | None) -> bool:
    name = (actor or "").strip().lower()
    return name.startswith("zf-") or name in ("dispatcher", "system")


def _spec_actor(requested: str | None, *, operator_only: bool = True) -> str:
    active = get_active_profile()
    if active and _automation_actor(active):
        return active
    # An adapter can carry a dispatch token without a specialist profile.
    # Resolve only ambient execution context, not the requested actor's session
    # or the target task's ownership (operator gates are normally worker-free).
    if (
        operator_only
        and resolve_worker_execution_id is not None
        and resolve_worker_execution_id()
    ):
        return "dispatcher"
    return requested or active or "user"


def _matches_current_worker(
    row: sqlite3.Row,
    meta: dict[str, Any],
    actor: str | None,
    execution_id: str | None,
) -> bool:
    # Call with the task snapshot read in the same write transaction as the report.
    return (
        bool(execution_id)
        and execution_id == meta.get("worker_execution_id")
        and row["status"] == "running"
        and row["assignee"] == actor
    )


def _review_publication(cursor, task):
    try:
        return _native_review_publication(cursor, task)
    except (sqlite3.Error, ValueError) as exc:
        raise HTTPException(
            409, "The task no longer matches its native review publication."
        ) from exc


def _require_spec_gate(
    task: dict, meta: dict, req: TaskApproveRequest | TaskRejectRequest, actor: str
) -> None:
    if _automation_actor(actor):
        raise HTTPException(403, "Only an operator may decide on an EGM specification.")
    if not spec_approval_open(task, meta) or (
        "expected_spec_approval_gate_id" in req.model_fields_set
        and req.expected_spec_approval_gate_id != meta.get("spec_approval_gate_id")
    ):
        raise HTTPException(
            409,
            "The specification approval gate is closed or has changed. Refresh the task.",
        )


def _clear_spec_gate(meta: dict) -> None:
    meta["egm"] = True
    for key in ("awaiting_approval", "spec_approval_gate_id"):
        meta.pop(key, None)
    if meta.get("triage_phase") == "human_approval":
        meta.pop("triage_phase")


def _clear_spawn_failure_state(meta: dict) -> None:
    for key in ("spawn_failure_retries", "last_spawn_failure", "spawn_failure_origin"):
        meta.pop(key, None)


def _trigger_async_dispatch(log_context: str) -> None:
    """Spawn a daemon thread running one dispatch cycle (best-effort, silent on failure)."""
    try:
        if __package__ in ("dashboard.routes", "routes"):
            from dispatcher import dispatcher_owned_elsewhere  # type: ignore
            from dispatcher import run_dispatch_cycle  # type: ignore
        else:
            from ...dispatcher import dispatcher_owned_elsewhere
            from ...dispatcher import run_dispatch_cycle

        if dispatcher_owned_elsewhere():
            # Another process owns the dispatch loop and its own interval picks
            # this change up; running a cycle here would parent the worker to
            # the web server, whose restart would kill it.
            _log.debug(
                "Skipping async dispatch after %s: dispatch loop owned elsewhere.",
                log_context,
            )
            return

        Thread(
            target=copy_context().run,
            args=(run_dispatch_cycle,),
            daemon=True,
        ).start()
    except Exception as disp_err:
        _log.debug("Async dispatch trigger after %s failed: %s", log_context, disp_err)


def _session_counter(value: Any) -> int:
    """Return an integer session counter, defaulting malformed values to zero."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _task_metadata_worker_pid(metadata: dict[str, Any]) -> int | None:
    """Return a usable PID recorded in task metadata, if present."""
    value = metadata.get("worker_pid")
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _worker_cleanup_confirms_execution(
    cleanup_targets: list[tuple[Any, Any, Any]], execution_id: Any
) -> bool:
    """Confirm an execution only when its successful stop had a usable PID target."""
    if not isinstance(execution_id, str) or not execution_id:
        return False
    for target_pid, identity, target_execution_id in cleanup_targets:
        if target_execution_id != execution_id:
            continue
        identity_pid = identity.get("pid") if isinstance(identity, dict) else None
        if type(target_pid) is not int or target_pid <= 1:
            target_pid = identity_pid
        if (
            type(target_pid) is int
            and target_pid > 1
            and (identity_pid is None or identity_pid == target_pid)
        ):
            return True
    return False


def _task_quarantined_worker_execution_ids(
    cursor: Any, task_id: str, *, include_unpublished_reservations: bool = True
) -> list[Any]:
    """List each task-scoped durable stop for exact resolution."""
    table = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'superseded_worker_stops'"
    ).fetchone()
    if table is None:
        return []
    reservation_filter = (
        ""
        if include_unpublished_reservations
        else " AND NOT (state = 'reserved' AND pid = 0)"
    )
    rows = cursor.execute(
        "SELECT worker_execution_id FROM superseded_worker_stops "
        f"WHERE task_id = ?{reservation_filter} ORDER BY created_at DESC, rowid DESC",
        (task_id,),
    ).fetchall()
    return [row[0] for row in rows]


_DETACHED_LEGACY_HANDOFF_KEYS = (
    "legacy_packaging_worker_detached",
    "reviewer_handoff_pending",
    "reviewer_handoff_worker_stop_unconfirmed",
    "last_reviewer_handoff_error",
)


def _has_detached_legacy_handoff(
    task: sqlite3.Row | dict[str, Any], meta: dict[str, Any]
) -> bool:
    """Recognize reaper proof without any newer worker occupancy evidence."""
    status = task["status"]
    sessions = meta.get("sessions")
    return (
        meta.get("legacy_packaging_worker_detached") is True
        and (
            (status == "running" and meta.get("awaiting_pr") is True)
            # Older Move-to-Todo calls removed awaiting_pr but left the handoff.
            or (
                status == "todo"
                and "awaiting_pr" not in meta
                and meta.get("reviewer_handoff_pending") is True
            )
        )
        and bool(task["pr_url"])
        and normalize_assignee(task["assignee"])
        not in {"human", "zf-reviewer", "zf-orchestrator"}
        and "worker_pid" in task.keys()
        and "started_at" in task.keys()
        and task["worker_pid"] is None
        and task["started_at"] is None
        and all(
            meta.get(key) is None
            for key in (
                "worker_pid",
                "worker_process_identity",
                "worker_execution_id",
                "session_id",
                "started_at",
                "spawning_at",
            )
        )
        and not any(
            key in meta
            for key in (
                "pending_worker_transition",
                "pending_worker_timeout",
                _PENDING_PRECOMMIT_FAILURE,
            )
        )
        and not any(
            meta.get(key)
            for key in (
                "worker_teardown_unconfirmed",
                "reviewer_handoff_worker_stop_unconfirmed",
                "superseded_worker_stop_pending",
            )
        )
        and (
            sessions is None
            or (
                isinstance(sessions, list)
                and all(
                    isinstance(session, dict)
                    and session.get("status") != "ongoing"
                    # A prior move may have aborted an ongoing record without
                    # verifying its worker was gone.
                    and (status != "todo" or session.get("status") != "aborted")
                    for session in sessions
                )
            )
        )
    )


def _require_matching_quarantine_for_current_worker(
    current_worker_stop: tuple[Any, Any, Any],
    resolved_quarantines: list[tuple[int, dict[str, Any], str]],
    *,
    route: str,
) -> None:
    current_pid, current_identity, current_execution_id = current_worker_stop
    for (
        quarantine_pid,
        quarantine_identity,
        quarantine_execution_id,
    ) in resolved_quarantines:
        if quarantine_execution_id != current_execution_id:
            continue
        if (
            type(current_pid) is not int
            or quarantine_pid != current_pid
            or quarantine_identity != current_identity
        ):
            raise RuntimeError(
                f"Cannot safely {route} task: current worker identity conflicts "
                "with quarantined worker identity"
            )


def _pending_stop_matches_quarantine(
    pending_stop: Any,
    resolved_quarantines: list[tuple[int, dict[str, Any], str]],
) -> bool:
    """Require durable teardown evidence to match the exact pending execution."""
    if not isinstance(pending_stop, dict):
        return False
    pending_execution_id = pending_stop.get("worker_execution_id")
    pending_pid = pending_stop.get("pid")
    pending_identity = pending_stop.get("identity")
    if (
        not isinstance(pending_execution_id, str)
        or not pending_execution_id
        or type(pending_pid) is not int
        or pending_pid <= 1
        or not isinstance(pending_identity, dict)
        or type(pending_identity.get("pid")) is not int
        or pending_identity["pid"] != pending_pid
    ):
        return False
    return any(
        quarantine_execution_id == pending_execution_id
        and type(quarantine_pid) is int
        and quarantine_pid == pending_pid
        and quarantine_identity == pending_identity
        for quarantine_pid, quarantine_identity, quarantine_execution_id in (
            resolved_quarantines
        )
    )


def _validate_linked_repo_aliases(
    cursor: Any, board_slug: str | None, aliases: Any
) -> list[str]:
    """Require each requested repository alias to be a linked safe path component."""
    if not isinstance(aliases, list):
        raise HTTPException(status_code=400, detail="Repository aliases must be a list")

    if any(not isinstance(alias, str) for alias in aliases):
        raise HTTPException(
            status_code=400, detail="Repository aliases must be strings"
        )
    try:
        cleaned = [_validate_path_component(alias) or "" for alias in aliases]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if any(not alias for alias in cleaned):
        raise HTTPException(
            status_code=400, detail="Repository aliases must not be empty"
        )

    if not cleaned:
        return cleaned
    if not board_slug:
        raise HTTPException(
            status_code=400,
            detail="Repository aliases must belong to a configured board",
        )

    cursor.execute(
        "SELECT repo_alias FROM board_repositories WHERE board_slug = ?",
        (board_slug,),
    )
    linked_aliases = {str(row[0]) for row in cursor.fetchall() if row[0]}
    unknown = sorted(set(cleaned) - linked_aliases)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Repository alias(es) not linked to board '{board_slug}': {', '.join(unknown)}",
        )
    return cleaned


@router.get("/tasks")
def list_tasks(
    board: str | None = Query(None, description="Board slug filter"),
    repo: str | None = Query(None, description="Repository alias filter"),
    status: str | None = Query(None, description="Status column filter"),
    assignee: str | None = Query(None, description="Assignee filter"),
    priority: str | None = Query(None, description="Priority filter"),
    search: str | None = Query(None, description="Search term in title or description"),
):
    """List tasks with flexible filtering."""
    init_db()

    # Normalize if invoked directly in python with default Query descriptors
    if not isinstance(board, str):
        board = None
    if not isinstance(repo, str):
        repo = None
    if not isinstance(status, str):
        status = None
    if not isinstance(assignee, str):
        assignee = None
    if not isinstance(priority, str):
        priority = None
    if not isinstance(search, str):
        search = None

    query = "SELECT * FROM tasks WHERE 1=1"
    params: list[Any] = []

    if board and board != "all":
        query += " AND board_slug = ?"
        params.append(board)
    if repo:
        query += " AND repo_alias = ?"
        params.append(repo)
    if status:
        query += " AND status = ?"
        params.append(status)
    if assignee:
        query += " AND assignee = ?"
        params.append(assignee)
    if priority:
        query += " AND priority = ?"
        params.append(priority)
    if search:
        query += " AND (title LIKE ? OR description LIKE ? OR id LIKE ?)"
        s = f"%{search}%"
        params.extend([s, s, s])

    query += " ORDER BY CASE priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, created_at DESC"

    with get_db_conn() as conn:
        conn.execute("BEGIN")
        db_path = database_path_for_connection(conn)
        cursor = conn.cursor()
        cursor.execute(query, params)
        rows = cursor.fetchall()
        tasks = [row_to_dict(r) for r in rows]
        facts = read_facts(cursor, tasks, db_path)

        task_ids = [t["id"] for t in tasks]
        if task_ids:
            placeholders = ",".join("?" for _ in task_ids)
            cursor.execute(
                f"SELECT child_id, COUNT(*) as count FROM task_links WHERE child_id IN ({placeholders}) GROUP BY child_id",
                task_ids,
            )
            parent_counts = {r["child_id"]: r["count"] for r in cursor.fetchall()}

            cursor.execute(
                f"""
                SELECT tl.child_id, COUNT(*) as count
                FROM task_links tl
                JOIN tasks pt ON pt.id = tl.parent_id
                WHERE tl.child_id IN ({placeholders}) AND pt.status != 'done'
                GROUP BY tl.child_id
            """,
                task_ids,
            )
            blocking_counts = {r["child_id"]: r["count"] for r in cursor.fetchall()}

            cursor.execute(
                f"SELECT parent_id, COUNT(*) as count FROM task_links WHERE parent_id IN ({placeholders}) GROUP BY parent_id",
                task_ids,
            )
            child_counts = {r["parent_id"]: r["count"] for r in cursor.fetchall()}

            cursor.execute(
                f"SELECT task_id, COUNT(*) as count FROM task_comments WHERE task_id IN ({placeholders}) GROUP BY task_id",
                task_ids,
            )
            comment_counts = {r["task_id"]: r["count"] for r in cursor.fetchall()}

            conn.commit()
            apply_status(tasks, facts, db_path)
            for t in tasks:
                t_id = t["id"]
                t["parent_count"] = parent_counts.get(t_id, 0)
                # Preserve the legacy count of all unfinished parents in the API.
                t["blocking_parent_count"] = blocking_counts.get(t_id, 0)
                t["child_count"] = child_counts.get(t_id, 0)
                t["comment_count"] = comment_counts.get(t_id, 0)
                if _is_native_projection(t):
                    continue
                meta_obj = t.get("metadata")
                if not isinstance(meta_obj, dict):
                    meta_obj = {}
                meta_sessions = meta_obj.get("sessions") or []

                if t.get("status") == "running":
                    prog = resolve_task_session_progress(t, backfill=False)
                    t["session_progress"] = {
                        "has_session": prog["has_session"],
                        "session_id": prog.get("session_id"),
                        "is_alive": prog.get("is_alive", False),
                        "turn_count": prog.get("turn_count", 0),
                        "message_count": prog.get("message_count", 0),
                        "last_action": prog.get("last_action"),
                        "is_stuck": prog.get("is_stuck", False),
                        "stuck_reason": prog.get("stuck_reason"),
                        "running_seconds": prog.get("running_seconds", 0),
                        "idle_seconds": prog.get("idle_seconds", 0),
                        "sessions": prog.get("sessions", []),
                    }
                elif meta_sessions:
                    clean_sessions = []
                    for s in meta_sessions:
                        if isinstance(s, dict):
                            s_copy = dict(s)
                            if s_copy.get("status") == "ongoing":
                                s_copy["status"] = "finished"
                            s_copy["is_active"] = False
                            clean_sessions.append(s_copy)
                    t["session_progress"] = {
                        "has_session": True,
                        "session_id": meta_obj.get("session_id"),
                        "is_alive": False,
                        "turn_count": sum(
                            _session_counter(s.get("turn_count"))
                            for s in clean_sessions
                        ),
                        "message_count": sum(
                            _session_counter(s.get("message_count"))
                            for s in clean_sessions
                        ),
                        "sessions": clean_sessions,
                    }

        return {"ok": True, "tasks": tasks, "count": len(tasks)}


@router.post("/tasks")
def create_task(req: TaskCreate):
    """Create a new task."""
    _validate_task_intent_metadata(req.metadata)
    init_db()
    now = int(time.time())
    status_val = req.status if req.status in VALID_STATUSES else "triage"
    priority_val = req.priority if req.priority in VALID_PRIORITIES else "P2"
    assignee_val = resolve_status_assignee(
        status_val,
        target_assignee=req.assignee,
    )
    if assignee_val == "zf-goldfish":
        raise HTTPException(409, "Only EGM drafting can queue a Goldfish audit.")
    tags_json = json.dumps(req.tags or [])
    metadata_json = "{}"

    with get_db_conn() as conn:
        cursor = conn.cursor()
        scanner_board = os.environ.get("ZEROFACTORY_IDLE_SCAN_BOARD")
        enforce_scanner_cap = (
            os.environ.get("ZEROFACTORY_IDLE_SCAN") == "1"
            and status_val == "todo"
            and bool(scanner_board)
        )
        if enforce_scanner_cap:
            # Serialize scanner admission with all other SQLite writers so a
            # concurrent task creation cannot consume the same remaining slot.
            conn.execute("BEGIN IMMEDIATE")
        board_slug = req.board_slug
        if board_slug and board_slug != "all":
            cursor.execute("SELECT slug FROM boards WHERE slug = ?", (board_slug,))
            if not cursor.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown board '{board_slug}'. Select a configured board.",
                )
        else:
            board_slug = None
        if not board_slug:
            cursor.execute("SELECT slug FROM boards ORDER BY created_at ASC LIMIT 1")
            row = cursor.fetchone()
            board_slug = row[0] if row else ""

        if enforce_scanner_cap:
            if board_slug != scanner_board:
                raise HTTPException(
                    status_code=403,
                    detail="Idle scanner may only create todo tasks on its target board.",
                )
            cursor.execute(
                "SELECT value FROM settings WHERE key = ?",
                (f"idle_scan_max_todo_{board_slug}",),
            )
            cap_row = cursor.fetchone()
            try:
                max_todo = (
                    max(0, int(cap_row[0])) if cap_row else DEFAULT_IDLE_SCAN_MAX_TODO
                )
            except (TypeError, ValueError):
                max_todo = DEFAULT_IDLE_SCAN_MAX_TODO
            cursor.execute(
                "SELECT COUNT(*) FROM tasks WHERE board_slug = ? AND status = 'todo'",
                (board_slug,),
            )
            if cursor.fetchone()[0] >= max_todo:
                raise HTTPException(
                    status_code=409,
                    detail="Idle scanner todo task cap reached for this board.",
                )

        task_id = req.task_id or generate_task_id(board_slug)
        branch_name = req.branch_name or f"task/{task_id}"

        if req.task_id:
            cursor.execute(
                "SELECT id, title, status FROM tasks WHERE id = ?", (req.task_id,)
            )
            existing_row = cursor.fetchone()
            if existing_row:
                return {
                    "ok": True,
                    "id": existing_row["id"],
                    "duplicate": True,
                    "message": f"Task already exists ({existing_row['id']}) in status '{existing_row['status']}': {existing_row['title']}",
                }

        dedup_key = req.dedup_key or compute_dedup_key(req.files, req.category)
        cursor.execute(
            """
            SELECT id, title, status, metadata FROM tasks 
            WHERE board_slug = ? AND status IN ('triage', 'todo', 'running')
        """,
            (board_slug,),
        )
        active_tasks = cursor.fetchall()

        norm_title = req.title.strip().lower()
        for row in active_tasks:
            m = row["metadata"]
            if isinstance(m, str):
                try:
                    m = json.loads(m)
                except Exception:
                    m = {}
            existing_key = m.get("dedup_key") if isinstance(m, dict) else None
            if dedup_key and existing_key == dedup_key:
                return {
                    "ok": True,
                    "id": row["id"],
                    "duplicate": True,
                    "message": f"Task already exists ({row['id']}) with matching file fingerprint in status '{row['status']}': {row['title']}",
                }
            elif not dedup_key and row["title"].strip().lower() == norm_title:
                return {
                    "ok": True,
                    "id": row["id"],
                    "duplicate": True,
                    "message": f"Task already exists ({row['id']}) with identical title in status '{row['status']}'",
                }

        meta: dict[str, Any] = {}
        if req.metadata:
            meta.update(req.metadata)
        requested_reason = meta.get("blocked_reason")
        blocked_reason = resolve_block_reason(
            "",
            None,
            status_val,
            requested_reason if isinstance(requested_reason, str) else None,
        )
        if blocked_reason is None:
            meta.pop("blocked_reason", None)
        if status_val != "blocked":
            meta.pop("blocked_reason_type", None)
        if dedup_key:
            meta["dedup_key"] = dedup_key
        if req.files:
            cleaned_files = []
            for f in req.files:
                if isinstance(f, str):
                    for part in f.split(","):
                        norm = normalize_file_path(part)
                        if norm:
                            cleaned_files.append(norm)
            if cleaned_files:
                meta["files"] = sorted(set(cleaned_files))
        if req.category:
            meta["category"] = req.category.strip().lower()

        tags = list(req.tags or [])
        if meta.get("category") and f"cat:{meta['category']}" not in tags:
            tags.append(f"cat:{meta['category']}")
        for f in meta.get("files", []):
            t = f"file:{f}"
            if t not in tags:
                tags.append(t)

        if req.target_repos:
            meta["target_repos"] = req.target_repos

        if "target_repos" in meta:
            meta["target_repos"] = _validate_linked_repo_aliases(
                cursor, board_slug, meta["target_repos"]
            )

        repo_alias_val = (req.repo_alias or "").strip() or None
        if repo_alias_val:
            repo_alias_val = _validate_linked_repo_aliases(
                cursor, board_slug, [repo_alias_val]
            )[0]
        if not repo_alias_val and meta.get("target_repos"):
            repo_alias_val = meta["target_repos"][0]
        if not repo_alias_val and board_slug:
            cursor.execute(
                "SELECT repo_alias FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
                (board_slug,),
            )
            r_row = cursor.fetchone()
            if r_row:
                repo_alias_val = r_row[0]

        tags_json = json.dumps(tags)
        metadata_json = json.dumps(meta)

        cursor.execute(
            """
            INSERT INTO tasks (
                id, board_slug, repo_alias, title, description, status, assignee, priority,
                workspace_path, workspace_kind, branch_name, pr_url, tenant,
                tags, metadata, blocked_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                task_id,
                board_slug,
                repo_alias_val,
                req.title.strip(),
                req.description or "",
                status_val,
                assignee_val,
                priority_val,
                req.workspace_path,
                req.workspace_kind or "worktree",
                branch_name,
                req.pr_url,
                req.tenant or "",
                tags_json,
                metadata_json,
                blocked_reason,
                now,
                now,
            ),
        )

        if req.parent_id:
            cursor.execute("SELECT id FROM tasks WHERE id = ?", (req.parent_id,))
            if cursor.fetchone():
                cursor.execute(
                    "INSERT OR IGNORE INTO task_links (parent_id, child_id, created_at) VALUES (?, ?, ?)",
                    (req.parent_id, task_id, now),
                )

        creator_actor = req.actor
        if not creator_actor and (
            req.dedup_key
            or (req.tags and any(t.startswith("cat:") for t in req.tags))
            or meta.get("dedup_key")
        ):
            creator_actor = "zf-orchestrator"
        if not creator_actor:
            creator_actor = get_active_profile() or "user"

        log_activity(
            conn, task_id, creator_actor, "create", f"Task created in {status_val}"
        )
        record_block_reason_change(
            cursor,
            task_id,
            actor=creator_actor,
            now=now,
            previous_status="",
            previous_reason=None,
            next_status=status_val,
            next_reason=blocked_reason,
        )
        conn.commit()

        if board_slug:
            _mark_scanner_task_created(board_slug, repo_alias=req.repo_alias)

    return {"ok": True, "id": task_id}


_MAX_COMMENT_PAGE = 99
_SQLITE_MAX_INTEGER = (1 << 63) - 1


def _require_integer_query(value: object) -> object:
    # Pydantic's default integer coercion also accepts strings like "1.0".
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+", value):
        raise ValueError("Expected an integer")
    return value


_QueryInteger = Annotated[int, BeforeValidator(_require_integer_query)]


def _read_comment_page(
    conn: sqlite3.Connection,
    task_id: str,
    limit: int,
    before: tuple[int, int] | None = None,
) -> dict[str, Any]:
    limit = min(limit, _MAX_COMMENT_PAGE)
    where = "task_id = ?"
    params: tuple[str | int, ...] = (task_id,)
    if before is not None:
        where += " AND (created_at, id) < (?, ?)"
        params += before
    # idx_comments_task orders by task_id, created_at, and implicit rowid (id).
    rows = conn.execute(
        f"SELECT * FROM task_comments WHERE {where} "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    count = conn.execute(
        "SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (task_id,)
    ).fetchone()[0]
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = {"created_at": last["created_at"], "id": last["id"]}
    return {
        "comments": [dict(row) for row in rows[:limit]],
        "comment_count": count,
        "next_cursor": next_cursor,
    }


def _read_task_links(cursor: sqlite3.Cursor, task: dict[str, Any]) -> None:
    cursor.execute(
        """
        SELECT t.id, t.title, t.status, t.assignee, t.priority, t.repo_alias, tl.link_type
        FROM task_links tl
        JOIN tasks t ON t.id = tl.parent_id
        WHERE tl.child_id = ?
        """,
        (task["id"],),
    )
    task["parents"] = [dict(row) for row in cursor.fetchall()]

    cursor.execute(
        """
        SELECT t.id, t.title, t.status, t.assignee, t.priority, t.repo_alias, tl.link_type
        FROM task_links tl
        JOIN tasks t ON t.id = tl.child_id
        WHERE tl.parent_id = ?
        """,
        (task["id"],),
    )
    task["children"] = [dict(row) for row in cursor.fetchall()]


def _read_task(cursor: sqlite3.Cursor, task_id: str) -> dict[str, Any]:
    cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    return row_to_dict(row)


def _editable_task_metadata(task: dict[str, Any]) -> dict[str, Any]:
    raw_meta = task.get("metadata") or "{}"
    try:
        return json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
    except Exception:
        return {}


def _is_native_projection(task: dict[str, Any]) -> bool:
    return task["pipeline_status"]["key"].startswith("native_")


def _projected_session_progress(task: dict[str, Any]) -> dict[str, Any]:
    if _is_native_projection(task):
        return {"has_session": False, "is_alive": False, "sessions": []}
    return resolve_task_session_progress(task, backfill=False)


@router.get("/tasks/{task_id}")
def get_task(
    task_id: str, limit: Annotated[_QueryInteger, Query(ge=1)] = _MAX_COMMENT_PAGE
):
    """Get task details including dependencies, the newest comment page, and activity."""
    init_db()
    with get_db_conn() as conn:
        conn.execute("BEGIN")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        task["interview_question_id"] = _pending_interview_question_id(conn, task)

        _read_task_links(cursor, task)

        task.update(_read_comment_page(conn, task_id, limit))

        cursor.execute(
            "SELECT * FROM task_activity WHERE task_id = ? ORDER BY created_at DESC LIMIT 50",
            (task_id,),
        )
        task["activity"] = [dict(r) for r in cursor.fetchall()]

        db_path = database_path_for_connection(conn)
        facts = read_facts(cursor, [task], db_path)
    apply_status([task], facts, db_path)
    task["session_progress"] = _projected_session_progress(task)

    return {"ok": True, "task": task}


def _native_intake_nomination_config() -> tuple[str, str, str, str] | None:
    inbox = os.environ.get("ZEROFACTORY_NATIVE_NOMINATIONS")
    profiles = os.environ.get("ZEROFACTORY_NATIVE_NOMINATION_PROFILES")
    profile = os.environ.get("ZEROFACTORY_NATIVE_NOMINATION_PROFILE")
    digest = os.environ.get("ZEROFACTORY_NATIVE_NOMINATION_DIGEST")
    if sys.platform == "linux" and inbox and profiles and profile and digest:
        return inbox, profiles, profile, digest
    return None


def _load_native_intake_queue():
    try:
        from ...dispatcher import native_intake_queue
    except ImportError:
        from dispatcher import native_intake_queue
    return native_intake_queue


@router.get("/tasks/{task_id}/native-intake-nomination")
def get_native_intake_nomination(task_id: str):
    config = _native_intake_nomination_config()
    if config is None:
        return {"enabled": False}

    queue = _load_native_intake_queue()
    inbox, profiles, profile, digest = config
    try:
        queue._check_nomination_readiness(Path(inbox), Path(profiles), profile, digest)
    except (OSError, ValueError, RuntimeError):
        return {"enabled": False}
    return {"enabled": True}


@router.post("/tasks/{task_id}/native-intake-nomination")
def queue_native_intake_nomination(task_id: str):
    config = _native_intake_nomination_config()
    if config is None:
        raise HTTPException(404, detail="Native intake nomination is disabled.")
    if _automation_actor(_spec_actor(None)):
        raise HTTPException(403, detail="Only operators can queue native intake.")
    queue = _load_native_intake_queue()
    inbox, profiles, profile, digest = config
    try:
        queue._nominate_todo(
            _validated_db_path(), task_id, Path(inbox), Path(profiles), profile, digest
        )
    except queue.lane.LaneRefused as error:
        raise HTTPException(409, detail=str(error)) from error
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        raise HTTPException(
            409,
            detail="Could not verify or write the private native intake nomination.",
        ) from error
    return {"status": "queued", "task_id": task_id}


@router.get("/tasks/{task_id}/session")
def get_task_session(task_id: str):
    """Get real-time agent session execution progress, turns, active tool calls, and logs."""
    return _get_task_sessions(task_id)


@router.get("/tasks/{task_id}/sessions")
def get_task_sessions(task_id: str):
    """Get all historical and ongoing execution sessions for a task across all agents."""
    return _get_task_sessions(task_id)


def _get_task_sessions(task_id: str):
    init_db()
    with get_db_conn() as conn:
        conn.execute("BEGIN")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        task["interview_question_id"] = _pending_interview_question_id(conn, task)
        _read_task_links(cursor, task)
        db_path = database_path_for_connection(conn)
        facts = read_facts(cursor, [task], db_path)
    apply_status([task], facts, db_path)
    prog = _projected_session_progress(task)
    return {
        "ok": True,
        **{
            key: task[key]
            for key in (
                "status",
                "stage",
                "interview_question_id",
                "ui_column",
                "pr_url",
                "pipeline_status",
                "spec_approval_open",
                "spec_approval_required",
                "metadata",
                "assignee",
                "parents",
                "children",
            )
        },
        "session_progress": prog,
        "sessions": prog.get("sessions", []),
    }


def _finalize_stopped_profile_session(profile: str, session_id: str, now: int) -> None:
    try:
        state_db = resolve_profile_state_db(profile)
        if state_db is None:
            return
        uri = state_db.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.execute(
                "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                (now, session_id),
            )
            conn.commit()
    except Exception as profile_cleanup_error:
        _log.debug(
            "Could not finalize session %s for profile %s: %s",
            session_id,
            profile,
            profile_cleanup_error,
        )


def _attached_worker_profile(
    task: dict[str, Any], meta: dict[str, Any], pid: Any
) -> str | None:
    """Use the session recorded at attachment, not the mutable task assignee."""
    started_at = task.get("started_at")
    sessions = meta.get("sessions")
    if (
        type(pid) is not int
        or pid <= 1
        or type(started_at) is not int
        or started_at <= 0
        or meta.get("started_at") != started_at
        or not isinstance(sessions, list)
    ):
        return None
    ongoing = [
        session
        for session in sessions
        if isinstance(session, dict) and session.get("status") == "ongoing"
    ]
    if len(ongoing) != 1:
        return None
    session = ongoing[0]
    profile = session.get("agent")
    if (
        session.get("pid") == pid
        and session.get("started_at") == started_at
        and session.get("ended_at") is None
        and profile in AGENT_ROLES
    ):
        return profile
    return None


def _finalize_stopped_execution_session(
    execution_id: str, profile: str | None, now: int
) -> None:
    """End a session only if its newest dispatch token matches unambiguously."""
    if token_from_prompt is None:
        return
    try:
        with ExitStack() as stack:
            seen = set()
            match = None
            for role in (profile,) if profile is not None else AGENT_ROLES:
                state_db = resolve_profile_state_db(role)
                if state_db is None:
                    continue
                path = state_db.resolve()
                if path in seen:
                    continue
                seen.add(path)
                conn = stack.enter_context(
                    closing(
                        sqlite3.connect(
                            path.as_uri() + "?mode=rw", uri=True, timeout=2.0
                        )
                    )
                )
                # Keep the scan and write stable across the searched databases.
                # Multiple profiles can resolve to the same fallback database.
                conn.execute("BEGIN IMMEDIATE")
                candidates = conn.execute(
                    """
                    SELECT s.id FROM sessions s
                    WHERE s.ended_at IS NULL AND EXISTS (
                        SELECT 1 FROM messages m
                        WHERE m.session_id = s.id AND m.role = 'user'
                          AND instr(m.content, ?) > 0
                    )
                    """,
                    (execution_id,),
                )
                for (session_id,) in candidates:
                    messages = conn.execute(
                        "SELECT content FROM messages "
                        "WHERE session_id = ? AND role = 'user' AND content LIKE ? "
                        "ORDER BY rowid DESC",
                        (session_id, f"{HEADER_INSTRUCTION}%"),
                    )
                    for (content,) in messages:
                        token = token_from_prompt(content)
                        if token is not None:
                            break
                    else:
                        continue
                    if token != execution_id:
                        continue
                    if match is not None:
                        return
                    match = conn, session_id
            if match is not None:
                conn, session_id = match
                conn.execute(
                    "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                    (now, session_id),
                )
                conn.commit()
    except Exception as profile_cleanup_error:
        _log.debug(
            "Could not finalize an execution session for profile %s: %s",
            profile,
            profile_cleanup_error,
        )


@router.post("/tasks/{task_id}/stop")
def stop_task_session(
    task_id: str,
    to_status: str | None = "blocked",
    expected_execution_id: str | None = None,
):
    """Safely terminate any running AI session / worker for the task and update status."""
    init_db()
    now = int(time.time())
    with get_db_conn() as conn:
        cursor = conn.cursor()
        # Keep task state and any durable worker-stop ledger update in one
        # caller-owned transaction.
        conn.execute("BEGIN IMMEDIATE")
        _require_legacy_task(cursor, task_id)
        cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        task_row = cursor.fetchone()
        if not task_row:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        task = row_to_dict(task_row)
        worker_teardown_snapshot = {
            "status": task.get("status"),
            "assignee": task.get("assignee"),
            "metadata": task_row["metadata"],
        }
        if "worker_pid" in task:
            worker_teardown_snapshot["worker_pid"] = task.get("worker_pid")
        if "started_at" in task:
            worker_teardown_snapshot["started_at"] = task.get("started_at")

        raw_meta = task.get("metadata") or "{}"
        try:
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
        except Exception:
            meta = {}

        if to_status == "todo":
            _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "stopping this task")
        legacy_review_hold = not meta.get(
            "operator_pr_hold"
        ) and _legacy_operator_review_hold(cursor, task_id, task, meta)
        if to_status == "todo" and (_OPERATOR_PR_REVIEW in meta or legacy_review_hold):
            raise HTTPException(
                409, "Release the PR hold with Move to Todo or Recover."
            )
        retired_review_keys = {}
        if legacy_review_hold:
            old_keys = set(meta)
            _record_operator_pr_review(
                cursor, task_id, task, meta, actor="user", now=now
            )
            retired_review_keys = dict.fromkeys(old_keys - meta.keys())

        # The dispatcher writes the deliberate-stop marker before signalling;
        # refuse to signal or transition state if that support is unavailable.
        try:
            from ...dispatcher import _mark_task_session_ended, stop_task_worker
            from ...dispatcher.process_manager import (
                cleanup_stopped_task_worker,
                resolve_quarantined_worker_stop,
            )
        except Exception:
            try:
                from dispatcher import (  # type: ignore
                    _mark_task_session_ended,
                    stop_task_worker,
                )
                from dispatcher.process_manager import (  # type: ignore
                    cleanup_stopped_task_worker,
                    resolve_quarantined_worker_stop,
                )
            except Exception:
                stop_task_worker = None
                _mark_task_session_ended = None
                cleanup_stopped_task_worker = None
                resolve_quarantined_worker_stop = None
        stop_pid = worker_teardown_snapshot.get("worker_pid")
        metadata_worker_pid = meta.get("worker_pid")
        if stop_pid is None:
            stop_pid = _task_metadata_worker_pid(meta)
        stop_identity = meta.get("worker_process_identity")
        stop_execution_id = meta.get("worker_execution_id")
        current_execution_id = None
        current_worker_pid = stop_pid
        current_worker_identity = stop_identity
        current_worker_execution_id = stop_execution_id
        current_worker_is_tracked = any(
            value is not None
            for value in (
                worker_teardown_snapshot.get("worker_pid"),
                metadata_worker_pid,
                current_worker_identity,
                current_worker_execution_id,
            )
        )
        pending_stop = meta.get("superseded_worker_stop_pending")
        pending_execution_id = (
            pending_stop.get("worker_execution_id")
            if isinstance(pending_stop, dict)
            else None
        )
        quarantine_execution_ids = _task_quarantined_worker_execution_ids(
            cursor, task_id
        )
        has_pending_stop = pending_stop is not None
        # A projected Stop authorizes only the observed worker, not any
        # pending or quarantined teardown that the legacy route can resolve.
        if expected_execution_id is not None and (
            expected_execution_id != stop_execution_id
            or has_pending_stop
            or quarantine_execution_ids
            or not worker_active(task, database_path_for_connection(conn))
        ):
            raise HTTPException(
                status_code=409,
                detail="The observed worker is no longer confirmed. Refresh the task before stopping it.",
            )
        needs_worker_stop = (
            current_worker_is_tracked
            or has_pending_stop
            or bool(quarantine_execution_ids)
        )
        if needs_worker_stop and (
            stop_task_worker is None
            or cleanup_stopped_task_worker is None
            or (
                (has_pending_stop or quarantine_execution_ids)
                and resolve_quarantined_worker_stop is None
            )
        ):
            raise RuntimeError(
                "Cannot safely stop task worker without dispatcher marker support"
            )
        resolved_quarantines = []
        if has_pending_stop or quarantine_execution_ids:
            if has_pending_stop and (
                not isinstance(pending_execution_id, str)
                or not pending_execution_id
                or pending_execution_id not in quarantine_execution_ids
            ):
                raise RuntimeError(
                    "Cannot safely stop task: quarantined identity is missing or ambiguous"
                )
            for quarantine_execution_id in quarantine_execution_ids:
                if (
                    not isinstance(quarantine_execution_id, str)
                    or not quarantine_execution_id
                ):
                    raise RuntimeError(
                        "Cannot safely stop task: quarantined identity is missing or ambiguous"
                    )
                resolved = resolve_quarantined_worker_stop(
                    cursor,
                    task_id,
                    get_db_path(),
                    execution_id=quarantine_execution_id,
                )
                if resolved is None:
                    raise RuntimeError(
                        "Cannot safely stop task: quarantined identity is missing or ambiguous"
                    )
                resolved_quarantines.append(resolved)
        if has_pending_stop and not _pending_stop_matches_quarantine(
            pending_stop, resolved_quarantines
        ):
            conn.rollback()
            return {
                "ok": False,
                "stopped": False,
                "outcome": "unconfirmed",
                "task_id": task_id,
                "status": task.get("status"),
                "message": (
                    "Worker stop remains unconfirmed; task state and occupancy "
                    "evidence were preserved."
                ),
            }
        resolved_quarantine = bool(resolved_quarantines)
        unconfirmed_worker_occupancy = any(
            meta.get(key)
            for key in (
                "reviewer_handoff_worker_stop_unconfirmed",
                "worker_teardown_unconfirmed",
            )
        )
        worker_identity_pid = (
            current_worker_identity.get("pid")
            if isinstance(current_worker_identity, dict)
            else None
        )
        has_exact_current_stop_target = (
            type(worker_identity_pid) is int
            and worker_identity_pid > 1
            and (
                current_worker_pid is None or current_worker_pid == worker_identity_pid
            )
        )
        has_exact_pending_quarantine_target = isinstance(
            pending_execution_id, str
        ) and any(target[2] == pending_execution_id for target in resolved_quarantines)
        if (
            unconfirmed_worker_occupancy
            and not has_exact_current_stop_target
            and not has_exact_pending_quarantine_target
        ):
            conn.rollback()
            return {
                "ok": False,
                "stopped": False,
                "outcome": "unconfirmed",
                "task_id": task_id,
                "status": task.get("status"),
                "message": (
                    "Worker stop remains unconfirmed; task state and occupancy "
                    "evidence were preserved."
                ),
            }

        _require_matching_quarantine_for_current_worker(
            (
                current_worker_pid,
                current_worker_identity,
                current_worker_execution_id,
            ),
            resolved_quarantines,
            route="stop",
        )
        stop_cleanup_targets = []
        stopped_execution_ids = set()
        for quarantine_target in resolved_quarantines:
            pid, identity, execution_id = quarantine_target
            if execution_id in stopped_execution_ids:
                continue
            if (
                stop_task_worker(
                    task_id,
                    cursor=cursor,
                    pid=pid,
                    identity=identity,
                    execution_id=execution_id,
                    worker_teardown_snapshot=worker_teardown_snapshot,
                    defer_cleanup=True,
                )
                is False
            ):
                raise RuntimeError(
                    "Cannot complete task stop while the quarantined worker PID is alive"
                )
            stopped_execution_ids.add(execution_id)
            stop_cleanup_targets.append(quarantine_target)
        current_worker_stop = (
            current_worker_pid,
            current_worker_identity,
            current_worker_execution_id,
        )
        if current_worker_is_tracked and not (
            isinstance(current_worker_execution_id, str)
            and current_worker_execution_id in stopped_execution_ids
        ):
            if (
                stop_task_worker(
                    task_id,
                    cursor=cursor,
                    pid=current_worker_pid,
                    identity=current_worker_identity,
                    execution_id=current_worker_execution_id,
                    worker_teardown_snapshot=worker_teardown_snapshot,
                    defer_cleanup=True,
                )
                is False
            ):
                raise RuntimeError(
                    "Cannot complete task stop while the current worker PID is alive"
                )
            stop_cleanup_targets.append(current_worker_stop)
        current_execution_id = (
            current_worker_execution_id
            if _worker_cleanup_confirms_execution(
                stop_cleanup_targets, current_worker_execution_id
            )
            else None
        )
        stopped_profile = (
            _attached_worker_profile(task, meta, current_worker_pid)
            if current_execution_id
            else None
        )
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if stop_cleanup_targets:
            meta.pop("reviewer_handoff_worker_stop_unconfirmed", None)
            meta.pop("worker_teardown_unconfirmed", None)

        # Finalize ongoing sessions in metadata
        if _mark_task_session_ended is not None:
            meta = _mark_task_session_ended(meta, now, "aborted")
        else:
            sessions = meta.get("sessions")
            if isinstance(sessions, list):
                for s in sessions:
                    if isinstance(s, dict) and s.get("status") == "ongoing":
                        s["status"] = "aborted"
                        if not s.get("ended_at"):
                            s["ended_at"] = now

        active_sid = meta.get("session_id")
        pending_spec = is_egm_spec(meta) and not meta.get("approved_at")
        cleared_phase = pending_spec and meta.get("triage_phase") == "human_approval"
        if pending_spec:
            _clear_spec_gate(meta)
        target_status = (
            "todo" if to_status == "todo" and not pending_spec else "blocked"
        )
        blocked_reason = (
            "AI session stopped by user" if target_status == "blocked" else None
        )
        if blocked_reason is not None:
            meta["blocked_reason"] = blocked_reason
            meta["blocked_reason_type"] = "human-gate"
        else:
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
        meta.pop("worker_pid", None)
        meta.pop("worker_process_identity", None)
        meta.pop("worker_execution_id", None)
        transition_metadata_patch = meta
        if stop_cleanup_targets or resolved_quarantine:
            transition_metadata_patch = dict(meta)
        if pending_spec:
            transition_metadata_patch = {
                **transition_metadata_patch,
                "awaiting_approval": None,
                "spec_approval_gate_id": None,
            }
            if cleared_phase:
                transition_metadata_patch["triage_phase"] = None
        if stop_cleanup_targets:
            transition_metadata_patch["reviewer_handoff_worker_stop_unconfirmed"] = None
            transition_metadata_patch["worker_teardown_unconfirmed"] = None
        if resolved_quarantine:
            meta.pop("superseded_worker_stop_pending", None)
            transition_metadata_patch["superseded_worker_stop_pending"] = None
        meta.pop("session_id", None)
        meta.pop("started_at", None)

        if target_status == "blocked" and _OPERATOR_PR_REVIEW in meta:
            meta["operator_pr_hold"] = True
            transition_metadata_patch = {
                **transition_metadata_patch,
                **retired_review_keys,
                "operator_pr_hold": True,
            }
        if target_status == "todo" and meta.get("operator_pr_hold") is True:
            meta.pop("operator_pr_hold")
            transition_metadata_patch = {
                **transition_metadata_patch,
                "operator_pr_hold": None,
            }

        assignee = resolve_status_assignee(
            target_status,
            current_assignee=task.get("assignee"),
        )
        if transition_task:
            transition_task(
                conn,
                task_id,
                target_status,
                target_assignee=assignee,
                blocked_reason=blocked_reason,
                metadata_patch=transition_metadata_patch,
                actor="user",
                comment="⏹ AI session manually stopped by user.",
                worker_teardown_done=True,
                worker_teardown_snapshot=worker_teardown_snapshot,
                worker_execution_id=current_execution_id,
                expected_assignee=task.get("assignee"),
                operator_action=True,
                caller_managed_transaction=True,
            )
        else:
            previous_reason = task.get("blocked_reason")
            if (
                target_status != "blocked"
                or assignee != "human"
                or blocked_reason != previous_reason
            ):
                retire_review_park(
                    cursor,
                    task_id,
                    meta,
                    actor="user",
                    now=now,
                    hold_pr=target_status == "blocked" and assignee == "human",
                )
            if task["status"] == "done" and target_status != "done":
                meta.pop("manual_close_renewal_pr", None)
            if task["status"] == "done" and take_terminal_checkout_cleanup(meta):
                record_terminal_checkout_cleanup_retirement(
                    cursor, task_id, actor="user", now=now
                )
            where = (
                "id = ? AND status IS ? AND metadata IS ? AND assignee IS ? "
                "AND blocked_reason IS ?"
            )
            params = [
                target_status,
                assignee,
                blocked_reason,
                json.dumps(meta),
                now,
                task_id,
                worker_teardown_snapshot["status"],
                worker_teardown_snapshot["metadata"],
                worker_teardown_snapshot["assignee"],
                previous_reason,
            ]
            if "worker_pid" in worker_teardown_snapshot:
                where += " AND worker_pid IS ?"
                params.append(worker_teardown_snapshot["worker_pid"])
            if "started_at" in worker_teardown_snapshot:
                where += " AND started_at IS ?"
                params.append(worker_teardown_snapshot["started_at"])
            worker_clear = (
                ", worker_pid = NULL, started_at = NULL"
                if "worker_pid" in worker_teardown_snapshot
                else ""
            )
            cursor.execute(
                "UPDATE tasks SET status = ?, assignee = ?, blocked_reason = ?, metadata = ?, updated_at = ?"
                + worker_clear
                + " WHERE "
                + where,
                params,
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Task {task_id} changed after its worker was stopped"
                )
            record_block_reason_change(
                cursor,
                task_id,
                actor="user",
                now=now,
                previous_status=worker_teardown_snapshot["status"],
                previous_reason=previous_reason,
                next_status=target_status,
                next_reason=blocked_reason,
                explicit_block=blocked_reason is not None,
            )
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'user', 'session_aborted', 'AI session stopped by user', ?)",
                (task_id, now),
            )
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'user', '⏹ AI session manually stopped by user.', ?)",
                (task_id, now),
            )
        for quarantine_pid, _, quarantine_execution_id in resolved_quarantines:
            cursor.execute(
                "DELETE FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ? "
                "AND pid = ? AND state = 'quarantined'",
                (task_id, quarantine_execution_id, quarantine_pid),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    "Quarantined worker stop record changed before it could be removed"
                )
        conn.commit()
        # The profile database is independent of the task transaction. Only
        # finalize its session after the task transition has committed.
        if active_sid:
            for prof in AGENT_ROLES:
                _finalize_stopped_profile_session(prof, active_sid, now)
        elif current_execution_id:
            _finalize_stopped_execution_session(
                current_execution_id, stopped_profile, now
            )

        for cleanup_pid, cleanup_identity, cleanup_execution_id in stop_cleanup_targets:
            try:
                cleanup_stopped_task_worker(
                    task_id,
                    cleanup_pid,
                    cursor=cursor,
                    identity=cleanup_identity,
                    execution_id=cleanup_execution_id,
                )
            except Exception as cleanup_error:
                _log.warning(
                    "Committed stop for task %s but worker artifact cleanup failed: %s",
                    task_id,
                    cleanup_error,
                )
        if (
            target_status == "todo"
            and not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER")
            and not os.environ.get("ZEROFACTORY_DISABLE_DISPATCHER")
        ):
            _trigger_async_dispatch("stop_task_session")

        return {
            "ok": True,
            "stopped": True,
            "task_id": task_id,
            "status": target_status,
            "message": f"AI session for task {task_id} successfully stopped.",
        }


@router.patch("/tasks/{task_id}")
def update_task(task_id: str, req: TaskUpdate):
    """Update task fields."""
    _validate_task_intent_metadata(req.metadata)
    init_db()
    now = int(time.time())
    updates: list[str] = []
    params: list[Any] = []
    changes: list[str] = []

    if req.title is not None:
        updates.append("title = ?")
        params.append(req.title.strip())
        changes.append("title updated")
    if req.description is not None:
        updates.append("description = ?")
        params.append(req.description)
        changes.append("description updated")
    if req.board_slug is not None:
        updates.append("board_slug = ?")
        params.append(req.board_slug)
        changes.append(f"moved to board {req.board_slug}")
    if req.priority is not None:
        if req.priority not in VALID_PRIORITIES:
            raise HTTPException(
                status_code=400, detail=f"Invalid priority: {req.priority}"
            )
        updates.append("priority = ?")
        params.append(req.priority)
        changes.append(f"priority changed to {req.priority}")
    if req.workspace_path is not None:
        updates.append("workspace_path = ?")
        params.append(req.workspace_path)
    if req.workspace_kind is not None:
        updates.append("workspace_kind = ?")
        params.append(req.workspace_kind)
    if req.branch_name is not None:
        updates.append("branch_name = ?")
        params.append(req.branch_name)
    if req.pr_url is not None:
        updates.append("pr_url = ?")
        params.append(req.pr_url)
    if req.tenant is not None:
        updates.append("tenant = ?")
        params.append(req.tenant)
    if req.tags is not None:
        updates.append("tags = ?")
        params.append(json.dumps(req.tags))

    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        if any(getattr(req, field) is not None for field in _NATIVE_PATCH_FIELDS):
            _require_legacy_task(cursor, task_id)
        if req.status is not None:
            # Only /move applies the side effects of a status transition.
            raise HTTPException(
                status_code=400,
                detail=(
                    "Status cannot be changed via PATCH; use "
                    f"POST /tasks/{task_id}/move (or `hermes zerofactory move`) "
                    "so lifecycle side effects are applied"
                ),
            )
        cursor.execute(
            "SELECT status, assignee, metadata, board_slug, repo_alias, tenant, pr_url, "
            "workspace_kind, workspace_path, branch_name, blocked_reason, created_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
        m_row = cursor.fetchone()
        if not m_row:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        effective_board = (
            req.board_slug if req.board_slug is not None else m_row["board_slug"]
        )
        if req.board_slug is not None:
            cursor.execute("SELECT 1 FROM boards WHERE slug = ?", (effective_board,))
            if not cursor.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown board '{effective_board}'. Select a configured board.",
                )

        existing_meta: dict[str, Any] = {}
        if m_row["metadata"]:
            try:
                existing_meta = (
                    json.loads(m_row["metadata"])
                    if isinstance(m_row["metadata"], str)
                    else dict(m_row["metadata"])
                )
            except Exception:
                existing_meta = {}

        effective_alias = (
            req.repo_alias if req.repo_alias is not None else m_row["repo_alias"]
        )
        board_changed = (
            req.board_slug is not None and req.board_slug != m_row["board_slug"]
        )
        cleaned_repo_alias = req.repo_alias
        if effective_alias and (req.repo_alias is not None or board_changed):
            cleaned_repo_alias = _validate_linked_repo_aliases(
                cursor, effective_board, [effective_alias]
            )[0]

        cleaned_target_repos: list[str] | None = None
        if req.target_repos is not None:
            cleaned_target_repos = _validate_linked_repo_aliases(
                cursor, effective_board, req.target_repos
            )
        cleaned_metadata = dict(req.metadata) if req.metadata is not None else None
        if cleaned_metadata or req.target_repos is not None:
            _require_precommit_failure_settled(existing_meta)
        egm_spec = is_egm_spec(existing_meta)
        pending_spec = egm_spec and not existing_meta.get("approved_at")
        if pending_spec and set(cleaned_metadata or {}).intersection(
            {
                "triage_phase",
                "worker_failure_retries",
                "spawn_failure_retries",
                "spawn_failure_origin",
                "last_spawn_failure",
                "orchestrator_recovery_count",
                "permanently_blocked",
                "awaiting_interview",
                "spawning_at",
            }
        ):
            raise HTTPException(
                400, "EGM lifecycle and retry metadata are managed by task transitions."
            )
        if cleaned_metadata and {"blocked_reason", "blocked_reason_type"}.intersection(
            cleaned_metadata
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Blocked reasons are managed by POST /tasks/{task_id}/move.",
            )
        if cleaned_metadata and "target_repos" in cleaned_metadata:
            cleaned_metadata["target_repos"] = _validate_linked_repo_aliases(
                cursor, effective_board, cleaned_metadata["target_repos"]
            )
        elif (
            board_changed
            and req.target_repos is None
            and existing_meta.get("target_repos") is not None
        ):
            _validate_linked_repo_aliases(
                cursor, effective_board, existing_meta["target_repos"]
            )

        if req.repo_alias is not None:
            updates.append("repo_alias = ?")
            params.append(cleaned_repo_alias or None)
            changes.append(f"repo_alias set to {req.repo_alias}")

        proposed = cleaned_metadata or {}
        top_level_spec = "specification" in req.model_fields_set
        metadata_spec = "specification" in proposed
        if egm_spec and (top_level_spec or metadata_spec):
            if (
                not pending_spec
                or existing_meta.get("triage_phase") != "elephant_drafting"
                or not _matches_current_worker(
                    m_row, existing_meta, "zf-orchestrator", req.worker_execution_id
                )
            ):
                raise HTTPException(
                    409,
                    "Only the current EGM drafting execution can save a specification.",
                )
            spec = proposed.get("specification")
            if (top_level_spec and not (req.specification or "").strip()) or (
                metadata_spec and (not isinstance(spec, str) or not spec.strip())
            ):
                raise HTTPException(
                    400, "The EGM specification must be non-empty text."
                )
            existing_meta["egm_draft_saved"] = req.worker_execution_id
        if (
            pending_spec
            and (
                board_changed
                or (
                    req.repo_alias is not None
                    and cleaned_repo_alias != m_row["repo_alias"]
                )
                or (req.pr_url is not None and req.pr_url != m_row["pr_url"])
                or (
                    ("target_repos" in proposed or req.target_repos is not None)
                    and proposed.get("target_repos", cleaned_target_repos)
                    != existing_meta.get("target_repos")
                )
            )
            and (
                spec_worker_pending(dict(m_row), existing_meta)
                or existing_meta.get("triage_phase")
                in (
                    "goldfish_auditing",
                    "human_approval",
                )
                or existing_meta.get("awaiting_approval")
                or req.pr_url
            )
        ):
            raise HTTPException(
                409,
                "Park the EGM task and redraft before changing its repository scope.",
            )

        assignee_changed = False
        if req.assignee is not None:
            asgn = resolve_status_assignee(
                m_row["status"],
                current_assignee=m_row["assignee"],
                target_assignee=req.assignee,
                metadata=existing_meta,
            )
            updates.append("assignee = ?")
            params.append(asgn)
            changes.append(f"assignee changed to {asgn}")
            assignee_changed = asgn != m_row["assignee"]
            if assignee_changed and (pending_spec or asgn == "zf-goldfish"):
                raise HTTPException(
                    409, "Use the EGM workflow to change specification ownership."
                )
        if (
            assignee_changed
            or any(
                value is not None and value != m_row[column]
                for column, value in (
                    ("board_slug", req.board_slug),
                    ("tenant", req.tenant),
                    ("pr_url", req.pr_url),
                    ("workspace_kind", req.workspace_kind),
                    ("workspace_path", req.workspace_path),
                    ("branch_name", req.branch_name),
                )
            )
            or (
                req.repo_alias is not None
                and (cleaned_repo_alias or None) != m_row["repo_alias"]
            )
        ):
            _require_checkout_provisioned(existing_meta, "changing task ownership")

        meta_changes = False
        was_review_cap = existing_meta.get(
            "blocked_reason_type"
        ) != "approved" and bool(existing_meta.get("review_cap_reached"))
        if assignee_changed:
            _clear_spawn_failure_state(existing_meta)
            meta_changes = True
        if req.target_repos is not None:
            existing_meta["target_repos"] = cleaned_target_repos or []
            changes.append(
                f"target_repos updated ({len(cleaned_target_repos or [])} repos)"
            )
            meta_changes = True

        if req.specification is not None:
            existing_meta["specification"] = req.specification
            changes.append("specification updated")
            meta_changes = True

        if cleaned_metadata is not None:
            existing_meta.update(cleaned_metadata)
            changes.append("metadata updated")
            meta_changes = True
        pr_url_changed = req.pr_url is not None and req.pr_url != m_row["pr_url"]
        checkout_owner_changed = (
            pr_url_changed
            or board_changed
            or assignee_changed
            or (
                req.repo_alias is not None
                and (cleaned_repo_alias or None) != m_row["repo_alias"]
            )
            or any(
                value is not None and value != m_row[column]
                for column, value in (
                    ("workspace_path", req.workspace_path),
                    ("workspace_kind", req.workspace_kind),
                    ("branch_name", req.branch_name),
                    ("tenant", req.tenant),
                )
            )
        )
        if checkout_owner_changed:
            changes.append("checkout ownership changed")
            meta_changes |= _take_legacy_review_cap_checkout(existing_meta, now=now)
        elif changes and all(
            change in ("title updated", "description updated") for change in changes
        ):
            # A legacy title audit could also include an unlogged workspace
            # change. Record that this edit preserved the checkout owner.
            changes.append("checkout ownership unchanged")
        if (
            (changes or meta_changes)
            and not existing_meta.get("operator_pr_hold")
            and _OPERATOR_PR_REVIEW not in existing_meta
            and _legacy_operator_review_hold(cursor, task_id, m_row, existing_meta)
        ):
            if not checkout_owner_changed:
                _record_operator_pr_review(
                    cursor, task_id, m_row, existing_meta, actor="user", now=now
                )
            else:
                existing_meta[_OPERATOR_PR_REVIEW] = {"needs_pin": True}
            existing_meta["operator_pr_hold"] = True
            meta_changes = True
        if checkout_owner_changed and _OPERATOR_PR_REVIEW in existing_meta:
            # A new binding needs its own explicit release. Never reuse the
            # previous PR's verdict or the previous checkout's identity.
            existing_meta[_OPERATOR_PR_REVIEW] = {"needs_pin": True}
            existing_meta["operator_pr_hold"] = True
            meta_changes = True
        builder_route_retired = (
            checkout_owner_changed and "pending_review_builder_route" in existing_meta
        )
        if builder_route_retired:
            del existing_meta["pending_review_builder_route"]
            # Standing feedback cannot claim the replacement checkout. The
            # operator can explicitly release the hold with Move or Recover.
            existing_meta["operator_pr_hold"] = True
            log_activity(
                conn,
                task_id,
                "user",
                "review_builder_route_retired",
                "Checkout ownership changed; deferred review handoff retired",
            )
            meta_changes = True
        pending_cleanup = existing_meta.get("terminal_pr_cleanup")
        manual_close_retired = pr_url_changed and (
            bool(existing_meta.get("close_pr"))
            or (
                isinstance(pending_cleanup, dict)
                and pending_cleanup.get("manual") is True
            )
        )
        if checkout_owner_changed and (
            manual_close_retired
            or builder_route_retired
            or "terminal_pr_cleanup" in existing_meta
        ):
            terminal_retired = take_terminal_checkout_cleanup(existing_meta)
            if terminal_retired or builder_route_retired:
                existing_meta["terminal_pr_cleanup"] = False
                record_terminal_checkout_cleanup_retirement(
                    cursor, task_id, actor="user", now=now
                )
                meta_changes = True
        if manual_close_retired:
            log_activity(
                conn,
                task_id,
                "user",
                "manual_close_retired",
                "PR changed before manual close completed",
            )
        if pr_url_changed:
            changes.append("PR URL changed")
            if "manual_close_renewal_pr" in existing_meta:
                del existing_meta["manual_close_renewal_pr"]
                meta_changes = True
        if checkout_owner_changed or (
            was_review_cap and not existing_meta.get("review_cap_reached")
        ):
            meta_changes = (
                retire_review_park(
                    cursor,
                    task_id,
                    existing_meta,
                    actor="user",
                    now=now,
                    hold_pr=m_row["status"] == "blocked"
                    and (asgn if req.assignee is not None else m_row["assignee"])
                    == "human",
                )
                or meta_changes
            )

        if meta_changes:
            updates.append("metadata = ?")
            params.append(json.dumps(existing_meta))

        if not updates:
            return {"ok": True, "message": "No changes requested"}

        # Purpose-bound journals pin updated_at even for edits to unrelated fields.
        if isinstance(existing_meta, dict):
            pending = existing_meta.get("pending_checkout_add")
            if isinstance(pending, dict) and pending.get("purpose") in (
                "fresh_checkout",
                "pr_conflict",
            ):
                _require_checkout_provisioned(existing_meta, "editing this task")

        updates.append("updated_at = ?")
        params.append(now)
        params.append(task_id)
        cursor.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", params)
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        log_activity(conn, task_id, "user", "update", "; ".join(changes))
        conn.commit()

    return {"ok": True, "id": task_id}


def _legacy_manual_close_renewal_event(
    cursor: sqlite3.Cursor, task_id: str
) -> int | None:
    """Recover pre-marker evidence only if no intervening move or edit can have rebound it."""
    latest = cursor.execute(
        "SELECT id, action, actor FROM task_activity WHERE task_id = ? "
        "AND action IN ('move', 'update', 'merged', 'closed', 'manual_done', "
        "'manual_close_retired', 'manual_close_unverified', 'terminal_checkout_cleanup_retired', "
        "'triage_dispatched', 'approve_spec', 'reject_spec', 'blocked') "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if (
        latest is not None
        and latest[1] == "manual_close_unverified"
        and latest[2] == "dispatcher"
    ):
        return latest[0]
    return None


def _record_operator_pr_review(cursor, task_id, row, meta, *, actor, now):
    """Pin the held review, not an old handoff's checkout removal authority."""
    try:
        from ...dispatcher.scheduler import _pending_review_builder_route
    except (ImportError, ValueError):
        from dispatcher.scheduler import _pending_review_builder_route

    repinning = meta.get(_OPERATOR_PR_REVIEW, {}).get("needs_pin")
    review = {"pr_url": row["pr_url"]}
    workspace = row["workspace_path"]
    if workspace:
        # Under the task writer lock, read only local Git state for the pinned checkout.
        try:
            stat = os.lstat(workspace)
            try:
                head = _review_git_output(
                    Path(workspace), "rev-parse", "--verify", "HEAD"
                )
            except CalledProcessError:
                head = ""
            current = os.lstat(workspace)
            if (stat.st_dev, stat.st_ino) == (current.st_dev, current.st_ino):
                review["checkout"] = [stat.st_dev, stat.st_ino]
                if re.fullmatch(r"[0-9a-f]{40}", head):
                    review["head"] = head
        except (OSError, SubprocessError):
            pass

    pending = _pending_review_builder_route(row, meta)
    retired_pending = meta.pop("pending_review_builder_route", None)
    if (
        not repinning
        and row["status"] == "blocked"
        and meta.get("blocked_reason_type") == "changes-requested"
        and review.get("head")
    ):
        review["changes_requested"] = True
    if not repinning and pending is not None:
        verdict = pending.get("verdict")
        head = pending.get("head")
        if (
            isinstance(verdict, dict)
            and verdict.get("pr_url") == row["pr_url"]
            and isinstance(head, str)
            and re.fullmatch(r"[0-9a-f]{40}", head)
            and review.get("head", head) == head
        ):
            # Mirrored feedback can be reconsidered on its exact head without
            # replaying its checkout journal or mirroring it twice.
            review.update(head=head, pr_id=verdict.get("pr_id"), changes_requested=True)

    retire_review_park(cursor, task_id, meta, actor=actor, now=now)
    retired = take_terminal_checkout_cleanup(meta) or retired_pending is not None
    for key in (
        "pr_conflict_checkout_journal",
        "review_fix_checkout_journal",
        "reviewer_handoff_pending",
        "last_reviewer_handoff_error",
    ):
        retired |= meta.pop(key, None) is not None
    if retired:
        record_terminal_checkout_cleanup_retirement(
            cursor, task_id, actor=actor, now=now
        )
    meta.update({_OPERATOR_PR_REVIEW: review, "terminal_pr_cleanup": False})


def _running_move_execution_conflict(
    status: object,
    current_worker_execution_id: object,
    supplied_worker_execution_id: object | None = None,
    *,
    field_supplied: bool = False,
    compare_supplied: bool = True,
) -> str | None:
    """The execution conflict for a move of a running row, from the locked row.

    Decided from the row's status and current execution id alone — never from
    residual worker evidence or the target status. A running row without a
    current execution id cannot record the confirmed worker stop every move
    out of it depends on (a same-status move would still rewrite packaging
    state such as ``awaiting_pr``), so the move is refused before any
    teardown, lookup or write, naming Recover as the way to requeue. That
    holds for every actor that is not reporting as a tracked worker: an
    operator or the automation actors ``system`` and ``dispatcher``. A
    tracked agent's own report is the separate worker-report ownership
    contract, acknowledged or parked below. A supplied execution id (an
    empty string or JSON null included) must match the row's current one;
    only an absent field is omitted, and comparing a supplied id stays
    operator-specific.
    """
    if status != "running":
        return None
    if not (
        isinstance(current_worker_execution_id, str) and current_worker_execution_id
    ):
        return (
            "The task has no current worker execution, so this move cannot "
            "record a confirmed worker stop; nothing was changed. Use Recover "
            "to requeue the task."
        )
    if (
        compare_supplied
        and field_supplied
        and supplied_worker_execution_id != current_worker_execution_id
    ):
        return (
            "The supplied worker_execution_id does not match the task's "
            "current worker execution; nothing was changed."
        )
    return None


def _no_pr_request_error(
    req: TaskMove, *, operator_move: bool, target_status: str
) -> str | None:
    """The request-shape refusal for a --no-pr move: a human-only decision.

    Shared by the Done preflight (after execution validation, before any
    checkout or GitHub work) and the locked path (after the row's execution
    conflict), computed from the effective target — after the Human-lane
    remap — and the actor kind.
    """
    if req.no_pr and (
        target_status != "done"
        or not operator_move
        or _automation_actor(_spec_actor(req.actor))
    ):
        return "--no-pr is only valid for a human closing a task without a PR"
    return None


@router.post("/tasks/{task_id}/move")
def move_task(
    task_id: str,
    req: TaskMove,
    http_response: Response = None,  # type: ignore[assignment]
):
    """Move a task to another status / column (e.g. via Drag and Drop)."""
    init_db()
    if req.status not in VALID_STATUSES and req.status != "human":
        raise HTTPException(status_code=400, detail=f"Invalid status: {req.status}")

    reviewer_report = req.actor == "zf-reviewer" and req.status in (
        "blocked",
        "human",
        "done",
    )
    reviewer_verdict = reviewer_report and req.status == "blocked"
    if req.review_id is not None and not reviewer_verdict:
        raise HTTPException(400, "A review ID is only valid for a reviewer verdict.")

    operator_move = not _automation_actor(req.actor)
    human_lane_move = req.status == "human"
    operator_human_move = operator_move and human_lane_move
    # The Done preflight uses the request target; after locking, classify the
    # effective target and assignee once for all move guards.
    effective_status = req.status
    effective_assignee = req.assignee

    now = int(time.time())
    try:
        from ...dispatcher import log_step_end, log_step_start, log_step_state
    except (ImportError, ValueError):
        try:
            from dispatcher import (  # type: ignore
                log_step_end,
                log_step_start,
                log_step_state,
            )
        except (ImportError, ValueError):

            def log_step_start(*_a, **_kw):
                return 0.0

            def log_step_end(*_a, **_kw):
                return None

            def log_step_state(*_a, **_kw):
                return None

    with get_db_conn() as conn:
        cursor = conn.cursor()
        close_authorization = None
        done_snapshot = None
        legacy_renewal_event = None
        preflight_refusal = None
        move_query = "SELECT * FROM tasks WHERE id = ?"
        verified_publication = None
        if req.review_id is not None:
            snapshot = cursor.execute(move_query, (task_id,)).fetchone()
            if snapshot is None:
                raise HTTPException(404, f"Task '{task_id}' not found")
            publication = _review_publication(cursor, snapshot)
            try:
                evidence = json.loads(snapshot["metadata"] or "{}")
            except (TypeError, ValueError):
                evidence = None
            if (
                publication is None
                or req.reason not in NATIVE_REVIEW_VERDICTS
                or not isinstance(evidence, dict)
                or not _matches_current_worker(
                    snapshot, evidence, req.actor, req.worker_execution_id
                )
                or evidence.get("operator_pr_hold") is True
                or not verify_native_review(
                    publication, req.review_id, req.worker_execution_id, req.reason
                )
            ):
                raise HTTPException(
                    409, "The native review verdict has no matching GitHub review."
                )
            verified_publication = publication

        if operator_move and req.status == "done":
            # Treat the read and the locked move as one optimistic operation.
            # A task relinked during the GitHub lookup needs a new Done action.
            done_snapshot = cursor.execute(move_query, (task_id,)).fetchone()
            if done_snapshot is None:
                preflight_refusal = HTTPException(
                    status_code=404, detail=f"Task '{task_id}' not found"
                )
                done_meta = {}
            else:
                try:
                    done_meta = json.loads(done_snapshot["metadata"] or "{}")
                except (TypeError, ValueError):
                    done_meta = {}
                if not isinstance(done_meta, dict):
                    done_meta = {}
            snapshot_execution_conflict = (
                _running_move_execution_conflict(
                    done_snapshot["status"],
                    done_meta.get("worker_execution_id"),
                    req.worker_execution_id,
                    field_supplied="worker_execution_id" in req.model_fields_set,
                )
                if done_snapshot is not None
                else None
            )
            if done_snapshot is not None and snapshot_execution_conflict is None:
                if _legacy_fence.active() and done_snapshot["pr_url"]:
                    raise HTTPException(409, _legacy_fence.REFUSAL)
                no_pr_error = _no_pr_request_error(
                    req, operator_move=operator_move, target_status=req.status
                )
                if no_pr_error is not None:
                    preflight_refusal = HTTPException(
                        status_code=400, detail=no_pr_error
                    )
                elif req.no_pr and done_snapshot["pr_url"]:
                    preflight_refusal = HTTPException(
                        status_code=400,
                        detail="--no-pr is only valid for a human closing a task without a PR",
                    )
                if preflight_refusal is None:
                    try:
                        _require_checkout_provisioned(done_meta, "moving this task")
                    except HTTPException as exc:
                        # This refusal is returned only after the locked
                        # execution check below.
                        preflight_refusal = exc
                    else:
                        renew_close = False
                        if (
                            done_snapshot["status"] == "done"
                            and done_snapshot["pr_url"]
                        ):
                            close_request = done_meta.get("close_pr")
                            pending = done_meta.get("terminal_pr_cleanup")
                            authorization = (
                                pending
                                if isinstance(pending, dict)
                                and pending.get("manual") is True
                                else close_request
                            )
                            pin = (
                                authorization.get("manual_pr_id")
                                if isinstance(authorization, dict)
                                else None
                            )
                            renew_close = bool(close_request) and not (
                                isinstance(pin, str) and pin.strip()
                            )
                            if not close_request and pending is False:
                                if "manual_close_renewal_pr" in done_meta:
                                    renew_close = (
                                        done_meta["manual_close_renewal_pr"]
                                        == done_snapshot["pr_url"]
                                    )
                                else:
                                    legacy_renewal_event = (
                                        _legacy_manual_close_renewal_event(
                                            cursor, task_id
                                        )
                                    )
                                    renew_close = legacy_renewal_event is not None
                        if done_snapshot["pr_url"] and (
                            done_snapshot["status"] != "done" or renew_close
                        ):
                            try:
                                from ...dispatcher.scheduler import (
                                    _authorize_manual_pr_close,
                                )
                            except (ImportError, ValueError):
                                from dispatcher.scheduler import (
                                    _authorize_manual_pr_close,
                                )

                            close_authorization = _authorize_manual_pr_close(
                                task_id, done_snapshot["pr_url"]
                            )
                            if close_authorization is None:
                                # Defer the out-of-lock GitHub refusal until
                                # after the locked execution check, which may
                                # observe a detach.
                                preflight_refusal = HTTPException(
                                    status_code=409,
                                    detail="Could not verify the linked GitHub pull request. "
                                    "Check the PR link and GitHub access, then move to Done again.",
                                )
        # Serialize the ownership check with checkout provisioning and the move.
        conn.execute("BEGIN IMMEDIATE")
        _require_legacy_task(cursor, task_id)
        cursor.execute(move_query, (task_id,))
        curr = cursor.fetchone()
        locked_meta = {}
        if curr is not None:
            # The locked row's metadata is parsed once here, with the same
            # object check as the Done preflight, and passed to the move
            # below.
            try:
                locked_meta = json.loads(curr["metadata"] or "{}")
            except (TypeError, ValueError):
                locked_meta = {}
            if not isinstance(locked_meta, dict):
                locked_meta = {}
            _require_precommit_failure_settled(locked_meta)
            is_agent_actor = bool(req.actor and req.actor.startswith("zf-"))
            is_orchestrator_actor = req.actor == "zf-orchestrator"
            wants_packaging = is_agent_actor and not is_orchestrator_actor
            if human_lane_move:
                effective_status = (
                    "triage"
                    if (
                        curr["status"] == "triage"
                        or locked_meta.get("triage_phase")
                        in ("elephant_drafting", "goldfish_auditing", "human_approval")
                        or locked_meta.get("awaiting_interview")
                        or locked_meta.get("awaiting_approval")
                    )
                    else "blocked"
                )
                effective_assignee = "human"
            if _legacy_fence.active() and (
                effective_status in ("todo", "running")
                or (effective_status == "triage" and effective_assignee != "human")
                or (
                    effective_status == "done"
                    and (wants_packaging or (operator_move and curr["pr_url"]))
                )
            ):
                # A native reviewer must confirm its dispatch before writing a
                # verdict. Acknowledge only the locked, current owner; never
                # pass this exception through the move or dispatch machinery.
                if (
                    effective_status == "running"
                    and req.actor == "zf-reviewer"
                    and _spec_actor(req.actor, operator_only=False) == req.actor
                    and effective_assignee is None
                    and not req.no_pr
                    and _matches_current_worker(
                        curr, locked_meta, req.actor, req.worker_execution_id
                    )
                    and locked_meta.get("operator_pr_hold") is not True
                    and _OPERATOR_PR_REVIEW not in locked_meta
                    and "pending_worker_transition" not in locked_meta
                    and "pending_worker_timeout" not in locked_meta
                    and not (
                        is_egm_spec(locked_meta) and not locked_meta.get("approved_at")
                    )
                    and _review_publication(cursor, curr) is not None
                ):
                    _require_checkout_provisioned(
                        locked_meta, "confirming this dispatch"
                    )
                    conn.commit()
                    return {
                        "ok": True,
                        "id": task_id,
                        "status": "running",
                        "prev_status": "running",
                        "reason": req.reason,
                        "outcome": "moved",
                    }
                raise HTTPException(409, _legacy_fence.REFUSAL)
            is_agent_block_report = is_agent_actor and effective_status == "blocked"
            is_agent_running_report = is_agent_actor and effective_status == "running"
            is_orchestrator_triage_report = (
                is_orchestrator_actor and effective_status == "triage"
            )
            is_packaging_completion_report = (
                wants_packaging and effective_status == "done"
            )
            is_stage_completion_report = (
                req.actor in ("zf-builder", "zf-reviewer")
                and is_packaging_completion_report
            )
            is_stage_block_report = req.actor == "zf-reviewer" and is_agent_block_report
            is_worker_report_shape = (
                is_agent_block_report
                or is_agent_running_report
                or is_orchestrator_triage_report
                or is_packaging_completion_report
            )
            if not is_worker_report_shape:
                execution_conflict = _running_move_execution_conflict(
                    curr["status"],
                    locked_meta.get("worker_execution_id"),
                    req.worker_execution_id,
                    field_supplied="worker_execution_id" in req.model_fields_set,
                    compare_supplied=operator_move,
                )
                if execution_conflict is not None:
                    raise HTTPException(status_code=409, detail=execution_conflict)
        if curr is not None:
            no_pr_error = _no_pr_request_error(
                req, operator_move=operator_move, target_status=effective_status
            )
            if no_pr_error is not None:
                raise HTTPException(status_code=400, detail=no_pr_error)
        if preflight_refusal is not None:
            raise preflight_refusal
        if done_snapshot is not None and (
            curr is None
            or tuple(curr) != tuple(done_snapshot)
            or (
                legacy_renewal_event is not None
                and _legacy_manual_close_renewal_event(cursor, task_id)
                != legacy_renewal_event
            )
        ):
            raise HTTPException(
                status_code=409,
                detail="The task changed during Done authorization. Review the task and move to Done again.",
            )
        if not curr:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        prev_status = curr["status"]
        # The locked row's metadata was parsed once above, with the same
        # object check as the Done preflight; reuse it here.
        meta = locked_meta
        _require_checkout_provisioned(meta, "moving this task")
        pending_spec = is_egm_spec(meta) and not meta.get("approved_at")
        move_t0 = log_step_start(
            "move",
            task_id,
            f"{prev_status} -> {effective_status} by {req.actor or 'user'}",
            logger=_log,
        )

        previous_reason_type = meta.get("blocked_reason_type")
        original_terminal_metadata = (
            {
                key: meta[key]
                for key in ("close_pr", "terminal_pr_cleanup")
                if key in meta
            }
            if prev_status == "done" and transition_task is None
            else None
        )
        original_worker_identity = meta.get("worker_process_identity")
        original_worker_execution_id = meta.get("worker_execution_id")
        metadata_worker_pid = meta.get("worker_pid")
        pending_worker_stop = meta.get("superseded_worker_stop_pending")
        pending_worker_execution_id = (
            pending_worker_stop.get("worker_execution_id")
            if isinstance(pending_worker_stop, dict)
            else None
        )
        quarantine_execution_ids = _task_quarantined_worker_execution_ids(
            cursor, task_id
        )
        resolved_worker_quarantines = []
        resolved_worker_quarantine = False
        worker_teardown_snapshot = {
            "status": prev_status,
            "assignee": curr["assignee"],
            "metadata": curr["metadata"],
        }
        if "worker_pid" in curr.keys():
            worker_teardown_snapshot["worker_pid"] = curr["worker_pid"]
        if "started_at" in curr.keys():
            worker_teardown_snapshot["started_at"] = curr["started_at"]
        worker_stop_pid = worker_teardown_snapshot.get("worker_pid")
        if worker_stop_pid is None:
            worker_stop_pid = _task_metadata_worker_pid(meta)
        worker_stop_identity = original_worker_identity
        worker_stop_execution_id = original_worker_execution_id
        current_worker_stop = (
            worker_stop_pid,
            worker_stop_identity,
            worker_stop_execution_id,
        )
        current_worker_pid, current_worker_identity, current_worker_execution_id = (
            current_worker_stop
        )
        current_worker_is_tracked = any(
            value is not None
            for value in (
                worker_teardown_snapshot.get("worker_pid"),
                metadata_worker_pid,
                current_worker_identity,
                current_worker_execution_id,
            )
        )
        try:
            resolved_worker_execution_id = None
            if (
                resolve_worker_execution_id is not None
                and is_worker_report_shape
                and prev_status == "running"
                and (curr["assignee"] or "") == req.actor
                and (not is_orchestrator_triage_report or effective_assignee == "human")
            ):
                resolved_worker_execution_id = resolve_worker_execution_id(
                    req.worker_execution_id, actor=req.actor
                )
        except Exception:
            resolved_worker_execution_id = None

        meta_updated = False
        if req.no_pr:
            meta["no_pr_decision"] = {"actor": req.actor or "user", "at": now}
            meta_updated = True
        if human_lane_move:
            if not pending_spec and meta.get("triage_phase") in (
                "elephant_drafting",
                "goldfish_auditing",
                "recovery",
            ):
                meta.pop("triage_phase", None)
                meta_updated = True

        # 'done' is strictly terminal. An agent reporting completion (builder/
        # reviewer) means "work finished — package it": the task stays 'running'
        # and the dispatcher runs precommit -> commit -> push -> PR -> reviewer,
        # marked via 'awaiting_pr'. Only an operator's verified Done action
        # authorizes the dispatcher to archive the linked PR.

        # A worker from an earlier stage of this task (never terminated, or still
        # finishing after a re-route) must not pull the task back: a builder's
        # late "done" report or a reviewer's late "block" call is stale once the
        # task has been handed to the other profile.
        stale_stage = None
        is_stage_report = is_stage_completion_report or is_stage_block_report
        if is_stage_report:
            assignee_row = conn.execute(
                "SELECT assignee FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            curr_assignee = (
                assignee_row["assignee"]
                if assignee_row and "assignee" in assignee_row.keys()
                else None
            )
            if (
                curr_assignee in ("zf-builder", "zf-reviewer")
                and curr_assignee != req.actor
                and prev_status in ("todo", "running")
            ):
                stale_stage = curr_assignee
        if stale_stage:
            stale_reason = (
                f"task now belongs to {stale_stage}; a late {effective_status} report from "
                f"{req.actor} belongs to an earlier stage"
            )
            log_step_state(
                "move", task_id, "stale_stage_report_ignored", stale_reason, logger=_log
            )
            log_step_end("move", move_t0, task_id, "skipped", stale_reason, logger=_log)
            log_activity(
                conn, task_id, req.actor or "user", "move_rejected", stale_reason
            )
            conn.commit()
            return {
                "ok": True,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "ignored": True,
                "outcome": "ignored",
                "reason": f"Report ignored: {stale_reason}",
            }

        current_worker_report = _matches_current_worker(
            curr, meta, req.actor, resolved_worker_execution_id
        )
        if is_orchestrator_triage_report and (
            prev_status != "running"
            or (curr["assignee"] or "") != "zf-orchestrator"
            or effective_assignee != "human"
            or not current_worker_report
        ):
            reject_reason = (
                "triage move requires the current zf-orchestrator execution, "
                "assignee human, and its matching worker execution ID"
            )
            log_step_state(
                "move",
                task_id,
                "stale_worker_triage_ignored",
                reject_reason,
                logger=_log,
            )
            log_step_end(
                "move", move_t0, task_id, "skipped", reject_reason, logger=_log
            )
            log_activity(
                conn,
                task_id,
                req.actor or "user",
                "move_rejected",
                f"Worker triage report ignored: {reject_reason}",
            )
            conn.commit()
            return {
                "ok": True,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "ignored": True,
                "outcome": "ignored",
                "reason": f"Worker triage report ignored: {reject_reason}",
            }

        if (
            is_agent_block_report
            and prev_status == "running"
            and not current_worker_report
        ):
            reject_reason = "no matching dispatcher-tracked worker execution"
            log_step_state(
                "move",
                task_id,
                "stale_worker_block_ignored",
                reject_reason,
                logger=_log,
            )
            log_step_end(
                "move", move_t0, task_id, "skipped", reject_reason, logger=_log
            )
            log_activity(
                conn,
                task_id,
                req.actor or "user",
                "move_rejected",
                f"Worker block report ignored: {reject_reason}",
            )
            conn.commit()
            return {
                "ok": True,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "ignored": True,
                "outcome": "ignored",
                "reason": f"Worker block report ignored: {reject_reason}",
            }
        worker_report_rejected = (
            is_agent_running_report or is_packaging_completion_report
        ) and not current_worker_report
        if reviewer_report:
            publication = _review_publication(cursor, curr)
            if publication is not None or verified_publication is not None:
                if (
                    publication is None
                    or publication != verified_publication
                    or not reviewer_verdict
                    or not current_worker_report
                    or resolved_worker_execution_id != req.worker_execution_id
                    or effective_assignee not in (None, "human")
                    or meta.get("operator_pr_hold") is True
                ):
                    raise HTTPException(
                        409,
                        "Report a native verdict with the verified review ID for this dispatch.",
                    )

        # A completion report from a stale/zombie worker must never clobber a
        # parked state: 'done' is strictly terminal and 'blocked' is a
        # human/reviewer gate. The sole builder-bound exception is
        # 'changes-requested', where finishing the fix is the desired outcome
        # (zf-hdz-4dc03cee: a zombie builder's `move done` flipped an
        # approved-for-merge task back to running and wiped its blocked_reason).
        park_reason = None
        if worker_report_rejected:
            park_reason = "no matching dispatcher-tracked worker execution"
        elif is_packaging_completion_report and (
            prev_status == "done"
            or (
                prev_status == "blocked"
                and str(meta.get("blocked_reason_type") or "human-gate")
                != "changes-requested"
            )
            or (curr["assignee"] or "") != (req.actor or "")
            or bool(meta.get("awaiting_pr"))
        ):
            park_reason = (
                "task is already done (terminal)"
                if prev_status == "done"
                else (
                    f"task is blocked for {str(meta.get('blocked_reason_type') or 'human-gate')}"
                    if prev_status == "blocked"
                    and str(meta.get("blocked_reason_type") or "human-gate")
                    != "changes-requested"
                    else (
                        "task is already awaiting PR packaging"
                        if meta.get("awaiting_pr")
                        else f"task is assigned to {curr['assignee'] or 'another agent'}"
                    )
                )
            )
        if park_reason:
            report_label = (
                "Worker running report" if is_agent_running_report else "Completion"
            )
            log_step_state(
                "move",
                task_id,
                "worker_report_ignored"
                if is_agent_running_report
                else "stale_completion_ignored",
                f"{park_reason}; keeping {prev_status}",
                logger=_log,
            )
            log_step_end("move", move_t0, task_id, "skipped", park_reason, logger=_log)
            log_activity(
                conn,
                task_id,
                req.actor or "user",
                "move_rejected",
                f"{report_label} ignored: {park_reason}",
            )
            conn.commit()
            return {
                "ok": True,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "ignored": True,
                "outcome": "ignored",
                "reason": f"{report_label} ignored: {park_reason}",
            }

        new_status = "running" if is_packaging_completion_report else effective_status
        legacy_review_hold = not meta.get(
            "operator_pr_hold"
        ) and _legacy_operator_review_hold(cursor, task_id, curr, meta)
        operator_review = _OPERATOR_PR_REVIEW in meta
        has_operator_hold = meta.get("operator_pr_hold") is True or legacy_review_hold
        release_operator_pr_hold = (
            operator_move and new_status in ("todo", "done") and has_operator_hold
        )
        if (has_operator_hold or operator_review) and (
            new_status == "running"
            or (new_status in ("todo", "done") and not operator_move)
        ):
            raise HTTPException(
                status_code=409,
                detail="An operator must release the PR hold with Move to Todo or Recover.",
            )
        # A tracked worker's same-status `running` report (the reviewer prompt's
        # pre-GitHub-write dispatch probe) is a pure ownership acknowledgement:
        # the row already runs under this execution id, and the transition path
        # below would only erase state (`worker_failure_retries`,
        # `last_worker_failure`, `awaiting_pr`), silently resetting the live
        # worker's retry budget as if a fresh dispatch had started.
        if (
            is_agent_running_report
            and prev_status == "running"
            and current_worker_report
            and not pending_spec
            and not effective_assignee
        ):
            conn.commit()
            log_step_end(
                "move",
                move_t0,
                task_id,
                "ok",
                f"{prev_status} -> {prev_status} ownership acknowledged",
                logger=_log,
            )
            return {
                "ok": True,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "reason": req.reason,
                "outcome": "moved",
            }
        stop_handoff_for_human = (
            operator_human_move
            and prev_status == "running"
            and meta.get("reviewer_handoff_worker_stop_unconfirmed") is True
        )
        hold_review = (
            operator_human_move
            and new_status == "blocked"
            and bool(curr["pr_url"])
            and not pending_spec
            and not stop_handoff_for_human
            and (
                operator_review
                or legacy_review_hold
                or (
                    not has_operator_hold
                    and not meta.get("review_cap_reached")
                    and _LEGACY_REVIEW_CAP_CHECKOUT not in meta
                    and previous_reason_type != "approved"
                )
            )
        )
        release_review = new_status == "todo" and (
            operator_review or legacy_review_hold
        )
        if release_review and not curr["pr_url"]:
            raise HTTPException(
                409, "Link the pull request before releasing its review hold."
            )
        retired_review_keys = {}
        if (
            hold_review
            and (not operator_review or not has_operator_hold)
            or release_review
            and (legacy_review_hold or meta[_OPERATOR_PR_REVIEW].get("needs_pin"))
        ):
            old_keys = meta.keys() - {_OPERATOR_PR_REVIEW}
            _record_operator_pr_review(
                cursor, task_id, curr, meta, actor=req.actor or "user", now=now
            )
            retired_review_keys = dict.fromkeys(old_keys - meta.keys())
            operator_review = True
        if hold_review:
            meta["operator_pr_hold"] = True
            meta_updated = True
        if release_operator_pr_hold:
            meta.pop("operator_pr_hold", None)
            meta_updated = True
        if operator_review and new_status == "todo":
            effective_assignee = "zf-reviewer"
        elif operator_review and new_status == "done":
            meta.pop(_OPERATOR_PR_REVIEW)
            retired_review_keys[_OPERATOR_PR_REVIEW] = None
        # Test the original locked evidence, before requeue removes awaiting_pr
        # or changes session state.
        clear_legacy_handoff = (
            new_status == "todo"
            and not is_agent_actor
            and not quarantine_execution_ids
            and _has_detached_legacy_handoff(curr, meta)
        )
        if clear_legacy_handoff:
            for key in _DETACHED_LEGACY_HANDOFF_KEYS:
                meta.pop(key, None)
            meta_updated = True

        if effective_status == "done":
            if is_packaging_completion_report:
                if not meta.get("awaiting_pr"):
                    meta["awaiting_pr"] = True
                    meta_updated = True
                if req.actor == "zf-builder":
                    meta["builder_completion_reported"] = meta["worker_execution_id"]
                # Keep the dispatch token while the worker PID remains attached.
                # The reaper clears both after confirming the worker has detached.
                if "close_pr" in meta:
                    meta.pop("close_pr", None)
                    meta_updated = True
            else:
                if "awaiting_pr" in meta:
                    meta.pop("awaiting_pr", None)
                    meta_updated = True
                if close_authorization is not None:
                    meta["close_pr"] = close_authorization
                    meta.pop("manual_close_renewal_pr", None)
                    if prev_status == "done":
                        # A renewed PR authorization cannot adopt the old checkout.
                        meta["terminal_pr_cleanup"] = False
                    meta_updated = True
        elif "awaiting_pr" in meta or "close_pr" in meta:
            meta.pop("awaiting_pr", None)
            meta.pop("close_pr", None)
            meta_updated = True
        if effective_status != "done" and "no_pr_decision" in meta:
            meta.pop("no_pr_decision", None)
            meta_updated = True

        requested_block_reason = (
            (req.reason or None) if effective_status == "blocked" else None
        )
        if requested_block_reason is not None:
            if requested_block_reason != meta.get("blocked_reason"):
                for key in (
                    "spawn_failure_retries",
                    "last_spawn_failure",
                    "spawn_failure_origin",
                ):
                    if key in meta:
                        meta.pop(key)
                        meta_updated = True
            # The pair: free text for humans, canonical code for deterministic
            # routing (agents emit one of BLOCKED_REASON_TYPES verbatim via
            # `block --reason <code>`; other prose classifies as human-gate).
            meta["blocked_reason"] = requested_block_reason
            # An approval is a recorded verdict, not a classification of its
            # display text. Repeating the same reason neither grants nor revokes it.
            if not (
                prev_status == "blocked"
                and curr["assignee"] == "human"
                and previous_reason_type == "approved"
                and requested_block_reason == curr["blocked_reason"]
            ):
                meta["blocked_reason_type"] = normalize_blocked_reason_type(
                    requested_block_reason
                )
            meta_updated = True

        if (stop_handoff_for_human or hold_review) and new_status == "blocked":
            meta["blocked_reason_type"] = "human-gate"
        should_stop_worker = stop_handoff_for_human
        worker_teardown_done = False
        if effective_status in ("todo", "running", "done") and not pending_spec:
            # A packaging report is not a clean worker exit; the reaper still
            # needs the retry budget if the reporting worker exits nonzero.
            if not is_packaging_completion_report:
                for key in ("last_worker_failure", "worker_failure_retries"):
                    if key in meta:
                        meta.pop(key)
                        meta_updated = True
            if "permanently_blocked" in meta:
                meta.pop("permanently_blocked", None)
                meta_updated = True
            if "blocked_reason" in meta or "blocked_reason_type" in meta:
                meta.pop("blocked_reason", None)
                meta.pop("blocked_reason_type", None)
                meta_updated = True
            if "conflict_retries" in meta:
                meta.pop("conflict_retries", None)
                meta_updated = True
            if effective_status == "todo" or (
                effective_status == "done" and not is_agent_actor
            ):
                if "worker_pid" in meta or "session_id" in meta or "started_at" in meta:
                    meta.pop("worker_pid", None)
                    meta.pop("session_id", None)
                    meta.pop("started_at", None)
                    meta_updated = True
                sessions = meta.get("sessions")
                if isinstance(sessions, list):
                    for s in sessions:
                        if isinstance(s, dict) and s.get("status") == "ongoing":
                            s["status"] = "aborted"
                            if not s.get("ended_at"):
                                s["ended_at"] = now
                            meta_updated = True
                if not is_agent_actor:
                    should_stop_worker = True

        resolved_assignee = resolve_status_assignee(
            new_status,
            current_assignee=curr["assignee"],
            target_assignee=effective_assignee,
            metadata=meta,
        )
        if pending_spec:
            cancel_spec = new_status == "done" and not _automation_actor(
                _spec_actor(req.actor)
            )
            same_assignment = (new_status, resolved_assignee) == (
                prev_status,
                curr["assignee"],
            )
            to_human = resolved_assignee == "human"
            allowed = same_assignment and new_status == "running"
            if to_human and new_status == "blocked":
                allowed = same_assignment or not human_lane_move
            elif to_human and new_status == "triage":
                allowed = same_assignment or is_orchestrator_triage_report
            if cancel_spec:
                should_stop_worker = True
            elif not allowed:
                raise HTTPException(
                    409,
                    "Use Stop to block this EGM task, Recover to resume it, or approve the audited spec.",
                )
            if cancel_spec or (to_human and not same_assignment):
                clear_phase = meta.get("triage_phase") == "human_approval"
                _clear_spec_gate(meta)
                meta.update(awaiting_approval=None, spec_approval_gate_id=None)
                if clear_phase:
                    meta["triage_phase"] = None
                meta_updated = True
        elif resolved_assignee == "zf-goldfish" and curr["assignee"] != "zf-goldfish":
            raise HTTPException(409, "Only EGM drafting can queue a Goldfish audit.")
        if new_status == "done" and not curr["pr_url"] and not req.no_pr:
            raise HTTPException(
                status_code=400,
                detail="Closing a task without a PR requires the explicit --no-pr decision",
            )
        if meta.get("reviewer_orphan_recovered") and (
            new_status != "todo" or resolved_assignee != "zf-reviewer"
        ):
            meta.pop("reviewer_orphan_recovered", None)
            meta_updated = True
        clear_failure_summary = False
        if new_status == "todo" and resolved_assignee == "zf-builder":
            if "awaiting_approval" in meta:
                meta.pop("awaiting_approval", None)
                meta_updated = True
            if "failure_summary" in meta:
                meta.pop("failure_summary", None)
                clear_failure_summary = True
                meta_updated = True
            if meta.get("triage_phase") in (
                "elephant_drafting",
                "goldfish_auditing",
                "human_approval",
                "recovery",
            ):
                meta.pop("triage_phase", None)
                meta_updated = True
        elif new_status == "blocked":
            if meta.get("triage_phase") == "recovery":
                meta.pop("triage_phase", None)
                meta["orchestrator_recovery_count"] = max(
                    1, int(meta.get("orchestrator_recovery_count", 0))
                )
                meta_updated = True
        assignee_changed = resolved_assignee != curr["assignee"]
        new_assignee = resolved_assignee
        if assignee_changed and not pending_spec:
            _clear_spawn_failure_state(meta)
            meta_updated = True

        transition_metadata_patch = meta

        unconfirmed_worker_occupancy = any(
            meta.get(key)
            for key in (
                "reviewer_handoff_worker_stop_unconfirmed",
                "worker_teardown_unconfirmed",
            )
        )
        worker_identity_pid = (
            current_worker_identity.get("pid")
            if isinstance(current_worker_identity, dict)
            else None
        )
        has_exact_current_stop_target = (
            type(worker_identity_pid) is int
            and worker_identity_pid > 1
            and (
                current_worker_pid is None or current_worker_pid == worker_identity_pid
            )
        )

        has_exact_pending_worker_quarantine = (
            isinstance(pending_worker_execution_id, str)
            and bool(pending_worker_execution_id)
            and pending_worker_execution_id in quarantine_execution_ids
        )

        unconfirmed_stop_detail = None

        def unconfirmed_worker_stop_result():
            if http_response is not None:
                http_response.status_code = 409
            conn.rollback()
            return {
                "ok": False,
                "id": task_id,
                "status": prev_status,
                "prev_status": prev_status,
                "outcome": "unconfirmed",
                "reason": (
                    unconfirmed_stop_detail
                    or "Worker stop remains unconfirmed; task state and occupancy "
                    "evidence were preserved."
                ),
            }

        if stop_handoff_for_human and (
            not has_exact_current_stop_target
            or (
                metadata_worker_pid is not None
                and metadata_worker_pid != worker_identity_pid
            )
            or not isinstance(current_worker_execution_id, str)
            or not current_worker_execution_id
        ):
            return unconfirmed_worker_stop_result()
        if stop_handoff_for_human and transition_task is None:
            raise RuntimeError("Cannot safely hold task without dispatcher support")

        if (
            should_stop_worker
            and unconfirmed_worker_occupancy
            and not has_exact_current_stop_target
            and not has_exact_pending_worker_quarantine
        ):
            return unconfirmed_worker_stop_result()

        if (
            effective_status == "done"
            and not should_stop_worker
            and unconfirmed_worker_occupancy
            and not has_exact_current_stop_target
        ):
            return unconfirmed_worker_stop_result()
        worker_cleanup_targets = []
        stopped_profile = None
        if should_stop_worker:
            if (
                current_worker_is_tracked
                or pending_worker_stop is not None
                or quarantine_execution_ids
            ):
                try:
                    from ...dispatcher import stop_task_worker
                    from ...dispatcher.process_manager import (
                        cleanup_stopped_task_worker,
                        resolve_quarantined_worker_stop,
                    )
                except Exception:
                    try:
                        from dispatcher import stop_task_worker  # type: ignore
                        from dispatcher.process_manager import (  # type: ignore
                            cleanup_stopped_task_worker,
                            resolve_quarantined_worker_stop,
                        )
                    except Exception:
                        stop_task_worker = None
                        cleanup_stopped_task_worker = None
                        resolve_quarantined_worker_stop = None
                if (
                    stop_task_worker is None
                    or cleanup_stopped_task_worker is None
                    or (
                        (pending_worker_stop is not None or quarantine_execution_ids)
                        and resolve_quarantined_worker_stop is None
                    )
                ):
                    if (
                        unconfirmed_worker_occupancy
                        and not has_exact_current_stop_target
                    ):
                        return unconfirmed_worker_stop_result()
                    raise RuntimeError(
                        "Cannot safely move task without dispatcher marker support"
                    )

                def stop_move_worker(pid, identity, execution_id):
                    try:
                        return stop_task_worker(
                            task_id,
                            cursor=cursor,
                            pid=pid,
                            identity=identity,
                            execution_id=execution_id,
                            worker_teardown_snapshot=worker_teardown_snapshot,
                            defer_cleanup=True,
                        )
                    except WorkerTeardownUnconfirmed as exc:
                        if stop_handoff_for_human:
                            # A Human hold keeps the unconfirmed response shape
                            # and carries the typed refusal's own message as
                            # its reason instead of replacing it.
                            nonlocal unconfirmed_stop_detail
                            unconfirmed_stop_detail = str(exc) or None
                            return False
                        if prev_status == "running":
                            # Any typed refusal of the route's own stop (a
                            # marker-write refusal, an invalid or unsafe
                            # worker target, an unconfirmed teardown)
                            # answers 409 with the refusal's own message
                            # for every actor on a running-row move. A
                            # refusal raised after a confirmed stop comes
                            # from the transition below (the replacement
                            # race) and is translated there the same way.
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    str(exc)
                                    or (
                                        "The worker stop for this move was "
                                        "refused; nothing was changed."
                                    )
                                ),
                            ) from exc
                        raise

                if pending_worker_stop is not None or quarantine_execution_ids:
                    if pending_worker_stop is not None and (
                        not isinstance(pending_worker_execution_id, str)
                        or not pending_worker_execution_id
                        or pending_worker_execution_id not in quarantine_execution_ids
                    ):
                        if (
                            unconfirmed_worker_occupancy
                            and not has_exact_current_stop_target
                        ):
                            return unconfirmed_worker_stop_result()
                        raise RuntimeError(
                            "Cannot safely move task: quarantined worker identity is "
                            "missing or ambiguous"
                        )
                    for quarantine_execution_id in quarantine_execution_ids:
                        if (
                            not isinstance(quarantine_execution_id, str)
                            or not quarantine_execution_id
                        ):
                            if (
                                unconfirmed_worker_occupancy
                                and not has_exact_current_stop_target
                            ):
                                return unconfirmed_worker_stop_result()
                            raise RuntimeError(
                                "Cannot safely move task: quarantined worker identity is "
                                "missing or ambiguous"
                            )
                        resolved = resolve_quarantined_worker_stop(
                            cursor,
                            task_id,
                            get_db_path(),
                            execution_id=quarantine_execution_id,
                        )
                        if resolved is None:
                            if (
                                unconfirmed_worker_occupancy
                                and not has_exact_current_stop_target
                            ):
                                return unconfirmed_worker_stop_result()
                            raise RuntimeError(
                                "Cannot safely move task: quarantined worker identity is "
                                "missing or ambiguous"
                            )
                        resolved_worker_quarantines.append(resolved)
                    if (
                        pending_worker_stop is not None
                        and not _pending_stop_matches_quarantine(
                            pending_worker_stop, resolved_worker_quarantines
                        )
                    ):
                        return unconfirmed_worker_stop_result()
                    resolved_worker_quarantine = bool(resolved_worker_quarantines)
                    _require_matching_quarantine_for_current_worker(
                        current_worker_stop,
                        resolved_worker_quarantines,
                        route="move",
                    )
                stopped_execution_ids = set()
                for quarantine_target in resolved_worker_quarantines:
                    pid, identity, execution_id = quarantine_target
                    if execution_id in stopped_execution_ids:
                        continue
                    if stop_move_worker(pid, identity, execution_id) is False:
                        if stop_handoff_for_human:
                            return unconfirmed_worker_stop_result()
                        raise RuntimeError(
                            "Cannot move task while the quarantined worker PID is alive"
                        )
                    stopped_execution_ids.add(execution_id)
                    worker_cleanup_targets.append(quarantine_target)
                if current_worker_is_tracked and not (
                    isinstance(current_worker_execution_id, str)
                    and current_worker_execution_id in stopped_execution_ids
                ):
                    if stop_move_worker(*current_worker_stop) is False:
                        if stop_handoff_for_human:
                            return unconfirmed_worker_stop_result()
                        raise RuntimeError(
                            "Cannot move task while the current worker PID is alive"
                        )
                    worker_cleanup_targets.append(current_worker_stop)
            if stop_handoff_for_human and not _worker_cleanup_confirms_execution(
                worker_cleanup_targets, current_worker_execution_id
            ):
                return unconfirmed_worker_stop_result()
            if stop_handoff_for_human:
                stopped_profile = _attached_worker_profile(
                    dict(curr), meta, worker_identity_pid
                )
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            meta.pop("worker_process_identity", None)
            meta.pop("worker_execution_id", None)
            if unconfirmed_worker_occupancy:
                meta.pop("reviewer_handoff_worker_stop_unconfirmed", None)
                meta.pop("worker_teardown_unconfirmed", None)
            transition_metadata_patch = dict(meta)
            if clear_legacy_handoff:
                transition_metadata_patch.update(
                    dict.fromkeys(_DETACHED_LEGACY_HANDOFF_KEYS)
                )
            if unconfirmed_worker_occupancy:
                transition_metadata_patch[
                    "reviewer_handoff_worker_stop_unconfirmed"
                ] = None
                transition_metadata_patch["worker_teardown_unconfirmed"] = None
            if stop_handoff_for_human:
                # A deliberate Human hold supersedes this stopped builder's
                # handoff, not the PR itself.
                transition_metadata_patch.update(
                    dict.fromkeys(
                        (
                            *_DETACHED_LEGACY_HANDOFF_KEYS,
                            "awaiting_pr",
                            "close_pr",
                            "spawning_at",
                        )
                    )
                )
                transition_metadata_patch["operator_pr_hold"] = True
            if release_operator_pr_hold:
                transition_metadata_patch["operator_pr_hold"] = None
            if resolved_worker_quarantine:
                meta.pop("superseded_worker_stop_pending", None)
                transition_metadata_patch["superseded_worker_stop_pending"] = None
            meta_updated = True
            worker_teardown_done = True

        if retired_review_keys:
            transition_metadata_patch = {
                **transition_metadata_patch,
                **retired_review_keys,
            }
        transition_result: dict[str, Any] | None = None
        if prev_status != effective_status or meta_updated or assignee_changed:
            if transition_task and prev_status != new_status:
                if effective_status != "done":
                    # transition_task merges metadata patches; send a tombstone so
                    # a prior explicit no-PR decision is removed when the task revives.
                    transition_metadata_patch = {
                        **transition_metadata_patch,
                        "no_pr_decision": None,
                    }
                if close_authorization is not None:
                    transition_metadata_patch = {
                        **transition_metadata_patch,
                        "manual_close_renewal_pr": None,
                    }
                if clear_failure_summary:
                    transition_metadata_patch = {
                        **transition_metadata_patch,
                        "failure_summary": None,
                    }
                try:
                    transition_result = transition_task(
                        conn,
                        task_id,
                        new_status,
                        target_assignee=resolved_assignee,
                        blocked_reason=requested_block_reason,
                        metadata_patch=transition_metadata_patch,
                        actor=req.actor or "user",
                        worker_execution_id=(
                            resolved_worker_execution_id
                            if current_worker_report
                            else (
                                current_worker_execution_id
                                if worker_teardown_done
                                and _worker_cleanup_confirms_execution(
                                    worker_cleanup_targets, current_worker_execution_id
                                )
                                else None
                            )
                        ),
                        worker_teardown_done=worker_teardown_done,
                        operator_action=operator_move,
                        worker_teardown_snapshot=(
                            worker_teardown_snapshot if worker_teardown_done else None
                        ),
                        finalize_worker_session=stop_handoff_for_human,
                        expected_assignee=curr["assignee"],
                        caller_managed_transaction=worker_teardown_done,
                    )
                except WorkerTeardownUnconfirmed as exc:
                    # Every typed refusal of a running-row move answers 409
                    # with its own message — the pending-outcome guard and
                    # the teardown-snapshot check inside the transition (the
                    # replacement-worker race) alike; the route does not
                    # mirror the dispatcher's snapshot comparison. The
                    # no-current-execution state is answered above, before
                    # any teardown or write, and refusals outside a
                    # running-row move keep their raw signal: other statuses
                    # are unchanged.
                    if prev_status != "running":
                        raise
                    if human_lane_move:
                        # The Human lane keeps the unconfirmed response shape
                        # for every actor — user, system and dispatcher
                        # alike — whether the typed refusal comes from its
                        # stop or from the transition, carrying the
                        # refusal's own message as the reason; ordinary
                        # Todo/Blocked refusals answer 409 with the message
                        # as detail below.
                        unconfirmed_stop_detail = str(exc) or None
                        return unconfirmed_worker_stop_result()
                    conn.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            str(exc)
                            or "The worker teardown for this move was refused; "
                            "nothing was changed."
                        ),
                    ) from exc
            else:
                previous_reason = curr["blocked_reason"]
                blocked_reason = resolve_block_reason(
                    prev_status, previous_reason, new_status, requested_block_reason
                )
                keep_block_reason = keeps_block_reason(
                    prev_status, new_status, requested_block_reason
                )
                if not keep_block_reason:
                    if new_status != "blocked":
                        meta.pop("blocked_reason_type", None)
                    if blocked_reason is None:
                        meta.pop("blocked_reason", None)
                    else:
                        meta["blocked_reason"] = blocked_reason
                if (
                    prev_status != "blocked"
                    or new_status != "blocked"
                    or blocked_reason != previous_reason
                    or worker_teardown_done
                    or curr["assignee"] != "human"
                    or resolved_assignee != "human"
                    or meta.get("blocked_reason_type") != previous_reason_type
                ):
                    retire_review_park(
                        cursor,
                        task_id,
                        meta,
                        actor=req.actor or "user",
                        now=now,
                        hold_pr=new_status == "blocked"
                        and resolved_assignee == "human",
                    )
                legacy_checkout_retired = (
                    operator_move
                    and prev_status != new_status
                    and (prev_status == "done" or new_status == "todo")
                    and _take_legacy_review_cap_checkout(meta, now=now)
                )
                if prev_status == "done" and new_status != "done":
                    meta.pop("manual_close_renewal_pr", None)
                    legacy_checkout_retired |= take_terminal_checkout_cleanup(
                        meta,
                        previous_metadata=original_terminal_metadata,
                    )
                if legacy_checkout_retired:
                    record_terminal_checkout_cleanup_retirement(
                        cursor, task_id, actor=req.actor or "user", now=now
                    )
                where = (
                    "id = ? AND status IS ? AND metadata IS ? AND assignee IS ? "
                    "AND blocked_reason IS ?"
                )
                params = [
                    new_status,
                    resolved_assignee,
                    blocked_reason,
                    json.dumps(meta),
                    now,
                    task_id,
                    worker_teardown_snapshot["status"],
                    worker_teardown_snapshot["metadata"],
                    worker_teardown_snapshot["assignee"],
                    previous_reason,
                ]
                if "worker_pid" in worker_teardown_snapshot:
                    where += " AND worker_pid IS ?"
                    params.append(worker_teardown_snapshot["worker_pid"])
                if "started_at" in worker_teardown_snapshot:
                    where += " AND started_at IS ?"
                    params.append(worker_teardown_snapshot["started_at"])
                worker_clear = (
                    ", worker_pid = NULL, started_at = NULL"
                    if worker_teardown_done and "worker_pid" in worker_teardown_snapshot
                    else ""
                )
                cursor.execute(
                    "UPDATE tasks SET status = ?, assignee = ?, "
                    "blocked_reason = ?, metadata = ?, updated_at = ?"
                    + worker_clear
                    + " WHERE "
                    + where,
                    params,
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        f"Task {task_id} changed before its transition could be applied"
                    )
                record_block_reason_change(
                    cursor,
                    task_id,
                    actor=req.actor or "user",
                    now=now,
                    previous_status=prev_status,
                    previous_reason=previous_reason,
                    next_status=new_status,
                    next_reason=blocked_reason,
                    explicit_block=requested_block_reason is not None,
                )
            actual_status = (
                transition_result.get("status", new_status)
                if isinstance(transition_result, dict)
                else new_status
            )
            pending_transition = bool(
                isinstance(transition_result, dict)
                and transition_result.get("pending_transition")
            )
            if prev_status != effective_status:
                move_actor = req.actor or "user"
                move_detail = (
                    "Block verdict recorded pending worker teardown"
                    if pending_transition
                    else (
                        "Agent reported completion; awaiting PR packaging"
                        if new_status != effective_status
                        else f"Moved from {prev_status} to {effective_status}"
                    )
                )
                if verified_publication is not None:
                    move_detail += f"; verified GitHub review {req.review_id} at {verified_publication.head}"
                log_activity(
                    conn,
                    task_id,
                    move_actor,
                    "move",
                    move_detail,
                )
            elif close_authorization is not None:
                log_activity(
                    conn,
                    task_id,
                    req.actor or "user",
                    "move",
                    "Renewed Done authorization for the verified linked GitHub PR",
                )
        else:
            actual_status = new_status
            pending_transition = False

        if requested_block_reason is not None:
            actor = req.actor or "user"
            comment_body = (
                f"Block pending worker teardown: {requested_block_reason}"
                if pending_transition
                else f"Blocked: {requested_block_reason}"
            )
            cursor.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (task_id,),
            )
            last_comment = cursor.fetchone()
            if not last_comment or last_comment["body"] != comment_body:
                cursor.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, actor, comment_body, now),
                )
                comment_id = cursor.lastrowid
                log_activity(
                    conn, task_id, actor, "comment", f"Added comment #{comment_id}"
                )

            b_slug = curr["board_slug"] if "board_slug" in curr.keys() else ""
            if b_slug:
                try:
                    extract_and_record_memory(
                        conn,
                        board_slug=b_slug,
                        text=requested_block_reason,
                        task_id=task_id,
                        author=actor,
                    )
                except Exception as _mem_err:
                    _log.debug(
                        "Auto-record memory from move_task reason failed: %s", _mem_err
                    )

        if req.no_pr:
            no_pr_comment = "Human explicitly closed this task without a PR (--no-pr)."
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (task_id, req.actor or "user", no_pr_comment, now),
            )
            log_activity(
                conn,
                task_id,
                req.actor or "user",
                "no_pr_decision",
                no_pr_comment,
            )

        for quarantine_pid, _, quarantine_execution_id in resolved_worker_quarantines:
            cursor.execute(
                "DELETE FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ? "
                "AND pid = ? AND state = 'quarantined'",
                (task_id, quarantine_execution_id, quarantine_pid),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    "Quarantined worker stop record changed before it could be removed"
                )
        conn.commit()
        if stop_handoff_for_human:
            # A linked session ID is only a discovery hint, not proof that
            # Hermes opened it for this builder execution.
            _finalize_stopped_execution_session(
                current_worker_execution_id, stopped_profile, now
            )
        if worker_teardown_done:
            for (
                cleanup_pid,
                cleanup_identity,
                cleanup_execution_id,
            ) in worker_cleanup_targets:
                try:
                    cleanup_stopped_task_worker(
                        task_id,
                        cleanup_pid,
                        cursor=cursor,
                        identity=cleanup_identity,
                        execution_id=cleanup_execution_id,
                    )
                except Exception as cleanup_error:
                    _log.warning(
                        "Committed move for task %s but worker artifact cleanup failed: %s",
                        task_id,
                        cleanup_error,
                    )
        log_step_end(
            "move",
            move_t0,
            task_id,
            "pending" if pending_transition else "ok",
            f"{prev_status} -> {actual_status} assignee={new_assignee or '-'}",
            logger=_log,
        )

        if (
            effective_status in ("todo", "done")
            and not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER")
            and not os.environ.get("ZEROFACTORY_DISABLE_DISPATCHER")
        ):
            _trigger_async_dispatch("move_task")

    response = {
        "ok": True,
        "id": task_id,
        "status": actual_status,
        "prev_status": prev_status,
        "reason": req.reason,
        "outcome": "pending"
        if pending_transition
        else ("blocked" if actual_status == "blocked" else "moved"),
    }
    if pending_transition:
        response["pending_transition"] = True
    return response


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str):
    """Delete a task and all associated comments, links, and activity."""
    with get_db_conn() as conn:
        cursor = conn.cursor()
        conn.execute("BEGIN IMMEDIATE")
        _require_legacy_task(cursor, task_id)
        task = _read_task(cursor, task_id)
        _require_checkout_provisioned(
            _editable_task_metadata(task), "deleting this task"
        )
        cursor.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        conn.commit()
    return {"ok": True, "deleted": task_id}


@router.get("/tasks/{task_id}/comments")
def get_comments(
    task_id: str,
    limit: Annotated[_QueryInteger, Query(ge=1)] = _MAX_COMMENT_PAGE,
    before_created_at: Annotated[
        _QueryInteger | None, Query(ge=0, le=_SQLITE_MAX_INTEGER)
    ] = None,
    before_id: Annotated[
        _QueryInteger | None, Query(ge=1, le=_SQLITE_MAX_INTEGER)
    ] = None,
):
    if (before_created_at is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="Both cursor fields are required")
    before = (
        (before_created_at, before_id)
        if before_created_at is not None and before_id is not None
        else None
    )
    with get_db_conn() as conn:
        conn.execute("BEGIN")
        return {"ok": True, **_read_comment_page(conn, task_id, limit, before)}


_INTERVIEW_REPLY_MARKER = "[Grill-with-Docs Human Response]"
_LEGACY_INTERVIEW_REPLY_MARKER = "Grill-with-Docs Response"
_INTERVIEW_REPLY_PREFIX = f"🎯 **{_INTERVIEW_REPLY_MARKER}**\n**Selection:** "
# Match the endpoint format and historical leading headers, not quotes in discussion.
_INTERVIEW_REPLY_PAYLOAD_SQL = (
    "CASE "
    + " ".join(
        f"WHEN instr(body, '{prefix}') = 1 THEN substr(body, {len(prefix) + 1})"
        for prefix in (
            _INTERVIEW_REPLY_PREFIX,
            f"{_INTERVIEW_REPLY_MARKER} Selection:",
            f"{_INTERVIEW_REPLY_MARKER}: Selection:",
            # The bare bracketed label must introduce a legacy A/B/C option title.
            *(f"{_INTERVIEW_REPLY_MARKER} Option {letter}:" for letter in "ABC"),
            f"{_LEGACY_INTERVIEW_REPLY_MARKER}: Selection:",
            f"{_LEGACY_INTERVIEW_REPLY_MARKER}:",
        )
    )
    + " ELSE '' END"
)
_INTERVIEW_MARKED_REPLY_SQL = f"interview_has_selection({_INTERVIEW_REPLY_PAYLOAD_SQL})"
_INTERVIEW_QUESTION_START_SQL = "ltrim(body, ' #*🎯')"
# Skip Unicode whitespace except for str.splitlines() boundaries. A selection
# needs non-whitespace on the first logical line, without splitting the notes.
_INTERVIEW_LINE_BREAKS = r"\n\r\v\f\x1c-\x1e\x85\u2028\u2029"
_INTERVIEW_FIRST_LINE_SELECTION = re.compile(rf"[^\S{_INTERVIEW_LINE_BREAKS}]*\S")


def _interview_has_selection(payload: str) -> bool:
    return _INTERVIEW_FIRST_LINE_SELECTION.match(payload) is not None


def _interview_question(
    conn: sqlite3.Connection, task: dict[str, Any], *, id_only: bool = False
) -> sqlite3.Row | None:
    columns = "id" if id_only else "*"
    meta = task.get("metadata")
    if isinstance(meta, dict) and "egm_interview_question_id" in meta:
        return conn.execute(
            f"SELECT {columns} FROM task_comments WHERE task_id = ? AND id = ?",
            (task["id"], meta["egm_interview_question_id"]),
        ).fetchone()
    conn.create_function(
        "interview_has_selection", 1, _interview_has_selection, deterministic=True
    )
    task_id = task["id"]
    return conn.execute(
        f"""SELECT {columns} FROM task_comments WHERE task_id = ?
            AND NOT {_INTERVIEW_MARKED_REPLY_SQL}
            AND instr({_INTERVIEW_QUESTION_START_SQL}, 'Grill-with-Docs') = 1
            AND instr({_INTERVIEW_QUESTION_START_SQL}, '{_LEGACY_INTERVIEW_REPLY_MARKER}') != 1
            AND (instr(body, 'Grill-with-Docs: Decision Required') > 0
                 OR instr(body, 'Option A') > 0 OR instr(body, 'Question:') > 0)
            ORDER BY created_at DESC, id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()


def _interview_binding(
    task: dict[str, Any], question: sqlite3.Row | None
) -> tuple[int | str | None, dict[str, Any] | None]:
    pending = task["stage"] == "interview"
    if question is not None:
        return question["id"] if pending else None, None
    meta = task.get("metadata")
    if not isinstance(meta, dict) or "egm_interview_question_id" in meta:
        return None, None
    active, reply = meta.get("active_interview"), meta.get("last_interview_reply")
    # The legacy JavaScript parser treats even empty objects and arrays as truthy.
    if not isinstance(active, dict) or reply or isinstance(reply, (dict, list)):
        return None, None
    if not pending:
        return None, active
    canonical = json.dumps(active, sort_keys=True, separators=(",", ":"))
    return f"metadata:{sha256(canonical.encode()).hexdigest()}", active


def _pending_interview_question_id(
    conn: sqlite3.Connection, task: dict[str, Any]
) -> int | str | None:
    if task["stage"] != "interview":
        return None
    question = _interview_question(conn, task, id_only=True)
    return _interview_binding(task, question)[0]


@router.get("/tasks/{task_id}/interview")
def get_interview(task_id: str):
    """Read the bound interview or the latest legacy question and its reply."""
    init_db()
    with get_db_conn() as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT id, status, assignee, pr_url, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        task = row_to_dict(row)

        question = _interview_question(conn, task)
        question_id, active_interview = _interview_binding(task, question)
        reply = None
        meta = task.get("metadata")
        if (
            question is not None
            and isinstance(meta, dict)
            and "egm_interview_question_id" in meta
        ):
            binding = meta.get("egm_interview_reply")
            if (
                task["stage"] != "interview"
                and isinstance(binding, list)
                and len(binding) == 2
                and binding[0] == question["id"]
            ):
                reply = conn.execute(
                    "SELECT * FROM task_comments WHERE task_id = ? AND id = ?",
                    (task_id, binding[1]),
                ).fetchone()
        elif question is not None:
            params = (task_id, question["created_at"], question["id"])
            after_question = (
                "SELECT * FROM task_comments WHERE task_id = ? "
                "AND (created_at, id) > (?, ?)"
            )
            reply = conn.execute(
                f"{after_question} AND {_INTERVIEW_MARKED_REPLY_SQL} "
                "ORDER BY created_at, id LIMIT 1",
                params,
            ).fetchone()
            # Only historical interviews may have an unmarked reply.
            if reply is None and task["stage"] != "interview":
                reply = conn.execute(
                    f"""{after_question} AND author IN ('human', 'user')
                        AND instr(body, '{_INTERVIEW_REPLY_MARKER}') = 0
                        AND instr(body, '{_LEGACY_INTERVIEW_REPLY_MARKER}') = 0
                        ORDER BY created_at, id LIMIT 1""",
                    params,
                ).fetchone()
        return {
            "ok": True,
            "question_id": question_id,
            "active_interview": active_interview,
            "question": dict(question) if question is not None else None,
            "reply": dict(reply) if reply is not None else None,
        }


_SPEC_AUDIT_HEADINGS = {
    "approved": "### SPEC AUDIT: APPROVED",
    "revision-requested": "### SPEC AUDIT: REVISION REQUESTED",
}


@router.post("/tasks/{task_id}/comments")
def add_comment(task_id: str, req: CommentCreate):
    now = int(time.time())
    author_val = req.author or get_active_profile() or "user"
    verdict = req.audit_verdict
    question = req.interview_question
    worker_report = question or verdict is not None
    if question:
        if verdict is not None:
            raise HTTPException(422, "An interview question cannot also be an audit.")
        first, *rest = re.split(rf"[{_INTERVIEW_LINE_BREAKS}]", req.body, maxsplit=1)
        if not (first := first.strip()):
            raise HTTPException(422, "An interview requires a nonblank first line.")
        body_str = f"{INTERVIEW_QUESTION_PREFIX}{first}"
        if rest and (details := rest[0].strip()):
            body_str += f"\n{details}"
    else:
        body_str = req.body.strip()
        if verdict is not None and not body_str:
            raise HTTPException(422, "A spec audit requires a nonblank report.")
    with get_db_conn() as conn:
        if worker_report:
            conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute(
            "SELECT board_slug, status, assignee, metadata FROM tasks WHERE id = ?",
            (task_id,),
        )
        task_row = cursor.fetchone()
        if not task_row:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        if worker_report:
            author = "zf-orchestrator" if question else "zf-goldfish"
            phase = "elephant_drafting" if question else "goldfish_auditing"
            try:
                meta = json.loads(task_row["metadata"] or "{}")
            except (TypeError, ValueError):
                meta = None
            if (
                author_val != author
                or not isinstance(meta, dict)
                or meta.get("triage_phase") != phase
                or meta.get("approved_at")
                or not _matches_current_worker(
                    task_row, meta, author_val, req.worker_execution_id
                )
            ):
                raise HTTPException(
                    409,
                    "Only the current Elephant execution can post an interview question."
                    if question
                    else "Only the current Goldfish execution can submit a spec audit.",
                )
            if question:
                saved = meta.get("egm_question_saved")
                if (
                    isinstance(saved, list)
                    and saved
                    and saved[0] == req.worker_execution_id
                ):
                    raise HTTPException(
                        409, "This Elephant execution already submitted its question."
                    )
            else:
                if meta.get("egm_audit_saved") == req.worker_execution_id:
                    raise HTTPException(
                        409, "This Goldfish execution already submitted its audit."
                    )
                body_str = f"{_SPEC_AUDIT_HEADINGS[verdict]}\n\n{body_str}"

        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author_val, body_str, now),
        )
        comment_id = cursor.lastrowid
        if worker_report:
            if question:
                meta["egm_question_saved"] = [req.worker_execution_id, comment_id]
            else:
                meta["egm_audit_saved"] = req.worker_execution_id
            cursor.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(meta), task_id),
            )
        first_line = body_str.split("\n")[0][:60]
        details_str = (
            f"Added comment #{comment_id}: {first_line}"
            if first_line
            else f"Added comment #{comment_id}"
        )
        log_activity(conn, task_id, author_val, "comment", details_str)

        b_slug = task_row["board_slug"]
        if b_slug:
            try:
                extract_and_record_memory(
                    conn,
                    board_slug=b_slug,
                    text=body_str,
                    task_id=task_id,
                    author=author_val,
                )
            except Exception as _mem_err:
                _log.debug("Auto-record memory from comment failed: %s", _mem_err)

        conn.commit()

    return {"ok": True, "id": comment_id}


@router.post("/tasks/{task_id}/dependencies")
def add_dependency(task_id: str, link: DependencyLink):
    """Add a dependency link between parent and child."""
    parent_id = link.parent_id or (task_id if link.child_id else None)
    child_id = link.child_id or (task_id if link.parent_id else None)
    if not parent_id or not child_id:
        parent_id = link.parent_id or task_id
        child_id = link.child_id or task_id

    now = int(time.time())
    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM tasks WHERE id = ?", (parent_id,))
        if not cursor.fetchone():
            raise HTTPException(
                status_code=404, detail=f"Parent task '{parent_id}' not found"
            )
        cursor.execute("SELECT id FROM tasks WHERE id = ?", (child_id,))
        if not cursor.fetchone():
            raise HTTPException(
                status_code=404, detail=f"Child task '{child_id}' not found"
            )
        _require_legacy_task(cursor, child_id)

        if parent_id == child_id:
            raise HTTPException(status_code=400, detail="Task cannot depend on itself")

        link_type_val = (link.link_type or "blocks").strip().lower()
        if link_type_val not in ("blocks", "relates_to"):
            link_type_val = "blocks"

        cursor.execute(
            """INSERT INTO task_links (parent_id, child_id, link_type, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(parent_id, child_id) DO UPDATE SET link_type = excluded.link_type""",
            (parent_id, child_id, link_type_val, now),
        )
        log_activity(
            conn,
            child_id,
            "user",
            "link",
            f"Added {link_type_val} dependency #{parent_id}",
        )
        conn.commit()

        return {
            "ok": True,
            "parent_id": parent_id,
            "child_id": child_id,
            "link_type": link_type_val,
        }


@router.delete("/tasks/{task_id}/dependencies/{parent_id}")
def remove_dependency(task_id: str, parent_id: str):
    """Remove a dependency link."""
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM task_links WHERE parent_id = ? AND child_id = ?",
            (parent_id, task_id),
        )
        log_activity(
            conn, task_id, "user", "unlink", f"Removed parent dependency #{parent_id}"
        )
        conn.commit()
    return {"ok": True, "removed": f"{parent_id} -> {task_id}"}


@router.post("/tasks/{task_id}/triage")
def triage_task(
    task_id: str,
    req: TaskTriageRequest | None = None,
    mode: str | None = None,
):
    """Trigger Grill-with-Docs or Sequential EGM triage dispatch for a task by zf-orchestrator."""
    init_db()
    now = int(time.time())
    mode = mode if mode is not None else (req.mode if req else None)
    if mode is not None:
        mode = mode.strip().lower()
        if mode not in ("grill", "egm"):
            raise HTTPException(400, "Triage mode must be grill or egm.")

    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        meta = _editable_task_metadata(task)

        _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "sending this task to triage")
        pending_spec = is_egm_spec(meta) and not meta.get("approved_at")
        if mode is not None:
            meta["triage_mode"] = mode
        else:
            meta.pop("triage_mode", None)
        effective_mode = "egm" if should_draft_egm(meta) else "grill"
        operator_only = effective_mode == "egm" or pending_spec
        actor = _spec_actor(req.actor if req else None, operator_only=operator_only)
        if operator_only:
            if _automation_actor(actor):
                raise HTTPException(403, "Only an operator may start EGM drafting.")
            if (
                pending_spec
                and task["status"] in ("triage", "todo")
                and (meta.get("triage_phase"), task["assignee"])
                in (
                    ("elephant_drafting", "zf-orchestrator"),
                    ("goldfish_auditing", "zf-goldfish"),
                )
            ):
                raise HTTPException(409, "EGM drafting or auditing is already queued.")
            if (
                (pending_spec and mode != "egm")
                or task.get("pr_url")
                or spec_worker_pending(task, meta)
            ):
                raise HTTPException(
                    409,
                    "An EGM restart requires a worker-free task without a PR and EGM mode.",
                )
            if meta.get("permanently_blocked"):
                raise HTTPException(409, "Use Recover to resume a failed EGM worker.")
            _clear_spec_gate(meta)
            meta.pop("approved_at", None)
            meta.pop("approved_by", None)

        meta.pop("blocked_reason", None)
        meta.pop("blocked_reason_type", None)
        retire_review_park(cursor, task_id, meta, actor=actor, now=now)
        target_status = "triage"
        assignee = "zf-orchestrator"
        if task["status"] == "done":
            meta.pop("manual_close_renewal_pr", None)

        if effective_mode == "egm":
            meta["egm"] = True
            meta["triage_phase"] = "elephant_drafting"
            meta["egm_revision_clarification_ids"] = []
            meta.pop("awaiting_interview", None)
            meta.pop("specification", None)
            activity_desc = (
                "Dispatched task to zf-orchestrator for Sequential EGM spec drafting"
            )
            msg = "Task queued for Sequential EGM spec drafting by zf-orchestrator."
        else:
            meta["egm"] = False
            meta.pop("triage_phase", None)
            meta.pop("awaiting_interview", None)
            meta.pop("egm_question_saved", None)
            meta.pop("egm_interview_question_id", None)
            meta.pop("egm_interview_reply", None)
            meta.pop("egm_revision_clarification_ids", None)
            activity_desc = (
                "Dispatched task to zf-orchestrator for Grill-with-Docs triage"
            )
            msg = "Task queued for Grill-with-Docs triage by zf-orchestrator."

        cursor.execute(
            "UPDATE tasks SET status = ?, assignee = ?, blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
            (target_status, assignee, json.dumps(meta), now, task_id),
        )
        log_activity(
            conn,
            task_id,
            actor,
            "triage_dispatched",
            activity_desc,
        )
        conn.commit()

        if not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") and not os.environ.get(
            "ZEROFACTORY_DISABLE_DISPATCHER"
        ):
            _trigger_async_dispatch("triage_task")

    return {
        "ok": True,
        "task_id": task_id,
        "mode": effective_mode,
        "status": target_status,
        "assignee": assignee,
        "message": msg,
    }


@router.post("/tasks/{task_id}/split")
def split_task(task_id: str, req: TaskSplitRequest | None = None):
    """Split/separate a Triage task into distinct Todo tasks (one per target repo)."""
    init_db()
    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _split_task(conn, task_id, req or TaskSplitRequest(), int(time.time()))


def _split_task(
    conn: sqlite3.Connection,
    task_id: str,
    req: TaskSplitRequest,
    now: int,
    *,
    approved_egm: bool = False,
):
    with conn:
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        board_slug = task.get("board_slug") or ""
        meta = task.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}

        _require_checkout_provisioned(meta, "splitting this task")
        if is_egm_spec(meta) and not approved_egm:
            raise HTTPException(
                409, "Use approve --split at the EGM specification approval gate."
            )

        # 1. Determine repos to split into
        target_repos: list[str] = []
        if req.repos:
            target_repos = [str(r).strip() for r in req.repos if str(r).strip()]
        elif req.tasks:
            target_repos = [
                str(t.get("repo_alias") or "").strip()
                for t in req.tasks
                if (t.get("repo_alias") or "").strip()
            ]
        elif meta.get("target_repos") and isinstance(meta["target_repos"], list):
            target_repos = [
                str(r).strip() for r in meta["target_repos"] if str(r).strip()
            ]
        elif not approved_egm:
            # Legacy non-EGM fallback to all repositories on the board
            cursor.execute(
                "SELECT repo_alias FROM board_repositories WHERE board_slug = ? ORDER BY id ASC",
                (board_slug,),
            )
            target_repos = [r[0] for r in cursor.fetchall() if r[0]]

        # Deduplicate preserving order
        seen = set()
        target_repos = [r for r in target_repos if not (r in seen or seen.add(r))]

        if len(target_repos) < 2:
            raise HTTPException(
                status_code=400,
                detail=f"At least 2 target repositories are required to split task (found: {target_repos})",
            )

        if approved_egm:
            _validate_linked_repo_aliases(cursor, board_slug, target_repos)

        # 2. Build child tasks per repo
        created_tasks: list[dict[str, Any]] = []
        raw_title = task.get("title") or "Task"
        clean_title = re.sub(
            r"^\[Triage\]\s*", "", raw_title, flags=re.IGNORECASE
        ).strip()
        parent_desc = task.get("description") or ""
        priority_val = task.get("priority") or "P2"
        parent_tags = task.get("tags") or []
        if isinstance(parent_tags, str):
            try:
                parent_tags = json.loads(parent_tags)
            except Exception:
                parent_tags = []

        actor = req.actor or get_active_profile() or "zf-orchestrator"

        custom_tasks_by_repo = {}
        if req.tasks:
            for ct in req.tasks:
                if isinstance(ct, dict) and ct.get("repo_alias"):
                    custom_tasks_by_repo[ct["repo_alias"]] = ct

        for repo in target_repos:
            child_id = generate_task_id(board_slug)
            custom_info = custom_tasks_by_repo.get(repo, {})
            child_title = custom_info.get("title") or f"[{repo}] {clean_title}"
            spec_content = meta.get("specification")
            spec_section = (
                f"\n\n### Specification & Acceptance Criteria:\n{spec_content}\n"
                if spec_content
                else ""
            )
            child_desc = custom_info.get("description") or (
                f"{parent_desc}{spec_section}\n\n---\n*Decomposed from Triage task `{task_id}` for repository `{repo}`.*"
            )

            child_meta = dict(meta)
            for k in (
                "worker_pid",
                "session_id",
                "started_at",
                "last_worker_failure",
                "manual_close_renewal_pr",
                "sessions",
                "target_repos",
                "triage_mode",
                "decomposed_into",
                "spec_approval_gate_id",
                "spec_revision_comment_id",
                "egm_revision_clarification_ids",
            ):
                child_meta.pop(k, None)
            child_meta["decomposed_from"] = task_id
            child_meta["parent_triage_task"] = task_id
            child_meta["repo_alias"] = repo

            child_tags = list(parent_tags)
            repo_tag = f"repo:{repo}"
            if repo_tag not in child_tags:
                child_tags.append(repo_tag)

            cursor.execute(
                """
                INSERT INTO tasks (
                    id, board_slug, repo_alias, title, description, status, assignee, priority,
                    workspace_path, workspace_kind, branch_name, pr_url, tenant,
                    tags, metadata, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'todo', 'zf-builder', ?, ?, 'worktree', ?, '', ?, ?, ?, ?, ?)
                """,
                (
                    child_id,
                    board_slug,
                    repo,
                    child_title,
                    child_desc,
                    priority_val,
                    None,
                    f"task/{child_id}",
                    task.get("tenant") or "",
                    json.dumps(child_tags),
                    json.dumps(child_meta),
                    now,
                    now,
                ),
            )

            cursor.execute(
                "INSERT OR IGNORE INTO task_links (parent_id, child_id, link_type, created_at) VALUES (?, ?, 'relates_to', ?)",
                (task_id, child_id, now),
            )

            log_activity(
                conn,
                child_id,
                actor,
                "create",
                f"Created from Triage split of {task_id} (target repo: {repo})",
            )
            created_tasks.append(
                {
                    "id": child_id,
                    "repo_alias": repo,
                    "title": child_title,
                    "status": "todo",
                    "assignee": "zf-builder",
                }
            )

        # 3. Transition parent Triage task to done (completed decomposition)
        child_ids = [c["id"] for c in created_tasks]
        meta["decomposed_into"] = child_ids
        meta["decomposed_at"] = now
        meta["target_repos"] = target_repos
        meta.pop("blocked_reason", None)
        meta.pop("blocked_reason_type", None)
        retire_review_park(cursor, task_id, meta, actor=actor, now=now)

        cursor.execute(
            "UPDATE tasks SET status = 'done', assignee = 'zf-orchestrator', blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(meta), now, task_id),
        )

        log_activity(
            conn,
            task_id,
            actor,
            "triage_split",
            f"Separated into {len(created_tasks)} Todo tasks: {', '.join(child_ids)}",
        )

        lines = [
            f"🔀 **Triage Decomposition Complete**: Separated into {len(created_tasks)} Todo tasks across {len(target_repos)} repositories for parallel implementation:\n"
        ]
        for c in created_tasks:
            lines.append(
                f"- **`{c['id']}`** (`{c['repo_alias']}`): {c['title']} → assigned to `zf-builder`"
            )
        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, actor, "\n".join(lines), now),
        )

        conn.commit()

        if not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") and not os.environ.get(
            "ZEROFACTORY_DISABLE_DISPATCHER"
        ):
            _trigger_async_dispatch("split_task")

    return {
        "ok": True,
        "parent_task_id": task_id,
        "message": f"Successfully separated {task_id} into {len(created_tasks)} Todo tasks.",
        "created_tasks": created_tasks,
    }


@router.post("/tasks/{task_id}/interview-reply")
def reply_interview(task_id: str, req: InterviewReply):
    """Submit human reply / option selection for a Grill-with-Docs interview question."""
    init_db()
    now = int(time.time())
    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        raw_meta = task.get("metadata")
        bound = isinstance(raw_meta, dict) and "egm_interview_question_id" in raw_meta
        if bound or req.question_id is not None:
            expected = _pending_interview_question_id(conn, task)
            if expected is None or req.question_id != expected:
                raise HTTPException(
                    status_code=409,
                    detail="The interview question changed. Refresh the task and review the current question before answering.",
                )
        meta = _editable_task_metadata(task)
        if task.get("status") != "triage" or not meta.get("awaiting_interview"):
            raise HTTPException(
                status_code=400,
                detail=f"Task '{task_id}' does not have a pending interview",
            )
        _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "resuming triage for this task")
        if is_egm_spec(meta) and not meta.get("approved_at"):
            if _automation_actor(_spec_actor(None)):
                raise HTTPException(
                    403, "Only an operator may answer an EGM interview."
                )
            if spec_worker_pending(task, meta):
                raise HTTPException(
                    409, "Wait for the EGM worker to finish before resuming triage."
                )
            _clear_spec_gate(meta)
            meta["spec_approval_gate_id"] = None

        selection = req.selection.strip()
        if not selection:
            raise HTTPException(status_code=422, detail="Selection must not be blank")
        reply_lines = [f"{_INTERVIEW_REPLY_PREFIX}{selection}"]
        if req.notes and req.notes.strip():
            reply_lines.append(
                f"**Additional Notes / Constraints:**\n{req.notes.strip()}"
            )
        comment_body = "\n\n".join(reply_lines)

        author_val = get_active_profile() or "human"
        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author_val, comment_body, now),
        )
        comment_id = cursor.lastrowid
        if bound:
            reply_ids = [req.question_id, comment_id]
            meta["egm_interview_reply"] = reply_ids
            meta.setdefault("egm_revision_clarification_ids", []).extend(reply_ids)
        meta["last_interview_reply"] = {
            "selection": selection,
            "notes": (req.notes or "").strip(),
            "replied_at": now,
        }
        meta.pop("awaiting_interview", None)
        meta["awaiting_interview"] = None
        target_status = "triage"
        if transition_task:
            transition_task(
                conn,
                task_id,
                target_status,
                target_assignee="zf-orchestrator",
                metadata_patch=meta,
                actor="human",
                operator_action=True,
            )
        else:
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
            cursor.execute(
                "UPDATE tasks SET status = ?, assignee = ?, blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
                (target_status, "zf-orchestrator", json.dumps(meta), now, task_id),
            )
        conn.commit()

        if (
            req.advance
            and not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER")
            and not os.environ.get("ZEROFACTORY_DISABLE_DISPATCHER")
        ):
            _trigger_async_dispatch("interview_reply")

    return {
        "ok": True,
        "task_id": task_id,
        "comment_id": comment_id,
        "status": target_status,
        "message": "Interview response recorded. Triage resuming with zf-orchestrator.",
    }


@router.post("/tasks/{task_id}/recover")
@router.put("/tasks/{task_id}/recover")
def recover_task(task_id: str, req: TaskRecoverRequest | None = None):
    """Recover a stuck or blocked task back to 'todo' with orchestrator or human guidance."""
    if req is None:
        req = TaskRecoverRequest()
    init_db()
    now = int(time.time())
    actor = req.actor or get_active_profile() or "user"
    is_agent = actor.startswith("zf-")

    with get_db_conn() as conn:
        cursor = conn.cursor()
        # Serialize the ownership check with dispatch reservation, worker
        # verdict recording, and the recovery update below.
        conn.execute("BEGIN IMMEDIATE")
        _require_legacy_task(cursor, task_id)
        task = _read_task(cursor, task_id)
        meta = _editable_task_metadata(task)

        _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "recovering this task")
        pending_spec = is_egm_spec(meta) and not meta.get("approved_at")
        spec_phase = meta.get("triage_phase")
        if pending_spec:
            actor = _spec_actor(req.actor)
            if _automation_actor(actor):
                raise HTTPException(
                    409,
                    "EGM recovery requires an operator; block with findings or report a platform defect.",
                )
            if task["status"] != "blocked" or spec_worker_pending(task, meta):
                raise HTTPException(
                    409, "Only a parked, worker-free EGM task can be recovered."
                )
            _clear_spec_gate(meta)

        legacy_review_hold = not meta.get(
            "operator_pr_hold"
        ) and _legacy_operator_review_hold(cursor, task_id, task, meta)
        resume_operator_review = legacy_review_hold or _OPERATOR_PR_REVIEW in meta
        if (meta.get("operator_pr_hold") is True or resume_operator_review) and (
            _automation_actor(actor)
        ):
            raise HTTPException(
                status_code=409,
                detail="An operator must release the PR hold with Move to Todo or Recover.",
            )

        execution_id = meta.get("worker_execution_id")
        spawn_in_flight = (
            task.get("status") == "running" and meta.get("spawning_at") is not None
        )
        if (
            isinstance(execution_id, str)
            and execution_id
            and (
                any(
                    isinstance(outcome, dict)
                    and outcome.get("worker_execution_id") == execution_id
                    for outcome in (
                        meta.get("pending_worker_transition"),
                        meta.get("pending_worker_timeout"),
                    )
                )
                or execution_id
                in _task_quarantined_worker_execution_ids(
                    cursor,
                    task_id,
                    include_unpublished_reservations=not spawn_in_flight,
                )
            )
        ):
            raise HTTPException(
                status_code=409,
                detail="Cannot recover while the current worker's outcome or teardown is pending.",
            )

        # Guardrail: Limit orchestrator autonomous recovery to 1 attempt
        if is_agent:
            recovery_count = int(meta.get("orchestrator_recovery_count", 0))
            if recovery_count >= 1:
                raise HTTPException(
                    status_code=400,
                    detail=f"Task '{task_id}' has already reached the maximum orchestrator recovery limit (1 attempt). Human intervention is required.",
                )
            meta["orchestrator_recovery_count"] = recovery_count + 1

        if resume_operator_review and not task.get("pr_url"):
            raise HTTPException(
                409, "Link the pull request before releasing its review hold."
            )
        if resume_operator_review and (
            legacy_review_hold
            or meta[_OPERATOR_PR_REVIEW].get("needs_pin")
            or "pending_review_builder_route" in meta
        ):
            _record_operator_pr_review(
                cursor, task_id, task, meta, actor=actor, now=now
            )

        spawn_failure_origin = meta.get("spawn_failure_origin")
        current_spawn_failure_park = (
            task.get("status") == "blocked"
            and meta.get("blocked_reason_type") == "stuck"
            and str(meta.get("blocked_reason") or "").startswith(
                "Deterministic worker spawn failure after "
            )
        )
        restore_spawn_route = (
            current_spawn_failure_park
            and isinstance(spawn_failure_origin, dict)
            and isinstance(meta.get("last_spawn_failure"), dict)
        )
        resume_reviewer_pr = (
            restore_spawn_route
            and isinstance(spawn_failure_origin, dict)
            and spawn_failure_origin.get("assignee") == "zf-reviewer"
            and bool(task.get("pr_url"))
        )
        if not (
            restore_spawn_route
            and isinstance(spawn_failure_origin, dict)
            and spawn_failure_origin.get("assignee") == "zf-orchestrator"
            and spawn_failure_origin.get("triage_phase") == "recovery"
        ):
            meta.pop("last_worker_failure", None)
            meta.pop("last_precommit_error", None)

        # Clear failure flags and counters
        meta.pop("worker_failure_retries", None)
        meta.pop("spawn_failure_retries", None)
        meta.pop("precommit_retries", None)
        meta.pop("conflict_retries", None)
        meta.pop("packaging_retries", None)
        if not restore_spawn_route:
            meta.pop("last_spawn_failure", None)
        meta.pop("last_packaging_error", None)
        meta.pop("permanently_blocked", None)
        # blocked_reason is the active park reason; failure_summary is retained
        # below only when recovery restores the same orchestrator diagnosis.
        meta.pop("blocked_reason", None)
        meta.pop("blocked_reason_type", None)
        meta.pop("review_cap_reached", None)
        journals = ("pr_conflict_checkout_journal", "review_fix_checkout_journal")
        had_checkout_journal = any(key in meta for key in journals)
        retire_review_park(cursor, task_id, meta, actor=actor, now=now)
        if task["status"] == "done":
            meta.pop("manual_close_renewal_pr", None)
        if "pending_review_builder_route" in meta:
            pending_route = meta.pop("pending_review_builder_route")
            verdict = (
                pending_route.get("verdict")
                if isinstance(pending_route, dict)
                else None
            )
            verdict_pr_url = (
                verdict.get("pr_url") if isinstance(verdict, dict) else None
            )
            try:
                from ...dispatcher.scheduler import _github_pr_identity
            except (ImportError, ValueError):
                from dispatcher.scheduler import _github_pr_identity

            verdict_pr_identity = _github_pr_identity(verdict_pr_url)
            if (
                verdict_pr_identity is not None
                and verdict_pr_identity == _github_pr_identity(task.get("pr_url"))
            ):
                # Supersede checkout authority without reviving the standing approval.
                block_floor = cursor.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM task_activity "
                    "WHERE task_id = ? AND action = 'blocked'",
                    (task_id,),
                ).fetchone()[0]
                meta["review_approval_requires_head"] = {
                    "pr_url": verdict_pr_url,
                    "block_id": block_floor,
                }
            meta["terminal_pr_cleanup"] = False
            log_activity(
                conn,
                task_id,
                actor,
                "review_builder_route_retired",
                "Task recovered; deferred review handoff retired",
            )
            retire_terminal_checkout = True
        else:
            retire_terminal_checkout = task["status"] == "done"
        if had_checkout_journal:
            for key in journals:
                meta.pop(key, None)
            if not _legacy_review_checkout_retired(meta):
                meta["review_checkout_journal_retired_at"] = now
            meta["terminal_pr_cleanup"] = False
            retire_terminal_checkout = True
        if (
            not is_agent
            and actor not in ("system", "dispatcher")
            and _take_legacy_review_cap_checkout(meta, now=now)
        ):
            retire_terminal_checkout = True
        if retire_terminal_checkout and take_terminal_checkout_cleanup(meta):
            record_terminal_checkout_cleanup_retirement(
                cursor, task_id, actor=actor, now=now
            )
        if not (resume_reviewer_pr or resume_operator_review):
            meta.pop("review_round", None)
            meta.pop("commit_review_count", None)
        # Supersede a reaper-proven detachment in this same locked requeue.
        if _has_detached_legacy_handoff(
            task, meta
        ) and not _task_quarantined_worker_execution_ids(cursor, task_id):
            for key in _DETACHED_LEGACY_HANDOFF_KEYS:
                meta.pop(key, None)
        # Retire packaging's authority to stop the previous builder. Keep the
        # worker evidence so dispatch can wait for its group to exit.
        for key in (
            "awaiting_pr",
            "reviewer_handoff_pending",
            "reviewer_handoff_worker_stop_unconfirmed",
            "last_reviewer_handoff_error",
        ):
            meta.pop(key, None)
        meta.pop("operator_pr_hold", None)
        meta.pop("spawn_failure_origin", None)
        meta["last_recovered_at"] = now
        meta["recovered_by"] = actor
        if spawn_in_flight and isinstance(execution_id, str) and execution_id:
            meta["recovered_worker_execution_id"] = execution_id
            meta.pop("worker_execution_id", None)
            meta.pop("spawning_at", None)

        target_status = "todo"
        assignee = "zf-builder"
        if restore_spawn_route and isinstance(spawn_failure_origin, dict):
            origin_status = spawn_failure_origin.get("status")
            origin_assignee = spawn_failure_origin.get("assignee")
            origin_phase = spawn_failure_origin.get("triage_phase")
            if origin_status in ("todo", "triage") and isinstance(origin_assignee, str):
                candidate_assignee = resolve_status_assignee(
                    origin_status,
                    target_assignee=origin_assignee,
                    triage_phase=origin_phase
                    if isinstance(origin_phase, str)
                    else None,
                )
                if candidate_assignee == origin_assignee:
                    target_status = origin_status
                    assignee = candidate_assignee
                    if isinstance(origin_phase, str) and origin_phase:
                        meta["triage_phase"] = origin_phase
                    else:
                        meta.pop("triage_phase", None)
                else:
                    meta.pop("triage_phase", None)
            else:
                meta.pop("triage_phase", None)
        else:
            meta.pop("triage_phase", None)

        if resume_operator_review:
            target_status, assignee = "todo", "zf-reviewer"

        if pending_spec:
            if (
                assignee == "zf-goldfish"
                and meta.get("triage_phase") == "goldfish_auditing"
            ) or (
                spec_phase == "goldfish_auditing"
                and str(meta.get("specification") or "").strip()
            ):
                target_status, assignee = "todo", "zf-goldfish"
                meta["triage_phase"] = "goldfish_auditing"
            else:
                target_status, assignee = "triage", "zf-orchestrator"
                meta["triage_phase"] = "elephant_drafting"
            meta.pop("awaiting_interview", None)

        if not (
            target_status in ("todo", "triage")
            and assignee == "zf-orchestrator"
            and meta.get("triage_phase") == "recovery"
        ):
            meta.pop("failure_summary", None)

        if req.guidance and req.guidance.strip():
            meta["orchestrator_guidance"] = req.guidance.strip()
            comment_body = (
                f"🔄 **[Task Recovery]** Task recovered to **{target_status.title()}** by `{actor}`.\n\n"
                f"**Guidance / Instructions for {assignee}:**\n{req.guidance.strip()}"
            )
        else:
            comment_body = f"🔄 **[Task Recovery]** Task recovered to **{target_status.title()}** by `{actor}`. Failure counters reset."

        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, actor, comment_body, now),
        )
        comment_id = cursor.lastrowid
        log_activity(
            conn,
            task_id,
            actor,
            "recover_task",
            f"Task recovered to {target_status} for {assignee} by {actor} (orchestrator_recovery_count={meta.get('orchestrator_recovery_count', 0)})",
        )

        blocked_reason = resolve_block_reason(
            task["status"], task["blocked_reason"], target_status
        )
        cursor.execute(
            "UPDATE tasks SET status = ?, assignee = ?, blocked_reason = ?, "
            "metadata = ?, updated_at = ? WHERE id = ?",
            (target_status, assignee, blocked_reason, json.dumps(meta), now, task_id),
        )
        conn.commit()

        if not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") and not os.environ.get(
            "ZEROFACTORY_DISABLE_DISPATCHER"
        ):
            _trigger_async_dispatch("task_recovered")

    return {
        "ok": True,
        "task_id": task_id,
        "status": target_status,
        "assignee": assignee,
        "comment_id": comment_id,
        "orchestrator_recovery_count": meta.get("orchestrator_recovery_count", 0),
        "message": f"Task '{task_id}' successfully recovered to {target_status}.",
    }


def _sanitize_defect_body(text: str) -> str:
    """Sanitize issue text before filing upstream: redacts home directory, API keys, tokens."""
    import re

    home_dir = str(Path.home())
    text = text.replace(home_dir, "~")
    text = re.sub(r"(sk-[a-zA-Z0-9_\-]{20,})", r"sk-***REDACTED***", text)
    text = re.sub(r"(ghp_[a-zA-Z0-9]{20,})", r"ghp_***REDACTED***", text)
    text = re.sub(
        r"(Bearer\s+[a-zA-Z0-9\-_\.]{20,})",
        r"Bearer ***REDACTED***",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"(X-Hermes-Session-Token:\s*)([^\s]+)", r"\1***REDACTED***", text)
    return text


def _bug_report_recovery_count(metadata: dict[str, Any], *, outcome: str = "") -> int:
    try:
        return max(1, int(metadata.get("orchestrator_recovery_count", 0)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=409,
            detail="Correct task metadata 'orchestrator_recovery_count' to an integer "
            f"before recording a defect.{outcome}",
        ) from exc


@router.post("/tasks/{task_id}/report-bug")
@router.put("/tasks/{task_id}/report-bug")
def report_task_bug(task_id: str, req: TaskReportBugRequest):
    """File a bug report on hotcode-dev/zerofactory/issues for an internal Zero Factory defect."""
    try:
        from ...dispatcher.worktree import _checkout_file_lock, _task_checkout_lock_path
    except (ImportError, ValueError):
        from dispatcher.worktree import _checkout_file_lock, _task_checkout_lock_path

    init_db()
    with get_db_conn() as conn:
        fence = _task_checkout_lock_path(
            conn, database_path_for_connection(conn), task_id
        )
        # Enrollment takes the same fence before it starts its write transaction.
        with _checkout_file_lock(fence) as fd:
            if fd is None:
                raise HTTPException(
                    status_code=409,
                    detail="Task checkout ownership is busy. Retry the defect report.",
                )
            return _report_task_bug(conn, task_id, req)


def _report_task_bug(conn: sqlite3.Connection, task_id: str, req: TaskReportBugRequest):
    import subprocess

    actor = req.actor or get_active_profile() or "user"
    raw_title = req.title.strip()

    with closing(conn.cursor()) as cursor:
        _require_legacy_task(cursor, task_id)
        cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        task_row = cursor.fetchone()
        if not task_row:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        task = row_to_dict(task_row)

        metadata = task.get("metadata")
        original_meta = metadata if isinstance(metadata, dict) else {}
        _require_checkout_provisioned(
            original_meta, "blocking this task for a platform defect"
        )
        _bug_report_recovery_count(original_meta)

        # Check whether GitHub issue creation is requested / enabled
        settings = load_settings(conn)
        should_create_issue = (
            req.create_issue
            if req.create_issue is not None
            else settings.get("auto_create_github_issues", False)
        )

    # Do not hold a SQLite writer while looking up or creating an upstream issue.
    existing_url = None
    issue_url = None
    if should_create_issue:
        # Check existing issues in ZEROFACTORY_REPO to prevent duplicates
        try:
            res = subprocess.run(
                [
                    "gh",
                    "issue",
                    "list",
                    "--repo",
                    ZEROFACTORY_REPO,
                    "--state",
                    "open",
                    "--limit",
                    "30",
                    "--json",
                    "number,title,url",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0 and res.stdout.strip():
                issues = json.loads(res.stdout)
                target_title_norm = req.title.strip().lower()
                if target_title_norm.startswith("[bug]:"):
                    target_title_norm = target_title_norm[6:].strip()
                for iss in issues:
                    iss_title = (iss.get("title") or "").strip().lower()
                    if iss_title.startswith("[bug]:"):
                        iss_title = iss_title[6:].strip()
                    if iss_title == target_title_norm or (
                        len(target_title_norm) > 15 and target_title_norm in iss_title
                    ):
                        existing_url = iss.get("url")
                        break
        except Exception as e:
            _log.debug("Failed checking existing issues on %s: %s", ZEROFACTORY_REPO, e)

    if should_create_issue and not existing_url:
        task_title = task.get("title", "")
        board_slug = task.get("board_slug", "default")
        repo_alias = task.get("repo_alias", "default")

        # Format issue title with [Bug]: prefix matching .github/ISSUE_TEMPLATE/bug_report.yml
        issue_title = (
            raw_title
            if raw_title.lower().startswith("[bug]:")
            else f"[Bug]: {raw_title}"
        )

        # Format issue body matching .github/ISSUE_TEMPLATE/bug_report.yml sections:
        # 1. Problem Description
        # 2. Steps to Reproduce
        # 3. Expected vs Actual Behavior
        # 4. Zero Factory AI Investigation
        body_lines = [
            "### Problem Description",
            "",
            f"Zero Factory encountered an internal platform defect while servicing task `{task_id}` on board `{board_slug}` (`{repo_alias}`).",
            "",
            f"- **Task ID:** `{task_id}`",
            f"- **Task Title:** {task_title}",
            f"- **Board / Repo:** `{board_slug}` / `{repo_alias}`",
            f"- **Reported By:** `{actor}`",
            "",
            "#### Defect Details & Context",
            (req.body or "No additional description provided.").strip(),
            "",
            "### Steps to Reproduce",
            "",
            f"1. Run or dispatch task `{task_id}` on board `{board_slug}`.",
            "2. Observe worker execution, precommit gate verification, or dispatch reaper cycle.",
            "3. Internal platform error occurs (see actual behavior / stack trace below).",
            "",
            "### Expected vs Actual Behavior",
            "",
            "**Expected Behavior:**",
            f"Task `{task_id}` executes cleanly through worker sessions, precommit validation, and PR packaging without unhandled exceptions or hangs.",
            "",
            "**Actual Behavior:**",
        ]
        if original_meta.get("last_worker_failure"):
            body_lines.extend(
                [
                    "",
                    "#### Last Worker Failure",
                    f"```json\n{json.dumps(original_meta.get('last_worker_failure'), indent=2)}\n```",
                ]
            )
        if original_meta.get("last_precommit_error"):
            snippet = str(original_meta.get("last_precommit_error")).strip()
            if len(snippet) > 1500:
                snippet = snippet[-1500:]
            body_lines.extend(
                [
                    "",
                    "#### Precommit Error Log",
                    f"```\n{snippet}\n```",
                ]
            )
        if not original_meta.get("last_worker_failure") and not original_meta.get(
            "last_precommit_error"
        ):
            body_lines.append(f"Internal defect observed: {raw_title}")

        body_lines.extend(
            [
                "",
                "### Zero Factory AI Investigation",
                "",
                "- [x] Request Zero Factory AI to investigate, reproduce, and prepare triage task",
                "",
            ]
        )

        full_body = _sanitize_defect_body("\n".join(body_lines))

        # File issue using gh CLI matching ISSUE_TEMPLATE labels and title
        try:
            cmd = [
                "gh",
                "issue",
                "create",
                "--repo",
                ZEROFACTORY_REPO,
                "--title",
                issue_title,
                "--label",
                "bug,zerofactory",
                "--body",
                full_body,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if line.startswith("http"):
                        issue_url = line
                        break
                if not issue_url and res.stdout.strip():
                    issue_url = res.stdout.strip()
            else:
                _log.warning("gh issue create failed: %s", res.stderr)
        except Exception as e:
            _log.warning("gh issue create raised exception: %s", e)

    activity = None
    issue_outcome = "GitHub issue creation was skipped."
    if existing_url:
        message = f"Matching issue already open on {ZEROFACTORY_REPO}: {existing_url}"
        issue_outcome = message
        comment_body = f"⚠️ **[Zero Factory Defect Already Tracked]** Similar open issue detected on `{ZEROFACTORY_REPO}`: {existing_url}"
        report = {"issue_url": existing_url, "duplicate": True}
    elif issue_url:
        message = f"Bug reported to {ZEROFACTORY_REPO}: {issue_url}"
        issue_outcome = f"GitHub issue created: {issue_url}"
        comment_body = f"🐛 **[Zero Factory Defect Filed]** Issue created on `{ZEROFACTORY_REPO}`: {issue_url}"
        report = {"issue_url": issue_url, "title": raw_title, "issue_created": True}
        activity = (
            "zf_bug_reported",
            f"Internal bug reported to {ZEROFACTORY_REPO}: {issue_url}",
        )
    else:
        report = {
            "title": raw_title,
            "body": req.body,
            "reported_by": actor,
            "issue_created": False,
        }
        if should_create_issue:
            message = f"Failed to auto-create GitHub issue on {ZEROFACTORY_REPO}. Defect recorded locally."
            issue_outcome = "No GitHub issue creation was confirmed."
            comment_body = f"⚠️ **[Zero Factory Defect Recorded Locally]** {message}\n\n**{raw_title}**\n{req.body or ''}"
            report["error"] = message
        else:
            message = f"Zero Factory defect recorded locally for task '{task_id}' (GitHub issue creation skipped)."
            comment_body = (
                f"🛠️ **[Zero Factory Defect Recorded Locally]** Platform defect reported by `{actor}`: **{raw_title}**\n\n"
                f"{(req.body or 'No additional description provided.').strip()}\n\n"
                f"*(GitHub issue creation skipped: optional auto-create disabled)*"
            )
            activity = (
                "zf_bug_recorded",
                f"Internal bug recorded locally: {raw_title}",
            )

    # Recheck the task context and lifecycle intent under the writer lock,
    # while preserving unrelated metadata edits made during the GitHub calls.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current_row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        not_recorded = f"Defect was not recorded on the task. {issue_outcome}"
        if current_row is None:
            raise HTTPException(
                status_code=404, detail=f"Task '{task_id}' not found. {not_recorded}"
            )
        current = row_to_dict(current_row)
        metadata = current.get("metadata")
        meta = metadata if isinstance(metadata, dict) else {}
        if "pending_checkout_add" in meta:
            raise HTTPException(
                status_code=409,
                detail="Resolve pending checkout provisioning before blocking this "
                f"task for a platform defect. {not_recorded}",
            )
        if any(
            current.get(key) != task.get(key)
            for key in (
                "created_at",
                "title",
                "status",
                "assignee",
                "blocked_reason",
                "tenant",
                "board_slug",
                "repo_alias",
                "pr_url",
                "worker_pid",
                "started_at",
                "workspace_kind",
                "workspace_path",
                "branch_name",
            )
        ) or any(
            meta.get(key) != original_meta.get(key)
            for key in _TASK_INTENT_METADATA
            | {
                "awaiting_pr",
                "blocked_reason",
                "blocked_reason_type",
                "pending_worker_timeout",
                "pending_worker_transition",
                "reviewer_handoff_worker_stop_unconfirmed",
                "superseded_worker_stop_pending",
                "target_repos",
                "triage_phase",
                "worker_teardown_unconfirmed",
                "zf_bug_report",
            }
        ):
            raise HTTPException(
                status_code=409,
                detail=f"Task context, ownership, or lifecycle state changed. {not_recorded}",
            )

        recovery_count = _bug_report_recovery_count(meta, outcome=f" {not_recorded}")
        now = int(time.time())
        if is_egm_spec(meta) and not meta.get("approved_at"):
            _clear_spec_gate(meta)
        meta.pop("triage_phase", None)
        cursor = conn.cursor()
        if current["status"] == "done":
            meta.pop("manual_close_renewal_pr", None)
            if actor not in ("system", "dispatcher") and not actor.startswith("zf-"):
                _take_legacy_review_cap_checkout(meta, now=now)
            if take_terminal_checkout_cleanup(meta):
                record_terminal_checkout_cleanup_retirement(
                    cursor, task_id, actor=actor, now=now
                )
        retire_review_park(cursor, task_id, meta, actor=actor, now=now, hold_pr=True)
        meta["orchestrator_recovery_count"] = recovery_count
        meta["zf_bug_report"] = {**report, "reported_at": now}
        tracked_url = issue_url or existing_url
        meta["blocked_reason"] = (
            f"Waiting on Zero Factory bug fix: {tracked_url}"
            if tracked_url
            else f"Internal Zero Factory defect: {raw_title}"
        )
        meta["blocked_reason_type"] = "human-gate"
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, actor, comment_body, now),
        )
        park_task_with_reason(
            cursor,
            task_id,
            actor=actor,
            now=now,
            previous_status=current["status"],
            previous_reason=current["blocked_reason"],
            reason=meta["blocked_reason"],
            metadata_json=json.dumps(meta),
            explicit_block=True,
        )
        if activity:
            log_activity(conn, task_id, actor, *activity)

    result = {
        "ok": True,
        "issue_created": bool(issue_url),
        "issue_url": tracked_url,
        "task_id": task_id,
        "message": message,
    }
    if not should_create_issue or tracked_url:
        result["duplicate"] = bool(existing_url)
    return result


@router.post("/tasks/{task_id}/approve")
def approve_task(task_id: str, req: TaskApproveRequest | None = None):
    """Approve a drafted specification in triage: decomposes multi-repo or promotes single-repo to todo."""
    if req is None:
        req = TaskApproveRequest()
    init_db()
    now = int(time.time())

    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        meta = _editable_task_metadata(task)

        _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "approving this task")

        egm = is_egm_spec(meta)
        operator_only = egm or "expected_spec_approval_gate_id" in req.model_fields_set
        actor = _spec_actor(req.actor, operator_only=operator_only)
        if operator_only:
            _require_spec_gate(task, meta, req, actor)
            aliases = meta.get("target_repos") or (
                [task["repo_alias"]] if task.get("repo_alias") else []
            )
            _validate_linked_repo_aliases(cursor, task.get("board_slug"), aliases)
            _clear_spec_gate(meta)
        meta.pop("awaiting_approval", None)
        meta["approved_at"] = now
        meta["approved_by"] = actor
        meta["triage_phase"] = "approved"

        target_repos = meta.get("target_repos")
        is_multi_repo = bool(req.split) or (
            isinstance(target_repos, list) and len(target_repos) > 1
        )

        if is_multi_repo:
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta), now, task_id),
            )
            return _split_task(
                conn, task_id, TaskSplitRequest(actor=actor), now, approved_egm=egm
            )
        else:
            target_status = "todo"
            assignee = "zf-builder"
            if task["status"] == "done":
                meta.pop("manual_close_renewal_pr", None)
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)
            retire_review_park(cursor, task_id, meta, actor=actor, now=now)
            cursor.execute(
                "UPDATE tasks SET status = ?, assignee = ?, blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
                (target_status, assignee, json.dumps(meta), now, task_id),
            )
            comment_body = (
                f"✅ **[Specification Approved]** Specification approved by `{actor}`. "
                "Task promoted to **Todo** and assigned to `zf-builder` for implementation."
            )
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (task_id, actor, comment_body, now),
            )
            log_activity(
                conn,
                task_id,
                actor,
                "approve_spec",
                f"Specification approved by {actor}; promoted to todo",
            )
            conn.commit()

            if not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") and not os.environ.get(
                "ZEROFACTORY_DISABLE_DISPATCHER"
            ):
                _trigger_async_dispatch("task_approved")

            cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            updated_row = cursor.fetchone()
            return row_to_dict(updated_row)


@router.post("/tasks/{task_id}/reject")
def reject_task(task_id: str, req: TaskRejectRequest):
    """Reject or request revision on a drafted specification in triage."""
    init_db()
    now = int(time.time())
    actor = _spec_actor(req.actor)
    feedback = req.feedback.strip()
    if not feedback:
        raise HTTPException(422, "Revision feedback must not be blank.")

    with get_db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        task = _read_task(cursor, task_id)
        meta = _editable_task_metadata(task)

        _require_legacy_retry_allowed()
        _require_checkout_provisioned(meta, "requesting a revision of this task")

        _require_spec_gate(task, meta, req, actor)
        _clear_spec_gate(meta)
        revision_count = _session_counter(meta.get("revision_count")) + 1
        meta["revision_count"] = revision_count

        comment_body = (
            f"🔄 **[Revision Requested (Round {revision_count})]** by `{actor}`:\n\n"
            f"{feedback}"
        )
        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, actor, comment_body, now),
        )

        meta["spec_revision_comment_id"] = cursor.lastrowid
        meta["egm_revision_clarification_ids"] = []
        # Capture human rejection feedback as a reusable rejected_path anti-pattern memory
        try:
            record_rejection_memory(
                conn,
                board_slug=task.get("board_slug"),
                feedback=feedback,
                task_id=task_id,
                task_title=task.get("title"),
                author=actor,
            )
        except Exception as _mem_err:
            _log.debug("Auto-record memory from reject_task failed: %s", _mem_err)

        meta["triage_phase"] = "elephant_drafting"
        meta.pop("blocked_reason", None)
        meta.pop("blocked_reason_type", None)
        cursor.execute(
            "UPDATE tasks SET status = 'triage', assignee = 'zf-orchestrator', blocked_reason = NULL, metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(meta), now, task_id),
        )
        log_activity(
            conn,
            task_id,
            actor,
            "reject_spec",
            f"Revision requested by {actor} (round {revision_count}); returned to zf-orchestrator",
        )

        conn.commit()

        if not os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") and not os.environ.get(
            "ZEROFACTORY_DISABLE_DISPATCHER"
        ):
            _trigger_async_dispatch("task_rejected")

        cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        updated_row = cursor.fetchone()
        return row_to_dict(updated_row)
