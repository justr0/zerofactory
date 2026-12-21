"""Read-only status projection shared by the task API representations."""

import json
import re
import sqlite3
from itertools import chain
from pathlib import Path
from time import time

# Use the embedded plugin's dispatcher and registry when loaded as a package.
if "." in __package__:
    from ..dispatcher import process_manager as pm
    from ..dispatcher.native_lane import native_facts
    from ..dispatcher.pipeline_observation import (
        _attempt_dir,
        _private_dir,
        _read_packaging_attempt,
        _read_pointer,
        approved_park,
        digest,
        packaging_active,
    )
    from ..dispatcher.reaper import _valid_worker_identity
    from ..paths import _PENDING_PRECOMMIT_FAILURE
else:
    from dispatcher import process_manager as pm
    from dispatcher.native_lane import native_facts
    from dispatcher.pipeline_observation import (
        _attempt_dir,
        _private_dir,
        _read_packaging_attempt,
        _read_pointer,
        approved_park,
        digest,
        packaging_active,
    )
    from dispatcher.reaper import _valid_worker_identity
    from paths import _PENDING_PRECOMMIT_FAILURE

AGENT_STAGES = {
    "building": ("Queued for implementation", "Implementing"),
    "review": ("Review queued", "Reviewing PR"),
    "grill": ("Interview preparation queued", "Preparing interview"),
    "spec_draft": ("Spec drafting queued", "Drafting specification"),
    "spec_audit": ("Spec audit queued", "Auditing specification"),
    "recovery": ("Recovery queued", "Diagnosing failure"),
}
_NATIVE_LABELS = {
    "queued": "Native build queued",
    "starting": "Native execution reserved",
    "running": "Native execution reserved",
    "packaged": "Native package ready for review",
    "held": "Native execution held",
    "cancelled": "Native execution cancelled",
}
_NATIVE_HOLD_REASONS = {
    "native_previous_boot": "This execution was bound to a previous host boot. The reboot does not confirm that it drained.",
    "native_packaged_binding_lost": "The package is preserved, but its original execution cgroup is missing or was replaced.",
}
RUNTIME_TTL = 15
PR_OBSERVATION_TTL = 90
STOP_FLAGS = (
    "pending_worker_transition",
    "pending_worker_timeout",
    _PENDING_PRECOMMIT_FAILURE,
    "reviewer_handoff_worker_stop_unconfirmed",
    "worker_teardown_unconfirmed",
)
INSPECT = "Inspect the task activity."
RESTORE_PR = "Restore the PR link on this task."


def execution_id(task: dict) -> str | None:
    meta = task.get("metadata")
    value = meta.get("worker_execution_id") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value else None


def _pr_link_problem(pr_url: object) -> tuple[str, str] | None:
    if pr_url is None or (isinstance(pr_url, str) and not pr_url.strip()):
        return "pr_link_missing", "PR link missing"

    if "." in __package__:
        from ..dispatcher.scheduler import _github_pr_identity
    else:
        from dispatcher.scheduler import _github_pr_identity

    if _github_pr_identity(pr_url) is None:
        return "pr_link_invalid", "PR link invalid"
    return None


