"""Worker process reaping, stuck task detection, and recovery for Zero Factory."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import closing, suppress
from pathlib import Path
from typing import Any, Callable, Collection, Iterator
from .config import (
    _active_workers,
    _d,
    _dispatcher_lock,
    _log,
    log_step_state,
)
from .process_manager import (
    ProcessState,
    WorkerTeardownUnconfirmed,
    _cleanup_worker_process_state,
    _identity_is_valid,
    _identity_matches_database,
    _identity_pid,
    _locked_stop_marker_dir,
    _read_marker_record,
    _task_marker_hash,
    cleanup_process_artifacts,
    consume_deliberate_stop,
    consume_residual_group_cleanup,
    database_path_for_connection,
    get_process_exit_code,
    get_worker_process_identity,
    resolve_quarantined_worker_stop,
    _PROC_STAT_UNKNOWN,
    _pid_namespace_identity,
    _proc_stat_identity,
    _procfs_matches_pid_namespace,
)

from .state_machine import transition_task


def _canonical_path(path: str | Path | None) -> Path | None:
    if path is None:
        return None
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _procfs_is_fully_visible() -> bool:
    """Require an unfiltered procfs mount before treating a session scan as complete."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return False

    found_proc = False
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) <= 4 or fields[4] != "/proc":
            continue
        try:
            separator = fields.index("-")
        except ValueError:
            return False
        if (
            separator + 3 >= len(fields)
            or fields[separator + 1] != "proc"
        ):
            return False
        found_proc = True
        options = fields[5].split(",") + fields[separator + 3].split(",")
        if any(
            option == "hidepid"
            or (
                option.startswith("hidepid=")
                and option.partition("=")[2] != "0"
            )
            for option in options
        ):
            return False
    return found_proc


def _legacy_worker_tree_gone(pid: int | str | None) -> bool:
    """Prove a pre-identity Linux worker session is empty without signaling it."""
    if os.name != "posix" or sys.platform != "linux":
        return False
    try:
        worker_pid = int(pid) if pid is not None else None
    except (TypeError, ValueError, OverflowError):
        return False
    if worker_pid is None or worker_pid <= 1:
        return False

    try:
        namespace = _pid_namespace_identity(os.getpid())
        if (
            namespace is None
            or not _procfs_matches_pid_namespace(namespace)
            or not _procfs_is_fully_visible()
        ):
            return False

        # The original worker was a session leader (setsid); a reused numeric
        # PID is ambiguous, even if it is not currently in that session.
        if _proc_stat_identity(worker_pid) is not None:
            return False
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            return False
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            member = _proc_stat_identity(int(entry.name))
            # A vanished member could have forked after enumeration. Its
            # absence cannot rule out a child missing from this census.
            if (
                member is None
                or member is _PROC_STAT_UNKNOWN
                or member[2] == worker_pid
            ):
                return False

        # Revalidate the view and leader after the scan to fail closed across
        # procfs remounts and PID reuse during enumeration.
        return (
            _procfs_matches_pid_namespace(namespace)
            and _procfs_is_fully_visible()
            and _proc_stat_identity(worker_pid) is None
        )
    except (OSError, TypeError, ValueError, OverflowError):
        return False


def _legacy_pid_evidence_agrees(
    metadata_pid: int | str | None, column_pid: int | str | None
) -> bool:
    """Require matching, valid persisted PIDs before legacy absence recovery."""
    if not (
        isinstance(metadata_pid, (int, str)) and isinstance(column_pid, (int, str))
    ):
        return False
    try:
        metadata_value = int(metadata_pid)
        column_value = int(column_pid)
    except (TypeError, ValueError, OverflowError):
        return False
    return metadata_value > 1 and metadata_value == column_value


def _valid_worker_identity(
    identity: Any, pid: int | str | None, db_path: str | Path
) -> dict[str, Any] | None:
    """Accept only a persisted identity for this PID and canonical database."""
    if not isinstance(identity, dict):
        return None
    try:
        expected_pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        return None
    if (
        expected_pid is None
        or expected_pid <= 1
        or not _identity_is_valid(identity)
        or _identity_pid(identity) != expected_pid
        or not _identity_matches_database(identity, db_path)
    ):
        return None
    return dict(identity)

def _pending_worker_outcomes(meta: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    for key in ("pending_worker_transition", "pending_worker_timeout"):
        outcome = meta.get(key)
        if outcome is not None:
            yield key, outcome


def _pending_outcome_matches_target(
    key: str, outcome: Any, pid: int | None, execution_id: str | None
) -> bool:
    if (
        execution_id is None
        or not isinstance(outcome, dict)
        or outcome.get("worker_execution_id") != execution_id
    ):
        return False
    pending_pid = outcome.get("pid") if key == "pending_worker_timeout" else None
    if pending_pid is not None:
        return type(pid) is int and pid > 1 and str(pending_pid) == str(pid)
    return True


def _registry_handle_matches_pending_outcomes(meta: dict[str, Any], proc: Any) -> bool:
    execution_id = _worker_execution_id(meta)
    for key, outcome in _pending_worker_outcomes(meta):
        if (
            getattr(proc, "_zerofactory_worker_execution_id", None) != execution_id
            or not _pending_outcome_matches_target(
                key, outcome, getattr(proc, "pid", None), execution_id
            )
        ):
            return False
    return True


def _worker_process_identity(
    task_id: str,
    meta: dict[str, Any],
    pid: int | str | None,
    db_path: str | Path,
) -> dict[str, Any] | None:
    """Prefer task metadata as authoritative; otherwise use its DB-owned handle."""
    if "worker_process_identity" in meta:
        return _valid_worker_identity(
            meta.get("worker_process_identity"), pid, db_path
        )
    if not _registry_handle_matches_pending_outcomes(meta, _active_workers.get(task_id)):
        return None
    try:
        registered = get_worker_process_identity(task_id, db_path=db_path)
    except (OSError, ValueError):
        return None
    return _valid_worker_identity(registered, pid, db_path)




def _worker_execution_id(meta: dict[str, Any]) -> str | None:
    execution_id = meta.get("worker_execution_id")
    return (
        execution_id
        if isinstance(execution_id, str) and execution_id
        else None
    )


def _worker_teardown_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    """Capture the row state that authorizes teardown of its worker."""
    return {
        "status": row["status"],
        "assignee": row["assignee"],
        "metadata": row["metadata"],
        "worker_pid": row["worker_pid"],
        "started_at": row["started_at"],
    }
def _probe_worker(
    task_id: str,
    proc: Any,
    pid: int | str | None,
    db_path: str | Path,
    identity: dict[str, Any] | None,
) -> tuple[int | None, ProcessState | None]:
    """Read worker exit state without recording a deliberate stop."""
    if pid is None:
        return None, None
    if proc is not None:
        retcode = proc.poll()
        return retcode, (
            ProcessState.COMPLETED if retcode is not None else ProcessState.RUNNING
        )
    state, retcode = get_process_exit_code(
        task_id, int(pid), identity=identity, db_path=db_path
    )
    if state != ProcessState.COMPLETED:
        retcode = None
    return retcode, state


def _cleanup_reaped_worker(
    task_id: str,
    pid: int | str | None,
    identity: dict[str, Any] | None,
    db_path: str | Path,
) -> None:
    """Clean only token-scoped artifacts and a matching DB-owned registry handle."""
    valid = _valid_worker_identity(identity, pid, db_path)
    if valid is None:
        return
    cleanup_process_artifacts(task_id, identity=valid, db_path=db_path)
    _cleanup_worker_process_state(
        task_id,
        int(pid),
        db_path=db_path,
        identity=valid,
        allow_stale_handle=True,
    )


def _defer_reaped_worker_cleanup(
    conn: sqlite3.Connection,
    post_commit_callbacks: list[Callable[[], None]] | None,
    task_id: str,
    pid: int | str | None,
    identity: dict[str, Any] | None,
    db_path: str | Path,
    *,
    execution_id: str | None = None,
) -> None:
    """Release worker handles and token artifacts only after a committed transition."""

    def cleanup_after_commit() -> None:
        if conn.in_transaction:
            _log.warning(
                "Reaper: preserving worker cleanup evidence for task %s because "
                "its transaction is still active",
                task_id,
            )
            return
        try:
            row = conn.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            try:
                row = conn.execute(
                    "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            except sqlite3.Error as exc:
                _log.warning(
                    "Reaper: could not verify committed worker transition for %s: %s",
                    task_id,
                    exc,
                )
                return
        except sqlite3.Error as exc:
            _log.warning(
                "Reaper: could not verify committed worker transition for %s: %s",
                task_id,
                exc,
            )
            return
        if row is None:
            return
        row_pid = row["worker_pid"] if "worker_pid" in row.keys() else None
        meta = _parse_task_metadata(row["metadata"])

        still_running = row["status"] == "running" and not meta.get("awaiting_pr")
        if still_running and (
            (execution_id and meta.get("worker_execution_id") == execution_id)
            or (
                identity is not None
                and meta.get("worker_process_identity") == identity
            )
            or (
                pid is not None
                and (row_pid == pid or meta.get("worker_pid") == pid)
            )
        ):
            return
        if isinstance(execution_id, str) and execution_id and pid is not None:
            try:
                consume_deliberate_stop(
                    task_id,
                    pid,
                    db_path=db_path,
                    execution_id=execution_id,
                )
            except Exception as exc:
                _log.warning(
                    "Reaper: preserving worker cleanup evidence for task %s "
                    "because its committed stop marker could not be consumed: %s",
                    task_id,
                    exc,
                )
                return
        if pid is not None:
            try:
                consume_residual_group_cleanup(task_id, pid, db_path=db_path)
            except Exception as exc:
                if not (
                    _is_stop_marker_error(exc)
                    or isinstance(exc, (OSError, ValueError))
                ):
                    raise
                _log.warning(
                    "Reaper: residual cleanup evidence for task %s could not be "
                    "consumed after commit: %s",
                    task_id,
                    exc,
                )
                return
        _cleanup_reaped_worker(task_id, pid, identity, db_path)

    if post_commit_callbacks is None:
        cleanup_after_commit()
    else:
        post_commit_callbacks.append(cleanup_after_commit)



def _record_deliberate_stop(
    cursor: sqlite3.Cursor,
    task_id: str,
    pid: int | None,
    meta: dict[str, Any],
    now: int,
    detail: str,
    *,
    expected_status: str,
    expected_assignee: str | None,
    expected_metadata: str | None,
    expected_worker_pid: int | None,
) -> bool:
    """Record a deliberate stop only while its worker row is unchanged."""
    meta = _mark_task_session_ended(meta, now, "stopped")
    meta.pop("worker_pid", None)
    meta.pop("worker_process_identity", None)
    meta.pop("worker_execution_id", None)
    meta.pop("pending_worker_transition", None)
    meta.pop("pending_worker_timeout", None)
    meta["last_worker_stop"] = {"pid": pid, "stopped_at": now}
    try:
        cursor.execute(
            "UPDATE tasks SET metadata = ?, worker_pid = NULL, updated_at = ? "
            "WHERE id = ? AND status IS ? AND assignee IS ? "
            "AND worker_pid IS ? AND (worker_pid IS NULL OR worker_pid IS ?) "
            "AND metadata IS ?",
            (
                json.dumps(meta),
                now,
                task_id,
                expected_status,
                expected_assignee,
                expected_worker_pid,
                pid,
                expected_metadata,
            ),
        )
    except sqlite3.OperationalError as exc:
        if "no such column: worker_pid" not in str(exc).lower():
            raise
        cursor.execute(
            "UPDATE tasks SET metadata = ?, updated_at = ? "
            "WHERE id = ? AND status IS ? AND assignee IS ? AND metadata IS ?",
            (
                json.dumps(meta),
                now,
                task_id,
                expected_status,
                expected_assignee,
                expected_metadata,
            ),
        )
    if cursor.rowcount != 1:
        _log.warning(
            "Reaper: deferring deliberate-stop bookkeeping for task %s because "
            "its row changed",
            task_id,
        )
        return False
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, 'dispatcher', 'worker_stopped', ?, ?)",
        (
            task_id,
            f"Worker stopped by the dispatcher (pid {pid}, {detail}); not counted as a failure",
            now,
        ),
    )
    _log.info(
        "Worker for task %s was stopped by the dispatcher (pid %s, %s); not a failure",
        task_id,
        pid,
        detail,
    )
    return True


