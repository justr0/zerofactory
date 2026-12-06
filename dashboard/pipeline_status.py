"""Read-only status projection shared by the task API representations."""

import json
import re
import sqlite3
from pathlib import Path
from time import time
from typing import Any

from dispatcher import process_manager as pm
from dispatcher.pipeline_observation import approved_park, digest, packaging_active
from dispatcher.reaper import _valid_worker_identity

AGENT_STAGES = {
    "building": ("Queued for implementation", "Implementing"),
    "review": ("Review queued", "Reviewing PR"),
    "grill": ("Interview preparation queued", "Preparing interview"),
    "spec_draft": ("Spec drafting queued", "Drafting specification"),
    "spec_audit": ("Spec audit queued", "Auditing specification"),
    "recovery": ("Recovery queued", "Diagnosing failure"),
}
RUNTIME_TTL = 15
STOP_FLAGS = (
    "pending_worker_transition",
    "pending_worker_timeout",
    "reviewer_handoff_worker_stop_unconfirmed",
    "worker_teardown_unconfirmed",
)
INSPECT = "Inspect the task activity."
TERMINAL_OUTCOMES = {
    "merged": ("merged", "Merged"),
    "automerged": ("merged", "Merged"),
    "closed": ("pr_closed", "PR closed"),
    "completed_no_diff": ("no_changes", "Completed without changes"),
}

# Audit IDs distinguish successive transitions even within the same second.
LIFECYCLE_ACTIONS_SQL = """
    ('status_change', 'move', 'manual_done', 'recover_task',
     'triage_dispatched', 'triage_split', 'approve_spec', 'reject_spec')
"""
TERMINAL_ACTIVITY_ID_SQL = f"""
    SELECT MAX(id) FROM task_activity WHERE task_id = t.id AND (
        (actor = 'dispatcher' AND action IN ('merged', 'automerged', 'closed', 'completed_no_diff'))
        OR action IN {LIFECYCLE_ACTIONS_SQL}
    )
"""


def execution_id(task: dict) -> str | None:
    meta = task.get("metadata")
    value = meta.get("worker_execution_id") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value else None


def _build_route(task: dict, events: list[dict]) -> str | None:
    if not events:
        return None
    candidate = events[0]
    if task.get("status") == "running":
        # A route applies to the first worker attached after it. The start
        # audit has no execution ID, so bind it to the confirmed worker's
        # attachment time, assignee and PID as emitted by the scheduler.
        pid, assignee = task.get("worker_pid"), task.get("assignee")
        if (
            len(events) < 2
            or candidate.get("actor") != "dispatcher"
            or candidate.get("action") != "start"
            or candidate.get("created_at") != task.get("started_at")
            or not (candidate.get("details") or "").startswith(
                (
                    f"Agent {assignee} dispatched to work on task (PID: {pid},",
                    f"Agent {assignee} spawned as PID {pid};",
                )
            )
        ):
            return None
        candidate = events[1]
    return candidate.get("action") if candidate.get("actor") == "dispatcher" else None