def project(
    task: dict,
    now: float,
    *,
    worker=False,
    packaging=False,
    packaging_retry=False,
    pr_details: str | None = None,
    native: tuple[str, str | None] | None = None,
) -> dict:
    """Classify current facts, never an assignee, session heuristic or PR link alone."""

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

    if native is not None:
        phase, hold_reason = native
        reason = next_action = None
        if phase == "packaged":
            reason = "Local package only; no PR was published."
        elif phase == "held" and hold_reason in _NATIVE_HOLD_REASONS:
            reason = _NATIVE_HOLD_REASONS[hold_reason]
            next_action = (
                "Review the preserved evidence. Do not resume or retry this job."
            )
        return result(f"native_{phase}", _NATIVE_LABELS[phase], reason, next_action)

    stage, status = task.get("stage"), task.get("status")
    stage = stage if isinstance(stage, str) else ""
    meta = task.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    parents = task.get("blocking_parent_count", 0)
    held = any(meta.get(flag) is not None for flag in STOP_FLAGS)

    if stage == "done":
        # Retention can erase a later lifecycle without erasing an older
        # outcome. No audit entry is bound to this row's current completion.
        return result("done", "Done")
    if stage in ("blocked", "awaiting_merge"):
        kind = meta.get("blocked_reason_type")
        if held:
            return result(
                "blocked",
                "Blocked",
                "The worker stop or transition is unconfirmed.",
                INSPECT,
            )
        if kind == "human-gate" or meta.get("operator_pr_hold"):
            return result(
                "human_gate",
                "Human action required",
                "This task is parked for human attention.",
                INSPECT,
            )
        if kind == "stuck" or meta.get("permanently_blocked"):
            return result("blocked", "Blocked", "The task could not proceed.", INSPECT)
        if parents:
            return result(
                "dependencies",
                "Waiting on dependencies",
                next_action="Inspect the linked blocking tasks.",
            )
        if kind in ("approved", "changes-requested"):
            if problem := _pr_link_problem(task.get("pr_url")):
                return result(*problem, next_action=RESTORE_PR)
        approval_park = kind == "approved" and approved_park(task)
        if approval_park:
            if pr_details is not None:
                try:
                    fact = json.loads(pr_details)
                    observed = fact["observed"]
                    valid = (
                        fact["version"] == 1
                        and fact["park"] == digest(task)
                        and type(observed) is int
                        and observed <= now < observed + PR_OBSERVATION_TTL
                        and isinstance(fact["node"], str)
                        and 0 < len(fact["node"]) <= 128
                        and re.fullmatch(r"[a-fA-F0-9]{40}", fact["head"])
                    )
                    if valid and fact["result"] == "manual":
                        return result(
                            "waiting_for_merge",
                            "Waiting for Merge",
                            next_action="Verify the PR on GitHub, then merge if it isn’t already queued.",
                            expires=observed + PR_OBSERVATION_TTL,
                        )
                    if valid and fact["result"] == "queue":
                        return result(
                            "github_queue",
                            "Queued for GitHub merge",
                            next_action="Check the GitHub merge queue or auto-merge request.",
                            expires=observed + PR_OBSERVATION_TTL,
                        )
                    if valid and fact["result"] == "blocked":
                        return result(
                            "merge_blocked",
                            "GitHub merge blocked",
                            "GitHub reported a merge hold.",
                            "Check the PR on GitHub.",
                            expires=observed + PR_OBSERVATION_TTL,
                        )
                except (KeyError, TypeError, ValueError):
                    pass
        # The parked reason can survive relinking. It indicates where to look,
        # not what GitHub says about the currently linked PR.
        if approval_park or kind == "changes-requested":
            return result("check_pr", "Check PR", next_action="Check the PR on GitHub.")
        pr_url = task.get("pr_url")
        if (
            kind != "approved"
            and task.get("assignee") == "human"
            and isinstance(pr_url, str)
            and pr_url.strip()
        ):
            return result("human_gate", "Human action required", next_action=INSPECT)
        return result("blocked", "Blocked", next_action=INSPECT)
    if stage == "packaging" and status == "running":
        if held:
            return result(
                "awaiting_packaging",
                "Awaiting packaging",
                "The worker stop or transition is unconfirmed.",
                INSPECT,
            )
        if meta.get("reviewer_handoff_pending"):
            if problem := _pr_link_problem(task.get("pr_url")):
                return result(*problem, next_action=RESTORE_PR)
            return result(
                "reviewer_handoff",
                "Reviewer handoff pending",
                next_action=INSPECT,
            )
        if packaging:
            return result(
                "packaging_active",
                "Packaging in progress",
                activity="dispatcher",
                expires=int(now) + RUNTIME_TTL,
            )
        if packaging_retry:
            return result("packaging_retry", "Packaging retry queued")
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
            and meta.get("reviewer_orphan_recovered")
        ):
            if problem := _pr_link_problem(task.get("pr_url")):
                return result(*problem, next_action=RESTORE_PR)
            return result(
                "verdict_pending",
                "Waiting for PR verdict",
                next_action="Check the PR on GitHub.",
            )
        # Build route audits describe the previous transition, not the
        # current checkout or PR. Retention can remove later ownership edits.
        if worker and status == "running":
            return result(
                stage + "_active",
                active,
                activity="worker",
                sid=attached_session(task, meta),
                expires=int(now) + RUNTIME_TTL,
            )
        return result(stage + "_queued", queued)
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
            # The Windows observation pins liveness, not the dispatch token.
            # Only the launcher's in-process handle independently carries both.
            proc = pm._active_workers.get(task_id)
            return (
                proc is not None
                and getattr(proc, "_zerofactory_worker_execution_id", None) == execution
                and getattr(proc, "pid", None) == pid
                and getattr(proc, pm._WORKER_IDENTITY_ATTR, None) == identity
                and pm._active_worker_db_identity(proc)
                == pm._effective_marker_db_path(db_path)
                and pm.observe_windows_worker(pid, identity)
            )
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