def _has_deliberate_stop(
    task_id: str,
    pid: int | str | None,
    execution_id: str | None,
    db_path: str | Path,
) -> bool:
    """Check for a matching deliberate-stop marker without consuming evidence."""
    if not isinstance(execution_id, str) or not execution_id:
        return False
    try:
        reaped_pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        return False
    if reaped_pid is None or reaped_pid <= 0:
        return False

    task_hash = _task_marker_hash(task_id)
    with _locked_stop_marker_dir(db_path) as directory:
        attempts = _read_marker_record(
            directory / f"task-{task_hash}.stop", task_hash
        )
    return bool(
        attempts
        and any(
            attempt["pid"] == reaped_pid
            and attempt.get("execution_id") == execution_id
            for attempt in attempts
        )
    )


def _consume_recorded_deliberate_stop(
    task_id: str,
    pid: int | str | None,
    execution_id: str | None,
    db_path: str | Path,
    conn: sqlite3.Connection,
    identity: dict[str, Any] | None,
    stopped_at: int,
    post_commit_callbacks: list[Callable[[], None]] | None,
) -> None:
    """Schedule evidence cleanup only after the owning task update commits."""
    if not isinstance(execution_id, str) or not execution_id:
        return

    def cleanup_after_commit() -> None:
        if conn.in_transaction:
            return
        try:
            row = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            _log.warning(
                "Reaper: could not verify committed stop for task %s: %s",
                task_id,
                exc,
            )
            return
        if row is None:
            return
        committed_meta = _parse_task_metadata(row["metadata"])
        stop = committed_meta.get("last_worker_stop")
        try:
            expected_pid = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            return
        if (
            committed_meta.get("worker_execution_id")
            or not isinstance(stop, dict)
            or stop.get("pid") != expected_pid
            or stop.get("stopped_at") != stopped_at
        ):
            return
        try:
            consume_deliberate_stop(
                task_id, pid, db_path=db_path, execution_id=execution_id
            )
        except Exception as exc:
            if not (
                _is_stop_marker_error(exc)
                or isinstance(exc, (OSError, ValueError))
            ):
                raise
            _log.warning(
                "Reaper: recorded deliberate stop for task %s, but its stop marker "
                "could not be consumed: %s",
                task_id,
                exc,
            )
            return
        _cleanup_reaped_worker(task_id, pid, identity, db_path)

    if post_commit_callbacks is None:
        _log.warning(
            "Reaper: preserving deliberate-stop evidence for task %s because "
            "its owner supplied no post-commit cleanup queue",
            task_id,
        )
        return
    post_commit_callbacks.append(cleanup_after_commit)


def _pending_timeout_for_pid(
    meta: dict[str, Any],
    pid: int | str | None,
    execution_id: str | None,
) -> dict[str, Any] | None:
    """Return a timeout only for the persisted worker PID and execution."""
    pending = meta.get("pending_worker_timeout")
    if (
        not isinstance(pending, dict)
        or type(pid) is not int
        or pid <= 1
        or execution_id is None
        or pending.get("worker_execution_id") != execution_id
    ):
        return None
    if str(pending.get("pid")) != str(pid):
        return None
    return pending


def _timeout_intent_metadata(
    meta: dict[str, Any],
    pid: int,
    execution_id: str,
    reason: str,
    now: int,
    *,
    block: bool = False,
) -> dict[str, Any]:
    intent = {
        "pid": pid,
        "worker_execution_id": execution_id,
        "reason": reason,
        "timed_out_at": now,
    }
    if block:
        intent["policy"] = "block"
    return {**meta, "pending_worker_timeout": intent}


def _committed_timeout_snapshot_matches(
    conn: sqlite3.Connection, where: str, values: tuple[Any, ...]
) -> bool:
    """Do not act on a timeout intent still inside a caller's transaction."""
    query = "SELECT 1 FROM tasks WHERE " + where
    if not conn.in_transaction:
        return conn.execute(query, values).fetchone() is not None
    db_file = conn.execute("PRAGMA database_list").fetchone()[2]
    if not db_file:
        return False
    uri = Path(db_file).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as committed:
        return committed.execute(query, values).fetchone() is not None


def _persist_worker_timeout(
    conn: sqlite3.Connection,
    raw_metadata: str,
    where: str,
    values: tuple[Any, ...],
) -> bool:
    """Write the intent by CAS; only signal if this write committed."""
    caller_transaction = conn.in_transaction
    conn.execute("SAVEPOINT reaper_timeout_intent")
    try:
        updated = conn.execute(
            "UPDATE tasks SET metadata = ? WHERE " + where,
            (raw_metadata, *values),
        ).rowcount
        conn.execute("RELEASE reaper_timeout_intent")
    except sqlite3.Error:
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK TO reaper_timeout_intent")
            conn.execute("RELEASE reaper_timeout_intent")
        raise
    # An outer transaction belongs to the caller. A subsequent pass can act
    # only once the intent is visible in the committed database.
    return updated == 1 and not caller_transaction


def _write_reaped_task(
    cursor: sqlite3.Cursor,
    meta: dict[str, Any],
    now: int,
    reason: str,
    session_status: str,
    where: str,
    values: tuple[Any, ...],
    *,
    block: bool,
    batch_timeout: bool,
    has_worker_pid_column: bool,
) -> bool:
    """Record a non-retrying reap against the exact worker snapshot."""
    if block:
        meta["blocked_reason"] = reason
        meta["blocked_reason_type"] = "stuck"
        if batch_timeout:
            meta.pop("reviewer_handoff_pending", None)
            meta.pop("last_reviewer_handoff_error", None)
    meta = _d()._mark_task_session_ended(meta, now, session_status)
    for key in (
        "worker_pid",
        "worker_process_identity",
        "worker_execution_id",
        "worker_teardown_unconfirmed",
        "reviewer_handoff_worker_stop_unconfirmed",
        "pending_worker_transition",
        "pending_worker_timeout",
    ):
        meta.pop(key, None)
    updates = "metadata = ?, updated_at = ?"
    if block:
        updates += ", assignee = 'human', status = 'blocked'"
    if has_worker_pid_column:
        updates += ", worker_pid = NULL"
    return cursor.execute(
        "UPDATE tasks SET " + updates + " WHERE " + where,
        (json.dumps(meta), now, *values),
    ).rowcount == 1


def _record_blocked_timeout(
    cursor: sqlite3.Cursor, task_id: str, reason: str, now: int
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, 'dispatcher', 'worker_timeout', ?, ?)",
        (task_id, reason, now),
    )


def _is_worker_teardown_unconfirmed(exc: Exception) -> bool:
    """Recognize teardown refusal across module aliases."""
    return getattr(exc, "is_worker_teardown_unconfirmed", False) is True


def _is_stop_marker_error(exc: Exception) -> bool:
    """Recognize the marker-store error across package/top-level imports."""
    return getattr(exc, "is_stop_marker_error", False) is True


def _apply_timeout_failure(
    cursor: sqlite3.Cursor,
    task_id: str,
    meta: dict[str, Any],
    now: int,
    stuck_reason: str,
    row_status: str,
    curr_asgn: str,
    worker_teardown_snapshot: dict[str, Any],
    worker_execution_id: str | None = None,
    *,
    batch_timeout_cas: tuple[str, tuple[Any, ...], bool] | None = None,
) -> bool:
    """Apply timeout retry/accounting after worker termination is confirmed."""
    if batch_timeout_cas is not None:
        where, values, has_worker_pid_column = batch_timeout_cas
        if not _write_reaped_task(
            cursor,
            meta,
            now,
            stuck_reason,
            "timed_out",
            where,
            values,
            block=True,
            batch_timeout=True,
            has_worker_pid_column=has_worker_pid_column,
        ):
            return False
        _record_blocked_timeout(cursor, task_id, stuck_reason, now)
        return True

    conn = cursor.connection
    meta = _d()._mark_task_session_ended(meta, now, "timed_out")
    meta["worker_process_identity"] = None
    # transition_task merges patches into current metadata; None removes keys.
    meta["pending_worker_timeout"] = None
    fail_retries = int(meta.get("worker_failure_retries", 0)) + 1
    meta["worker_failure_retries"] = fail_retries
    meta["last_worker_failure"] = {
        "retcode": -9,
        "reason": stuck_reason,
        "failed_at": now,
    }
    max_worker_retries = _d().get_max_worker_retries()
    if fail_retries >= max_worker_retries:
        reason = f"Worker timeout/inactivity {fail_retries} times (limit {max_worker_retries}): {stuck_reason}"
        meta["blocked_reason"] = reason
        if (
            curr_asgn != "zf-orchestrator"
            and int(meta.get("orchestrator_recovery_count", 0)) < 1
        ):
            meta.pop("awaiting_pr", None)
            meta["triage_phase"] = "recovery"
            if not _transition_after_worker_loss(
                conn,
                task_id,
                "todo",
                target_assignee="zf-orchestrator",
                blocked_reason=reason,
                metadata_patch=meta,
                actor="dispatcher",
                worker_teardown_done=True,
                worker_teardown_snapshot=worker_teardown_snapshot,
                worker_execution_id=worker_execution_id,
            ):
                return False
        else:
            meta["permanently_blocked"] = True
            meta["blocked_reason_type"] = "stuck"
            if not _transition_after_worker_loss(
                conn,
                task_id,
                "blocked",
                target_assignee="human",
                blocked_reason=reason,
                metadata_patch=meta,
                actor="dispatcher",
                worker_teardown_done=True,
                worker_teardown_snapshot=worker_teardown_snapshot,
                worker_execution_id=worker_execution_id,
                comment=f"Blocked: {reason}",
            ):
                return False
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_timeout_permanently', ?, ?)",
            (
                task_id,
                f"Task exceeded timeout/inactivity limit ({fail_retries}/{max_worker_retries}): {stuck_reason}; task permanently blocked",
                now,
            ),
        )
    else:
        reason = f"{stuck_reason} (attempt {fail_retries}/{max_worker_retries})"
        meta["blocked_reason"] = reason
        retry_status = (
            "triage"
            if (
                row_status == "running"
                and curr_asgn == "zf-orchestrator"
                and meta.get("triage_phase") != "recovery"
            )
            else ("todo" if row_status == "running" else "blocked")
        )
        if not _transition_after_worker_loss(
            conn,
            task_id,
            retry_status,
            blocked_reason=reason,
            metadata_patch=meta,
            actor="dispatcher",
            worker_teardown_done=True,
            worker_teardown_snapshot=worker_teardown_snapshot,
            worker_execution_id=worker_execution_id,
            comment=f"Retrying: {reason}",
        ):
            return False
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_timeout', ?, ?)",
            (
                task_id,
                f"{stuck_reason} (attempt {fail_retries}/{max_worker_retries}); queued for retry",
                now,
            ),
        )
    _log.warning(
        "Task %s reaped due to timeout/inactivity: %s; moved to blocked",
        task_id,
        stuck_reason,
    )
    return True


def _transition_after_worker_loss(
    conn: sqlite3.Connection,
    task_id: str,
    target_status: str,
    **kwargs: Any,
) -> bool:
    """Run a worker-lost transition only after teardown can be recorded safely."""
    try:
        transition_task(conn, task_id, target_status, **kwargs)
    except Exception as exc:
        if not (
            _is_worker_teardown_unconfirmed(exc)
            or isinstance(exc, (OSError, ValueError))
        ):
            raise
        _log.warning(
            "Reaper: deferring worker-lost task %s because teardown could not "
            "be confirmed: %s",
            task_id,
            exc,
        )
        return False
    return True


def _terminate_exited_worker_group(
    task_id: str,
    proc: Any,
    pid: int | None,
    meta: dict[str, Any],
    db_path: str | Path,
    *,
    task_worker_pid: int | str | None = None,
) -> tuple[bool, bool]:
    """Remove residual descendants and report trusted legacy absence proof."""
    identity = _worker_process_identity(task_id, meta, pid, db_path)
    if identity is None:
        if (
            "worker_process_identity" not in meta
            and not meta.get("awaiting_pr")
            and _legacy_pid_evidence_agrees(
                meta.get("worker_pid"), task_worker_pid
            )
            and _legacy_worker_tree_gone(pid)
        ):
            _log.info(
                "Reaper: confirmed legacy worker tree for task %s is gone",
                task_id,
            )
            return True, True
        _log.warning(
            "Reaper: deferring task %s because worker process identity is unknown",
            task_id,
        )
        return False, False
    try:
        terminated = _d().terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=db_path,
            identity=identity,
            cleanup_only=True,
            execution_id=_worker_execution_id(meta),
            defer_cleanup=True,
        )
    except Exception as exc:
        if not (
            _is_worker_teardown_unconfirmed(exc)
            or _is_stop_marker_error(exc)
            or isinstance(exc, (OSError, ValueError))
        ):
            raise
        _log.warning(
            "Reaper: deferring task %s because process-group cleanup failed: %s",
            task_id,
            exc,
        )
        return False, False
    if terminated is not True:
        _log.warning(
            "Reaper: deferring task %s because process-group cleanup was not confirmed",
            task_id,
        )
        return False, False
    return True, False