def project(
    task: dict,
    events: list[dict],
    now: float,
    *,
    worker=False,
    packaging=False,
    pr_details: str | None = None,
) -> dict:
    """Classify current facts, never an assignee, session heuristic or PR link alone."""
    stage, status = task.get("stage"), task.get("status")
    stage = stage if isinstance(stage, str) else ""
    meta = task.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    latest = events[0] if events else {}
    action = latest.get("action") if latest.get("actor") == "dispatcher" else None
    parents = task.get("blocking_parent_count", 0)
    precommit, package_error = (
        isinstance(meta.get(key), str) and bool(meta[key].strip())
        for key in ("last_precommit_error", "last_packaging_error")
    )
    held = any(meta.get(flag) is not None for flag in STOP_FLAGS)

    def result(
        key, label, reason=None, next_action=None, activity=None, sid=None, expires=None
    ):
        return dict(
            key=key,
            label=label,
            reason=reason,
            next_action=next_action,
            activity=activity,
            active_session_id=sid,
            valid_until=expires,
        )

    if stage == "done":
        key, label = TERMINAL_OUTCOMES.get(action, ("done", "Done"))
        return result(key, label)
    if stage in ("blocked", "awaiting_merge"):
        kind = meta.get("blocked_reason_type")
        reason = task.get("blocked_reason")
        if (
            latest.get("review_cap_current")
            and meta.get("review_cap_reached")
            and status == "blocked"
            and task.get("assignee") == "human"
            and kind == "human-gate"
            and isinstance(reason, str)
            and reason.startswith(("Review cap reached (", "Review cap reached; "))
        ):
            return result(
                "review_cap",
                "Review cap",
                "The review limit was reached.",
                "Review the PR feedback and decide how to proceed.",
            )
        if approved_park(task):
            if pr_details is not None:
                try:
                    fact = json.loads(pr_details)
                    observed = fact["observed"]
                    valid = (
                        fact["version"] == 1
                        and fact["park"] == digest(task)
                        and type(observed) is int
                        and observed <= now < observed + 90
                        and isinstance(fact["node"], str)
                        and 0 < len(fact["node"]) <= 128
                        and re.fullmatch(r"[a-fA-F0-9]{40}", fact["head"])
                    )
                    if valid and fact["result"] == "manual":
                        return result(
                            "waiting_for_merge",
                            "Waiting for Merge",
                            next_action="Verify the PR on GitHub, then merge if it isn’t already queued.",
                            expires=observed + 90,
                        )
                    if valid and fact["result"] == "queue":
                        return result(
                            "github_queue",
                            "Queued for GitHub merge",
                            next_action="Check the GitHub merge queue or auto-merge request.",
                            expires=observed + 90,
                        )
                    if valid and fact["result"] == "blocked":
                        return result(
                            "merge_blocked",
                            "Approved · merge blocked",
                            "GitHub reported a merge hold.",
                            "Check the PR on GitHub.",
                            expires=observed + 90,
                        )
                except (KeyError, TypeError, ValueError):
                    pass
            return result(
                "approved", "Approved · check PR", next_action="Check the PR on GitHub."
            )
        if held:
            return result(
                "blocked",
                "Blocked",
                "The worker stop or transition is unconfirmed.",
                INSPECT,
            )
        if kind == "changes-requested":
            return result(
                "changes_requested",
                "Changes requested",
                next_action="Review the PR feedback.",
            )
        # Failure handlers append their diagnostic after the dispatcher records
        # the park's exact reason. A later re-park audit can expire first after
        # a clock rollback, so the diagnostic alone does not explain this row.
        failure_action = (
            action
            if status == "blocked"
            and len(events) > 1
            and events[1].get("matches_dispatcher_block_reason")
            else None
        )
        conflict_park = failure_action in (
            "conflict_unverifiable",
            "merge_conflict",
            "merge_conflict_failed",
            "pr_conflict_failed",
        )
        if kind == "human-gate" or meta.get("operator_pr_hold"):
            return result(
                "human_gate",
                "Human action required",
                "Conflict resolution needs attention."
                if conflict_park
                else "This task is parked for human attention.",
                INSPECT,
            )
        if conflict_park:
            return result(
                "conflict",
                "Merge conflict",
                "Conflict resolution needs attention.",
                INSPECT,
            )
        if failure_action == "precommit_failed" and (
            latest.get("details") or ""
        ).endswith(". Moved to blocked for inspection."):
            return result(
                "packaging_failed",
                "Packaging failed",
                "Precommit checks failed.",
                INSPECT,
            )
        if failure_action == "packaging_failed":
            return result(
                "packaging_failed", "Packaging failed", "PR packaging failed.", INSPECT
            )
        if kind == "stuck" or meta.get("permanently_blocked"):
            return result("blocked", "Blocked", "The task could not proceed.", INSPECT)
        if parents and kind != "approved":
            return result(
                "dependencies",
                "Waiting on dependencies",
                next_action="Inspect the linked blocking tasks.",
            )
        if stage == "awaiting_merge":
            return result(
                "human_gate",
                "Human action required",
                "This task is parked for human attention.",
                INSPECT,
            )
        return result("blocked", "Blocked", next_action=INSPECT)
    if stage == "packaging" and status == "running":
        reason = (
            "Precommit checks failed."
            if precommit
            else "A packaging attempt failed."
            if package_error
            else None
        )
        if held:
            return result(
                "awaiting_packaging",
                "Awaiting packaging",
                "The worker stop or transition is unconfirmed.",
                INSPECT,
            )
        if meta.get("reviewer_handoff_pending") is True:
            return result(
                "reviewer_handoff",
                "Reviewer handoff pending",
                next_action=INSPECT,
            )
        if packaging:
            return result(
                "packaging_active",
                "Retrying packaging" if reason else "Packaging in progress",
                reason,
                activity="dispatcher",
                expires=int(now) + RUNTIME_TTL,
            )
        retries = meta.get("packaging_retries")
        if (
            package_error
            and not precommit
            and type(retries) is int
            and 1 <= retries <= 2
            and action == "pipeline_packaging_retry"
            and latest.get("details") == digest(task)
            and task.get("workspace_path")
            and "pending_checkout_add" not in meta
            and not (meta.get("permanently_blocked") or meta.get("operator_pr_hold"))
        ):
            return result("packaging_retry", "Packaging retry queued", reason)
        if reason:
            return result("packaging_failed", "Packaging failed", reason, INSPECT)
        return result("awaiting_packaging", "Awaiting packaging")
    if stage in AGENT_STAGES:
        queued, active = AGENT_STAGES[stage]
        if status == "running" and (not worker or held):
            return result(
                "worker_unconfirmed", "No active worker confirmed", next_action=INSPECT
            )
        if status != "running" and parents:
            return result(
                "dependencies",
                "Waiting on dependencies",
                next_action="Inspect the linked blocking tasks.",
            )
        if (
            stage == "review"
            and status == "todo"
            and meta.get("reviewer_orphan_recovered") is True
        ):
            return result(
                "verdict_pending",
                "Waiting for PR verdict",
                next_action="Check the PR on GitHub.",
            )
        reason = None
        if stage == "building" and (status == "todo" or worker):
            routed = _build_route(task, events)
            if (
                routed == "precommit_failed_retry"
                and precommit
                and meta.get("precommit_retries")
            ):
                queued, active, reason = (
                    "Precommit fixes queued",
                    "Implementing fixes",
                    "Precommit checks failed.",
                )
            elif routed == "changes_requested" and task.get("pr_url"):
                queued, active, reason = (
                    "Changes requested",
                    "Implementing fixes",
                    "PR review requested changes.",
                )
        if worker and status == "running":
            return result(
                stage + "_active",
                active,
                reason,
                activity="worker",
                sid=attached_session(task, meta),
                expires=int(now) + RUNTIME_TTL,
            )
        return result(stage + "_queued", queued, reason)
    key, label, next_action = {
        "triage": ("triage", "Triage", "Start Grill Me or Run EGM Spec."),
        "interview": ("interview", "Waiting for your answer", "Answer the interview."),
        "spec_approval": (
            "spec_approval",
            "Waiting for spec approval",
            "Review the specification.",
        ),
    }.get(stage, ("unknown", "Status unconfirmed", INSPECT))
    return result(key, label, next_action=next_action)