def _packaging_candidate(task: dict, db_path: Path) -> tuple[Path, bytes, int] | None:
    try:
        folder = _attempt_dir(task["id"], db_path)
        if _private_dir(folder.parent) and _private_dir(folder):
            pointer = folder / "current"
            raw, data = _read_packaging_attempt(pointer)
            after = data["audit_watermark"]
            if after < 2**63 and data["fingerprint"] == digest(task):
                return pointer, raw, after
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _audit_coverage(cursor: sqlite3.Cursor, after: int) -> tuple[int, int]:
    """Return the inclusive range of watermarks with a provably complete tail."""
    # ID allocation and pruning order differ. Seek the newest hole in the
    # indexed suffix once for the batch, stopping at the first missing ID.
    floor, seq = cursor.execute(
        """
        WITH bounds AS (
            SELECT COALESCE((SELECT seq FROM sqlite_sequence
                             WHERE name = 'task_activity'), 0) AS seq,
                   (SELECT COALESCE(MAX(id), 0) FROM task_activity) AS retained
        )
        SELECT CASE
            -- The publisher records retained MAX(id), not sqlite_sequence.
            -- A fresh publication cannot be distinguished from a stale one.
            WHEN seq > retained THEN seq
            ELSE COALESCE((
                SELECT a.id - 1 FROM task_activity a
                WHERE a.id > :after + 1
                  AND NOT EXISTS (SELECT 1 FROM task_activity WHERE id = a.id - 1)
                ORDER BY a.id DESC LIMIT 1
            ), :after)
        END, seq FROM bounds
        """,
        {"after": after},
    ).fetchone()
    return floor, seq


def _windows_worker_pin(
    identity: dict | None, pid: int, db_path: Path
) -> tuple[int, int, str, str | None] | None:
    fields = pm._windows_identity_fields(identity)
    if fields and fields[0] == pid and pm._identity_matches_database(identity, db_path):
        # The database is checked canonically. Extra metadata (e.g. Job
        # membership confirmation) is not part of the process pin.
        return (*fields[:3], pm._windows_identity_boot_id(identity))
    return None


def _matches_windows_quarantine(
    task: dict, pid: int, raw_identity: str | None, db_path: Path
) -> bool:
    meta = task.get("metadata")
    if pid != task.get("worker_pid") or not raw_identity or not isinstance(meta, dict):
        return False
    try:
        recorded = json.loads(raw_identity)
    except (TypeError, ValueError, RecursionError):
        return False
    pin = _windows_worker_pin(recorded, pid, db_path)
    return pin is not None and pin == _windows_worker_pin(
        meta.get("worker_process_identity"), pid, db_path
    )