def _clear_superseded_pending_verdict(
    conn: sqlite3.Connection, task_id: str
) -> bool:
    """Discard a pending verdict only when persisted metadata proves it stale."""
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None or row["status"] != "running":
        return False
    raw_metadata = row["metadata"]
    current_meta = _parse_task_metadata(raw_metadata)
    execution_id = _worker_execution_id(current_meta)
    pending = current_meta.get("pending_worker_transition")
    pending_execution_id = (
        pending.get("worker_execution_id") if isinstance(pending, dict) else None
    )
    pending_timeout = current_meta.get("pending_worker_timeout")
    timeout_execution_id = (
        pending_timeout.get("worker_execution_id")
        if isinstance(pending_timeout, dict)
        else None
    )
    pending_actor = pending.get("actor") if isinstance(pending, dict) else None
    stale_worker_assignment = (
        isinstance(pending_actor, str)
        and pending_actor.startswith("zf-")
        and row["assignee"] != pending_actor
    )
    has_current_execution = isinstance(execution_id, str) and bool(execution_id)
    stale_transition = stale_worker_assignment or (
        pending is not None
        and has_current_execution
        and isinstance(pending_execution_id, str)
        and bool(pending_execution_id)
        and pending_execution_id != execution_id
    )
    stale_timeout = (
        pending_timeout is not None
        and has_current_execution
        and isinstance(timeout_execution_id, str)
        and bool(timeout_execution_id)
        and timeout_execution_id != execution_id
    )
    if not stale_transition and not stale_timeout:
        return False
    if stale_transition:
        current_meta.pop("pending_worker_transition", None)
    if stale_timeout:
        current_meta.pop("pending_worker_timeout", None)
    cursor = conn.execute(
        "UPDATE tasks SET metadata = ?, updated_at = ? "
        "WHERE id = ? AND status IS ? AND assignee IS ? AND metadata IS ?",
        (
            json.dumps(current_meta),
            int(time.time()),
            task_id,
            row["status"],
            row["assignee"],
            raw_metadata,
        ),
    )
    return cursor.rowcount == 1