def attached_session(task: dict, meta: dict) -> str | None:
    sessions = meta.get("sessions")
    if not isinstance(sessions, list):
        return None
    current = [
        s
        for s in sessions
        if isinstance(s, dict)
        and s.get("status") == "ongoing"
        and s.get("pid") == task.get("worker_pid")
        and s.get("started_at") == task.get("started_at")
    ]
    sid = current[0].get("session_id") if len(current) == 1 else None
    return (
        sid
        if isinstance(sid, str)
        and sid
        and sum(isinstance(s, dict) and s.get("session_id") == sid for s in sessions)
        == 1
        else None
    )


def worker_active(task: dict, db_path: Path) -> bool:
    if task.get("status") != "running" or task.get("stage") not in AGENT_STAGES:
        return False
    meta, pid, started = (
        task.get("metadata"),
        task.get("worker_pid"),
        task.get("started_at"),
    )
    if (
        not isinstance(meta, dict)
        or type(pid) is not int
        or pid <= 1
        or type(started) is not int
        or started <= 0
        or pid != meta.get("worker_pid")
        or started != meta.get("started_at")
        or any(meta.get(flag) is not None for flag in STOP_FLAGS)
    ):
        return False
    execution = execution_id(task)
    identity = _valid_worker_identity(meta.get("worker_process_identity"), pid, db_path)
    if not identity or not execution:
        return False
    task_id = task["id"]
    if not re.fullmatch(r"[\w.-]+", task_id) or task_id in (".", ".."):
        return False
    try:
        prefix = pm._identity_artifact_prefix(task_id, identity, db_path)
        if prefix is None:
            return False
        try:
            Path(f"{prefix}.exit").lstat()
        except FileNotFoundError:
            pass
        else:
            return False
        root, directory = pm._stop_marker_locations(db_path)
        if any(p.is_symlink() or pm._is_junction(p) for p in (root, directory)):
            return False
        marker_hash = pm._task_marker_hash(task_id)
        stops = pm._read_marker_record(
            directory / f"task-{marker_hash}.stop", marker_hash
        )
        if any(
            s.get("execution_id") == execution or s["pid"] == pid for s in stops or ()
        ):
            return False
        if pm.IS_WINDOWS:
            return pm.observe_windows_worker(pid, identity)
        fields = pm._identity_fields(identity)
        if (
            not fields
            or pm._kernel_boot_id() != fields[3]
            or pm._pid_namespace_identity(pid) != pm._identity_pid_namespace(identity)
        ):
            return False
        expected = (fields[2], fields[1], fields[1])

        def attached():
            current = pm._proc_stat(pid)
            return (
                isinstance(current, tuple)
                and current[0] == expected
                and current[1] not in (b"Z", b"X", b"x")
            )

        if not attached():
            return False
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        return (
            f"{pm._WORKER_GROUP_TOKEN_ENV}={fields[4]}".encode() in env
            and f"ZEROFACTORY_WORKER_EXECUTION_ID={execution}".encode() in env
            and attached()
        )
    except (OSError, ValueError, pm.StopMarkerError):
        return False


