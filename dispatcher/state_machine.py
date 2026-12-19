"""Centralized task state machine governing all lifecycle transitions."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, Mapping, Optional

try:
    from ..paths import _PENDING_PRECOMMIT_FAILURE, is_egm_spec
except ImportError:
    from paths import _PENDING_PRECOMMIT_FAILURE, is_egm_spec

from . import legacy_checkout_fence as _legacy_fence
from .block_reason import (
    _take_legacy_review_cap_checkout,
    keeps_block_reason,
    record_block_reason_change,
    record_pending_review_park_fix_retirement,
    record_review_park_cleanup_retirement,
    record_terminal_checkout_cleanup_retirement,
    resolve_block_reason,
    take_pending_review_park_fix,
    take_review_park_cleanup,
    take_terminal_checkout_cleanup,
)
from .config import resolve_status_assignee
from .process_manager import (
    WorkerTeardownUnconfirmed,
    _identity_pid,
    cleanup_process_artifacts,
    cleanup_stopped_task_worker,
    database_path_for_connection,
    terminate_task_worker,
)


VALID_TRANSITIONS: dict[str, set[str]] = {
    "triage": {"todo", "running", "blocked", "done"},
    "todo": {"running", "blocked", "triage"},
    "running": {"todo", "triage", "running", "blocked", "done"},
    "blocked": {"todo", "triage", "running", "done"},
    "done": {"triage"},
}

KNOWN_STATUSES = {"triage", "todo", "running", "blocked", "done"}


class InvalidStateTransitionError(ValueError):
    """Raised when an illegal status transition is requested."""

    pass


def transition_task(
    conn: sqlite3.Connection,
    task_id: str,
    target_status: str,
    target_assignee: Optional[str] = None,
    blocked_reason: Optional[str] = None,
    metadata_patch: Optional[Dict[str, Any]] = None,
    worker_pid: Optional[int] = None,
    started_at: Optional[int] = None,
    actor: str = "system",
    comment: Optional[str] = None,
    worker_teardown_done: bool = False,
    worker_execution_id: Optional[str] = None,
    operator_action: Optional[str] = None,
    worker_teardown_snapshot: Optional[Mapping[str, Any]] = None,
    finalize_worker_session: bool = False,
    expected_assignee: Optional[str] = None,
    caller_managed_transaction: bool = False,
) -> dict[str, Any]:
    """Execute a task state transition with process teardown and atomic DB commit.

    Protocol:
    1. Validate transition legality against VALID_TRANSITIONS.
    2. Phase 1: OS resource teardown (outside DB transaction).
       If exiting running or switching workers within running, terminate old worker.
    3. Phase 2: Atomic SQLite update (status, assignee, worker_pid, started_at,
       blocked_reason, metadata, task_activity log, and optional comment).
       metadata_patch keys set to None delete the key from the stored
       metadata (so callers can clear stale state such as
       worker_failure_retries / last_worker_failure / permanently_blocked);
       other values are merged in as usual.
    Callers that already completed worker teardown before this transition may
    set ``worker_teardown_done`` to avoid terminating the same worker twice.
    ``worker_teardown_snapshot`` binds that teardown to the exact original row
    state, including its assignee. ``expected_assignee`` adds an assignee
    condition to validation and the final compare-and-set. ``operator_action`` is
    a trusted caller classification for non-reserved actor names.
    For an operator transition, ``finalize_worker_session`` aborts only an
    attached session matching the execution whose teardown was confirmed.
    Set ``caller_managed_transaction`` only when the caller has an active
    transaction and has already confirmed worker teardown; the caller then
    owns commit/rollback and post-commit cleanup.
    """
    if target_status not in KNOWN_STATUSES:
        raise InvalidStateTransitionError(f"Unknown status '{target_status}'")
    # Untrusted shared marker storage holds the installation before any
    # deliberate stop. Later marker I/O failures still report teardown errors.
    if _legacy_fence.active() and (
        target_status in ("todo", "running")
        or (target_status == "triage" and target_assignee != "human")
    ):
        raise InvalidStateTransitionError(_legacy_fence.REFUSAL)
    if finalize_worker_session and (
        not worker_teardown_done or target_status == "running"
    ):
        raise ValueError("Worker session finalization requires confirmed teardown")

    if worker_teardown_snapshot is not None and not worker_teardown_done:
        raise ValueError("Worker teardown snapshot requires confirmed teardown")
    if expected_assignee is not None and not isinstance(expected_assignee, str):
        raise ValueError("Expected assignee must be a string")
    if caller_managed_transaction:
        if not worker_teardown_done:
            raise ValueError(
                "Caller-managed transaction requires confirmed worker teardown"
            )
        if not conn.in_transaction:
            raise ValueError(
                "Caller-managed transaction requires an active database transaction"
            )
    is_operator = actor not in ("system", "dispatcher") and (
        operator_action or not actor.startswith("zf-")
    )
    cursor = conn.cursor()
    has_worker_pid_column = True
    try:
        cursor.execute(
            "SELECT status, assignee, worker_pid, started_at, blocked_reason, metadata FROM tasks WHERE id = ?",
            (task_id,),
        )
    except sqlite3.OperationalError:
        has_worker_pid_column = False
        cursor.execute(
            "SELECT status, assignee, NULL as worker_pid, NULL as started_at, NULL as blocked_reason, metadata FROM tasks WHERE id = ?",
            (task_id,),
        )
    row = cursor.fetchone()
    if not row:
        raise ValueError(f"Task '{task_id}' not found")

    if hasattr(row, "keys"):
        current_status = row["status"]
        current_assignee = row["assignee"]
        current_worker_pid = row["worker_pid"]
        current_started_at = row["started_at"]
        current_blocked_reason = row["blocked_reason"]
        raw_meta = row["metadata"]
    else:
        (
            current_status,
            current_assignee,
            current_worker_pid,
            current_started_at,
            current_blocked_reason,
            raw_meta,
        ) = row

    if expected_assignee is not None and current_assignee != expected_assignee:
        raise WorkerTeardownUnconfirmed(
            f"Task {task_id} assignee changed before its transition",
            task_id=task_id,
            pid=current_worker_pid,
            db_path=database_path_for_connection(conn),
        )
    if worker_teardown_snapshot is not None:
        required_snapshot_keys = {"status", "assignee", "metadata"}
        if not required_snapshot_keys.issubset(worker_teardown_snapshot):
            raise ValueError(
                "Worker teardown snapshot requires status, assignee, and metadata"
            )
        snapshot_matches = (
            current_status == worker_teardown_snapshot["status"]
            and current_assignee == worker_teardown_snapshot["assignee"]
            and raw_meta == worker_teardown_snapshot["metadata"]
        )
        if "worker_pid" in worker_teardown_snapshot:
            snapshot_matches = (
                snapshot_matches
                and current_worker_pid == worker_teardown_snapshot["worker_pid"]
            )
        if "started_at" in worker_teardown_snapshot:
            snapshot_matches = (
                snapshot_matches
                and current_started_at == worker_teardown_snapshot["started_at"]
            )
        if not snapshot_matches:
            raise WorkerTeardownUnconfirmed(
                f"Worker state for task {task_id} changed after teardown",
                task_id=task_id,
                pid=current_worker_pid,
                db_path=database_path_for_connection(conn),
            )

    try:
        current_meta = (
            json.loads(raw_meta or "{}")
            if isinstance(raw_meta, str)
            else dict(raw_meta or {})
        )
    except Exception:
        current_meta = {}
    if _PENDING_PRECOMMIT_FAILURE in current_meta and not (
        worker_teardown_done
        and worker_teardown_snapshot is not None
        and {"worker_pid", "started_at"}.issubset(worker_teardown_snapshot)
        and caller_managed_transaction
        and actor == "dispatcher"
        and target_status != "running"
        and metadata_patch
        and _PENDING_PRECOMMIT_FAILURE in metadata_patch
        and metadata_patch[_PENDING_PRECOMMIT_FAILURE] is None
    ):
        raise WorkerTeardownUnconfirmed(
            f"Task {task_id} has a gate rejection awaiting worker teardown",
            task_id=task_id,
            pid=current_worker_pid,
            db_path=database_path_for_connection(conn),
        )
    pending_transition = current_meta.get("pending_worker_transition")
    pending_timeout = current_meta.get("pending_worker_timeout")
    pending_outcome = pending_transition is not None or pending_timeout is not None
    evidence_keys = {
        "pending_worker_transition",
        "pending_worker_timeout",
        "worker_pid",
        "worker_process_identity",
        "worker_execution_id",
    }
    proposed_meta = dict(current_meta)
    previous_worker_execution_id = current_meta.get("worker_execution_id")
    if metadata_patch:
        for key, value in metadata_patch.items():
            if value is None:
                proposed_meta.pop(key, None)
            else:
                proposed_meta[key] = value
    if target_status != "running" or worker_pid is None:
        for key in evidence_keys:
            proposed_meta.pop(key, None)
    elif previous_worker_execution_id != proposed_meta.get("worker_execution_id"):
        proposed_meta.pop("pending_worker_transition", None)
        proposed_meta.pop("pending_worker_timeout", None)
    if target_status == "running" and worker_pid is not None:
        proposed_meta["worker_pid"] = worker_pid
    worker_evidence_keys = {
        "worker_pid",
        "worker_process_identity",
        "worker_execution_id",
    }
    evidence_replaced_or_removed = any(
        key in current_meta
        and (key not in proposed_meta or current_meta[key] != proposed_meta[key])
        for key in evidence_keys
    )
    worker_evidence_present = current_worker_pid is not None or any(
        key in current_meta for key in worker_evidence_keys
    )
    worker_metadata_replaced_or_removed = any(
        key in current_meta
        and (key not in proposed_meta or current_meta[key] != proposed_meta[key])
        for key in worker_evidence_keys
    )
    worker_pid_replaced_or_removed = current_worker_pid is not None and (
        target_status != "running" or worker_pid != current_worker_pid
    )
    worker_evidence_replaced_or_removed = (
        worker_metadata_replaced_or_removed or worker_pid_replaced_or_removed
    )
    defers_worker_transition = (
        current_status == "running"
        and target_status != "running"
        and not worker_teardown_done
        and (
            (target_status == "blocked" and worker_execution_id is not None)
            or (target_status == "triage" and actor == "zf-orchestrator")
        )
    )
    internal_worker_teardown = (
        current_status == "running"
        and not worker_teardown_done
        and not defers_worker_transition
        and (
            target_status != "running"
            or (target_assignee is not None and target_assignee != current_assignee)
            or (worker_pid is not None and worker_pid != current_worker_pid)
        )
    )
    internal_execution_id = current_meta.get("worker_execution_id")
    internal_execution_matches = (
        isinstance(internal_execution_id, str)
        and bool(internal_execution_id)
        and (
            worker_execution_id is None or worker_execution_id == internal_execution_id
        )
    )
    internally_confirmed_teardown = (
        internal_worker_teardown and internal_execution_matches and not pending_outcome
    )
    externally_confirmed_teardown = False
    if (
        pending_outcome
        and evidence_replaced_or_removed
        and not defers_worker_transition
    ) or (
        worker_evidence_present
        and worker_evidence_replaced_or_removed
        and not defers_worker_transition
        and not internally_confirmed_teardown
    ):
        required_snapshot_keys = {
            "status",
            "assignee",
            "metadata",
            "worker_pid",
            "started_at",
        }
        pending_matches_execution = all(
            pending is None
            or (
                isinstance(pending, dict)
                and pending.get("worker_execution_id") == worker_execution_id
            )
            for pending in (pending_transition, pending_timeout)
        )
        snapshot_is_full = (
            worker_teardown_snapshot is not None
            and required_snapshot_keys.issubset(worker_teardown_snapshot)
        )
        teardown_execution_id = (
            worker_execution_id
            if worker_teardown_done
            else current_meta.get("worker_execution_id")
        )
        exact_execution_matches = (
            isinstance(teardown_execution_id, str)
            and bool(teardown_execution_id)
            and current_meta.get("worker_execution_id") == teardown_execution_id
            and (
                worker_execution_id is None
                or worker_execution_id == teardown_execution_id
            )
        )
        externally_confirmed_teardown = (
            worker_teardown_done and snapshot_is_full and exact_execution_matches
        )
        if (
            (pending_outcome and evidence_replaced_or_removed)
            and not (externally_confirmed_teardown and pending_matches_execution)
        ) or (
            worker_evidence_present
            and worker_evidence_replaced_or_removed
            and not (externally_confirmed_teardown or internally_confirmed_teardown)
        ):
            raise WorkerTeardownUnconfirmed(
                f"Worker outcome for task {task_id} requires confirmed teardown "
                "of its current execution",
                task_id=task_id,
                pid=current_worker_pid,
                identity=current_meta.get("worker_process_identity"),
                db_path=database_path_for_connection(conn),
            )
    execution_guard = (
        (
            current_status,
            current_worker_pid,
            current_started_at,
            raw_meta,
            current_assignee,
        )
        if internal_worker_teardown
        else None
    )
    if worker_teardown_done:
        blocked_pending_matches_execution = (
            isinstance(worker_execution_id, str)
            and bool(worker_execution_id)
            and current_meta.get("worker_execution_id") == worker_execution_id
            and all(
                pending is None
                or (
                    isinstance(pending, dict)
                    and pending.get("worker_execution_id") == worker_execution_id
                )
                for pending in (pending_transition, pending_timeout)
            )
        )
        operator_supersedes_blocked_pending = (
            is_operator
            and current_status == "blocked"
            and target_status != "running"
            and worker_teardown_snapshot is not None
            and pending_outcome
            and blocked_pending_matches_execution
        )
        operator_supersedes_pending = (
            is_operator
            and target_status != "running"
            and pending_outcome
            and (current_status == "running" or operator_supersedes_blocked_pending)
        )
        if (
            worker_execution_id is None
            and pending_outcome
            and not operator_supersedes_pending
        ):
            raise WorkerTeardownUnconfirmed(
                f"Worker outcome for task {task_id} lacks its execution identity",
                task_id=task_id,
                pid=current_worker_pid,
                db_path=database_path_for_connection(conn),
            )
        if worker_execution_id is not None:
            if (
                not isinstance(worker_execution_id, str)
                or not worker_execution_id
                or (
                    current_status != "running"
                    and not operator_supersedes_pending
                    and not (externally_confirmed_teardown and not pending_outcome)
                )
                or current_meta.get("worker_execution_id") != worker_execution_id
                or (
                    pending_transition is not None
                    and (
                        not isinstance(pending_transition, dict)
                        or pending_transition.get("worker_execution_id")
                        != worker_execution_id
                    )
                )
                or (
                    pending_timeout is not None
                    and (
                        not isinstance(pending_timeout, dict)
                        or pending_timeout.get("worker_execution_id")
                        != worker_execution_id
                    )
                )
            ):
                raise WorkerTeardownUnconfirmed(
                    f"Worker outcome for task {task_id} no longer belongs to the current execution",
                    task_id=task_id,
                    pid=current_worker_pid,
                    db_path=database_path_for_connection(conn),
                )
            execution_guard = (
                current_status,
                current_worker_pid,
                current_started_at,
                raw_meta,
                current_assignee,
            )
        elif operator_supersedes_pending:
            execution_guard = (
                current_status,
                current_worker_pid,
                current_started_at,
                raw_meta,
                current_assignee,
            )
    if worker_teardown_snapshot is not None:
        execution_guard = (
            current_status,
            current_worker_pid,
            current_started_at,
            raw_meta,
            current_assignee,
        )
    # Check validity for automated system/agent actors. Reserved automation
    # names cannot gain operator override through caller classification.
    if not is_operator:
        allowed = VALID_TRANSITIONS.get(current_status, set())
        if target_status != current_status and target_status not in allowed:
            raise InvalidStateTransitionError(
                f"Cannot transition task '{task_id}' from '{current_status}' to '{target_status}'. "
                f"Allowed target states: {sorted(list(allowed))}"
            )
    is_exiting_running = current_status == "running" and target_status != "running"
    is_switching_worker_in_running = (
        current_status == "running"
        and target_status == "running"
        and (
            (target_assignee is not None and target_assignee != current_assignee)
            or (worker_pid is not None and worker_pid != current_worker_pid)
        )
    )
    deferred_worker_cleanup = False
    deferred_worker_identity: Mapping[str, Any] | None = None
    deferred_artifact_cleanup = False
    deferred_artifact_identity: Mapping[str, Any] | None = None
    if (
        is_exiting_running or is_switching_worker_in_running
    ) and not worker_teardown_done:
        try:
            teardown_meta = (
                json.loads(raw_meta or "{}")
                if isinstance(raw_meta, str)
                else dict(raw_meta or {})
            )
        except Exception:
            teardown_meta = {"unparsed_worker_metadata": raw_meta}
        worker_identity = teardown_meta.get("worker_process_identity")
        worker_block_candidate = (
            current_status == "running"
            and target_status == "blocked"
            and worker_execution_id is not None
        )
        worker_triage_candidate = (
            current_status == "running"
            and target_status == "triage"
            and actor == "zf-orchestrator"
        )
        if worker_triage_candidate and (
            current_assignee != "zf-orchestrator" or target_assignee != "human"
        ):
            raise WorkerTeardownUnconfirmed(
                f"Worker triage for task {task_id} must belong to the current "
                "zf-orchestrator execution and be assigned to human",
                task_id=task_id,
                pid=current_worker_pid,
                identity=worker_identity,
                db_path=database_path_for_connection(conn),
            )
        if worker_block_candidate or worker_triage_candidate:
            expected_execution_id = teardown_meta.get("worker_execution_id")
            if (
                not isinstance(worker_execution_id, str)
                or not worker_execution_id
                or worker_execution_id != expected_execution_id
            ):
                report_kind = "triage" if worker_triage_candidate else "block"
                raise WorkerTeardownUnconfirmed(
                    f"Worker {report_kind} for task {task_id} lacks its current execution identity",
                    task_id=task_id,
                    pid=current_worker_pid,
                    identity=worker_identity,
                    db_path=database_path_for_connection(conn),
                )
            pending_metadata_patch = (
                {
                    key: metadata_patch[key]
                    for key in ("blocked_reason", "blocked_reason_type")
                    if metadata_patch is not None and key in metadata_patch
                }
                if worker_block_candidate
                else {}
            )
            pending_transition = {
                "status": target_status,
                "blocked_reason": blocked_reason
                if target_status == "blocked"
                else None,
                "target_assignee": target_assignee,
                "metadata_patch": pending_metadata_patch,
                "actor": actor,
                "comment": comment,
                "worker_execution_id": worker_execution_id,
            }
            existing_pending = teardown_meta.get("pending_worker_transition")
            if existing_pending is not None and existing_pending != pending_transition:
                raise WorkerTeardownUnconfirmed(
                    f"Task {task_id} already has a different pending worker transition",
                    task_id=task_id,
                    pid=current_worker_pid,
                    identity=worker_identity,
                    db_path=database_path_for_connection(conn),
                )
            teardown_meta["pending_worker_transition"] = pending_transition
            now = int(time.time())
            if has_worker_pid_column:
                cursor.execute(
                    "UPDATE tasks SET metadata = ?, updated_at = ? "
                    "WHERE id = ? AND status IS ? AND assignee IS ? "
                    "AND worker_pid IS ? AND metadata IS ?",
                    (
                        json.dumps(teardown_meta),
                        now,
                        task_id,
                        current_status,
                        current_assignee,
                        current_worker_pid,
                        raw_meta,
                    ),
                )
            else:
                cursor.execute(
                    "UPDATE tasks SET metadata = ?, updated_at = ? "
                    "WHERE id = ? AND status IS ? AND assignee IS ? AND metadata IS ?",
                    (
                        json.dumps(teardown_meta),
                        now,
                        task_id,
                        current_status,
                        current_assignee,
                        raw_meta,
                    ),
                )
            if cursor.rowcount != 1:
                raise WorkerTeardownUnconfirmed(
                    f"Worker outcome for task {task_id} changed before its pending verdict could be persisted",
                    task_id=task_id,
                    pid=current_worker_pid,
                    identity=worker_identity,
                    db_path=database_path_for_connection(conn),
                )
            return {
                "id": task_id,
                "status": current_status,
                "prev_status": current_status,
                "assignee": current_assignee,
                "blocked_reason": current_blocked_reason,
                "worker_pid": current_worker_pid,
                "started_at": current_started_at,
                "metadata": teardown_meta,
                "updated_at": now,
                "pending_transition": True,
            }
        terminate_task_worker(
            task_id,
            current_worker_pid,
            db_path=database_path_for_connection(conn),
            identity=worker_identity,
            execution_id=teardown_meta.get("worker_execution_id"),
            defer_cleanup=True,
        )
        deferred_worker_cleanup = True
        deferred_worker_identity = worker_identity
    elif target_status != "running" and not worker_teardown_done:
        try:
            artifact_meta = (
                json.loads(raw_meta or "{}")
                if isinstance(raw_meta, str)
                else dict(raw_meta or {})
            )
        except Exception:
            artifact_meta = {}
        artifact_identity = artifact_meta.get("worker_process_identity")
        deferred_artifact_identity = (
            artifact_identity if isinstance(artifact_identity, Mapping) else None
        )
        deferred_artifact_cleanup = True
    # Phase 2: Metadata & Column Updates
    meta: dict[str, Any] = {}
    try:
        meta = (
            json.loads(raw_meta or "{}")
            if isinstance(raw_meta, str)
            else dict(raw_meta or {})
        )
    except Exception:
        meta = {}
    previous_worker_execution_id = meta.get("worker_execution_id")

    previous_triage_phase = meta.get("triage_phase")
    if metadata_patch:
        for key, value in metadata_patch.items():
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value

    if is_operator and not (
        is_egm_spec(current_meta) and not current_meta.get("approved_at")
    ):
        meta.pop("last_worker_failure", None)
        if target_status != "blocked" or not (
            metadata_patch and metadata_patch.get("permanently_blocked") is True
        ):
            meta.pop("permanently_blocked", None)
        meta.pop("worker_failure_retries", None)
        meta.pop("spawn_failure_retries", None)
        meta.pop("last_spawn_failure", None)
        meta.pop("spawn_failure_origin", None)
        meta.pop("conflict_retries", None)
        meta.pop("precommit_retries", None)
        if target_status != "blocked":
            meta.pop("blocked_reason", None)
            meta.pop("blocked_reason_type", None)

    now = int(time.time())
    retired_terminal_cleanup = (
        is_operator
        and current_status != target_status
        and (current_status == "done" or target_status == "todo")
        and _take_legacy_review_cap_checkout(meta, now=now)
    )
    if current_status == "done" and target_status != "done":
        meta.pop("manual_close_renewal_pr", None)
        retired_terminal_cleanup |= take_terminal_checkout_cleanup(
            meta, previous_metadata=current_meta
        )

    if target_status == "todo":
        meta.pop("awaiting_pr", None)
        meta.pop("close_pr", None)
        meta.pop("awaiting_interview", None)
        meta.pop("reply_interview", None)
    if target_status != "running" or worker_pid is None:
        meta.pop("worker_execution_id", None)
        meta.pop("builder_completion_reported", None)
        meta.pop("worker_process_identity", None)
        meta.pop("pending_worker_transition", None)
        meta.pop("pending_worker_timeout", None)
    elif previous_worker_execution_id != meta.get("worker_execution_id"):
        meta.pop("builder_completion_reported", None)
        meta.pop("pending_worker_transition", None)
        meta.pop("pending_worker_timeout", None)

    requested_reason = blocked_reason
    patch_reason = (metadata_patch or {}).get("blocked_reason")
    if (
        requested_reason is None
        and isinstance(patch_reason, str)
        and patch_reason != current_meta.get("blocked_reason")
    ):
        requested_reason = patch_reason
    new_blocked_reason = resolve_block_reason(
        current_status, current_blocked_reason, target_status, requested_reason
    )
    if target_status == "blocked":
        if keeps_block_reason(current_status, target_status, requested_reason):
            # The legacy column and metadata can disagree; keep each as stored.
            if "blocked_reason" in current_meta:
                meta["blocked_reason"] = current_meta["blocked_reason"]
            else:
                meta.pop("blocked_reason", None)
        elif new_blocked_reason is None:
            meta.pop("blocked_reason", None)
            if current_status != "blocked" and "blocked_reason_type" not in (
                metadata_patch or {}
            ):
                meta.pop("blocked_reason_type", None)
        else:
            meta["blocked_reason"] = new_blocked_reason
    else:
        if current_status == "blocked":
            meta.pop("worker_failure_retries", None)
            meta.pop("spawn_failure_retries", None)
            meta.pop("last_spawn_failure", None)
            meta.pop("last_worker_failure", None)
            meta.pop("permanently_blocked", None)
        if meta.get("triage_phase") == "recovery":
            was_in_recovery = current_meta.get("triage_phase") == "recovery"
            legacy_reason = (
                current_meta.get("blocked_reason")
                if was_in_recovery and current_status != "blocked"
                else None
            )
            if isinstance(legacy_reason, str) and legacy_reason:
                # Legacy active diagnoses are newer than any saved summary.
                meta["failure_summary"] = legacy_reason
            else:
                summary = blocked_reason or meta.get("blocked_reason")
                if isinstance(summary, str) and summary:
                    if was_in_recovery:
                        meta.setdefault("failure_summary", summary)
                    else:
                        meta["failure_summary"] = summary
        meta.pop("blocked_reason", None)
        meta.pop("blocked_reason_type", None)

    if is_exiting_running:
        new_worker_pid = None
        new_started_at = None
        meta.pop("worker_pid", None)
        meta.pop("session_id", None)
        meta.pop("started_at", None)
    elif target_status == "running":
        new_worker_pid = worker_pid
        new_started_at = started_at
        if new_worker_pid is not None:
            meta["worker_pid"] = new_worker_pid
        else:
            meta.pop("worker_pid", None)
            meta.pop("session_id", None)
        if new_started_at is not None:
            meta["started_at"] = new_started_at
        else:
            meta.pop("started_at", None)
    else:
        new_worker_pid = None
        new_started_at = None
        meta.pop("worker_pid", None)
        meta.pop("session_id", None)
        meta.pop("started_at", None)

    new_assignee = resolve_status_assignee(
        target_status,
        current_assignee=current_assignee,
        target_assignee=target_assignee,
        blocked_reason_type=meta.get("blocked_reason_type"),
        triage_phase=meta.get("triage_phase"),
    )
    leaving_review_park = (
        current_status != "blocked"
        or target_status != "blocked"
        or new_blocked_reason != current_blocked_reason
        or worker_evidence_replaced_or_removed
        or current_assignee != "human"
        or new_assignee != "human"
        or meta.get("blocked_reason_type") != current_meta.get("blocked_reason_type")
        or (
            current_meta.get("blocked_reason_type") != "approved"
            and current_meta.get("review_cap_reached")
            and not meta.get("review_cap_reached")
        )
    )
    spawn_route_changed = (
        new_assignee != current_assignee
        or previous_triage_phase != meta.get("triage_phase")
        or (
            current_status not in ("running", "blocked")
            and target_status not in ("running", "blocked")
            and current_status != target_status
        )
    )
    if spawn_route_changed and not (
        actor == "dispatcher"
        and metadata_patch
        and "spawn_failure_retries" in metadata_patch
    ):
        meta.pop("spawn_failure_retries", None)
        meta.pop("last_spawn_failure", None)
        meta.pop("spawn_failure_origin", None)
    if target_status != "todo" or new_assignee != "zf-reviewer":
        meta.pop("reviewer_orphan_recovered", None)
    if new_assignee == "zf-reviewer" and (
        target_status == "running"
        or (
            target_status == "todo"
            and (is_operator or current_assignee != "zf-reviewer")
        )
    ):
        # A new review supersedes a queued handoff to the builder, not the
        # record of comments already accepted.
        meta.pop("pending_review_builder_route", None)
    if target_status == "todo" and new_assignee == "zf-builder":
        meta.pop("awaiting_approval", None)
        if meta.get("triage_phase") in (
            "elephant_drafting",
            "goldfish_auditing",
            "human_approval",
            "recovery",
        ):
            meta.pop("triage_phase", None)
    elif target_status == "blocked" and meta.get("triage_phase") == "recovery":
        meta.pop("triage_phase", None)
        spawn_budget_park = (
            actor == "dispatcher"
            and str(blocked_reason or meta.get("blocked_reason") or "").startswith(
                "Deterministic worker spawn failure after "
            )
            and isinstance(metadata_patch, dict)
            and isinstance(metadata_patch.get("last_spawn_failure"), dict)
        )
        if not spawn_budget_park:
            meta["orchestrator_recovery_count"] = max(
                1, int(meta.get("orchestrator_recovery_count", 0))
            )
    if finalize_worker_session:
        stopped_pid = _identity_pid(current_meta.get("worker_process_identity"))
        if is_operator and (not externally_confirmed_teardown or stopped_pid is None):
            raise WorkerTeardownUnconfirmed(
                f"Worker session for task {task_id} requires exact teardown proof",
                task_id=task_id,
                pid=current_worker_pid,
                db_path=database_path_for_connection(conn),
            )
        sessions = meta.get("sessions")
        spawning_at = current_meta.get("spawning_at")
        if (
            externally_confirmed_teardown
            and current_status == "running"
            and target_status == "blocked"
            and current_assignee == actor == "zf-builder"
            and isinstance(pending_transition, dict)
            and pending_transition.get("actor") == actor
            and pending_transition.get("status") == target_status
            and meta.get("blocked_reason_type") == "changes-requested"
            and type(spawning_at) is int
            and current_started_at is None
            and current_meta.get("started_at") is None
            and current_meta.get("session_id") is None
            and type(current_worker_pid) is int
            and current_worker_pid == current_meta.get("worker_pid")
            and current_worker_pid
            == _identity_pid(current_meta.get("worker_process_identity"))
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
        ):
            # Recovery bound this pre-attachment verdict to the stopped worker,
            # but attachment never wrote session history or a start time.
            if sessions is None:
                sessions = meta["sessions"] = []
            sessions.append(
                {
                    "session_id": None,
                    "agent": current_assignee,
                    "status": "finished",
                    "started_at": None,
                    "ended_at": now,
                    "pid": current_worker_pid,
                    "worker_execution_id": worker_execution_id,
                }
            )
            meta.pop("spawning_at", None)
            meta.pop("worker_teardown_unconfirmed", None)
        if isinstance(sessions, list):
            for session in sessions:
                if isinstance(session, dict) and session.get("status") == "ongoing":
                    if is_operator and (
                        session.get("pid") != stopped_pid
                        or session.get("worker_execution_id")
                        not in (None, worker_execution_id)
                        or session.get("started_at") != current_started_at
                        or session.get("session_id") != current_meta.get("session_id")
                    ):
                        continue
                    session["status"] = "aborted" if is_operator else "finished"
                    if not session.get("ended_at"):
                        session["ended_at"] = now

    park_cleanup_changed, retired_park_cleanup = (
        take_review_park_cleanup(meta) if leaving_review_park else (False, False)
    )
    retired_park_fix = leaving_review_park and take_pending_review_park_fix(
        meta, now=now, hold_pr=target_status == "blocked" and new_assignee == "human"
    )
    final_guard = execution_guard
    guarded_cleanup = (
        park_cleanup_changed or retired_terminal_cleanup or retired_park_fix
    )
    if final_guard is None and (expected_assignee is not None or guarded_cleanup):
        final_guard = (
            current_status,
            current_worker_pid,
            current_started_at,
            raw_meta,
            current_assignee,
        )
    where = "id = ?"
    where_params: list[Any] = [task_id]
    if final_guard is not None:
        (
            guarded_status,
            guarded_pid,
            guarded_started_at,
            guarded_metadata,
            guarded_assignee,
        ) = final_guard
        if has_worker_pid_column:
            where = (
                "id = ? AND status IS ? AND worker_pid IS ? "
                "AND started_at IS ? AND metadata IS ? AND blocked_reason IS ?"
            )
            where_params = [
                task_id,
                guarded_status,
                guarded_pid,
                guarded_started_at,
                guarded_metadata,
                current_blocked_reason,
            ]
        else:
            where = "id = ? AND status IS ? AND metadata IS ?"
            where_params = [task_id, guarded_status, guarded_metadata]
        if (
            worker_teardown_snapshot is not None
            or expected_assignee is not None
            or guarded_cleanup
        ):
            where += " AND assignee IS ?"
            where_params.append(
                expected_assignee if expected_assignee is not None else guarded_assignee
            )
    if final_guard is not None and not has_worker_pid_column:
        cursor.execute(
            "UPDATE tasks SET status = ?, assignee = ?, metadata = ?, updated_at = ? "
            "WHERE " + where,
            [target_status, new_assignee, json.dumps(meta), now, *where_params],
        )
    else:
        cursor.execute(
            "UPDATE tasks "
            "SET status = ?, assignee = ?, blocked_reason = ?, worker_pid = ?, "
            "started_at = ?, metadata = ?, updated_at = ? WHERE " + where,
            [
                target_status,
                new_assignee,
                new_blocked_reason,
                new_worker_pid,
                new_started_at,
                json.dumps(meta),
                now,
                *where_params,
            ],
        )
    if cursor.rowcount != 1:
        if final_guard is not None:
            raise WorkerTeardownUnconfirmed(
                f"Worker outcome for task {task_id} changed before it could be applied",
                task_id=task_id,
                pid=guarded_pid,
                db_path=database_path_for_connection(conn),
            )
        raise ValueError(f"Task '{task_id}' disappeared before its transition")
    if retired_park_cleanup:
        record_review_park_cleanup_retirement(cursor, task_id, actor=actor, now=now)
    if retired_terminal_cleanup:
        record_terminal_checkout_cleanup_retirement(
            cursor, task_id, actor=actor, now=now
        )
    if retired_park_fix:
        record_pending_review_park_fix_retirement(cursor, task_id, actor=actor, now=now)

    cursor.execute(
        """
        INSERT INTO task_activity (task_id, actor, action, details, created_at)
        VALUES (?, ?, 'status_change', ?, ?)
        """,
        (
            task_id,
            actor,
            f"{current_status} -> {target_status}",
            now,
        ),
    )
    record_block_reason_change(
        cursor,
        task_id,
        actor=actor,
        now=now,
        previous_status=current_status,
        previous_reason=current_blocked_reason,
        next_status=target_status,
        next_reason=new_blocked_reason,
        explicit_block=is_operator and blocked_reason is not None,
    )

    if comment:
        cursor.execute(
            """
            INSERT INTO task_comments (task_id, author, body, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                task_id,
                actor,
                comment,
                now,
            ),
        )

    if not caller_managed_transaction:
        conn.commit()
        if deferred_worker_cleanup:
            cleanup_stopped_task_worker(
                task_id,
                current_worker_pid,
                cursor=cursor,
                identity=deferred_worker_identity,
                execution_id=teardown_meta.get("worker_execution_id"),
            )
        elif deferred_artifact_cleanup:
            cleanup_process_artifacts(
                task_id,
                identity=deferred_artifact_identity,
                db_path=database_path_for_connection(conn),
            )

    return {
        "id": task_id,
        "status": target_status,
        "prev_status": current_status,
        "assignee": new_assignee,
        "blocked_reason": new_blocked_reason,
        "worker_pid": new_worker_pid,
        "started_at": new_started_at,
        "metadata": meta,
        "updated_at": now,
    }