def _apply_pending_worker_transition(
    conn: sqlite3.Connection,
    task_id: str,
    meta: dict[str, Any],
    worker_teardown_snapshot: dict[str, Any] | None = None,
) -> bool:
    """Apply a worker-requested transition only after its process has exited."""
    try:
        row = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(
            "SELECT status, assignee, metadata, NULL AS worker_pid, "
            "NULL AS started_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    if row is None or row["status"] != "running":
        return False
    if worker_teardown_snapshot is None:
        worker_teardown_snapshot = _worker_teardown_snapshot(row)
    current_meta = _parse_task_metadata(row["metadata"])
    pending = current_meta.get("pending_worker_transition")
    if not isinstance(pending, dict):
        _clear_superseded_pending_verdict(conn, task_id)
        _log.warning(
            "Reaper: deferring task %s because its pending worker transition is malformed",
            task_id,
        )
        return False
    execution_id = pending.get("worker_execution_id")
    status = pending.get("status")
    patch = pending.get("metadata_patch")
    actor = pending.get("actor")
    if (
        isinstance(actor, str)
        and actor.startswith("zf-")
        and row["assignee"] != actor
    ):
        _clear_superseded_pending_verdict(conn, task_id)
        _log.warning(
            "Reaper: discarding task %s worker verdict because its assignee changed",
            task_id,
        )
        return False
    is_blocked_verdict = (
        status == "blocked"
        and isinstance(patch, dict)
        and isinstance(actor, str)
        and actor.startswith("zf-")
    )
    is_orchestrator_triage = (
        row["status"] == "running"
        and status == "triage"
        and isinstance(patch, dict)
        and pending.get("blocked_reason") is None
        and patch == {}
        and actor == "zf-orchestrator"
        and row["assignee"] == "zf-orchestrator"
        and pending.get("target_assignee") == "human"
    )
    if (
        not isinstance(execution_id, str)
        or not execution_id
        or _worker_execution_id(current_meta) != execution_id
        or _worker_execution_id(meta) != execution_id
        or not (is_blocked_verdict or is_orchestrator_triage)
    ):
        _clear_superseded_pending_verdict(conn, task_id)
        _log.warning(
            "Reaper: deferring task %s because its pending worker transition is incomplete or stale",
            task_id,
        )
        return False
    if is_blocked_verdict:
        verdict_patch = {
            key: value
            for key, value in patch.items()
            if key in {"blocked_reason", "blocked_reason_type"}
        }
        verdict_patch.update(
            reviewer_handoff_pending=None,
            last_reviewer_handoff_error=None,
            reviewer_handoff_worker_stop_unconfirmed=None,
        )
    else:
        verdict_patch = patch
    try:
        transition_task(
            conn,
            task_id,
            status,
            target_assignee=pending.get("target_assignee"),
            blocked_reason=pending.get("blocked_reason"),
            metadata_patch=verdict_patch,
            actor=actor,
            comment=pending.get("comment"),
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot=worker_teardown_snapshot,
            expected_assignee=actor,
            finalize_worker_session=True,
        )
    except Exception as exc:
        if not (
            _is_worker_teardown_unconfirmed(exc)
            or isinstance(exc, (OSError, ValueError))
        ):
            raise
        _clear_superseded_pending_verdict(conn, task_id)
        _log.warning(
            "Reaper: deferring pending worker transition for task %s: %s",
            task_id,
            exc,
        )
        return False
    return True



def _worker_log_path(task_id: str) -> Path:
    """Return the canonical worker log path for a task."""
    from paths import get_hermes_home

    return get_hermes_home() / "logs" / f"worker_{task_id}.log"


def _parse_task_metadata(metadata: str | None) -> dict[str, Any]:
    """Decode task metadata, returning an empty dict when it is empty or invalid."""
    try:
        return json.loads(metadata or "{}")
    except Exception:
        return {}


_APPROVAL_FAILURE_MARKERS = (
    "approval required",
    "command requires approval",
    "requires user approval",
    "interactive approval",
    "eof when reading a line",
)


def _is_unattended_approval_failure(task_id: str) -> bool:
    """Return True when unattended approvals are off and worker log indicates an approval prompt."""
    from .worker_spawner import is_unattended_approvals_enabled

    if is_unattended_approvals_enabled():
        return False
    log_path = _worker_log_path(task_id)
    if not log_path.is_file():
        return False
    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as f:
            if size > 4096:
                f.seek(size - 4096)
            tail = f.read().decode("utf-8", errors="ignore").lower()
        return any(marker in tail for marker in _APPROVAL_FAILURE_MARKERS)
    except OSError:
        return False


# Ad-hoc reaper DB connections match the dispatcher convention
# (dispatcher/scheduler.py run_dispatch_cycle uses busy_timeout=15000): a WAL
# database can be briefly held by the dashboard process (many open connections
# plus an active writer), and a plain connect() with no busy window aborts the
# watchdog tick with sqlite3.OperationalError "database is locked".
_BUSY_TIMEOUT_MS = 15000


def _open_reaper_conn(db_path: Path) -> sqlite3.Connection:
    """Open a reaper DB connection with a WAL-tolerant busy timeout."""
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
    return conn


def _compute_stuck_state(
    now: int,
    started_at: Any,
    log_path: Path,
    task_timeout: int,
    inactivity_timeout: int,
    is_dead: bool | None = None,
    pid: int | None = None,
) -> tuple[bool, str | None, int]:
    """Compute (is_stuck, stuck_reason, idle_seconds) for a running task.

    Single source of truth for stuck-worker semantics, shared by
    ``reap_active_workers()`` (the only path that kills processes) and
    ``check_stuck_tasks()`` (the reporting/manual-reap detector) so the two
    gates cannot drift apart.
    """
    running_seconds = max(0, now - int(started_at))

    idle_seconds: int | None = None
    if log_path.exists():
        try:
            mtime = int(log_path.stat().st_mtime)
            if mtime > int(started_at):
                # Fresh mtime: authoritative evidence of the last write.
                idle_seconds = max(0, now - mtime)
        except Exception:
            idle_seconds = None

    is_stuck = False
    stuck_reason = None

    if is_dead is None:
        is_dead = False
    if is_dead:
        is_stuck = True
        stuck_reason = (
            f"Worker process PID {pid} is dead/not found"
            if pid
            else "Worker process not found / session lost"
        )
    elif running_seconds > task_timeout:
        is_stuck = True
        stuck_reason = (
            f"Exceeded running timeout ({running_seconds}s > {task_timeout}s)"
        )
    elif (
        running_seconds > inactivity_timeout
        and idle_seconds is not None
        and idle_seconds > inactivity_timeout
    ):
        is_stuck = True
        stuck_reason = f"Worker inactive with no updates for {idle_seconds}s (limit {inactivity_timeout}s)"

    # Report a display-safe int: a stale/absent log has no inactivity evidence,
    # so surface the running time, but the inactivity gate above has already refused to fire on it.
    reported_idle = running_seconds if idle_seconds is None else idle_seconds
    return is_stuck, stuck_reason, reported_idle


def _mark_task_session_ended(
    meta: dict[str, Any], now: int, final_status: str = "finished"
) -> dict[str, Any]:
    """Helper to finalize the ongoing session entry in task metadata."""
    sessions = meta.get("sessions")
    if isinstance(sessions, list):
        for s in sessions:
            if isinstance(s, dict) and s.get("status") == "ongoing":
                s["status"] = final_status
                if not s.get("ended_at"):
                    s["ended_at"] = now
    return meta


def _current_worker_handle(
    task_id: str, meta: dict[str, Any], db_path: str | Path
):
    """Return a registry handle only when its full identity matches the task."""
    proc = _active_workers.get(task_id)
    raw_pid = meta.get("worker_pid")
    try:
        recorded = int(raw_pid) if raw_pid is not None else None
    except (TypeError, ValueError):
        recorded = None
    if proc is not None and not _registry_handle_matches_pending_outcomes(meta, proc):
        return None, recorded

    handle_pid = getattr(proc, "pid", None) if proc is not None else None
    if recorded is None:
        if proc is None:
            return None, None
        registered = _valid_worker_identity(
            get_worker_process_identity(task_id, db_path=db_path),
            handle_pid,
            db_path,
        )
        if registered is None:
            _log.warning(
                "Reaper: preserving registry handle for workerless task %s "
                "(handle pid %s)",
                task_id,
                handle_pid,
            )
            return None, None
        pid = handle_pid
    else:
        pid = recorded

    expected = _worker_process_identity(task_id, meta, pid, db_path)
    if proc is not None:
        registered = _valid_worker_identity(
            get_worker_process_identity(task_id, db_path=db_path),
            handle_pid,
            db_path,
        )
        same_identity = (
            expected is not None
            and registered is not None
            and handle_pid == expected.get("pid")
            and expected.get("pid") == registered.get("pid")
            and expected.get("token") == registered.get("token")
            and _canonical_path(expected.get("db_path"))
            == _canonical_path(registered.get("db_path"))
        )
        if not same_identity or handle_pid != pid:
            _log.warning(
                "Reaper: preserving unowned or stale in-process handle for task %s "
                "(handle pid %s, recorded pid %s)",
                task_id,
                handle_pid,
                recorded,
            )
            proc = None
            if recorded is None:
                pid = None
    return proc, pid


def reap_active_workers(
    cursor: sqlite3.Cursor,
    now: int,
    db_path: str | Path | None = None,
    *,
    excluded_task_ids: Collection[str] = (),
    post_commit_callbacks: list[Callable[[], None]] | None = None,
) -> int:
    """Check running tasks and reap finished, crashed, or stuck worker processes."""
    marker_db_path = database_path_for_connection(
        cursor.connection, fallback=db_path
    )
    timeout_snapshot_columns = (
        "status", "assignee", "metadata", "updated_at", "worker_pid", "started_at"
    )
    try:
        cursor.execute(
            "SELECT id, title, status, assignee, metadata, updated_at, created_at, "
            "worker_pid, started_at FROM tasks WHERE status = 'running' OR "
            "(status = 'triage' AND metadata LIKE '%\"status\": \"ongoing\"%')"
        )
    except sqlite3.OperationalError:
        timeout_snapshot_columns = timeout_snapshot_columns[:-1]
        try:
            cursor.execute(
                "SELECT id, title, status, assignee, metadata, updated_at, "
                "created_at, worker_pid, NULL AS started_at FROM tasks WHERE "
                "status = 'running' OR (status = 'triage' AND metadata LIKE "
                "'%\"status\": \"ongoing\"%')"
            )
        except sqlite3.OperationalError:
            timeout_snapshot_columns = timeout_snapshot_columns[:-1]
            cursor.execute(
                "SELECT id, title, status, assignee, metadata, updated_at, "
                "created_at, NULL AS worker_pid, NULL AS started_at FROM tasks "
                "WHERE status = 'running' OR (status = 'triage' AND metadata LIKE "
                "'%\"status\": \"ongoing\"%')"
            )
    running_rows = cursor.fetchall()
    timeout_snapshot_where = "id IS ? AND " + " AND ".join(
        f"{column} IS ?" for column in timeout_snapshot_columns
    )
    reaped = 0

    task_timeout = _d().get_task_timeout_seconds(cursor)
    inactivity_timeout = _d().get_inactivity_timeout_seconds(cursor)
    conn = cursor.connection

    for row in running_rows:
        task_id = str(row["id"])
        if task_id in excluded_task_ids:
            continue
        row_status = str(row["status"]) if "status" in row.keys() else "running"
        teardown_snapshot = _worker_teardown_snapshot(row)
        curr_asgn = (
            str(row["assignee"])
            if ("assignee" in row.keys() and row["assignee"])
            else ""
        )
        meta = _parse_task_metadata(row["metadata"])
        metadata_pid = meta.get("worker_pid")
        column_pid = row["worker_pid"] if "worker_pid" in row.keys() else None
        if (
            metadata_pid is not None
            and column_pid is not None
            and not _legacy_pid_evidence_agrees(metadata_pid, column_pid)
        ):
            _log.warning(
                "Reaper: deferring task %s because metadata and task-column "
                "worker PIDs conflict",
                task_id,
            )
            continue
        awaiting_builder_packaging = (
            row_status == "running"
            and meta.get("awaiting_pr") is True
            and curr_asgn.strip().lower()
            not in {"human", "zf-reviewer", "zf-orchestrator"}
        )
        if (
            awaiting_builder_packaging
            and "worker_execution_id" not in meta
            and "worker_process_identity" not in meta
            and (metadata_pid is not None or column_pid is not None)
        ):
            # The legacy builder already requested packaging. Its absent process
            # is not a lost-worker outcome, and no persisted identity can authorize
            # a stop. Detach only the exact row for which the whole session is gone.
            sessions = meta.get("sessions")
            if (
                not _legacy_pid_evidence_agrees(metadata_pid, column_pid)
                or meta.get("superseded_worker_stop_pending")
                or "pending_worker_transition" in meta
                or "pending_worker_timeout" in meta
                or (
                    isinstance(sessions, list)
                    and any(
                        isinstance(session, dict)
                        and session.get("status") == "ongoing"
                        and session.get("pid") is not None
                        and not _legacy_pid_evidence_agrees(session["pid"], column_pid)
                        for session in sessions
                    )
                )
            ):
                continue
            try:
                registered_identity = get_worker_process_identity(
                    task_id, db_path=marker_db_path
                )
            except (OSError, ValueError):
                continue
            if registered_identity is not None or not _legacy_worker_tree_gone(column_pid):
                continue
            _mark_task_session_ended(meta, now)
            for key in (
                "worker_pid",
                "started_at",
                "session_id",
                "spawning_at",
                "worker_teardown_unconfirmed",
                "reviewer_handoff_worker_stop_unconfirmed",
            ):
                meta.pop(key, None)
            meta["legacy_packaging_worker_detached"] = True
            clear_started_at = (
                ", started_at = NULL"
                if "started_at" in timeout_snapshot_columns
                else ""
            )
            cursor.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ?, worker_pid = NULL"
                + clear_started_at
                + " WHERE "
                + timeout_snapshot_where,
                (
                    json.dumps(meta),
                    now,
                    task_id,
                    *(row[column] for column in timeout_snapshot_columns),
                ),
            )
            if cursor.rowcount == 1:
                reaped += 1
                _log.info(
                    "Reaper: detached absent legacy packaging worker for %s", task_id
                )
            continue

        worker_execution_id = _worker_execution_id(meta)

        proc, pid = _current_worker_handle(
            task_id,
            {**meta, "worker_pid": meta.get("worker_pid") or row["worker_pid"]},
            marker_db_path,
        )

        sessions = meta.get("sessions")
        has_ongoing_session = isinstance(sessions, list) and any(
            isinstance(session, dict) and session.get("status") == "ongoing"
            for session in sessions
        )
        worker_identity = _worker_process_identity(
            task_id, meta, pid, marker_db_path
        )
        if worker_identity is None and any(_pending_worker_outcomes(meta)):
            _log.warning(
                "Reaper: deferring task %s because its pending worker outcome "
                "has no exact stop target",
                task_id,
            )
            continue
        pending_timeout = _pending_timeout_for_pid(meta, pid, worker_execution_id)
        batch_timeout_cas = None
        if pending_timeout is not None:
            timeout_snapshot_values = (
                task_id, *(row[column] for column in timeout_snapshot_columns)
            )
            try:
                committed = _committed_timeout_snapshot_matches(
                    conn,
                    timeout_snapshot_where,
                    timeout_snapshot_values,
                )
            except sqlite3.Error as exc:
                _log.warning(
                    "Reaper: could not read committed timeout intent for task %s: %s",
                    task_id,
                    exc,
                )
                continue
            if not committed:
                continue
            timeout_reason = str(
                pending_timeout.get("reason") or "Worker timeout/inactivity"
            )
            if pending_timeout.get("policy") == "block":
                batch_timeout_cas = (
                    timeout_snapshot_where,
                    timeout_snapshot_values,
                    "worker_pid" in timeout_snapshot_columns,
                )
        # A committed batch timeout owns the outcome for this exact execution.
        # For automatic timeouts, a pending worker verdict still wins.
        apply_worker_transition = (
            batch_timeout_cas is None and "pending_worker_transition" in meta
        )
        try:
            retcode, proc_state = _probe_worker(
                task_id,
                proc,
                pid,
                marker_db_path,
                worker_identity,
            )
        except Exception as exc:
            if not (
                _is_stop_marker_error(exc)
                or isinstance(exc, (OSError, ValueError))
            ):
                raise
            _log.warning(
                "Reaper: deferring task %s because worker state could not be "
                "probed safely: %s",
                task_id,
                exc,
            )
            continue

        if retcode is not None:
            # A completed wrapper can leave descendants in its process group.
            # Only its persisted identity may authorize group teardown.
            teardown_confirmed, legacy_absence_confirmed = (
                _terminate_exited_worker_group(
                    task_id,
                    proc,
                    pid,
                    meta,
                    marker_db_path,
                    task_worker_pid=column_pid,
                )
            )
            if not teardown_confirmed:
                continue

            try:
                deliberate_stop = (
                    pending_timeout is None
                    and _has_deliberate_stop(
                        task_id, pid, worker_execution_id, marker_db_path
                    )
                )
            except Exception as exc:
                if not (
                    _is_stop_marker_error(exc)
                    or isinstance(exc, (OSError, ValueError))
                ):
                    raise
                _log.warning(
                    "Reaper: deferring task %s because its stop marker "
                    "could not be inspected: %s",
                    task_id,
                    exc,
                )
                continue
            if apply_worker_transition:
                if not _apply_pending_worker_transition(
                    conn, task_id, meta, teardown_snapshot
                ):
                    continue
                _defer_reaped_worker_cleanup(
                    conn, post_commit_callbacks, task_id, pid, worker_identity,
                    marker_db_path, execution_id=worker_execution_id
                )
                reaped += 1
                continue
            if pending_timeout is not None:
                if not _apply_timeout_failure(
                    cursor,
                    task_id,
                    meta,
                    now,
                    timeout_reason,
                    row_status,
                    curr_asgn,
                    teardown_snapshot,
                    worker_execution_id=worker_execution_id,
                    batch_timeout_cas=batch_timeout_cas,
                ):
                    continue
                _defer_reaped_worker_cleanup(
                    conn, post_commit_callbacks, task_id, pid, worker_identity,
                    marker_db_path, execution_id=worker_execution_id
                )
                reaped += 1
                continue
            if deliberate_stop:
                if not _record_deliberate_stop(
                    cursor,
                    task_id,
                    pid,
                    meta,
                    now,
                    f"exit code {retcode}",
                    expected_status=row_status,
                    expected_assignee=row["assignee"],
                    expected_metadata=row["metadata"],
                    expected_worker_pid=row["worker_pid"],
                ):
                    continue
                _consume_recorded_deliberate_stop(
                    task_id,
                    pid,
                    worker_execution_id,
                    marker_db_path,
                    conn,
                    worker_identity,
                    now,
                    post_commit_callbacks,
                )
                reaped += 1
                continue
            if retcode == 0:
                cursor.execute(
                    "SELECT assignee, status, title FROM tasks WHERE id = ?",
                    (task_id,),
                )
                t_check = cursor.fetchone()
                if t_check:
                    curr_asgn = t_check["assignee"] or curr_asgn
                    curr_stat = t_check["status"] or row_status
                else:
                    curr_stat = row_status

                meta = _d()._mark_task_session_ended(meta, now, "finished")
                meta["worker_process_identity"] = None
                # Set to None so transition_task deletes these keys from stored
                # metadata (transition_task re-reads the row and merges the patch;
                # a popped key would survive the merge).
                meta["worker_failure_retries"] = None
                meta["last_worker_failure"] = None
                meta.pop("worker_pid", None)
                meta.pop("session_id", None)
                meta.pop("started_at", None)

                is_triage_task = (
                    curr_stat == "triage"
                    or (
                        curr_asgn in ("zf-orchestrator", "zf-goldfish")
                        and meta.get("triage_phase") != "recovery"
                    )
                    or meta.get("triage_phase")
                    in ("elephant_drafting", "goldfish_auditing", "human_approval")
                    or bool(meta.get("awaiting_interview"))
                    or bool(meta.get("awaiting_approval"))
                )
                blocked_reason = str(meta.get("blocked_reason") or "").lower()
                target_asgn = curr_asgn

                if meta.get("triage_phase") == "recovery":
                    if curr_stat == "running":
                        meta["orchestrator_recovery_count"] = max(
                            1, int(meta.get("orchestrator_recovery_count", 0))
                        )
                        meta["permanently_blocked"] = True
                        meta["blocked_reason_type"] = "stuck"
                        meta["triage_phase"] = None
                        target_status = "blocked"
                        target_asgn = "human"
                    else:
                        target_status = curr_stat
                        target_asgn = curr_asgn
                elif is_triage_task and (
                    "grill" in blocked_reason
                    or "interview" in blocked_reason
                    or "human" in blocked_reason
                    or curr_asgn == "human"
                    or meta.get("awaiting_interview")
                ):
                    target_status = "triage"
                    target_asgn = "human"
                    meta["blocked_reason"] = None
                    meta["awaiting_interview"] = True
                elif curr_asgn == "zf-goldfish":
                    target_status = "triage"
                    target_asgn = "human"
                    meta["triage_phase"] = "human_approval"
                    meta["awaiting_approval"] = True
                elif curr_asgn == "zf-orchestrator" and (
                    meta.get("triage_phase") == "elephant_drafting"
                    or meta.get("egm")
                    or (meta.get("specification") and meta.get("egm") is not False)
                ):
                    target_status = "todo"
                    target_asgn = "zf-goldfish"
                    meta["triage_phase"] = "goldfish_auditing"
                elif curr_stat in ("blocked", "todo", "triage"):
                    target_status = curr_stat
                elif is_triage_task:
                    target_status = "triage"
                elif curr_asgn == "zf-reviewer":
                    # Reviewer exited cleanly without recording a verdict via
                    # `block --reason approved|changes-requested|human-gate`.
                    # Never stamp awaiting_pr (builder-only packaging state);
                    # park in blocked (human-gate) so pr_poll can still act on
                    # GitHub review decisions/comments or a human can resolve it.
                    target_status = "blocked"
                    target_asgn = "human"
                    meta["awaiting_pr"] = None
                    meta["blocked_reason"] = (
                        "Reviewer exited without recording a verdict; awaiting human review"
                    )
                    meta["blocked_reason_type"] = "human-gate"
                else:
                    target_status = "running"
                    meta["awaiting_pr"] = True
                    meta["permanently_blocked"] = None
                    meta["blocked_reason"] = None
                    meta["blocked_reason_type"] = None

                if not _transition_after_worker_loss(
                    conn,
                    task_id,
                    target_status,
                    target_assignee=target_asgn,
                    metadata_patch=meta,
                    actor="dispatcher",
                    worker_teardown_done=True,
                    worker_teardown_snapshot=teardown_snapshot,
                    worker_execution_id=worker_execution_id,
                    legacy_worker_absence_confirmed=legacy_absence_confirmed,
                ):
                    continue
                _defer_reaped_worker_cleanup(
                    conn, post_commit_callbacks, task_id, pid, worker_identity,
                    marker_db_path, execution_id=worker_execution_id
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_done', ?, ?)",
                    (
                        task_id,
                        f"Worker process completed successfully (exit 0); status set to {target_status} ({target_asgn})",
                        now,
                    ),
                )
                _log.info(
                    "Worker for task %s finished successfully (exit 0); moved to %s (%s)",
                    task_id,
                    target_status,
                    target_asgn,
                )
            else:
                cursor.execute(
                    "SELECT assignee, status, title FROM tasks WHERE id = ?",
                    (task_id,),
                )
                t_check = cursor.fetchone()
                curr_stat = t_check["status"] if t_check else row_status
                if curr_stat in ("todo", "done"):
                    # A task transition won the race with this worker exit.
                    # Its row now owns the metadata and execution token; never
                    # finalize it from the stale running snapshot captured above.
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    _log.info(
                        "Worker for task %s exited with code %d but task is already in %s; keeping %s",
                        task_id,
                        retcode,
                        curr_stat,
                        curr_stat,
                    )
                    reaped += 1
                    continue

                meta = _d()._mark_task_session_ended(meta, now, "failed")
                meta["worker_process_identity"] = None
                if _is_unattended_approval_failure(task_id):
                    reason = (
                        "Worker stopped on an approval prompt while unattended approvals are disabled. "
                        "Configure command allowlists in zf-*/config.yaml or enable allow_unattended_approvals."
                    )
                    meta["blocked_reason"] = reason
                    meta["blocked_reason_type"] = "human-gate"
                    if not _transition_after_worker_loss(
                        conn,
                        task_id,
                        "blocked",
                        blocked_reason=reason,
                        metadata_patch=meta,
                        actor="dispatcher",
                        worker_teardown_done=True,
                        worker_teardown_snapshot=teardown_snapshot,
                        worker_execution_id=worker_execution_id,
                        legacy_worker_absence_confirmed=legacy_absence_confirmed,
                        comment=f"Blocked: {reason}",
                    ):
                        continue
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_approval_blocked', ?, ?)",
                        (task_id, reason, now),
                    )
                    _log.warning(
                        "Worker for task %s blocked on unattended approval prompt (code %d)",
                        task_id,
                        retcode,
                    )
                    reaped += 1
                    continue

                fail_retries = int(meta.get("worker_failure_retries", 0)) + 1
                meta["worker_failure_retries"] = fail_retries
                meta["last_worker_failure"] = {"retcode": retcode, "failed_at": now}
                max_worker_retries = _d().get_max_worker_retries()
                if fail_retries >= max_worker_retries:
                    reason = f"Worker process failed {fail_retries} times (limit {max_worker_retries})"
                    meta["blocked_reason"] = reason
                    if (
                        curr_asgn != "zf-orchestrator"
                        and int(meta.get("orchestrator_recovery_count", 0)) < 1
                    ):
                        meta["awaiting_pr"] = None
                        meta["triage_phase"] = "recovery"
                        if not _transition_after_worker_loss(
                            conn,
                            task_id,
                            "todo",
                            target_assignee="zf-orchestrator",
                            blocked_reason=reason,
                            metadata_patch=meta,
                            actor="dispatcher",
                            worker_teardown_done=True,
                            worker_teardown_snapshot=teardown_snapshot,
                            worker_execution_id=worker_execution_id,
                            legacy_worker_absence_confirmed=legacy_absence_confirmed,
                        ):
                            continue
                    else:
                        meta["permanently_blocked"] = True
                        meta["blocked_reason_type"] = "stuck"
                        if not _transition_after_worker_loss(
                            conn,
                            task_id,
                            "blocked",
                            target_assignee="human",
                            blocked_reason=reason,
                            metadata_patch=meta,
                            actor="dispatcher",
                            worker_teardown_done=True,
                            worker_teardown_snapshot=teardown_snapshot,
                            worker_execution_id=worker_execution_id,
                            legacy_worker_absence_confirmed=legacy_absence_confirmed,
                            comment=f"Blocked: {reason}",
                        ):
                            continue
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_failed_permanently', ?, ?)",
                        (
                            task_id,
                            f"Worker process failed with exit code {retcode} ({fail_retries}/{max_worker_retries} retries exceeded); task permanently blocked",
                            now,
                        ),
                    )
                    _log.warning(
                        "Worker for task %s permanently blocked after %d failures (code %d)",
                        task_id,
                        fail_retries,
                        retcode,
                    )
                else:
                    reason = f"Worker process exited with code {retcode} (attempt {fail_retries}/{max_worker_retries})"
                    meta["blocked_reason"] = reason
                    retry_status = (
                        "triage"
                        if (
                            row_status == "running"
                            and curr_asgn == "zf-orchestrator"
                            and meta.get("triage_phase") != "recovery"
                        )
                        else ("todo" if row_status == "running" else "blocked")
                    )
                    if not _transition_after_worker_loss(
                        conn,
                        task_id,
                        retry_status,
                        blocked_reason=reason,
                        metadata_patch=meta,
                        actor="dispatcher",
                        worker_teardown_done=True,
                        worker_teardown_snapshot=teardown_snapshot,
                        worker_execution_id=worker_execution_id,
                        legacy_worker_absence_confirmed=legacy_absence_confirmed,
                        comment=f"Retrying: {reason}",
                    ):
                        continue
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_failed', ?, ?)",
                        (
                            task_id,
                            f"Worker process exited with code {retcode} (attempt {fail_retries}/{max_worker_retries}); queued for retry",
                            now,
                        ),
                    )
                    _log.warning(
                        "Worker for task %s failed with exit code %d; queued for retry",
                        task_id,
                        retcode,
                    )
            reaped += 1
            continue
        elif proc is None and pid:
            if proc_state == ProcessState.CRASHED:
                teardown_confirmed, legacy_absence_confirmed = (
                    _terminate_exited_worker_group(
                        task_id,
                        None,
                        pid,
                        meta,
                        marker_db_path,
                        task_worker_pid=column_pid,
                    )
                )
                if not teardown_confirmed:
                    continue
                try:
                    deliberate_stop = (
                        pending_timeout is None
                        and _has_deliberate_stop(
                            task_id, pid, worker_execution_id, marker_db_path
                        )
                    )
                except Exception as exc:
                    if not (
                        _is_stop_marker_error(exc)
                        or isinstance(exc, (OSError, ValueError))
                    ):
                        raise
                    _log.warning(
                        "Reaper: deferring task %s because its stop marker "
                        "could not be inspected: %s",
                        task_id,
                        exc,
                    )
                    continue
                if apply_worker_transition:
                    if not _apply_pending_worker_transition(
                        conn, task_id, meta, teardown_snapshot
                    ):
                        continue
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    reaped += 1
                    continue
                if pending_timeout is not None:
                    try:
                        timeout_applied = _apply_timeout_failure(
                            cursor,
                            task_id,
                            meta,
                            now,
                            timeout_reason,
                            row_status,
                            curr_asgn,
                            teardown_snapshot,
                            worker_execution_id=_worker_execution_id(meta),
                            batch_timeout_cas=batch_timeout_cas,
                        )
                    except (OSError, ValueError) as exc:
                        _log.warning(
                            "Reaper: deferring timed-out task %s because worker "
                            "teardown could not be confirmed: %s",
                            task_id,
                            exc,
                        )
                        continue
                    if not timeout_applied:
                        continue
                    _defer_reaped_worker_cleanup(
                        conn, post_commit_callbacks, task_id, pid, worker_identity,
                        marker_db_path, execution_id=worker_execution_id
                    )
                    reaped += 1
                    continue
                if deliberate_stop:
                    if not _record_deliberate_stop(
                        cursor,
                        task_id,
                        int(pid),
                        meta,
                        now,
                        "process gone",
                        expected_status=row_status,
                        expected_assignee=row["assignee"],
                        expected_metadata=row["metadata"],
                        expected_worker_pid=row["worker_pid"],
                    ):
                        continue
                    _consume_recorded_deliberate_stop(
                        task_id,
                        pid,
                        _worker_execution_id(meta),
                        marker_db_path,
                        conn,
                        worker_identity,
                        now,
                        post_commit_callbacks,
                    )
                    reaped += 1
                    continue
                meta = _d()._mark_task_session_ended(meta, now, "lost")
                meta["worker_process_identity"] = None
                fail_retries = int(meta.get("worker_failure_retries", 0)) + 1
                meta["worker_failure_retries"] = fail_retries
                meta["last_worker_failure"] = {
                    "retcode": -1,
                    "reason": "PID not found",
                    "failed_at": now,
                }
                max_worker_retries = _d().get_max_worker_retries()
                if fail_retries >= max_worker_retries:
                    reason = (
                        f"Worker lost {fail_retries} times (limit {max_worker_retries})"
                    )
                    meta["blocked_reason"] = reason
                    if (
                        curr_asgn != "zf-orchestrator"
                        and int(meta.get("orchestrator_recovery_count", 0)) < 1
                    ):
                        meta["awaiting_pr"] = None
                        meta["triage_phase"] = "recovery"
                        if not _transition_after_worker_loss(
                            conn,
                            task_id,
                            "todo",
                            target_assignee="zf-orchestrator",
                            blocked_reason=reason,
                            metadata_patch=meta,
                            actor="dispatcher",
                            worker_teardown_done=True,
                            worker_teardown_snapshot=teardown_snapshot,
                            worker_execution_id=worker_execution_id,
                            legacy_worker_absence_confirmed=legacy_absence_confirmed,
                        ):
                            continue
                    else:
                        meta["permanently_blocked"] = True
                        meta["blocked_reason_type"] = "stuck"
                        if not _transition_after_worker_loss(
                            conn,
                            task_id,
                            "blocked",
                            target_assignee="human",
                            blocked_reason=reason,
                            metadata_patch=meta,
                            actor="dispatcher",
                            worker_teardown_done=True,
                            worker_teardown_snapshot=teardown_snapshot,
                            worker_execution_id=worker_execution_id,
                            legacy_worker_absence_confirmed=legacy_absence_confirmed,
                            comment=f"Blocked: {reason}",
                        ):
                            continue
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_failed_permanently', ?, ?)",
                        (
                            task_id,
                            f"Worker process PID {pid} not found ({fail_retries}/{max_worker_retries} retries exceeded); task permanently blocked",
                            now,
                        ),
                    )
                else:
                    reason = f"Worker process PID {pid} not found (attempt {fail_retries}/{max_worker_retries})"
                    meta["blocked_reason"] = reason
                    retry_status = (
                        "triage"
                        if (
                            row_status == "running"
                            and curr_asgn == "zf-orchestrator"
                            and meta.get("triage_phase") != "recovery"
                        )
                        else ("todo" if row_status == "running" else "blocked")
                    )
                    if not _transition_after_worker_loss(
                        conn,
                        task_id,
                        retry_status,
                        blocked_reason=reason,
                        metadata_patch=meta,
                        actor="dispatcher",
                        worker_teardown_done=True,
                        worker_teardown_snapshot=teardown_snapshot,
                        worker_execution_id=worker_execution_id,
                        legacy_worker_absence_confirmed=legacy_absence_confirmed,
                        comment=f"Retrying: {reason}",
                    ):
                        continue
                    cursor.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_lost', ?, ?)",
                        (
                            task_id,
                            f"Worker process PID {pid} not found (attempt {fail_retries}/{max_worker_retries}); queued for retry",
                            now,
                        ),
                    )
                _defer_reaped_worker_cleanup(
                    conn, post_commit_callbacks, task_id, pid, worker_identity,
                    marker_db_path, execution_id=worker_execution_id
                )
                _log.warning(
                    "Worker PID %d for task %s not found; retry/block policy applied "
                    "(see task activity for the resulting status)",
                    pid,
                    task_id,
                )
                reaped += 1
                continue
        elif (
            row_status == "running"
            and proc is None
            and not pid
            and not has_ongoing_session
        ):
            if (
                awaiting_builder_packaging
                and meta.get("legacy_packaging_worker_detached") is True
                and "worker_execution_id" not in meta
                and "worker_process_identity" not in meta
            ):
                continue
            claim_age = max(0, now - int(row["updated_at"] or now))
            spawning_at = meta.get("spawning_at")
            spawn_age = max(0, now - int(spawning_at)) if spawning_at else claim_age
            if spawn_age < _d().get_spawn_grace_seconds():
                log_step_state(
                    "reap",
                    task_id,
                    "spawning",
                    f"spawn in flight for {spawn_age}s (grace {_d().get_spawn_grace_seconds()}s); not an orphan yet",
                )
                continue
            orphan_status = (
                "triage"
                if (
                    curr_asgn == "zf-orchestrator"
                    and meta.get("triage_phase") != "recovery"
                )
                else "todo"
            )
            try:
                transition_task(
                    conn,
                    task_id,
                    orphan_status,
                    metadata_patch=(
                        {"reviewer_orphan_recovered": True}
                        if curr_asgn == "zf-reviewer"
                        else None
                    ),
                    actor="dispatcher",
                )
            except WorkerTeardownUnconfirmed as exc:
                orphan_identity = meta.get("worker_process_identity")
                if not (
                    proc is None
                    and pid is None
                    and metadata_pid is None
                    and column_pid is None
                    and isinstance(orphan_identity, dict)
                    and exc.task_id == task_id
                    and exc.pid is None
                    and exc.identity == orphan_identity
                ):
                    raise
                _log.warning(
                    "Reaper: deferring orphaned task %s because its persisted "
                    "worker identity has no PID or registered handle: %s",
                    task_id,
                    exc,
                )
                continue
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'worker_recovered', 'Orphaned running task (no active worker process or session) recovered to todo', ?)",
                (task_id, now),
            )
            _log.warning(
                "Recovered orphaned running task %s to %s (no active worker or session, age %ds)",
                task_id,
                orphan_status,
                claim_age,
            )
            reaped += 1
            continue

        if pending_timeout is None:
            started_at = (
                meta.get("started_at") or row["updated_at"] or row["created_at"] or now
            )
            is_stuck, stuck_reason, _idle = _d()._compute_stuck_state(
                now=now,
                started_at=started_at,
                log_path=_d()._worker_log_path(task_id),
                task_timeout=task_timeout,
                inactivity_timeout=inactivity_timeout,
                is_dead=False,
            )
        else:
            is_stuck, stuck_reason = True, timeout_reason

        if is_stuck:
            if (
                worker_execution_id is None
                or worker_identity is None
                or type(pid) is not int
                or pid <= 1
            ):
                _log.warning(
                    "Reaper: deferring timed-out task %s because its worker "
                    "has no exact stop target",
                    task_id,
                )
                continue
            if pending_timeout is None:
                intent_meta = _timeout_intent_metadata(
                    meta, pid, worker_execution_id, str(stuck_reason), now
                )
                raw_metadata = json.dumps(intent_meta)
                try:
                    ready_to_stop = _persist_worker_timeout(
                        conn,
                        raw_metadata,
                        timeout_snapshot_where,
                        (task_id, *(row[column] for column in timeout_snapshot_columns)),
                    )
                except sqlite3.Error as exc:
                    _log.warning(
                        "Reaper: could not persist timeout intent for task %s: %s",
                        task_id,
                        exc,
                    )
                    continue
                if not ready_to_stop:
                    continue
                meta = intent_meta
                teardown_snapshot["metadata"] = raw_metadata
            try:
                stopped = _d().terminate_worker_process(
                    proc,
                    pid,
                    task_id=task_id,
                    db_path=marker_db_path,
                    identity=worker_identity,
                    execution_id=worker_execution_id,
                    defer_cleanup=True,
                )
            except Exception as exc:
                if not (
                    _is_stop_marker_error(exc)
                    or _is_worker_teardown_unconfirmed(exc)
                    or isinstance(exc, (OSError, ValueError))
                ):
                    raise
                _log.warning(
                    "Reaper: deferring timed-out task %s because worker "
                    "termination could not be confirmed: %s",
                    task_id,
                    exc,
                )
                continue
            if stopped is not True:
                _log.warning(
                    "Reaper: deferring timed-out task %s because worker "
                    "termination could not be confirmed",
                    task_id,
                )
                continue
            if apply_worker_transition:
                if not _apply_pending_worker_transition(
                    conn, task_id, meta, teardown_snapshot
                ):
                    continue
                _defer_reaped_worker_cleanup(
                    conn, post_commit_callbacks, task_id, pid, worker_identity,
                    marker_db_path, execution_id=worker_execution_id
                )
                reaped += 1
                continue
            if not _apply_timeout_failure(
                cursor,
                task_id,
                meta,
                now,
                str(stuck_reason),
                row_status,
                curr_asgn,
                teardown_snapshot,
                worker_execution_id=worker_execution_id,
                batch_timeout_cas=batch_timeout_cas,
            ):
                continue
            _defer_reaped_worker_cleanup(
                conn, post_commit_callbacks, task_id, pid, worker_identity,
                marker_db_path, execution_id=worker_execution_id
            )
            reaped += 1

    return reaped