def read_facts(
    cursor: sqlite3.Cursor, tasks: list[dict]
) -> tuple[dict, set, int | None, dict[str, str]]:
    """Read bounded activity and batched dependency, quarantine and PR facts."""
    if not tasks:
        return {}, set(), None, {}
    ids = {task["id"]: task for task in tasks}
    placeholders = ",".join("?" for _ in ids)
    for task in tasks:
        task["blocking_parent_count"] = 0
    for row in cursor.execute(
        f"""
        SELECT l.child_id, COUNT(*) FROM task_links l JOIN tasks p ON p.id = l.parent_id
        WHERE l.child_id IN ({placeholders}) AND p.status != 'done'
        AND (l.link_type = 'blocks' OR l.link_type IS NULL) GROUP BY l.child_id
    """,
        tuple(ids),
    ):
        ids[row[0]]["blocking_parent_count"] = row[1]
    events: dict[str, list[dict[str, Any]]] = {}
    transition_stages = ("building", "blocked", "awaiting_merge")
    task_local_stages = (*transition_stages, "done")
    tail = cursor.execute(
        "SELECT id, task_id, actor, action, substr(details, 1, 1024) AS details FROM task_activity ORDER BY id DESC LIMIT 512"
    ).fetchall()
    for row in tail:
        task = ids.get(row["task_id"])
        if task is not None and task["stage"] not in task_local_stages:
            events.setdefault(row["task_id"], []).append(dict(row))
    # Keep the global tail for the active-attempt fence. Retry proof instead
    # needs the latest audit for this task, which may be outside that tail.
    packaging_ids = tuple(
        task_id
        for task_id, task in ids.items()
        if task["stage"] == "packaging" and task_id not in events
    )
    if packaging_ids:
        packaging_placeholders = ",".join("?" for _ in packaging_ids)
        for row in cursor.execute(
            f"""
            SELECT a.id, a.task_id, a.actor, a.action, substr(a.details, 1, 1024) AS details
            FROM tasks t JOIN task_activity a ON a.id = (
                SELECT MAX(id) FROM task_activity WHERE task_id = t.id
            )
            WHERE t.id IN ({packaging_placeholders})
            """,
            packaging_ids,
        ):
            events[row["task_id"]] = [dict(row)]
    # Look past unrelated traffic and commentary, not later parks, ownership
    # changes or lifecycle transitions. A block uses the newest relevant row;
    # a build can use one more row for the route before its attached start.
    # Only explicitly ownership-preserving PATCH audits can be skipped. Legacy
    # updates can hide checkout changes even if the text looks safe.
    # A flag can outlive the park and its audit history. Require a retained
    # cap entry and the dispatcher-authored reason (which arbitration may
    # update); an exact operator replay is not a new park.
    transition_ids = tuple(
        task_id for task_id, task in ids.items() if task["stage"] in transition_stages
    )
    if transition_ids:
        transition_placeholders = ",".join("?" for _ in transition_ids)
        for row in cursor.execute(
            f"""
            SELECT a.id, a.task_id, a.actor, a.action, a.created_at,
                   substr(a.details, 1, 1024) AS details,
                   CASE WHEN a.action = 'blocked' AND a.actor = 'dispatcher'
                        THEN a.details = t.blocked_reason
                   END AS matches_dispatcher_block_reason,
                   CASE WHEN cap.id IS NOT NULL THEN t.blocked_reason = (
                       SELECT details FROM task_activity WHERE task_id = t.id
                       AND actor = 'dispatcher' AND action = 'blocked'
                       ORDER BY id DESC LIMIT 1
                   ) AND NOT EXISTS (
                       SELECT 1 FROM task_activity b WHERE b.task_id = t.id AND b.id > cap.id
                       AND (
                           b.action IN {LIFECYCLE_ACTIONS_SQL}
                           OR (b.action = 'update' AND b.details LIKE '%checkout ownership changed%')
                           OR (b.action = 'blocked' AND b.actor IS NOT 'dispatcher'
                               AND b.details IS NOT (
                                   SELECT details FROM task_activity WHERE task_id = t.id
                                   AND action = 'blocked' AND id < b.id ORDER BY id DESC LIMIT 1
                               ))
                       )
                   ) END AS review_cap_current
            FROM tasks t LEFT JOIN task_activity cap ON t.status = 'blocked'
                AND t.assignee = 'human'
                AND json_extract(CASE WHEN json_valid(t.metadata) THEN t.metadata END,
                                 '$.review_cap_reached')
                AND cap.id = (
                    SELECT MAX(id) FROM task_activity WHERE task_id = t.id
                    AND actor = 'dispatcher' AND action = 'review_cap_reached'
                )
            JOIN task_activity a ON a.id IN (
                SELECT id FROM task_activity WHERE task_id = t.id AND (
                    (actor = 'dispatcher' AND action NOT IN ('comment', 'review_comment')
                        AND (action <> 'worktree_provisioned' OR t.status = 'blocked'))
                    OR action IN {LIFECYCLE_ACTIONS_SQL}
                    OR action IN ('update', 'session_aborted', 'review_builder_route_retired')
                    OR (t.status = 'blocked' AND action = 'blocked')
                )
                AND NOT (action = 'update' AND COALESCE(details, '') IN (
                    'title updated; checkout ownership unchanged',
                    'description updated; checkout ownership unchanged',
                    'title updated; description updated; checkout ownership unchanged'
                ))
                ORDER BY id DESC LIMIT 2
            )
            WHERE t.id IN ({transition_placeholders}) ORDER BY a.id DESC
            """,
            transition_ids,
        ):
            events.setdefault(row["task_id"], []).append(dict(row))
    done_ids = tuple(
        task_id for task_id, task in ids.items() if task["stage"] == "done"
    )
    if done_ids:
        # Terminal writers stamp the row and outcome together. Later edits can
        # advance updated_at, but an outcome newer than the row is not proof
        # of this completion: a clock rollback can leave it after newer audit
        # IDs were pruned. Apply the check after selecting the last audit by ID.
        done_placeholders = ",".join("?" for _ in done_ids)
        for row in cursor.execute(
            f"""
            SELECT a.id, a.task_id, a.actor, a.action
            FROM tasks t JOIN task_activity a ON a.id = ({TERMINAL_ACTIVITY_ID_SQL})
            WHERE t.id IN ({done_placeholders}) AND a.created_at <= t.updated_at
            """,
            done_ids,
        ):
            events[row["task_id"]] = [dict(row)]
    try:
        stopped = {
            (r[0], r[1])
            for r in cursor.execute(
                f"SELECT task_id, worker_execution_id FROM superseded_worker_stops WHERE task_id IN ({placeholders})",
                tuple(ids),
            )
        }
    except sqlite3.Error:
        stopped = {(task["id"], execution_id(task)) for task in tasks}
    # Check for invalidating audit activity even beyond the bounded tail.
    pr_details = dict(
        cursor.execute(
            "SELECT o.task_id, o.details FROM task_pr_observations o "
            f"WHERE o.task_id IN ({placeholders}) AND NOT EXISTS ("
            "SELECT 1 FROM task_activity a WHERE a.task_id = o.task_id "
            "AND a.id > o.audit_watermark)",
            tuple(ids),
        )
    )
    return events, stopped, tail[-1]["id"] if len(tail) == 512 else None, pr_details


def apply_status(tasks: list[dict], facts: tuple, db_path: Path) -> None:
    events, stopped, floor, pr_details = facts
    now = time()
    for task in tasks:
        task_id = task["id"]
        execution = execution_id(task)
        history = events.get(task_id, [])
        task["pipeline_status"] = project(
            task,
            history,
            now,
            worker=(task_id, execution) not in stopped and worker_active(task, db_path),
            packaging=task["stage"] == "packaging"
            and packaging_active(task, db_path, history, floor),
            pr_details=pr_details.get(task_id),
        )