def read_facts(
    cursor: sqlite3.Cursor, tasks: list[dict], db_path: Path
) -> tuple[
    set[str],
    set[str],
    set[tuple[str, str | None]],
    dict[str, str],
    dict[str, tuple[str, str | None]],
]:
    """Read batched native, dependency, packaging, quarantine, and PR facts."""
    if not tasks:
        return set(), set(), set(), {}, {}
    ids = {task["id"]: task for task in tasks}
    task_ids = tuple(ids)
    native_jobs = native_facts(cursor, task_ids)
    placeholders = ",".join("?" for _ in task_ids)
    for task in tasks:
        task["blocking_parent_count"] = 0
    for row in cursor.execute(
        f"""
        SELECT l.child_id, COUNT(*) FROM task_links l JOIN tasks p ON p.id = l.parent_id
        WHERE l.child_id IN ({placeholders}) AND p.status != 'done'
        AND (l.link_type = 'blocks' OR l.link_type IS NULL) GROUP BY l.child_id
    """,
        task_ids,
    ):
        ids[row[0]]["blocking_parent_count"] = row[1]
    packaging_ids = [
        task_id
        for task_id, task in ids.items()
        if task_id not in native_jobs
        and task["stage"] == "packaging"
        and task["status"] == "running"
    ]
    attempts = {
        task_id: attempt
        for task_id in packaging_ids
        if (attempt := _packaging_candidate(ids[task_id], db_path)) is not None
    }
    retry_candidates = {}
    if packaging_ids:
        packaging_placeholders = ",".join("?" for _ in packaging_ids)
        for task_id, activity_id, retry_digest in cursor.execute(
            "SELECT t.id, a.id, CASE WHEN a.actor = 'dispatcher' "
            "AND a.action = 'pipeline_packaging_retry' THEN a.details END "
            "FROM tasks t JOIN task_activity a ON a.id = ("
            "SELECT id FROM task_activity WHERE task_id = t.id ORDER BY id DESC LIMIT 1"
            f") WHERE t.id IN ({packaging_placeholders})",
            packaging_ids,
        ):
            attempt = attempts.get(task_id)
            if attempt is not None and activity_id > attempt[2]:
                del attempts[task_id]
            if retry_digest is not None and retry_digest == digest(ids[task_id]):
                retry_candidates[task_id] = activity_id
    try:
        columns = "task_id, worker_execution_id"
        if pm.IS_WINDOWS:
            columns += ", pid, identity"
        stopped = set()
        # The ledger's (task_id, worker_execution_id) primary key bounds this
        # batch to the selected tasks, including any superseded executions.
        for row in cursor.execute(
            f"SELECT {columns} FROM superseded_worker_stops WHERE task_id IN ({placeholders})",
            task_ids,
        ):
            task_id, stopped_execution = row[0], row[1]
            if task_id in native_jobs:
                continue
            stopped.add((task_id, stopped_execution))
            if pm.IS_WINDOWS:
                task = ids[task_id]
                execution = execution_id(task)
                if (
                    execution
                    and execution != stopped_execution
                    and task["status"] == "running"
                    and task["stage"] in AGENT_STAGES
                    and _matches_windows_quarantine(task, row[2], row[3], db_path)
                ):
                    stopped.add((task_id, execution))
    except sqlite3.Error:
        stopped = {(task["id"], execution_id(task)) for task in tasks}
    pr_candidates = {}
    parked_ids = tuple(
        task_id
        for task_id, task in ids.items()
        if task_id not in native_jobs
        and task["stage"] in ("blocked", "awaiting_merge")
        and approved_park(task)
    )
    if parked_ids:
        parked_placeholders = ",".join("?" for _ in parked_ids)
        now = time()
        pr_candidates = {
            task_id: (after, details)
            for task_id, after, details in cursor.execute(
                "SELECT o.task_id, o.audit_watermark, o.details FROM task_pr_observations o "
                f"WHERE o.task_id IN ({parked_placeholders}) "
                "AND CASE WHEN json_valid(o.details) THEN "
                "json_type(o.details, '$.observed') = 'integer' "
                "AND json_extract(o.details, '$.observed') > ? "
                "AND json_extract(o.details, '$.observed') <= ? END "
                "AND NOT EXISTS (SELECT 1 FROM task_activity a WHERE a.task_id = o.task_id "
                "AND a.id > o.audit_watermark)",
                (*parked_ids, now - PR_OBSERVATION_TTL, now),
            )
        }
    oldest = min(
        chain(
            (after for _, _, after in attempts.values()),
            retry_candidates.values(),
            (after for after, _ in pr_candidates.values()),
        ),
        default=None,
    )
    active_packaging = set()
    queued_retries = set()
    pr_details = {}
    if oldest is not None:
        floor, ceiling = _audit_coverage(cursor, oldest)
        for task_id, (pointer, raw, after) in attempts.items():
            if not floor <= after <= ceiling:
                continue
            if packaging_active(ids[task_id], db_path, [], floor):
                # The continuity proof belongs to the pointer we inspected
                # before querying SQLite, not a concurrently published one.
                try:
                    if (
                        _private_dir(pointer.parent.parent)
                        and _private_dir(pointer.parent)
                        and _read_pointer(pointer) == raw
                    ):
                        active_packaging.add(task_id)
                except (OSError, ValueError):
                    pass
        queued_retries = {
            task_id
            for task_id, after in retry_candidates.items()
            if floor <= after <= ceiling
        }
        pr_details = {
            task_id: details
            for task_id, (after, details) in pr_candidates.items()
            if floor <= after <= ceiling
        }
    return active_packaging, queued_retries, stopped, pr_details, native_jobs


def apply_status(tasks: list[dict], facts: tuple, db_path: Path) -> None:
    active_packaging, queued_retries, stopped, pr_details, native_jobs = facts
    now = time()
    for task in tasks:
        task_id = task["id"]
        if (native := native_jobs.get(task_id)) is not None:
            task["pipeline_status"] = project(task, now, native=native)
            continue
        execution = execution_id(task)
        status = project(
            task,
            now,
            worker=(task_id, execution) not in stopped and worker_active(task, db_path),
            packaging=task_id in active_packaging,
            packaging_retry=task_id in queued_retries,
            pr_details=pr_details.get(task_id),
        )
        if status["activity"] == "worker" and execution is not None:
            status["worker_execution_id"] = execution
        if status["valid_until"] is not None:
            status["observed_at"] = now
        task["pipeline_status"] = status