def check_stuck_tasks(
    cursor: sqlite3.Cursor | None = None,
    db_path: Path | None = None,
    include_blocked: bool = False,
) -> list[dict[str, Any]]:
    """Inspect tasks and identify any that are stuck, inactive, or exhausted."""
    if db_path is None:
        db_path = _d().get_db_path()

    if not db_path.exists():
        return []

    close_conn = False
    if cursor is None:
        conn = _open_reaper_conn(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        close_conn = True

    marker_db_path = database_path_for_connection(
        cursor.connection, fallback=db_path
    )
    now = int(time.time())
    task_timeout = _d().get_task_timeout_seconds(cursor)
    inactivity_timeout = _d().get_inactivity_timeout_seconds(cursor)

    results = []
    try:
        task_columns = {
            str(column[1])
            for column in cursor.execute("PRAGMA table_info(tasks)").fetchall()
        }
        has_worker_pid_column = "worker_pid" in task_columns
        has_started_at_column = "started_at" in task_columns
        worker_pid_select = (
            "worker_pid" if has_worker_pid_column else "NULL AS worker_pid"
        )
        started_at_select = (
            "started_at" if has_started_at_column else "NULL AS started_at"
        )
        cursor.execute(
            "SELECT id, title, status, assignee, workspace_path, metadata, "
            "created_at, updated_at, board_slug, "
            f"{worker_pid_select}, {started_at_select} "
            "FROM tasks WHERE status = 'running'"
        )
        col_names = [description[0] for description in cursor.description or ()]
        for raw_row in cursor.fetchall():
            row = (
                dict(zip(col_names, raw_row))
                if not hasattr(raw_row, "keys")
                else raw_row
            )
            task_id = str(row["id"])
            meta = _parse_task_metadata(row["metadata"])
            column_pid = row["worker_pid"] if has_worker_pid_column else None
            probe_meta = {
                **meta,
                "worker_pid": meta.get("worker_pid") or column_pid,
            }
            proc, pid = _current_worker_handle(
                task_id, probe_meta, marker_db_path
            )
            worker_identity = _worker_process_identity(
                task_id, probe_meta, pid, marker_db_path
            )

            # Unknown ownership is not evidence that the recorded PID is dead.
            is_alive = bool(pid)
            if pid and worker_identity is not None:
                try:
                    if proc is not None:
                        is_alive = proc.poll() is None
                    else:
                        is_alive = _d().is_pid_alive(int(pid))
                except Exception as exc:
                    _log.warning(
                        "Reaper: unable to safely probe worker %s: %s",
                        task_id,
                        exc,
                    )
                    is_alive = True
            started_at = (
                meta.get("started_at") or row["updated_at"] or row["created_at"] or now
            )
            running_seconds = max(0, now - int(started_at))

            is_dead = (not is_alive) and bool(pid)
            if proc is None and not pid and not meta.get("awaiting_pr"):
                sessions = meta.get("sessions")
                has_ongoing = isinstance(sessions, list) and any(
                    isinstance(s, dict) and s.get("status") == "ongoing"
                    for s in sessions
                )
                claim_age = max(0, now - int(row["updated_at"] or now))
                if not has_ongoing and claim_age > _d().get_spawn_grace_seconds():
                    is_dead = True

            is_stuck, stuck_reason, idle_seconds = _d()._compute_stuck_state(
                now=now,
                started_at=started_at,
                log_path=_d()._worker_log_path(task_id),
                task_timeout=task_timeout,
                inactivity_timeout=inactivity_timeout,
                is_dead=is_dead,
                pid=pid,
            )

            stuck_state = None
            if meta.get("awaiting_pr"):
                # State 3: Stuck PR packaging
                pack_age = max(0, now - int(row["updated_at"] or started_at))
                if pack_age > task_timeout:
                    is_stuck = True
                    stuck_reason = f"PR packaging phase timed out after {pack_age}s (limit {task_timeout}s)"
                    stuck_state = "stuck_packaging"
                else:
                    is_stuck = False
                    stuck_reason = None
                    stuck_state = None
            elif is_stuck:
                if is_dead:
                    stuck_state = "dead_worker"
                else:
                    stuck_state = "timeout_inactivity"

            results.append(
                {
                    "id": task_id,
                    "title": row["title"],
                    "board_slug": row["board_slug"]
                    if "board_slug" in row.keys()
                    else None,
                    "worker_pid": (
                        column_pid
                        if has_worker_pid_column
                        else meta.get("worker_pid")
                    ),
                    "worker_process_identity": worker_identity,
                    "worker_execution_id": _worker_execution_id(meta),
                    "is_alive": is_alive,
                    "started_at": started_at,
                    "running_seconds": running_seconds,
                    "idle_seconds": idle_seconds,
                    "is_stuck": is_stuck,
                    "stuck_reason": stuck_reason,
                    "stuck_state": stuck_state,
                    "orchestrator_recovery_count": int(
                        meta.get("orchestrator_recovery_count", 0)
                    ),
                    "timeout_limit": task_timeout,
                    "inactivity_limit": inactivity_timeout,
                    "snapshot_status": row["status"],
                    "snapshot_assignee": row["assignee"],
                    "snapshot_metadata": row["metadata"],
                    "snapshot_worker_pid_column": column_pid,
                    "snapshot_started_at_column": (
                        row["started_at"] if has_started_at_column else None
                    ),
                    "snapshot_has_worker_pid_column": has_worker_pid_column,
                    "snapshot_has_started_at_column": has_started_at_column,
                }
            )

        if include_blocked:
            cursor.execute(
                "SELECT id, title, status, assignee, workspace_path, metadata, created_at, updated_at, board_slug FROM tasks WHERE status = 'blocked'"
            )
            b_col_names = (
                [d[0] for d in cursor.description] if cursor.description else []
            )
            for raw_row in cursor.fetchall():
                row = (
                    dict(zip(b_col_names, raw_row))
                    if not hasattr(raw_row, "keys")
                    else raw_row
                )
                task_id = str(row["id"])
                meta = _parse_task_metadata(row["metadata"])

                # State 4: Failure exhausted stuck tasks eligible for orchestrator recovery
                b_type = str(meta.get("blocked_reason_type") or "").strip().lower()
                is_perm = bool(meta.get("permanently_blocked"))
                if b_type == "stuck" or is_perm:
                    recovery_count = int(meta.get("orchestrator_recovery_count", 0))
                    if recovery_count < 1:
                        reason = (
                            meta.get("blocked_reason")
                            or "Failure retry budget exhausted; task permanently blocked"
                        )
                        results.append(
                            {
                                "id": task_id,
                                "title": row["title"],
                                "board_slug": row["board_slug"]
                                if "board_slug" in row.keys()
                                else None,
                                "assignee": row["assignee"] or "human",
                                "status": "blocked",
                                "worker_pid": None,
                                "is_alive": False,
                                "started_at": row["updated_at"]
                                or row["created_at"]
                                or now,
                                "running_seconds": max(
                                    0, now - int(row["updated_at"] or now)
                                ),
                                "idle_seconds": max(
                                    0, now - int(row["updated_at"] or now)
                                ),
                                "is_stuck": True,
                                "stuck_reason": reason,
                                "stuck_state": "failure_exhausted",
                                "orchestrator_recovery_count": recovery_count,
                                "timeout_limit": task_timeout,
                                "inactivity_limit": inactivity_timeout,
                            }
                        )

        return results
    finally:
        if close_conn:
            try:
                conn.close()
            except Exception:
                pass


def reap_stuck_tasks(
    task_id: str | None = None, db_path: Path | None = None
) -> dict[str, Any]:
    """Manually or programmatically reap stuck tasks or a specific running task.

    Tolerates a WAL database that is briefly locked by another process (the
    dashboard holds many connections plus an active writer). The connection
    sets ``busy_timeout`` (matching the dispatcher convention) and the write
    section retries on ``sqlite3.OperationalError`` "database is locked" with
    exponential backoff, capped at ~30s total. On final failure it logs a
    warning and returns a clean failure dict instead of raising, so a busy DB
    can never abort the watchdog tick again.
    """
    db: Path = db_path if db_path is not None else _d().get_db_path()
    from paths import validate_zerofactory_db_path

    validate_zerofactory_db_path(db)

    now = int(time.time())
    max_wait = 30.0
    deadline = time.monotonic() + max_wait
    attempt = 0
    base_delay = 0.5
    reaped_tasks = []
    reaped_ids = set()

    with _dispatcher_lock:
        while True:
            attempt += 1
            deferred_tasks = []
            try:
                with closing(_open_reaper_conn(db)) as conn, conn:
                    conn.row_factory = sqlite3.Row
                    marker_db_path = database_path_for_connection(
                        conn, fallback=db
                    )
                    cursor = conn.cursor()

                    stuck_list = _d().check_stuck_tasks(
                        cursor=cursor, db_path=marker_db_path
                    )
                    if task_id and not any(
                        item.get("id") == task_id for item in stuck_list
                    ):
                        try:
                            retained_row = cursor.execute(
                                "SELECT id, title, status, assignee, metadata, "
                                "worker_pid FROM tasks WHERE id = ?",
                                (task_id,),
                            ).fetchone()
                            retained_has_worker_pid_column = True
                        except sqlite3.OperationalError as exc:
                            if "no such column: worker_pid" not in str(exc).lower():
                                raise
                            retained_row = cursor.execute(
                                "SELECT id, title, status, assignee, metadata, "
                                "NULL AS worker_pid FROM tasks WHERE id = ?",
                                (task_id,),
                            ).fetchone()
                            retained_has_worker_pid_column = False
                        if (
                            retained_row is not None
                            and retained_row["status"] != "running"
                        ):
                            retained_meta = _parse_task_metadata(
                                retained_row["metadata"]
                            )
                            retained_pid = (
                                retained_row["worker_pid"]
                                if retained_has_worker_pid_column
                                else retained_meta.get("worker_pid")
                            )
                            retained_identity = retained_meta.get(
                                "worker_process_identity"
                            )
                            retained_execution_id = _worker_execution_id(
                                retained_meta
                            )
                            retained_quarantine_table = cursor.execute(
                                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                "AND name = 'superseded_worker_stops'"
                            ).fetchone()
                            retained_has_quarantined_worker = (
                                retained_quarantine_table is not None
                                and cursor.execute(
                                    "SELECT 1 FROM superseded_worker_stops "
                                    "WHERE task_id = ? AND state = 'quarantined' "
                                    "LIMIT 1",
                                    (task_id,),
                                ).fetchone()
                                is not None
                            )
                            pending_stop = retained_meta.get(
                                "superseded_worker_stop_pending"
                            )
                            if (
                                retained_pid is not None
                                or retained_identity is not None
                                or retained_execution_id is not None
                                or pending_stop is not None
                                or retained_has_quarantined_worker
                            ):
                                stuck_list.append(
                                    {
                                        "id": task_id,
                                        "title": retained_row["title"] or task_id,
                                        "worker_pid": retained_pid,
                                        "worker_execution_id": retained_execution_id,
                                        "worker_process_identity": (
                                            _worker_process_identity(
                                                task_id,
                                                retained_meta,
                                                retained_meta.get("worker_pid")
                                                or retained_row["worker_pid"],
                                                marker_db_path,
                                            )
                                        ),
                                        "is_stuck": True,
                                        "stuck_reason": (
                                            "Task retains worker evidence outside running state"
                                        ),
                                        "running_seconds": 0,
                                    }
                                )
                    task_columns = {
                        str(column["name"])
                        for column in cursor.execute(
                            "PRAGMA table_info(tasks)"
                        ).fetchall()
                    }
                    has_worker_pid_column = "worker_pid" in task_columns
                    has_started_at_column = "started_at" in task_columns
                    worker_pid_select = (
                        "worker_pid"
                        if has_worker_pid_column
                        else "NULL AS worker_pid"
                    )
                    started_at_select = (
                        "started_at"
                        if has_started_at_column
                        else "NULL AS started_at"
                    )
                    cas_columns = ["metadata", "status", "assignee"]
                    if has_worker_pid_column:
                        cas_columns.append("worker_pid")
                    if has_started_at_column:
                        cas_columns.append("started_at")
                    cas_where = "id IS ? AND " + " AND ".join(
                        f"{column} IS ?" for column in cas_columns
                    )
                    for item in stuck_list:
                        t_id = item["id"]
                        if t_id in reaped_ids or (task_id and t_id != task_id):
                            continue
                        if task_id or item["is_stuck"]:
                            _row = cursor.execute(
                                    "SELECT status, assignee, metadata, "
                                    f"{worker_pid_select}, {started_at_select} "
                                    "FROM tasks WHERE id = ?",
                                    (t_id,),
                                ).fetchone()
                            if _row is None:
                                deferred_tasks.append(
                                    {"id": t_id, "reason": "Task no longer exists"}
                                )
                                continue
                            row_status = _row["status"]
                            if row_status != "running" and task_id is None:
                                deferred_tasks.append(
                                    {"id": t_id, "reason": "Task is no longer running"}
                                )
                                continue
                            snapshot_schema_matches = (
                                item.get(
                                    "snapshot_has_worker_pid_column",
                                    has_worker_pid_column,
                                )
                                == has_worker_pid_column
                                and item.get(
                                    "snapshot_has_started_at_column",
                                    has_started_at_column,
                                )
                                == has_started_at_column
                            )
                            snapshot_values_match = all(
                                key not in item or item[key] == value
                                for key, value in (
                                    ("snapshot_status", _row["status"]),
                                    ("snapshot_assignee", _row["assignee"]),
                                    ("snapshot_metadata", _row["metadata"]),
                                    (
                                        "snapshot_worker_pid_column",
                                        _row["worker_pid"],
                                    ),
                                    (
                                        "snapshot_started_at_column",
                                        _row["started_at"],
                                    ),
                                )
                            )
                            if not snapshot_schema_matches or not snapshot_values_match:
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": "Task state changed since stuck probe",
                                    }
                                )
                                continue
                            row_status = item.get("snapshot_status", _row["status"])
                            original_metadata = item.get(
                                "snapshot_metadata", _row["metadata"]
                            )
                            original_assignee = item.get(
                                "snapshot_assignee", _row["assignee"]
                            )
                            original_started_at = item.get(
                                "snapshot_started_at_column", _row["started_at"]
                            )
                            _meta = _parse_task_metadata(original_metadata)
                            metadata_pid = _meta.get("worker_pid")
                            column_pid = item.get(
                                "snapshot_worker_pid_column", _row["worker_pid"]
                            )
                            row_execution_id = _worker_execution_id(_meta)
                            try:
                                if (
                                    metadata_pid is not None
                                    and column_pid is not None
                                    and int(metadata_pid) != int(column_pid)
                                ):
                                    raise ValueError("conflicting worker PID evidence")
                            except (TypeError, ValueError, OverflowError) as exc:
                                deferred_tasks.append(
                                    {"id": t_id, "reason": str(exc)}
                                )
                                continue
                            recorded_pid = (
                                metadata_pid
                                if metadata_pid is not None
                                else column_pid
                            )
                            current_meta = {
                                **_meta,
                                "worker_pid": recorded_pid,
                            }
                            current_proc, current_pid = _current_worker_handle(
                                t_id, current_meta, marker_db_path
                            )
                            current_identity = _worker_process_identity(
                                t_id, current_meta, current_pid, marker_db_path
                            )
                            snapshot_pid = (
                                column_pid if has_worker_pid_column else metadata_pid
                            )
                            item_pid = item.get("worker_pid")
                            try:
                                if "worker_pid" in item and (
                                    (item_pid is None) != (snapshot_pid is None)
                                    or (
                                        item_pid is not None
                                        and snapshot_pid is not None
                                        and int(item_pid) != int(snapshot_pid)
                                    )
                                ):
                                    raise ValueError(
                                        "worker PID changed since stuck probe"
                                    )
                                if (
                                    "worker_execution_id" in item
                                    and item.get("worker_execution_id")
                                    != row_execution_id
                                ):
                                    raise ValueError(
                                        "worker execution changed since stuck probe"
                                    )
                                if (
                                    "worker_process_identity" in item
                                    and item.get("worker_process_identity")
                                    != current_identity
                                ):
                                    raise ValueError(
                                        "worker process identity changed since stuck probe"
                                    )
                            except (TypeError, ValueError) as exc:
                                deferred_tasks.append(
                                    {"id": t_id, "reason": str(exc)}
                                )
                                continue

                            pending_stop = _meta.get(
                                "superseded_worker_stop_pending"
                            )
                            pending_execution_id = None
                            pending_pid = None
                            pending_identity = None
                            if pending_stop is not None:
                                if not isinstance(pending_stop, dict):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Quarantined worker identity is "
                                                "missing or ambiguous"
                                            ),
                                        }
                                    )
                                    continue
                                pending_execution_id = pending_stop.get(
                                    "worker_execution_id"
                                )
                                pending_pid = pending_stop.get("pid")
                                pending_identity = pending_stop.get("identity")
                                if (
                                    not isinstance(pending_execution_id, str)
                                    or not pending_execution_id
                                ):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Quarantined worker execution is missing"
                                            ),
                                        }
                                    )
                                    continue
                                if (
                                    type(pending_pid) is not int
                                    or pending_pid <= 1
                                    or not isinstance(pending_identity, dict)
                                ):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Quarantined worker identity is "
                                                "missing or ambiguous"
                                            ),
                                        }
                                    )
                                    continue


                            quarantine_targets = []
                            quarantine_identity_records = {}
                            quarantine_execution_ids = []
                            quarantine_table = cursor.execute(
                                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                "AND name = 'superseded_worker_stops'"
                            ).fetchone()
                            ledger_rows = (
                                cursor.execute(
                                    "SELECT worker_execution_id "
                                    "FROM superseded_worker_stops "
                                    "WHERE task_id = ? AND state = 'quarantined' "
                                    "ORDER BY created_at, rowid",
                                    (t_id,),
                                ).fetchall()
                                if quarantine_table is not None
                                else []
                            )
                            quarantine_resolution_error = None
                            for ledger_row in ledger_rows:
                                ledger_execution_id = ledger_row[
                                    "worker_execution_id"
                                ]
                                if (
                                    not isinstance(ledger_execution_id, str)
                                    or not ledger_execution_id
                                ):
                                    quarantine_resolution_error = (
                                        "Quarantined worker execution is missing"
                                    )
                                    break
                                quarantine_execution_ids.append(
                                    ledger_execution_id
                                )
                            if (
                                pending_execution_id is not None
                                and pending_execution_id
                                not in quarantine_execution_ids
                            ):
                                quarantine_execution_ids.append(
                                    pending_execution_id
                                )

                            if quarantine_resolution_error is None:
                                for quarantine_execution_id in quarantine_execution_ids:
                                    resolved = resolve_quarantined_worker_stop(
                                        cursor,
                                        t_id,
                                        marker_db_path,
                                        execution_id=quarantine_execution_id,
                                        pid=(
                                            pending_pid
                                            if quarantine_execution_id
                                            == pending_execution_id
                                            else None
                                        ),
                                        identity=(
                                            pending_identity
                                            if quarantine_execution_id
                                            == pending_execution_id
                                            else None
                                        ),
                                    )
                                    if resolved is None:
                                        quarantine_resolution_error = (
                                            "Quarantined worker identity is "
                                            "missing or ambiguous"
                                        )
                                        break
                                    (
                                        quarantine_pid,
                                        quarantine_identity,
                                        resolved_execution_id,
                                    ) = resolved
                                    ledger_row = cursor.execute(
                                        "SELECT identity FROM superseded_worker_stops "
                                        "WHERE task_id = ? AND worker_execution_id = ? "
                                        "AND pid = ? AND state = 'quarantined'",
                                        (
                                            t_id,
                                            resolved_execution_id,
                                            quarantine_pid,
                                        ),
                                    ).fetchone()
                                    if ledger_row is None:
                                        quarantine_resolution_error = (
                                            "Quarantined worker evidence changed "
                                            "during resolution"
                                        )
                                        break
                                    quarantine_identity_records[
                                        resolved_execution_id
                                    ] = ledger_row["identity"]
                                    quarantine_targets.append(
                                        (
                                            None,
                                            quarantine_pid,
                                            quarantine_identity,
                                            resolved_execution_id,
                                        )
                                    )
                            if quarantine_resolution_error is not None:
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": quarantine_resolution_error,
                                    }
                                )
                                continue

                            legacy_current_gone = False
                            if (
                                current_pid is not None
                                and current_identity is None
                                and "worker_process_identity" not in _meta
                                and _legacy_pid_evidence_agrees(
                                    metadata_pid, column_pid
                                )
                            ):
                                try:
                                    has_quarantine = cursor.execute(
                                        "SELECT 1 FROM superseded_worker_stops "
                                        "WHERE task_id = ? LIMIT 1",
                                        (t_id,),
                                    ).fetchone()
                                except sqlite3.OperationalError as exc:
                                    has_quarantine = (
                                        True
                                        if "no such table" not in str(exc).lower()
                                        else None
                                    )
                                legacy_current_gone = (
                                    has_quarantine is None
                                    and _legacy_worker_tree_gone(current_pid)
                                )
                                if legacy_current_gone and (
                                    not has_started_at_column
                                    or original_started_at is None
                                    or (
                                        "snapshot_started_at_column" not in item
                                        and "started_at" not in item
                                    )
                                    or item.get(
                                        "snapshot_started_at_column",
                                        item.get("started_at"),
                                    )
                                    != original_started_at
                                ):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Worker start timestamp changed "
                                                "or is missing"
                                            ),
                                        }
                                    )
                                    continue
                                if legacy_current_gone and (
                                    _meta.get("pending_worker_transition") is not None
                                    or _meta.get("pending_worker_timeout") is not None
                                ):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Pending worker outcome requires "
                                                "a tracked transition"
                                            ),
                                        }
                                    )
                                    continue

                            current_worker_evidence = (
                                current_pid is not None
                                or current_identity is not None
                                or metadata_pid is not None
                                or column_pid is not None
                                or "worker_process_identity" in _meta
                            )
                            current_tracked = (
                                current_worker_evidence
                                or row_execution_id is not None
                            )
                            current_is_distinct = current_tracked
                            quarantine_conflict = False
                            for (
                                _,
                                quarantine_pid,
                                quarantine_identity,
                                quarantine_execution_id,
                            ) in quarantine_targets:
                                if row_execution_id != quarantine_execution_id:
                                    continue
                                if not current_worker_evidence:
                                    current_is_distinct = False
                                    continue
                                try:
                                    current_pid_matches = (
                                        current_pid is not None
                                        and int(current_pid) == quarantine_pid
                                    )
                                except (TypeError, ValueError, OverflowError):
                                    current_pid_matches = False
                                if (
                                    not current_pid_matches
                                    or current_identity is None
                                    or _identity_pid(current_identity)
                                    != quarantine_pid
                                    or _identity_pid(quarantine_identity)
                                    != quarantine_pid
                                    or current_identity != quarantine_identity
                                ):
                                    quarantine_conflict = True
                                    break
                                current_is_distinct = False

                            if not quarantine_targets and not current_tracked:
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": "Worker stop identity is missing",
                                    }
                                )
                                continue
                            stop_targets = list(quarantine_targets)
                            if (
                                current_is_distinct
                                and not quarantine_conflict
                                and not legacy_current_gone
                            ):
                                if (
                                    current_pid is None
                                    or current_identity is None
                                    or row_execution_id is None
                                ):
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": "Worker stop identity is missing",
                                        }
                                    )
                                    continue
                                stop_targets.append(
                                    (
                                        current_proc,
                                        int(current_pid),
                                        current_identity,
                                        row_execution_id,
                                    )
                                )
                            if any(
                                not any(
                                    _pending_outcome_matches_target(
                                        key, outcome, stop_pid, stop_execution_id
                                    )
                                    for _, stop_pid, _, stop_execution_id in stop_targets
                                )
                                for key, outcome in _pending_worker_outcomes(_meta)
                            ):
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": (
                                            "Pending worker outcome has no exact "
                                            "stop target"
                                        ),
                                    }
                                )
                                continue
                            cas_values = (
                                t_id, *(_row[column] for column in cas_columns)
                            )
                            if row_status == "running":
                                reason = (
                                    item.get("stuck_reason")
                                    or "Manually reaped after running "
                                    f"{item.get('running_seconds', 0)}s"
                                )
                            else:
                                reason = (
                                    "Cleared retained worker evidence after "
                                    "confirmed teardown"
                                )
                            if _meta.get("pending_worker_timeout") is not None and not (
                                _committed_timeout_snapshot_matches(
                                    conn, cas_where, cas_values
                                )
                            ):
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": "Timeout intent is not committed",
                                    }
                                )
                                continue

                            stop_failed = False
                            batch_timeout = False
                            for proc, stop_pid, stop_identity, stop_execution_id in stop_targets:
                                # Only the task's current execution can acquire a
                                # batch timeout; superseded workers have their ledger.
                                if (
                                    task_id is None
                                    and not quarantine_conflict
                                    and stop_pid == current_pid
                                    and stop_execution_id == row_execution_id
                                    and stop_identity == current_identity
                                ):
                                    pending_timeout = _pending_timeout_for_pid(
                                        _meta, stop_pid, stop_execution_id
                                    )
                                    if pending_timeout is None and _meta.get(
                                        "pending_worker_timeout"
                                    ) is not None:
                                        deferred_tasks.append(
                                            {
                                                "id": t_id,
                                                "reason": "Current timeout target changed",
                                            }
                                        )
                                        stop_failed = True
                                        break
                                    if pending_timeout is not None:
                                        reason = str(pending_timeout.get("reason") or reason)
                                    if pending_timeout is None or pending_timeout.get(
                                        "policy"
                                    ) != "block":
                                        intent_meta = _timeout_intent_metadata(
                                            _meta,
                                            stop_pid,
                                            stop_execution_id,
                                            reason,
                                            now,
                                            block=True,
                                        )
                                        raw_metadata = json.dumps(intent_meta)
                                        if not _persist_worker_timeout(
                                            conn, raw_metadata, cas_where, cas_values
                                        ):
                                            deferred_tasks.append(
                                                {
                                                    "id": t_id,
                                                    "reason": "Could not commit timeout intent",
                                                }
                                            )
                                            stop_failed = True
                                            break
                                        _meta = intent_meta
                                        cas_values = (t_id, raw_metadata, *cas_values[2:])
                                    batch_timeout = True
                                try:
                                    stopped = _d().terminate_worker_process(
                                        proc,
                                        stop_pid,
                                        task_id=t_id,
                                        db_path=marker_db_path,
                                        identity=stop_identity,
                                        execution_id=stop_execution_id,
                                        defer_cleanup=True,
                                    )
                                except Exception as exc:
                                    if not (
                                        _is_stop_marker_error(exc)
                                        or _is_worker_teardown_unconfirmed(exc)
                                        or isinstance(exc, (OSError, ValueError))
                                    ):
                                        raise
                                    if task_id is not None and not (
                                        _is_stop_marker_error(exc)
                                        or _is_worker_teardown_unconfirmed(exc)
                                    ):
                                        raise
                                    _log.warning(
                                        "reap_stuck_tasks: deferring task %s because "
                                        "worker termination could not be confirmed: %s",
                                        t_id,
                                        exc,
                                    )
                                    deferred_tasks.append(
                                        {"id": t_id, "reason": str(exc)}
                                    )
                                    stop_failed = True
                                    break
                                if stopped is not True:
                                    reason = (
                                        "Worker termination could not be confirmed"
                                    )
                                    _log.warning(
                                        "reap_stuck_tasks: deferring timed-out task %s "
                                        "because worker termination could not be confirmed",
                                        t_id,
                                    )
                                    deferred_tasks.append(
                                        {"id": t_id, "reason": reason}
                                    )
                                    stop_failed = True
                                    break
                            if stop_failed:
                                continue
                            if quarantine_conflict:
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": (
                                            "Current and quarantined worker "
                                            "evidence conflict"
                                        ),
                                    }
                                )
                                continue

                            _meta.pop("superseded_worker_stop_pending", None)
                            # Commit each task before considering another timeout
                            # intent; no database write lock may span a stop.
                            cursor.execute("BEGIN")
                            if not _write_reaped_task(
                                cursor,
                                _meta,
                                now,
                                reason,
                                (
                                    ("aborted" if task_id else "timed_out")
                                    if row_status == "running"
                                    else "finished"
                                ),
                                cas_where,
                                cas_values,
                                block=row_status == "running",
                                batch_timeout=batch_timeout,
                                has_worker_pid_column=has_worker_pid_column,
                            ):
                                conn.rollback()
                                deferred_tasks.append(
                                    {
                                        "id": t_id,
                                        "reason": (
                                            "Task worker evidence changed during teardown"
                                        ),
                                    }
                                )
                                continue
                            quarantine_evidence_changed = False
                            for (
                                _,
                                quarantine_pid,
                                _quarantine_identity,
                                quarantine_execution_id,
                            ) in quarantine_targets:
                                cursor.execute(
                                    "DELETE FROM superseded_worker_stops "
                                    "WHERE task_id = ? AND worker_execution_id = ? "
                                    "AND pid = ? AND state = 'quarantined' "
                                    "AND identity IS ?",
                                    (
                                        t_id,
                                        quarantine_execution_id,
                                        quarantine_pid,
                                        quarantine_identity_records[
                                            quarantine_execution_id
                                        ],
                                    ),
                                )
                                if cursor.rowcount != 1:
                                    conn.rollback()
                                    deferred_tasks.append(
                                        {
                                            "id": t_id,
                                            "reason": (
                                                "Quarantined worker evidence changed "
                                                "during teardown"
                                            ),
                                        }
                                    )
                                    quarantine_evidence_changed = True
                                    break
                            if quarantine_evidence_changed:
                                continue
                            if row_status == "running":
                                _record_blocked_timeout(cursor, t_id, reason, now)
                            conn.commit()
                            reaped_ids.add(t_id)
                            post_commit_cleanup: list[Callable[[], None]] = []

                            for (
                                stop_proc,
                                stop_pid,
                                stop_identity,
                                stop_execution_id,
                            ) in stop_targets:
                                _defer_reaped_worker_cleanup(
                                    conn,
                                    post_commit_cleanup,
                                    t_id,
                                    stop_pid,
                                    stop_identity,
                                    marker_db_path,
                                    execution_id=stop_execution_id,
                                )
                            reaped_tasks.append(
                                {
                                    "id": t_id,
                                    "title": item.get("title") or t_id,
                                    "reason": reason,
                                }
                            )

                            for cleanup in post_commit_cleanup:
                                cleanup()
                break
            except sqlite3.OperationalError as e:
                if "database is locked" not in str(e).lower():
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _log.warning(
                        "reap_stuck_tasks: database locked after %d attempts "
                        "(~%ds total); leaving reaping to the next watchdog tick",
                        attempt,
                        int(max_wait),
                    )
                    return {
                        "ok": False,
                        "reason": "database locked",
                        "reaped_count": len(reaped_tasks),
                        "reaped_tasks": reaped_tasks,
                        "reaped": reaped_tasks,
                        "deferred_count": 0,
                        "deferred_tasks": [],
                    }
                delay = min(base_delay * (2 ** (attempt - 1)), 5.0, remaining)
                time.sleep(delay)

    return {
        "ok": True,
        "reaped_count": len(reaped_tasks),
        "reaped_tasks": reaped_tasks,
        "reaped": reaped_tasks,
        "deferred_count": len(deferred_tasks),
        "deferred_tasks": deferred_tasks,
    }


def build_stuck_task_context(
    task_id: str, db_path: Path | None = None
) -> dict[str, Any]:
    """Gather diagnostic logs, error snippets, and worktree info for a stuck task."""
    if db_path is None:
        db_path = _d().get_db_path()

    result = {
        "id": task_id,
        "title": "",
        "board_slug": "",
        "repo_alias": "",
        "status": "",
        "assignee": "",
        "stuck_reason": "",
        "worker_failure_retries": 0,
        "precommit_retries": 0,
        "packaging_retries": 0,
        "orchestrator_recovery_count": 0,
        "last_worker_failure": None,
        "last_precommit_error": None,
        "last_packaging_error": None,
        "worker_log_tail": None,
        "comments": [],
    }

    if not db_path.exists():
        return result

    try:
        with _open_reaper_conn(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            t_row = cur.fetchone()
            if not t_row:
                return result

            t = dict(t_row)
            result["title"] = t.get("title", "")
            result["board_slug"] = t.get("board_slug", "default")
            result["repo_alias"] = t.get("repo_alias", "default")
            result["status"] = t.get("status", "")
            result["assignee"] = t.get("assignee", "")

            meta = _parse_task_metadata(t.get("metadata"))

            result["stuck_reason"] = meta.get("blocked_reason") or ""
            result["worker_failure_retries"] = int(
                meta.get("worker_failure_retries", 0)
            )
            result["precommit_retries"] = int(meta.get("precommit_retries", 0))
            result["packaging_retries"] = int(meta.get("packaging_retries", 0))
            result["orchestrator_recovery_count"] = int(
                meta.get("orchestrator_recovery_count", 0)
            )
            result["last_worker_failure"] = meta.get("last_worker_failure")
            result["last_precommit_error"] = meta.get("last_precommit_error")
            result["last_packaging_error"] = meta.get("last_packaging_error")

            cur.execute(
                "SELECT author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY created_at DESC LIMIT 5",
                (task_id,),
            )
            result["comments"] = [dict(c) for c in cur.fetchall()]
    except Exception as e:
        _log.warning(
            "Failed querying db in build_stuck_task_context for %s: %s", task_id, e
        )

    # Tail worker log if available
    log_path = _worker_log_path(task_id)
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            result["worker_log_tail"] = "\n".join(lines[-40:])
        except Exception as e:
            _log.debug("Failed reading worker log for %s: %s", task_id, e)

    return result
