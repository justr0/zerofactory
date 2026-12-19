"""Unit tests for dispatcher/reaper.py: stuck state computation, active worker reaping, and recovery."""

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.config import _active_workers
from dispatcher.process_manager import (
    ProcessState,
    StopMarkerError,
    _WORKER_IDENTITY_VERSION,
    _WORKER_WINDOWS_IDENTITY_VERSION,
    _register_active_worker,
    _stop_marker_path,
    database_path_for_connection,
    get_exit_file_path,
    mark_deliberate_stop,
)
from dispatcher.reaper import (
    _compute_stuck_state,
    _mark_task_session_ended,
    _parse_task_metadata,
    _current_worker_handle,
    reap_active_workers,
    reap_stuck_tasks,
)


def _worker_identity(pid: int, db_path: str | Path, token: str) -> dict:
    return {
        "version": _WORKER_IDENTITY_VERSION,
        "db_path": str(Path(db_path).expanduser().resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 100,
        "boot_id": "test-boot-id",
        "pid_namespace": [0, 0],
        "token": hashlib.sha256(token.encode("utf-8")).hexdigest()[:32],
    }


def _register_test_worker(
    conn: sqlite3.Connection,
    task_id: str,
    proc: MagicMock,
    *,
    db_path: str | Path | None = None,
) -> tuple[Path, dict]:
    owner = database_path_for_connection(conn, fallback=db_path)
    identity = _worker_identity(proc.pid, owner, f"test-{task_id}-{proc.pid}")
    assert _register_active_worker(task_id, proc, owner, identity=identity)
    return owner, identity


def _persist_worker_identity(
    conn: sqlite3.Connection, task_id: str, identity: dict
) -> dict:
    row = conn.execute(
        "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    metadata = json.loads(row["metadata"])
    metadata["worker_process_identity"] = identity
    conn.execute(
        "UPDATE tasks SET metadata = ? WHERE id = ?",
        (json.dumps(metadata), task_id),
    )
    conn.commit()
    return metadata


@contextmanager
def _tracked_reaper_task(db_path, now, assignee, returncode, metadata, blocked_reason=None):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        proc = MagicMock(pid=6402, _zerofactory_worker_execution_id="exec-reaper")
        proc.poll.return_value = returncode
        _, identity = _register_test_worker(conn, "t-reaper", proc)
        try:
            started_at = now - 100
            session = dict(
                session_id="session-reaper", agent=assignee, status="ongoing", started_at=started_at
            )
            meta = dict(
                metadata, worker_pid=proc.pid, worker_execution_id="exec-reaper",
                worker_process_identity=identity, session_id=session["session_id"],
                started_at=started_at, sessions=[session],
            )
            with conn:
                conn.execute(
                    "INSERT INTO boards (slug, created_at, updated_at) VALUES ('reaper', ?, ?)",
                    (started_at, started_at),
                )
                conn.execute(
                    "INSERT INTO tasks (id, board_slug, title, status, assignee, worker_pid, "
                    "started_at, blocked_reason, metadata, created_at, updated_at) "
                    "VALUES ('t-reaper', 'reaper', 'Reap worker', 'running', ?, 6402, ?, ?, ?, ?, ?)",
                    (assignee, started_at, blocked_reason, json.dumps(meta), started_at, started_at),
                )
            with patch("dispatcher.terminate_worker_process", return_value=True):
                yield conn, proc
        finally:
            _active_workers.pop("t-reaper", None)


def test_parse_task_metadata_empty_or_malformed():
    assert _parse_task_metadata(None) == {}
    assert _parse_task_metadata("") == {}
    assert _parse_task_metadata("not-json") == {}


def test_compute_stuck_state_dead_worker(tmp_path: Path):
    """Dead worker process is immediately flagged stuck."""
    log_file = tmp_path / "worker.log"
    is_stuck, reason, idle = _compute_stuck_state(
        now=1000,
        started_at=900,
        log_path=log_file,
        task_timeout=3600,
        inactivity_timeout=600,
        is_dead=True,
        pid=12345,
    )
    assert is_stuck is True
    assert "dead/not found" in reason


def test_compute_stuck_state_exceeded_task_timeout(tmp_path: Path):
    """Worker running beyond task_timeout is flagged stuck."""
    log_file = tmp_path / "worker.log"
    is_stuck, reason, idle = _compute_stuck_state(
        now=5000,
        started_at=1000,
        log_path=log_file,
        task_timeout=3600,
        inactivity_timeout=600,
        is_dead=False,
    )
    assert is_stuck is True
    assert "Exceeded running timeout" in reason


def test_compute_stuck_state_inactive_log(tmp_path: Path):
    """Worker with mtime older than inactivity_timeout is flagged stuck."""
    log_file = tmp_path / "worker.log"
    log_file.write_text("progress\n")
    # Set log mtime to 800s ago
    now = 2000
    os.utime(str(log_file), (1200, 1200))

    is_stuck, reason, idle = _compute_stuck_state(
        now=now,
        started_at=1000,
        log_path=log_file,
        task_timeout=3600,
        inactivity_timeout=600,
        is_dead=False,
    )
    assert is_stuck is True
    assert "inactive with no updates" in reason
    assert idle == 800


def test_compute_stuck_state_active_healthy(tmp_path: Path):
    """Worker with recent log activity is healthy and not stuck."""
    log_file = tmp_path / "worker.log"
    log_file.write_text("working\n")
    now = 1200
    os.utime(str(log_file), (1150, 1150))

    is_stuck, reason, idle = _compute_stuck_state(
        now=now,
        started_at=1000,
        log_path=log_file,
        task_timeout=3600,
        inactivity_timeout=600,
        is_dead=False,
    )
    assert is_stuck is False
    assert reason is None
    assert idle == 50


def test_mark_task_session_ended():
    """Helper marks ongoing sessions with terminal status and timestamp."""
    meta = {
        "sessions": [
            {"session_id": "s1", "status": "ongoing", "started_at": 100},
            {
                "session_id": "s0",
                "status": "completed",
                "started_at": 50,
                "ended_at": 90,
            },
        ]
    }
    updated = _mark_task_session_ended(meta, now=200, final_status="aborted")
    s1 = next(s for s in updated["sessions"] if s["session_id"] == "s1")
    s0 = next(s for s in updated["sessions"] if s["session_id"] == "s0")

    assert s1["status"] == "aborted"
    assert s1["ended_at"] == 200
    assert s0["status"] == "completed"
    assert s0["ended_at"] == 90


def test_reap_active_workers_transitions_stuck_task(tmp_path: Path):
    """Stuck running task is stopped and queued for retry (claimable 'todo')
    while its failure budget lasts."""
    conn = _running_task_conn(worker_columns=True)

    now = 5000
    started_at = now - 4000  # Exceeded default timeout (3600s)
    meta = json.dumps(
        {
            "started_at": started_at,
            "worker_pid": 1111,
            "worker_execution_id": "exec-t-stuck",
            "blocked_reason": "Old reason",
            "sessions": [
                {"session_id": "s1", "status": "ongoing", "started_at": started_at}
            ],
        }
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-stuck', 'Stuck Task', 'running', 'zf-builder', "
        "?, ?, ?, 1111, ?, 'Old reason')",
        (meta, started_at, started_at, started_at),
    )
    conn.commit()

    mock_proc = MagicMock()
    mock_proc.pid = 1111
    mock_proc.poll.return_value = None
    marker_db = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    _, identity = _register_test_worker(conn, "t-stuck", mock_proc, db_path=marker_db)

    import dispatcher

    post_commit_cleanup = []
    with patch.object(
        dispatcher, "terminate_worker_process", return_value=True
    ) as mock_term:
        reaped = reap_active_workers(
            conn.cursor(), now=now, post_commit_callbacks=post_commit_cleanup
        )
        conn.commit()
    for cleanup in post_commit_cleanup:
        cleanup()

    assert reaped == 1
    mock_term.assert_called_once_with(
        mock_proc,
        1111,
        task_id="t-stuck",
        db_path=marker_db,
        identity=identity,
        execution_id="exec-t-stuck",
        defer_cleanup=True,
    )

    row = conn.execute(
        "SELECT status, blocked_reason, metadata FROM tasks WHERE id = 't-stuck'"
    ).fetchone()
    assert row["status"] == "todo"
    saved_meta = json.loads(row["metadata"])
    assert row["blocked_reason"] is None
    assert "blocked_reason" not in saved_meta
    assert saved_meta["worker_failure_retries"] == 1
    assert not saved_meta.get("permanently_blocked")

    comments = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = 't-stuck'"
    ).fetchall()
    assert any(c[0].startswith("Retrying:") for c in comments)


def test_reap_active_workers_parks_exhausted_stuck_task(tmp_path: Path):
    """Once the failure budget is exhausted, the stuck task is parked in
    'blocked' for a human (permanently_blocked)."""
    conn = _running_task_conn()

    now = 5000
    started_at = now - 4000  # Exceeded default timeout (3600s)
    meta = json.dumps(
        {
            "started_at": started_at,
            "worker_pid": 2222,
            "worker_execution_id": "exec-t-stuck2",
            "worker_failure_retries": 2,
            "sessions": [
                {"session_id": "s1", "status": "ongoing", "started_at": started_at}
            ],
        }
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-stuck2', 'Stuck Task', 'running', 'zf-builder', ?, ?, ?)",
        (meta, started_at, started_at),
    )
    conn.commit()

    marker_db = Path(os.environ["ZEROFACTORY_DB"]).resolve()

    def reap(pid, execution_id):
        proc = MagicMock(pid=pid)
        proc.poll.return_value = None
        _, identity = _register_test_worker(conn, "t-stuck2", proc, db_path=marker_db)
        callbacks = []
        with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
            assert reap_active_workers(
                conn.cursor(), now=now, post_commit_callbacks=callbacks
            ) == 1
            conn.commit()
        for callback in callbacks:
            callback()
        stop.assert_called_once_with(
            proc,
            pid,
            task_id="t-stuck2",
            db_path=marker_db,
            identity=identity,
            execution_id=execution_id,
            defer_cleanup=True,
        )

    reap(2222, "exec-t-stuck2")

    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't-stuck2'"
    ).fetchone()
    # First retry exhaustion (orchestrator_recovery_count == 0) routes to todo (recovery) for zf-orchestrator
    assert row["status"] == "todo"
    assert row["assignee"] == "zf-orchestrator"
    saved_meta = json.loads(row["metadata"])
    assert saved_meta["triage_phase"] == "recovery"
    assert saved_meta["worker_failure_retries"] == 3

    # When orchestrator_recovery_count >= 1, retry exhaustion parks in blocked (human)
    saved_meta["worker_execution_id"] = "exec-t-stuck2-retry"
    saved_meta["orchestrator_recovery_count"] = 1
    saved_meta["worker_failure_retries"] = 2
    saved_meta["started_at"] = started_at
    saved_meta["worker_pid"] = 3333
    saved_meta.pop("triage_phase", None)
    saved_meta["sessions"] = [
        {"session_id": "s2", "status": "ongoing", "started_at": started_at}
    ]
    conn.execute(
        "UPDATE tasks SET status = 'running', assignee = 'zf-builder', metadata = ? WHERE id = 't-stuck2'",
        (json.dumps(saved_meta),),
    )
    conn.commit()
    reap(3333, "exec-t-stuck2-retry")
    row2 = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't-stuck2'"
    ).fetchone()
    assert row2["status"] == "blocked"
    assert row2["assignee"] == "human"
    saved_meta2 = json.loads(row2["metadata"])
    assert saved_meta2["permanently_blocked"] is True
    assert saved_meta2["worker_failure_retries"] == 3
    assert saved_meta2["blocked_reason_type"] == "stuck"


def _spawn_grace_conn(
    task_id: str, meta: dict, now: int, db_path: str | Path = ":memory:"
) -> sqlite3.Connection:
    """Minimal running-task harness for orphan-recovery tests."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            metadata TEXT,
            updated_at INTEGER,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            actor TEXT,
            action TEXT,
            details TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'Spawning Task', 'running', 'zf-builder', ?, ?, ?)",
        (task_id, json.dumps(meta), now, now),
    )
    conn.commit()
    return conn


def test_reaper_respects_spawn_grace_window():
    """A freshly-claimed task whose worker is still spawning is NOT recovered.

    Regression for the zf-hdz-4dc03cee duplicate-worker race: orphan recovery
    fired mid-spawn (age 33s) and double-dispatched the builder onto one
    worktree. The claim stamps `spawning_at`; recovery must wait out the grace.
    """
    now = 5000
    meta = {"spawning_at": now - 33}
    conn = _spawn_grace_conn("t-spawning", meta, now)

    reaped = reap_active_workers(conn.cursor(), now=now)
    conn.commit()

    assert reaped == 0
    row = conn.execute("SELECT status FROM tasks WHERE id = 't-spawning'").fetchone()
    assert row["status"] == "running"
    activity = conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-spawning' AND action = 'worker_recovered'"
    ).fetchone()[0]
    assert activity == 0


def test_reaper_recovers_orphan_after_spawn_grace_expires():
    """Once the grace window passes with no worker/session registered, the task
    is genuinely orphaned and is recovered to todo."""
    now = 5000
    meta = {"spawning_at": now - 400}  # grace default 180s
    conn = _spawn_grace_conn("t-orphan", meta, now)

    reaped = reap_active_workers(conn.cursor(), now=now)
    conn.commit()

    assert reaped == 1
    row = conn.execute("SELECT status FROM tasks WHERE id = 't-orphan'").fetchone()
    assert row["status"] == "todo"
    activity = conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-orphan' AND action = 'worker_recovered'"
    ).fetchone()[0]
    assert activity == 1



def test_reaper_defers_identity_orphan_and_recovers_sibling():
    now = 5000
    orphan_identity = {"pid": 4321, "token": "unowned-legacy-identity"}
    orphan_metadata = {
        "worker_process_identity": orphan_identity,
        "worker_execution_id": "exec-orphan-without-pid",
        "orphan_evidence": "preserve",
        "spawning_at": now - 400,
    }
    conn = _spawn_grace_conn("t-orphan-without-pid", orphan_metadata, now)
    sibling_metadata = {"spawning_at": now - 400}
    conn.execute(
        "INSERT INTO tasks VALUES ('t-unrelated-orphan', 'Sibling', 'running', "
        "'zf-builder', ?, ?, ?)",
        (json.dumps(sibling_metadata), now - 400, now - 400),
    )
    conn.commit()

    try:
        reaped = reap_active_workers(conn.cursor(), now=now)
        conn.commit()

        assert reaped == 1
        orphan = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-orphan-without-pid'"
        ).fetchone()
        assert orphan["status"] == "running"
        assert json.loads(orphan["metadata"]) == orphan_metadata
        sibling = conn.execute(
            "SELECT status FROM tasks WHERE id = 't-unrelated-orphan'"
        ).fetchone()
        assert sibling["status"] == "todo"
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity "
            "WHERE task_id = 't-unrelated-orphan' AND action = 'worker_recovered'"
        ).fetchone()[0] == 1
    finally:
        _active_workers.pop("t-orphan-without-pid", None)
        conn.close()


@pytest.mark.parametrize(
    ("pending_key", "pending_value"),
    [
        (
            "pending_worker_transition",
            {
                "status": "blocked",
                "actor": "zf-reviewer",
                "target_assignee": "human",
                "metadata_patch": {},
                "worker_execution_id": "exec-orphan-pending",
            },
        ),
        ("pending_worker_timeout", {"reason": "timeout awaiting worker loss"}),
    ],
)
def test_reaper_defers_untracked_pending_outcome_and_recovers_sibling(
    pending_key: str, pending_value: dict
):
    now = 5000
    orphan_metadata = {
        pending_key: pending_value,
        "spawning_at": now - 400,
    }
    conn = _spawn_grace_conn("t-pending-orphan", orphan_metadata, now)
    sibling_metadata = {"spawning_at": now - 400}
    conn.execute(
        "INSERT INTO tasks VALUES ('t-pending-sibling', 'Sibling', 'running', "
        "'zf-builder', ?, ?, ?)",
        (json.dumps(sibling_metadata), now - 400, now - 400),
    )
    conn.commit()

    try:
        reaped = reap_active_workers(conn.cursor(), now=now)
        conn.commit()

        assert reaped == 1
        orphan = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-pending-orphan'"
        ).fetchone()
        assert orphan["status"] == "running"
        assert json.loads(orphan["metadata"]) == orphan_metadata
        sibling = conn.execute(
            "SELECT status FROM tasks WHERE id = 't-pending-sibling'"
        ).fetchone()
        assert sibling["status"] == "todo"
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity "
            "WHERE task_id = 't-pending-sibling' AND action = 'worker_recovered'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("retcode", [None, 7])
def test_reaper_keeps_numeric_only_worker_after_unverified_exit(
    tmp_path: Path, retcode: int | None
):
    now = 5000
    pid = 9876
    started_at = now - 4000
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            metadata TEXT,
            updated_at INTEGER,
            created_at INTEGER,
            worker_pid INTEGER,
            blocked_reason TEXT,
            started_at INTEGER
        )
        """
    )
    conn.execute(
        "CREATE TABLE task_activity (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "task_id TEXT, actor TEXT, action TEXT, details TEXT, created_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
    )
    metadata = {"worker_pid": pid, "started_at": started_at, "legacy": "keep"}
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'Legacy worker', 'running', 'zf-builder', "
        "?, ?, ?, ?, ?, ?)",
        (
            "t-legacy-absence",
            json.dumps(metadata),
            started_at,
            started_at,
            pid,
            None,
            started_at,
        ),
    )
    conn.commit()

    try:
        with (
            patch(
                "dispatcher.reaper._probe_worker",
                return_value=(retcode, ProcessState.CRASHED),
            ),
            patch("dispatcher.terminate_worker_process") as stop,
        ):
            reaped = reap_active_workers(
                conn.cursor(), now=now, db_path=tmp_path / "legacy-board.db"
            )
        conn.commit()

        stop.assert_not_called()
        assert reaped == 0
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks "
            "WHERE id = 't-legacy-absence'"
        ).fetchone()
        assert row["status"] == "running"
        assert row["worker_pid"] == pid
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute("SELECT COUNT(*) FROM task_activity").fetchone()[0] == 0
    finally:
        conn.close()


def test_reaper_preserves_pending_outcome_without_current_execution_id():
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-pending-verdict-without-current-execution"
    pending = {
        "status": "blocked",
        "actor": "zf-reviewer",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "worker_execution_id": "exec-pending-review",
    }
    pending_timeout = {
        "pid": 8621,
        "reason": "stale timeout",
        "worker_execution_id": "exec-pending-review",
    }
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8621,
        8610,
        {
            "pending_worker_transition": pending,
            "pending_worker_timeout": pending_timeout,
        },
    )
    metadata.pop("worker_execution_id")
    conn.execute(
        "UPDATE tasks SET assignee = 'zf-reviewer', metadata = ? WHERE id = ?",
        (json.dumps(metadata), task_id),
    )
    conn.commit()

    try:
        with patch("dispatcher.reaper.transition_task") as transition:
            assert (
                _apply_pending_worker_transition(conn, task_id, metadata) is False
            )

        transition.assert_not_called()
        saved = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
        )
        assert "worker_execution_id" not in saved
        assert saved["pending_worker_transition"] == pending
        assert saved["pending_worker_timeout"] == pending_timeout
    finally:
        conn.close()


def test_reaper_recovers_stalled_awaiting_pr_packaging():
    """A workerless builder packaging handoff is bounded by the spawn grace."""
    now = 5000
    conn = _spawn_grace_conn(
        "t-stalled-packaging",
        {"awaiting_pr": True, "sessions": [], "spawning_at": now - 400},
        now,
    )

    reaped = reap_active_workers(conn.cursor(), now=now)
    conn.commit()

    task = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = 't-stalled-packaging'"
    ).fetchone()
    assert reaped == 1
    assert task["status"] == "todo"
    assert "awaiting_pr" not in json.loads(task["metadata"])
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-stalled-packaging' AND action = 'worker_recovered'"
        ).fetchone()[0]
        == 1
    )


def test_reaper_spawn_grace_env_override(monkeypatch):
    """ZEROFACTORY_SPAWN_GRACE_SECONDS tunes the grace window."""
    import dispatcher

    monkeypatch.setenv("ZEROFACTORY_SPAWN_GRACE_SECONDS", "600")
    assert dispatcher.get_spawn_grace_seconds() == 600

    now = 5000
    meta = {"spawning_at": now - 400}  # within the 600s override
    conn = _spawn_grace_conn("t-long-grace", meta, now)
    reaped = reap_active_workers(conn.cursor(), now=now)
    conn.commit()

    assert reaped == 0


def test_get_task_timeout_seconds_db_fallback(tmp_path: Path, monkeypatch):
    """get_task_timeout_seconds reads settings table from DB even without explicit conn."""
    from dispatcher.config import (
        get_task_timeout_seconds,
        get_inactivity_timeout_seconds,
    )
    import sqlite3

    db_file = tmp_path / "test_zerofactory.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_file))
    monkeypatch.delenv("ZEROFACTORY_TASK_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("ZEROFACTORY_INACTIVITY_TIMEOUT_SECONDS", raising=False)

    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings VALUES ('task_timeout_seconds', '7200')")
    conn.execute("INSERT INTO settings VALUES ('inactivity_timeout_seconds', '1800')")
    conn.commit()

    # Call with conn
    assert get_task_timeout_seconds(conn) == 7200
    assert get_inactivity_timeout_seconds(conn) == 1800
    assert get_task_timeout_seconds(conn.cursor()) == 7200
    assert get_inactivity_timeout_seconds(conn.cursor()) == 1800

    # Call without conn (should open DB automatically)
    assert get_task_timeout_seconds() == 7200
    assert get_inactivity_timeout_seconds() == 1800

    # Valid environment overrides take precedence; invalid ones fall back to DB.
    monkeypatch.setenv("ZEROFACTORY_TASK_TIMEOUT_SECONDS", "9999")
    monkeypatch.setenv("ZEROFACTORY_INACTIVITY_TIMEOUT_SECONDS", "999")
    assert get_task_timeout_seconds() == 9999
    assert get_inactivity_timeout_seconds() == 999
    monkeypatch.setenv("ZEROFACTORY_TASK_TIMEOUT_SECONDS", "invalid")
    monkeypatch.setenv("ZEROFACTORY_INACTIVITY_TIMEOUT_SECONDS", "invalid")
    assert get_task_timeout_seconds() == 7200
    assert get_inactivity_timeout_seconds() == 1800
    conn.close()


def test_check_stuck_tasks_all_4_states(tmp_path: Path, monkeypatch):
    """check_stuck_tasks accurately identifies the 4 distinct stuck states."""
    import sqlite3
    import json
    from dispatcher.reaper import check_stuck_tasks, build_stuck_task_context

    db_file = tmp_path / "test_stuck_states.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_file))

    conn = sqlite3.connect(str(db_file))
    conn.execute("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            workspace_path TEXT,
            metadata TEXT,
            created_at INTEGER,
            updated_at INTEGER,
            board_slug TEXT,
            repo_alias TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
    """)

    now = 10000
    monkeypatch.setattr("time.time", lambda: float(now))

    # State 1: Dead worker / orphan running task
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "t-orphan",
            "Orphan Task",
            "running",
            "zf-builder",
            None,
            json.dumps({"sessions": []}),
            now - 500,
            now - 500,
            "default",
            "api",
        ),
    )

    # State 2: Worker timeout / inactivity in running
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "t-timeout",
            "Timeout Task",
            "running",
            "zf-builder",
            None,
            json.dumps(
                {
                    "worker_pid": 999999,
                    "worker_execution_id": "exec-t-timeout",
                    "started_at": now - 7200,
                }
            ),
            now - 7200,
            now - 7200,
            "default",
            "api",
        ),
    )

    # State 3: Stuck PR packaging
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "t-packaging",
            "Packaging Hang",
            "running",
            "zf-builder",
            None,
            json.dumps({"awaiting_pr": True, "started_at": now - 4000}),
            now - 4000,
            now - 4000,
            "default",
            "api",
        ),
    )

    # State 3b: Healthy PR packaging (within timeout, dead worker process must NOT be flagged stuck)
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "t-packaging-healthy",
            "Packaging In Flight",
            "running",
            "zf-builder",
            None,
            json.dumps({"awaiting_pr": True, "started_at": now - 60}),
            now - 60,
            now - 60,
            "default",
            "api",
        ),
    )

    # State 4: Failure exhausted in blocked
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "t-exhausted",
            "Exhausted Task",
            "blocked",
            "human",
            None,
            json.dumps(
                {
                    "blocked_reason_type": "stuck",
                    "blocked_reason": "Deterministic precommit failed after 3 attempts",
                    "precommit_retries": 3,
                    "orchestrator_recovery_count": 0,
                    "last_precommit_error": "SyntaxError on line 42",
                }
            ),
            now - 1000,
            now - 1000,
            "default",
            "api",
        ),
    )
    conn.commit()

    # 1. Calling with include_blocked=False returns only running stuck tasks
    with (
        patch(
            "dispatcher.reaper._current_worker_handle",
            side_effect=lambda task_id, *_args: (
                (None, 999999) if task_id == "t-timeout" else (None, None)
            ),
        ),
        patch(
            "dispatcher.reaper._worker_process_identity",
            side_effect=lambda task_id, *_args: (
                {} if task_id == "t-timeout" else None
            ),
        ),
    ):
        running_stuck = check_stuck_tasks(
            conn.cursor(), db_path=db_file, include_blocked=False
        )
    stuck_ids = {t["id"]: t for t in running_stuck if t.get("is_stuck")}
    assert "t-orphan" in stuck_ids
    assert stuck_ids["t-orphan"]["stuck_state"] == "dead_worker"
    assert "t-timeout" in stuck_ids
    assert stuck_ids["t-timeout"]["stuck_state"] in (
        "dead_worker",
        "timeout_inactivity",
    )
    assert "t-packaging" in stuck_ids
    assert stuck_ids["t-packaging"]["stuck_state"] == "stuck_packaging"
    assert "t-packaging-healthy" not in stuck_ids
    healthy_entry = next(t for t in running_stuck if t["id"] == "t-packaging-healthy")
    assert healthy_entry["is_stuck"] is False
    assert healthy_entry["stuck_reason"] is None
    assert "t-exhausted" not in stuck_ids

    # 2. Calling with include_blocked=True includes State 4
    all_stuck = check_stuck_tasks(conn.cursor(), db_path=db_file, include_blocked=True)
    all_stuck_map = {t["id"]: t for t in all_stuck if t.get("is_stuck")}
    assert "t-exhausted" in all_stuck_map
    assert all_stuck_map["t-exhausted"]["stuck_state"] == "failure_exhausted"

    # 3. Test build_stuck_task_context
    ctx = build_stuck_task_context("t-exhausted", db_path=db_file)
    assert ctx["id"] == "t-exhausted"
    assert ctx["precommit_retries"] == 3
    assert "SyntaxError" in ctx["last_precommit_error"]

    conn.close()


def test_reap_active_workers_exit0_clears_worker_pid(
    tmp_path: Path, monkeypatch
):
    """Exit-0 builder transition moves the task to the deterministic
    packaging phase and clears the live worker identity (worker_pid /
    session_id / started_at) so the dead-PID branch has nothing to misfire on.
    Regression for the GitHub #84 3-day PR-packaging respawn loop."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            metadata TEXT,
            updated_at INTEGER,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            actor TEXT,
            action TEXT,
            details TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
        """
    )

    now = 5000
    meta = json.dumps(
        {
            "worker_pid": 4242,
            "worker_execution_id": "exec-t-exit0",
            "builder_completion_reported": "exec-t-exit0",
            "session_id": "sess-abc",
            "started_at": now - 100,
            "sessions": [
                {
                    "session_id": "sess-abc",
                    "status": "ongoing",
                    "started_at": now - 100,
                }
            ],
        }
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-exit0', 'Done Task', 'running', 'zf-builder', ?, ?, ?)",
        (meta, now - 100, now - 100),
    )
    conn.commit()

    from dispatcher.config import _active_workers

    mock_proc = MagicMock()
    mock_proc.pid = 4242
    mock_proc.poll.return_value = 0
    _, identity = _register_test_worker(conn, "t-exit0", mock_proc)
    _persist_worker_identity(conn, "t-exit0", identity)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    try:
        with patch(
            "dispatcher.terminate_worker_process", return_value=True
        ) as terminate_worker:
            reaped = reap_active_workers(conn.cursor(), now=now)
            terminate_worker.assert_called_once_with(
                mock_proc,
                4242,
                task_id="t-exit0",
                db_path=database_path_for_connection(conn),
                identity=identity,
                cleanup_only=True,
                execution_id="exec-t-exit0",
                defer_cleanup=True,
            )
    finally:
        _active_workers.pop("t-exit0", None)

    assert reaped == 1
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = 't-exit0'"
    ).fetchone()
    assert row["status"] == "running"
    saved_meta = json.loads(row["metadata"])
    assert saved_meta.get("awaiting_pr") is True
    assert "worker_pid" not in saved_meta
    assert "session_id" not in saved_meta
    assert "started_at" not in saved_meta
    assert "worker_process_identity" not in saved_meta
    assert saved_meta.get("worker_failure_retries") in (None, 0)


def test_reaper_does_not_reap_awaiting_pr_stale_pid(tmp_path: Path):
    """A running task in the deterministic packaging phase (awaiting_pr) that
    still carries a stale worker_pid is left alone: no worker_lost activity,
    no failure-budget increment, no route to todo/blocked. Regression for
    GitHub #84 (dead-PID branch misfiring on the packaging phase)."""
    conn = _spawn_grace_conn(
        "t-packaged",
        {
            "awaiting_pr": True,
            "worker_pid": 999999,  # stale; no live _active_workers entry
            "worker_execution_id": "exec-t-packaged",
            "worker_failure_retries": 1,
        },
        now=5000,
    )

    reaped = reap_active_workers(conn.cursor(), now=5000)
    conn.commit()

    assert reaped == 0
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = 't-packaged'"
    ).fetchone()
    assert row["status"] == "running"
    saved_meta = json.loads(row["metadata"])
    assert saved_meta.get("worker_failure_retries") == 1
    lost = conn.execute(
        "SELECT COUNT(*) FROM task_activity "
        "WHERE task_id = 't-packaged' AND action = 'worker_lost'"
    ).fetchone()[0]
    assert lost == 0


def test_reaper_recovers_workerless_awaiting_pr_reviewer_after_spawn_grace():
    """A reviewer-routed row is not packaging work and must not stay running
    just because a late builder report left awaiting_pr set."""
    now = 5000
    conn = _spawn_grace_conn(
        "t-awaiting-pr-reviewer",
        {"awaiting_pr": True, "spawning_at": now - 400, "sessions": []},
        now,
    )
    conn.execute(
        "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = 't-awaiting-pr-reviewer'"
    )

    reaped = reap_active_workers(conn.cursor(), now=now)
    conn.commit()

    assert reaped == 1
    row = conn.execute(
        "SELECT status FROM tasks WHERE id = 't-awaiting-pr-reviewer'"
    ).fetchone()
    assert row["status"] == "todo"
    activity = conn.execute(
        "SELECT action FROM task_activity WHERE task_id = 't-awaiting-pr-reviewer'"
    ).fetchall()
    assert [item["action"] for item in activity].count("worker_recovered") == 1


def test_reaper_keeps_live_awaiting_pr_reviewer_worker():
    """A live worker remains protected from orphan recovery, even with awaiting_pr."""
    now = 5000
    conn = _spawn_grace_conn(
        "t-live-awaiting-pr",
        {"awaiting_pr": True, "spawning_at": now - 400, "sessions": []},
        now,
    )
    conn.execute(
        "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = 't-live-awaiting-pr'"
    )
    proc = MagicMock()
    proc.pid = 4242
    proc.poll.return_value = None
    _register_test_worker(conn, "t-live-awaiting-pr", proc)
    try:
        assert reap_active_workers(conn.cursor(), now=now) == 0
    finally:
        _active_workers.pop("t-live-awaiting-pr", None)

    row = conn.execute(
        "SELECT status FROM tasks WHERE id = 't-live-awaiting-pr'"
    ).fetchone()
    assert row["status"] == "running"


def test_reaper_recovers_stalled_workerless_packaging_after_spawn_grace():
    """A builder packaging handoff with no worker is bounded by the spawn grace."""
    now = 5000
    conn = _spawn_grace_conn(
        "t-stalled-packaging",
        {"awaiting_pr": True, "spawning_at": now - 400, "sessions": []},
        now,
    )

    assert reap_active_workers(conn.cursor(), now=now) == 1
    conn.commit()

    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = 't-stalled-packaging'"
    ).fetchone()
    assert row["status"] == "todo"
    assert "awaiting_pr" not in json.loads(row["metadata"])
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_activity "
            "WHERE task_id = 't-stalled-packaging' AND action = 'worker_recovered'"
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("journal", [{"phase": "published"}, None])
def test_reaper_preserves_workerless_packaging_with_pending_checkout(journal):
    now = 5000
    task_id = "t-packaging-checkout"
    metadata = {
        "awaiting_pr": True,
        "spawning_at": now - 400,
        "pending_checkout_add": journal,
    }
    with closing(_spawn_grace_conn(task_id, metadata, now - 400)) as conn:
        assert reap_active_workers(conn.cursor(), now=now) == 0
        row = conn.execute(
            "SELECT status, metadata, updated_at FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert tuple(row) == ("running", json.dumps(metadata), now - 400)
        assert conn.execute("SELECT COUNT(*) FROM task_activity").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["journal", "routing", "claim_time", "worker"])
def test_reaper_does_not_apply_stale_orphan_recovery(tmp_path, monkeypatch, change):
    now = 5000
    task_id = "t-packaging-changed-after-scan"
    db_path = tmp_path / "board.db"
    metadata = {"awaiting_pr": True}
    current_metadata = json.dumps(
        {**metadata, "pending_checkout_add": {"phase": "claimed"}}
        if change == "journal"
        else metadata
    )
    with closing(_spawn_grace_conn(task_id, metadata, now - 400, db_path)) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN blocked_reason TEXT")

        def change_after_scan(*_args):
            with closing(sqlite3.connect(db_path)) as writer, writer:
                if change == "journal":
                    writer.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (current_metadata, task_id),
                    )
                elif change == "routing":
                    writer.execute(
                        "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?",
                        (task_id,),
                    )
                elif change == "claim_time":
                    writer.execute(
                        "UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id)
                    )
                else:
                    writer.execute(
                        "UPDATE tasks SET worker_pid = 2222 WHERE id = ?", (task_id,)
                    )
            return None, None

        monkeypatch.setattr("dispatcher.reaper._probe_worker", change_after_scan)
        with patch("dispatcher.state_machine.terminate_task_worker") as stop:
            assert reap_active_workers(conn.cursor(), now=now, db_path=db_path) == 0
        stop.assert_not_called()
        row = conn.execute(
            "SELECT status, assignee, metadata, updated_at, worker_pid FROM tasks "
            "WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == ("zf-reviewer" if change == "routing" else "zf-builder")
        assert row["metadata"] == current_metadata
        assert row["updated_at"] == (now if change == "claim_time" else now - 400)
        assert row["worker_pid"] == (2222 if change == "worker" else None)
        assert conn.execute("SELECT COUNT(*) FROM task_activity").fetchone()[0] == 0


def _reaper_db_file(tmp_path: Path) -> Path:
    """Minimal on-disk DB for reap_stuck_tasks (no stuck tasks)."""
    db_file = tmp_path / "reaper.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            workspace_path TEXT,
            metadata TEXT,
            created_at INTEGER,
            updated_at INTEGER,
            board_slug TEXT,
            repo_alias TEXT,
            blocked_reason TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            actor TEXT,
            action TEXT,
            details TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
        """
    )
    conn.commit()
    conn.close()
    return db_file


def test_manual_reaper_validates_database_path_before_opening(
    tmp_path: Path, monkeypatch
):
    import paths

    db_path = tmp_path / "board.db"
    with (
        patch.object(
            paths, "validate_zerofactory_db_path", side_effect=ValueError("reserved")
        ) as validate_path,
        patch("dispatcher.reaper.sqlite3.connect") as connect,
    ):
        with pytest.raises(ValueError, match="reserved"):
            reap_stuck_tasks(db_path=db_path)
    validate_path.assert_called_once_with(db_path)
    connect.assert_not_called()

def _insert_stuck_reaper_task(
    db_file: Path, task_id: str, pid: int, now: int
) -> str:
    started_at = now - 100_000
    metadata = json.dumps(
        {
            "worker_pid": pid,
            "worker_execution_id": f"exec-{task_id}",
            "started_at": started_at,
            "sessions": [
                {"session_id": f"session-{task_id}", "status": "ongoing"}
            ],
        }
    )
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            INSERT INTO tasks
                (id, title, status, assignee, workspace_path, metadata,
                 created_at, updated_at, board_slug, repo_alias)
            VALUES (?, ?, 'running', 'zf-reviewer', NULL, ?, ?, ?, NULL, NULL)
            """,
            (task_id, task_id, metadata, started_at, started_at),
        )
    return metadata


def _insert_quarantined_reaper_worker(
    db_file: Path, task_id: str, pid: int, now: int, *, with_ledger: bool = True
) -> tuple[str, dict]:
    execution_id = f"exec-{task_id}"
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    identity = _worker_identity(pid, db_file, f"quarantine-{task_id}")
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()
        metadata = json.loads(row[0])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata["superseded_worker_stop_pending"] = {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": execution_id,
        }
        conn.execute(
            "UPDATE tasks SET worker_pid = NULL, metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        if with_ledger:
            conn.execute(
                "CREATE TABLE superseded_worker_stops ("
                "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
                "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
                "created_at INTEGER NOT NULL, board_slug TEXT, "
                "state TEXT NOT NULL DEFAULT 'quarantined', "
                "PRIMARY KEY (task_id, worker_execution_id))"
            )
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, identity, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, execution_id, pid, json.dumps(identity), now),
            )
    return execution_id, identity


def _remove_reaper_quarantine_marker(db_file: Path, task_id: str) -> None:
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata.pop("superseded_worker_stop_pending", None)
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )


def _manual_quarantine_stuck_item(task_id: str, execution_id: str) -> dict:
    return {
        "id": task_id,
        "title": task_id,
        "worker_pid": None,
        "worker_execution_id": execution_id,
        "worker_process_identity": None,
        "is_stuck": True,
        "stuck_reason": "timed out",
        "running_seconds": 100,
    }


def test_reap_active_workers_defers_only_marker_write_failure(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = int(time.time())
    marker_db = tmp_path / "board.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    task_metadata = {}
    for task_id, pid in (("t-marker-failure", 6101), ("t-normal", 6102)):
        metadata = {
            "worker_pid": pid,
            "worker_execution_id": f"exec-{task_id}",
            "started_at": now - 100_000,
            "sessions": [{"session_id": task_id, "status": "ongoing"}],
        }
        task_metadata[task_id] = metadata
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?, 'running', 'zf-reviewer', ?, ?, ?)",
            (
                task_id,
                task_id,
                json.dumps(metadata),
                now - 100_000,
                now - 100_000,
            ),
        )
        proc = MagicMock()
        proc.pid = pid
        proc.poll.return_value = None
        _register_test_worker(conn, task_id, proc, db_path=marker_db)
    conn.commit()

    import dispatcher.process_manager as process_manager

    real_mark = process_manager.mark_deliberate_stop

    def fail_only_this_task(task_id, pid, db_path=None, execution_id=None):
        if task_id == "t-marker-failure":
            raise StopMarkerError(
                "Malformed stop-marker record for task t-marker-failure"
            )
        return real_mark(
            task_id, pid, db_path=db_path, execution_id=execution_id
        )

    monkeypatch.setattr(process_manager, "mark_deliberate_stop", fail_only_this_task)
    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )
    # The fake PID is absent; simulate a live group to exercise marker creation.
    post_commit_cleanup = []
    try:
        with (
            patch(
                "dispatcher.process_manager._worker_process_group_gone",
                return_value=False,
            ),
            patch(
                "dispatcher.process_manager.terminate_process_group",
                return_value=True,
            ) as terminate_group,
        ):
            reaped = reap_active_workers(
                conn.cursor(),
                now=now,
                db_path=marker_db,
                post_commit_callbacks=post_commit_cleanup,
            )
        conn.commit()
        for cleanup in post_commit_cleanup:
            cleanup()

        assert reaped == 1
        assert terminate_group.call_count == 1
        assert terminate_group.call_args.args[1] == 6102
        failed = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-marker-failure'"
        ).fetchone()
        assert failed["status"] == "running"
        failed_metadata = json.loads(failed["metadata"])
        assert failed_metadata.pop("pending_worker_timeout") == {
            "pid": 6101,
            "worker_execution_id": "exec-t-marker-failure",
            "reason": "Exceeded running timeout (100000s > 1s)",
            "timed_out_at": now,
        }
        assert failed_metadata == task_metadata["t-marker-failure"]
        normal = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-normal'"
        ).fetchone()
        assert normal["status"] == "todo"
        assert "last_worker_failure" in json.loads(normal["metadata"])
        assert _active_workers["t-marker-failure"].pid == 6101
        assert "t-normal" not in _active_workers
    finally:
        _active_workers.pop("t-marker-failure", None)
        _active_workers.pop("t-normal", None)
        conn.close()


def test_reap_stuck_tasks_bulk_defers_marker_failure_and_single_returns_deferred_result(
    tmp_path: Path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    bad_metadata = _insert_stuck_reaper_task(
        db_file, "t-bad-marker", 6201, now
    )
    _insert_stuck_reaper_task(db_file, "t-normal-marker", 6202, now)
    import dispatcher.process_manager as process_manager

    real_mark = process_manager.mark_deliberate_stop

    def fail_only_bad_task(task_id, pid, db_path=None, execution_id=None):
        if task_id == "t-bad-marker":
            raise StopMarkerError(
                "Malformed stop-marker record for task t-bad-marker"
            )
        return real_mark(
            task_id, pid, db_path=db_path, execution_id=execution_id
        )

    monkeypatch.setattr(process_manager, "mark_deliberate_stop", fail_only_bad_task)
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        for task_id, pid in (("t-bad-marker", 6201), ("t-normal-marker", 6202)):
            proc = MagicMock()
            proc.pid = pid
            proc.poll.return_value = None
            proc._zerofactory_worker_execution_id = f"exec-{task_id}"
            _register_test_worker(conn, task_id, proc, db_path=db_file)

    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )
    # The fake PIDs are absent; simulate live groups to exercise marker creation.
    try:
        with (
            patch(
                "dispatcher.process_manager._worker_process_group_gone",
                return_value=False,
            ),
            patch(
                "dispatcher.process_manager.terminate_process_group",
                return_value=True,
            ) as terminate_group,
        ):
            result = reap_stuck_tasks(db_path=db_file)

            assert result["ok"] is True
            assert result["reaped_count"] == 1
            assert [task["id"] for task in result["reaped_tasks"]] == [
                "t-normal-marker"
            ]
            assert result["deferred_count"] == 1
            assert [task["id"] for task in result["deferred_tasks"]] == [
                "t-bad-marker"
            ]
            assert "stop marker" in result["deferred_tasks"][0]["reason"].lower()
            assert terminate_group.call_count == 1
            with sqlite3.connect(db_file) as conn:
                rows = {
                    row[0]: (row[1], row[2])
                    for row in conn.execute(
                        "SELECT id, status, metadata FROM tasks"
                    )
                }
            bad_status, bad_raw = rows["t-bad-marker"]
            assert bad_status == "running"
            bad_saved = json.loads(bad_raw)
            pending_timeout = bad_saved.pop("pending_worker_timeout")
            assert pending_timeout["policy"] == "block"
            assert pending_timeout["pid"] == 6201
            assert bad_saved == json.loads(bad_metadata)
            assert rows["t-normal-marker"][0] == "blocked"
            assert _active_workers["t-bad-marker"].pid == 6201
            assert "t-normal-marker" not in _active_workers

            single_result = reap_stuck_tasks(
                task_id="t-bad-marker", db_path=db_file
            )
            assert single_result["ok"] is True
            assert single_result["reaped_count"] == 0
            assert single_result["reaped_tasks"] == []
            assert single_result["deferred_count"] == 1
            assert single_result["deferred_tasks"] == [
                {
                    "id": "t-bad-marker",
                    "reason": "Could not record stop marker for task t-bad-marker",
                }
            ]
            assert terminate_group.call_count == 1

    finally:
        _active_workers.pop("t-bad-marker", None)
        _active_workers.pop("t-normal-marker", None)


def test_reap_active_workers_defers_when_worker_stop_unconfirmed(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = int(time.time())
    task_id = "t-unconfirmed-stop"
    metadata = _insert_live_reaper_task(conn, task_id, 6301, now)
    proc = MagicMock()
    proc.pid = 6301
    proc.poll.return_value = None
    _register_test_worker(conn, task_id, proc)
    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=False) as stop_worker,
            patch("dispatcher.reaper.transition_task") as transition,
        ):
            reaped = reap_active_workers(conn.cursor(), now=now)

        assert reaped == 0
        stop_worker.assert_called_once()
        transition.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved_metadata = json.loads(row["metadata"])
        pending_timeout = saved_metadata.pop("pending_worker_timeout")
        assert saved_metadata == metadata
        assert pending_timeout["pid"] == 6301
        assert pending_timeout["reason"].startswith("Exceeded running timeout")
        assert pending_timeout["timed_out_at"] == now
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
        assert _active_workers[task_id] is proc
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


@pytest.mark.parametrize("outer_transaction", [False, True])
def test_reap_stuck_tasks_bulk_defers_without_committed_intent_or_confirmed_stop(
    tmp_path: Path, monkeypatch, outer_transaction: bool
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-unconfirmed-manual-stop"
    metadata = _insert_stuck_reaper_task(db_file, task_id, 6401, now)
    proc = MagicMock()
    proc.pid = 6401
    proc.poll.return_value = None
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        _register_test_worker(conn, task_id, proc, db_path=db_file)
    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )
    if outer_transaction:
        from dispatcher import reaper

        open_reaper_conn = reaper._open_reaper_conn

        def open_in_transaction(path):
            conn = open_reaper_conn(path)
            conn.execute("BEGIN")
            return conn

        monkeypatch.setattr(reaper, "_open_reaper_conn", open_in_transaction)

    try:
        with patch("dispatcher.terminate_worker_process", return_value=False) as stop_worker:
            result = reap_stuck_tasks(db_path=db_file)

        assert result["ok"] is True
        assert result["reaped_count"] == 0
        assert result["reaped_tasks"] == []
        assert result["deferred_count"] == 1
        assert result["deferred_tasks"] == [
            {
                "id": task_id,
                "reason": (
                    "Could not commit timeout intent"
                    if outer_transaction
                    else "Worker termination could not be confirmed"
                ),
            }
        ]
        if outer_transaction:
            stop_worker.assert_not_called()
        else:
            stop_worker.assert_called_once()
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            activity_count = conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
        assert row[0] == "running"
        saved = json.loads(row[1])
        pending_timeout = saved.pop("pending_worker_timeout")
        assert pending_timeout["policy"] == "block"
        assert pending_timeout["pid"] == 6401
        assert saved == json.loads(metadata)
        assert activity_count == 0
        assert _active_workers[task_id] is proc
    finally:
        _active_workers.pop(task_id, None)


@pytest.mark.parametrize("replay", [None, "exited", "missing", "running"])
def test_batch_timeout_wins_over_later_worker_transition(
    tmp_path: Path, monkeypatch, replay: str | None
):
    from dispatcher.state_machine import transition_task

    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-batch-timeout-cas"
    pid = 6402
    execution_id = f"exec-{task_id}"
    reason = "timed out in batch"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr("time.time", lambda: float(now))
    monkeypatch.setattr(
        "dispatcher._compute_stuck_state", lambda **kwargs: (True, reason, 0)
    )
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    proc = MagicMock(pid=pid, _zerofactory_worker_execution_id=execution_id)
    proc.poll.return_value = None
    with closing(sqlite3.connect(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        _, identity = _register_test_worker(conn, task_id, proc)
        metadata = _persist_worker_identity(conn, task_id, identity)
        handoff = {
            "reviewer_handoff_pending": True,
            "last_reviewer_handoff_error": "previous handoff failed",
            "reviewer_handoff_worker_stop_unconfirmed": True,
        }
        with conn:
            conn.execute(
                "UPDATE tasks SET assignee = 'zf-orchestrator', blocked_reason = 'Old reason', "
                "metadata = ? WHERE id = ?",
                (json.dumps(metadata | handoff), task_id),
            )

        during_batch_stop = True

        def stop_and_report(*args, **kwargs):
            if during_batch_stop:
                with closing(sqlite3.connect(db_file)) as other, other:
                    other.execute("BEGIN IMMEDIATE")
                    raw = other.execute("SELECT metadata FROM tasks").fetchone()[0]
                    meta = json.loads(raw)
                    # A second connection sees the exact intent before the stop.
                    assert meta["pending_worker_timeout"] == {
                        "pid": pid,
                        "worker_execution_id": execution_id,
                        "reason": reason,
                        "timed_out_at": now,
                        "policy": "block",
                    }
                    mark_deliberate_stop(
                        task_id, pid, db_path=db_file, execution_id=execution_id
                    )
                    if replay:
                        meta["operator_note"] = "patched during teardown"
                        other.execute(
                            "UPDATE tasks SET metadata = ? WHERE id = ?",
                            (json.dumps(meta), task_id),
                        )
                        report = transition_task(
                            other,
                            task_id,
                            "triage",
                            actor="zf-orchestrator",
                            target_assignee="human",
                            comment="Human review required",
                            worker_execution_id=execution_id,
                        )
                        assert report["status"] == "running"
                        pending = report["metadata"]["pending_worker_transition"]
                        assert pending["status"] == "triage"
            return True

        callbacks = []
        marker = _stop_marker_path(task_id, db_path=db_file)
        try:
            with (
                patch(
                    "dispatcher.terminate_worker_process", side_effect=stop_and_report
                ) as stop,
                patch(
                    "dispatcher.reaper.get_process_exit_code",
                    return_value=(ProcessState.CRASHED, -1),
                ),
            ):
                result = reap_stuck_tasks(db_path=db_file)
                during_batch_stop = False
                if replay:
                    assert result["reaped_count"] == 0
                    assert result["deferred_tasks"] == [
                        {
                            "id": task_id,
                            "reason": "Task worker evidence changed during teardown",
                        }
                    ]
                    before = conn.execute("SELECT status, metadata FROM tasks").fetchone()
                    assert before["status"] == "running"
                    assert handoff.items() <= json.loads(before["metadata"]).items()
                    assert marker.exists()

                    if replay == "missing":
                        _active_workers.pop(task_id)
                    elif replay == "exited":
                        proc.poll.return_value = -9
                    assert reap_active_workers(
                        conn.cursor(), now + 1, post_commit_callbacks=callbacks
                    ) == 1
                else:
                    assert result["reaped_count"] == 1
                    assert result["deferred_tasks"] == []

            assert [
                call.kwargs.get("cleanup_only", False) for call in stop.call_args_list
            ] == ([False, replay != "running"] if replay else [False])
            if replay:
                assert marker.exists()
                conn.commit()
                for callback in callbacks:
                    callback()
            assert not marker.exists()
            row = conn.execute(
                "SELECT status, assignee, blocked_reason, metadata FROM tasks"
            ).fetchone()
            assert (row["status"], row["assignee"]) == ("blocked", "human")
            saved = json.loads(row["metadata"])
            assert handoff.keys().isdisjoint(saved)
            if replay:
                assert saved["operator_note"] == "patched during teardown"
            assert row["blocked_reason"] == saved["blocked_reason"] == reason
            assert saved["blocked_reason_type"] == "stuck"
            assert saved["sessions"][0]["status"] == "timed_out"
            assert "pending_worker_timeout" not in saved
            assert "pending_worker_transition" not in saved
            assert "worker_failure_retries" not in saved
            assert "last_worker_stop" not in saved
            assert [
                tuple(activity)
                for activity in conn.execute("SELECT action, details FROM task_activity")
            ] == [("worker_timeout", reason)]
        finally:
            _active_workers.pop(task_id, None)


@pytest.mark.parametrize(
    ("outcome", "assignee", "action", "summary"),
    [
        ("retry", "zf-reviewer", "worker_timeout", None),
        ("recovery", "zf-orchestrator", "worker_timeout_permanently", None),
        ("park", "human", "worker_timeout_permanently", None),
        ("batch", "human", "worker_timeout", None),
        ("manual-batch", "human", "worker_timeout", None),
        ("done", "human", "worker_done", None),
        ("done", "human", "worker_done", "Current merge conflict"),
        ("done-legacy", "human", "worker_done", "Current precommit failure: lint"),
    ],
)
def test_reaped_worker_outcome_rolls_back_when_final_audit_fails(
    initialized_db: Path, monkeypatch, outcome, assignee, action, summary
):
    now = int(time.time())
    done = action == "worker_done"
    manual = outcome == "manual-batch"
    batch = manual or outcome == "batch"
    reason = "Worker idle for 100s\nNo further progress" if manual else "timed out"
    worker = "zf-builder" if manual else "zf-orchestrator" if done else "zf-reviewer"
    monkeypatch.setattr("dispatcher.get_max_worker_retries", lambda: 2)
    if done:
        meta = {"triage_phase": "recovery"}
        if outcome == "done-legacy":
            meta.update(blocked_reason=summary, failure_summary="Previous merge conflict")
        elif summary:
            meta["failure_summary"] = summary
    elif manual:
        meta = {"blocked_reason": "Previous reason"}
        monkeypatch.setattr("time.time", lambda: float(now))
        monkeypatch.setattr("dispatcher._compute_stuck_state", lambda **_: (True, reason, 0))
        monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    else:
        meta = {
            "pending_worker_timeout": dict(
                pid=6402, worker_execution_id="exec-reaper", reason=reason, timed_out_at=now
            ),
            "worker_failure_retries": int(outcome != "retry"),
            "orchestrator_recovery_count": int(outcome == "park"),
        }
        if outcome == "batch":
            meta["pending_worker_timeout"]["policy"] = "block"
    with (
        _tracked_reaper_task(
            initialized_db, now, worker,
            None if manual else 0 if done else -9, meta, "Previous reason",
        ) as (conn, proc),
        closing(sqlite3.connect(initialized_db)) as observer,
    ):
        def reap():
            if manual:
                return reap_stuck_tasks(db_path=initialized_db)["reaped_count"]
            return reap_active_workers(conn.cursor(), now, post_commit_callbacks=callbacks)

        observer.row_factory = sqlite3.Row
        conn.execute(f"""
            CREATE TRIGGER fail_outcome BEFORE INSERT ON task_activity WHEN NEW.action = '{action}'
            BEGIN SELECT RAISE(ABORT, 'outcome audit failed'); END
        """)
        original = observer.execute("SELECT * FROM tasks").fetchone()
        callbacks = []
        with pytest.raises(sqlite3.IntegrityError, match="outcome audit failed"):
            reap()
        rolled_back = observer.execute("SELECT * FROM tasks").fetchone()
        if manual:
            assert (rolled_back["status"], rolled_back["assignee"]) == ("running", worker)
            saved = json.loads(rolled_back["metadata"])
            assert rolled_back["blocked_reason"] == saved["blocked_reason"] == "Previous reason"
        else:
            assert rolled_back == original
            if batch:
                assert conn.execute("SELECT * FROM tasks").fetchone() == original
        assert observer.execute("SELECT 1 FROM task_activity").fetchone() is None
        assert not callbacks
        assert _active_workers["t-reaper"] is proc

        conn.execute("DROP TRIGGER fail_outcome")
        with conn:
            assert reap() == 1
        for callback in callbacks:
            callback()
        status = "blocked" if assignee == "human" else "todo"
        row = observer.execute(
            "SELECT status, assignee, blocked_reason, worker_pid, started_at, metadata FROM tasks"
        ).fetchone()
        assert row[:2] == (status, assignee)
        if batch:
            assert row[2:4] == (reason, None)
            assert json.loads(row[5])["blocked_reason"] == reason
        if manual:
            from dashboard.models import TaskRecoverRequest
            from dashboard.routes.tasks import recover_task

            monkeypatch.setattr("time.time", lambda: float(now + 1))
            assert recover_task("t-reaper", TaskRecoverRequest(actor="human"))["status"] == "todo"
            blocked_reason, metadata = observer.execute("SELECT blocked_reason, metadata FROM tasks").fetchone()
            assert blocked_reason is None and "blocked_reason" not in json.loads(metadata)
        history = [tuple(entry) for entry in observer.execute(
            "SELECT action, actor, details, created_at FROM task_activity "
            "WHERE action IN (?, 'blocked', ?) ORDER BY id",
            ("worker_timeout" if manual else "status_change", action),
        )]
        if batch:
            assert history == [("worker_timeout", "dispatcher", reason, now)]
        else:
            actions = ["status_change", "blocked"] if status == "blocked" else ["status_change"]
            assert [entry[0] for entry in history] == [*actions, action]
        if done:
            reason = (
                "Orchestrator exited without recording a recovery verdict; "
                "awaiting human intervention"
            )
            assert row[2:5] == (reason, None, None)
            assert history[1][:3] == ("blocked", "dispatcher", reason)
            saved = json.loads(row[5])
            assert saved["blocked_reason"] == reason
            assert saved.get("failure_summary") == summary
            assert saved["blocked_reason_type"] == "stuck"
            assert saved["permanently_blocked"] is True
            assert saved["orchestrator_recovery_count"] == 1
            assert {"triage_phase", "worker_execution_id"}.isdisjoint(saved)
            assert saved["sessions"][0]["status"] == "finished"


@pytest.mark.parametrize("timeout_kind", ["automatic", "wrong_pid", "wrong_execution"])
def test_batch_timeout_precedence_requires_policy_and_exact_target(
    tmp_path: Path, timeout_kind: str
):
    from dispatcher.state_machine import transition_task

    now = int(time.time())
    task_id = "t-worker-transition-precedence"
    pid = 6404
    execution_id = f"exec-{task_id}"
    timeout = {
        "pid": pid,
        "worker_execution_id": execution_id,
        "reason": "timeout should not win",
        "timed_out_at": now - 1,
    }
    if timeout_kind == "wrong_pid":
        timeout.update(policy="block", pid=pid + 1)
    elif timeout_kind == "wrong_execution":
        timeout.update(policy="block", worker_execution_id="older-execution")

    with closing(_running_task_conn(tmp_path / "board.db")) as conn:
        _insert_live_reaper_task(
            conn,
            task_id,
            pid,
            now,
            {
                "worker_execution_id": execution_id,
                "pending_worker_timeout": timeout,
                "reviewer_handoff_pending": True,
            },
        )
        _persist_worker_identity(
            conn, task_id, _worker_identity(pid, database_path_for_connection(conn), task_id)
        )
        with conn:
            conn.execute("UPDATE tasks SET assignee = 'zf-orchestrator'")
            transition_task(
                conn,
                task_id,
                "triage",
                actor="zf-orchestrator",
                target_assignee="human",
                worker_execution_id=execution_id,
            )

        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        ):
            if timeout_kind == "wrong_execution":
                # The existing stale-verdict guard removes the old execution's
                # timeout on one pass before applying the current report.
                assert reap_active_workers(conn.cursor(), now) == 0
                row = conn.execute("SELECT status, metadata FROM tasks").fetchone()
                assert row["status"] == "running"
                pending = json.loads(row["metadata"])
                assert "pending_worker_timeout" not in pending
                assert pending["pending_worker_transition"]["status"] == "triage"
                conn.commit()
                stop.reset_mock()
            assert reap_active_workers(conn.cursor(), now) == 1

        stop.assert_called_once()
        row = conn.execute("SELECT status, assignee, metadata FROM tasks").fetchone()
        assert (row["status"], row["assignee"]) == ("triage", "human")
        saved = json.loads(row["metadata"])
        assert saved["reviewer_handoff_pending"] is True
        assert "pending_worker_timeout" not in saved
        assert "pending_worker_transition" not in saved
        assert "worker_failure_retries" not in saved
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE action = 'worker_timeout'"
        ).fetchone()[0] == 0


def test_batch_reap_does_not_persist_timeout_for_quarantine_only_worker(
    tmp_path: Path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-batch-quarantine-only"
    pid = 6403
    execution_id, _ = _insert_quarantined_reaper_worker(
        db_file, task_id, pid, int(time.time())
    )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )
    with patch("dispatcher.terminate_worker_process", return_value=False) as stop:
        result = reap_stuck_tasks(db_path=db_file)

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    stop.assert_called_once()
    assert stop.call_args.args == (None, pid)
    with closing(sqlite3.connect(db_file)) as conn:
        metadata = json.loads(conn.execute("SELECT metadata FROM tasks").fetchone()[0])
        assert "pending_worker_timeout" not in metadata
        assert metadata["superseded_worker_stop_pending"]["pid"] == pid



@pytest.mark.parametrize(
    ("change", "expected_reason"),
    [
        ("attach", "worker PID changed since stuck probe"),
        ("execution", "worker execution changed since stuck probe"),
        ("identity", "worker process identity changed since stuck probe"),
    ],
)
def test_reap_stuck_tasks_skips_claim_changed_since_stuck_snapshot(
    tmp_path: Path, monkeypatch, change: str, expected_reason: str
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = f"t-changed-snapshot-{change}"
    old_pid = 6402
    old_execution = "exec-snapshot-old"
    old_identity = _worker_identity(old_pid, db_file, "snapshot-old")
    replacement_pid = 6410 if change == "attach" else old_pid
    replacement_execution = (
        old_execution if change == "identity" else "exec-snapshot-new"
    )
    replacement_identity = (
        _worker_identity(replacement_pid, db_file, "snapshot-new")
        if change in {"attach", "identity"}
        else old_identity
    )
    original_metadata = {"started_at": now - 100_000, "sessions": []}
    if change != "attach":
        original_metadata.update(
            {
                "worker_pid": old_pid,
                "worker_execution_id": old_execution,
                "worker_process_identity": old_identity,
            }
        )
    replacement_metadata = {
        **original_metadata,
        "worker_pid": replacement_pid,
        "worker_execution_id": replacement_execution,
        "worker_process_identity": replacement_identity,
    }
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            INSERT INTO tasks
                (id, title, status, assignee, workspace_path, metadata,
                 created_at, updated_at, board_slug, repo_alias)
            VALUES (?, ?, 'running', 'zf-builder', NULL, ?, ?, ?, NULL, NULL)
            """,
            (
                task_id,
                task_id,
                json.dumps(original_metadata),
                now - 100_000,
                now - 100_000,
            ),
        )
    snapshot = {
        "id": task_id,
        "is_stuck": True,
        "worker_pid": original_metadata.get("worker_pid"),
        "worker_execution_id": original_metadata.get("worker_execution_id"),
        "worker_process_identity": original_metadata.get(
            "worker_process_identity"
        ),
    }

    def replace_claim_after_snapshot(*, cursor, db_path):
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(replacement_metadata), task_id),
            )
        return [snapshot]

    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )
    with (
        patch(
            "dispatcher.check_stuck_tasks",
            side_effect=replace_claim_after_snapshot,
        ),
        patch(
            "dispatcher.reaper._worker_process_identity",
            return_value=replacement_identity,
        ),
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
    ):
        result = reap_stuck_tasks(db_path=db_file)

    assert result["ok"] is True
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    assert result["deferred_tasks"] == [
        {"id": task_id, "reason": expected_reason}
    ]
    stop.assert_not_called()


def test_reap_stuck_tasks_uses_open_connection_marker_identity_on_directory_alias_change(
    tmp_path: Path, monkeypatch, dir_link
):
    import dispatcher.process_manager as process_manager
    source_dir = tmp_path / "original"
    source_dir.mkdir()
    db_file = _reaper_db_file(source_dir)
    replacement_dir = tmp_path / "replacement"
    replacement_dir.mkdir()
    replacement_db = _reaper_db_file(replacement_dir)
    configured_dir = tmp_path / "configured"
    try:
        dir_link(db_file.parent, configured_dir)
    except OSError as exc:
        pytest.skip(f"directory alias unavailable: {exc}")
    configured_db = configured_dir / db_file.name

    def remove_alias():
        if os.name == "nt":
            configured_dir.rmdir()
        else:
            configured_dir.unlink()
    now = int(time.time())
    _insert_stuck_reaper_task(db_file, "t-db-identity", 6301, now)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    proc = MagicMock()
    proc.pid = 6301
    proc.poll.return_value = None
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        _, identity = _register_test_worker(conn, "t-db-identity", proc, db_path=db_file)
        _persist_worker_identity(conn, "t-db-identity", identity)

    def retarget_alias_and_report(cursor, db_path=None):
        assert db_path == db_file.resolve()
        remove_alias()
        dir_link(replacement_dir, configured_dir)
        return [
            {
                "id": "t-db-identity",
                "title": "identity",
                "worker_pid": 6301,
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100_000,
            }
        ]

    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks", retarget_alias_and_report
    )
    # The fake PID is absent; simulate a live group to exercise marker creation.
    try:
        with (
            patch(
                "dispatcher.process_manager._worker_process_group_gone",
                return_value=False,
            ),
            patch(
                "dispatcher.process_manager.terminate_process_group",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                wraps=process_manager.consume_deliberate_stop,
            ) as consume_marker,
        ):
            result = reap_stuck_tasks(db_path=configured_db)

        assert result["ok"] is True
        assert result["reaped_count"] == 1
        assert not _stop_marker_path(
            "t-db-identity", db_path=db_file
        ).exists()
        assert not _stop_marker_path(
            "t-db-identity", db_path=replacement_db
        ).exists()
        consume_marker.assert_called_once_with(
            "t-db-identity",
            6301,
            db_path=db_file.resolve(),
            execution_id="exec-t-db-identity",
        )
        with sqlite3.connect(db_file) as conn:
            assert conn.execute(
                "SELECT status FROM tasks WHERE id = 't-db-identity'"
            ).fetchone()[0] == "blocked"

    finally:
        if configured_dir.exists():
            remove_alias()
        _active_workers.pop("t-db-identity", None)

def test_reap_stuck_tasks_locked_db_returns_not_ok(tmp_path: Path, monkeypatch):
    """A 'database is locked' OperationalError on the first connect attempt is
    retried with backoff; the call never propagates OperationalError — it
    either succeeds after backoff or returns a clean failure dict. Regression
    for GitHub #84 (watchdog tick aborted on a WAL-locked kanban.db)."""
    import dispatcher.reaper as reaper_mod

    db_file = _reaper_db_file(tmp_path)

    real_connect = sqlite3.connect
    connect_calls = {"n": 0}

    def flaky_connect(*args, **kwargs):
        connect_calls["n"] += 1
        if connect_calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(reaper_mod.sqlite3, "connect", flaky_connect)
    sleeps = []
    monkeypatch.setattr(reaper_mod.time, "sleep", lambda s: sleeps.append(s))

    res = reap_stuck_tasks(db_path=db_file)

    # No exception propagated; DB unlock was waited out and reaping succeeded.
    assert connect_calls["n"] == 2
    assert sleeps, "expected a backoff sleep between attempts"
    assert res.get("ok") is True
    assert res.get("reaped_count") == 0
    assert res.get("reaped_tasks") == []
    assert res.get("reaped") == []


def test_reap_stuck_tasks_persistently_locked_db_fails_clean(
    tmp_path: Path, monkeypatch
):
    """When the DB stays locked past the retry budget, reap_stuck_tasks logs a
    warning and returns a clean failure dict instead of raising."""
    import dispatcher.reaper as reaper_mod

    db_file = _reaper_db_file(tmp_path)

    def always_locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(reaper_mod.sqlite3, "connect", always_locked)
    monkeypatch.setattr(reaper_mod.time, "sleep", lambda s: None)
    # Advance the monotonic clock past the 30s budget on each poll so the
    # retry loop exhausts quickly instead of looping forever.
    clock = [0.0]

    def fake_monotonic():
        clock[0] += 10.0
        return clock[0]

    monkeypatch.setattr(reaper_mod.time, "monotonic", fake_monotonic)

    res = reap_stuck_tasks(db_path=db_file)

    assert res.get("ok") is False
    assert res.get("reason") == "database locked"
    assert res.get("reaped_count") == 0
    assert res.get("reaped_tasks") == []
    assert res.get("reaped") == []


def test_reap_active_workers_reviewer_exit0_without_verdict_parks_blocked(
    tmp_path: Path, monkeypatch
):
    """A successful reviewer exit parks the task after its group is torn down."""
    conn = _running_task_conn(worker_columns=True)

    now = 6000
    metadata = json.dumps(
        {
            "worker_pid": 5151,
            "worker_execution_id": "exec-reviewer-exit0",
            "session_id": "sess-rev",
            "started_at": now - 100,
            "sessions": [
                {
                    "session_id": "sess-rev",
                    "agent": "zf-reviewer",
                    "status": "ongoing",
                    "started_at": now - 100,
                }
            ],
        }
    )
    conn.execute(
        """
        INSERT INTO tasks
            (id, title, status, assignee, metadata, updated_at, created_at,
             worker_pid, started_at, blocked_reason)
        VALUES ('t-rev-exit0', 'Reviewed Task', 'running', 'zf-reviewer',
                ?, ?, ?, 5151, ?, NULL)
        """,
        (metadata, now - 100, now - 100, now - 100),
    )
    conn.commit()

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    marker_db = tmp_path / "board.db"
    marker = _stop_marker_path("t-rev-exit0", db_path=marker_db)

    mock_proc = MagicMock()
    mock_proc.pid = 5151
    mock_proc.poll.return_value = 0
    _, identity = _register_test_worker(conn, "t-rev-exit0", mock_proc, db_path=marker_db)
    try:
        with (
            patch(
                "dispatcher.terminate_worker_process", return_value=True
            ) as terminate_worker,
            patch("dispatcher.state_machine.terminate_task_worker") as duplicate_stop,
        ):
            reaped = reap_active_workers(
                conn.cursor(), now=now, db_path=marker_db
            )
            conn.commit()
        terminate_worker.assert_called_once_with(
            mock_proc,
            5151,
            task_id="t-rev-exit0",
            db_path=marker_db.resolve(),
            identity=identity,
            cleanup_only=True,
            execution_id="exec-reviewer-exit0",
            defer_cleanup=True,
        )
        duplicate_stop.assert_not_called()
    finally:
        _active_workers.pop("t-rev-exit0", None)

    assert reaped == 1
    row = conn.execute(
        "SELECT status, assignee, blocked_reason, metadata FROM tasks WHERE id = 't-rev-exit0'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["assignee"] == "human"
    saved_meta = json.loads(row["metadata"])
    assert not saved_meta.get("awaiting_pr")
    assert saved_meta.get("blocked_reason_type") == "human-gate"
    assert row["blocked_reason"] == saved_meta["blocked_reason"] == (
        "Reviewer exited without recording a verdict; awaiting human review"
    )
    assert "worker_pid" not in saved_meta
    assert saved_meta["sessions"][0]["status"] == "finished"
    assert not marker.exists()


def test_reap_active_workers_exit0_clears_stale_failure_state(monkeypatch):
    """A clean exit 0 must delete stale failure keys from stored metadata via
    transition_task (not leave them behind via dict.update), so the scheduler
    packaging gate does not skip the finished task. Regression for GitHub #91."""
    now = 5000
    meta = {
        "worker_pid": 4321,
        "worker_execution_id": "exec-t-clear-stale",
        "builder_completion_reported": "exec-t-clear-stale",
        "session_id": "sess-ok",
        "started_at": now - 100,
        "sessions": [
            {"session_id": "sess-ok", "status": "ongoing", "started_at": now - 100}
        ],
        "last_worker_failure": {"retcode": 130, "failed_at": now - 500},
        "worker_failure_retries": 2,
        "permanently_blocked": True,
        "blocked_reason": "Worker process exited with code 130 (attempt 2/3)",
        "blocked_reason_type": "stuck",
    }
    conn = _spawn_grace_conn("t-clear-stale", meta, now)

    from dispatcher.config import _active_workers

    mock_proc = MagicMock()
    mock_proc.pid = 4321
    mock_proc.poll.return_value = 0
    _, identity = _register_test_worker(conn, "t-clear-stale", mock_proc)
    try:
        with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
            reaped = reap_active_workers(conn.cursor(), now=now)
            conn.commit()
        stop.assert_called_once_with(
            mock_proc,
            4321,
            task_id="t-clear-stale",
            db_path=database_path_for_connection(conn),
            identity=identity,
            cleanup_only=True,
            execution_id="exec-t-clear-stale",
            defer_cleanup=True,
        )
    finally:
        _active_workers.pop("t-clear-stale", None)

    assert reaped == 1
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = 't-clear-stale'"
    ).fetchone()
    assert row["status"] == "running"
    saved_meta = json.loads(row["metadata"])
    assert saved_meta.get("awaiting_pr") is True
    for key in (
        "last_worker_failure",
        "worker_failure_retries",
        "permanently_blocked",
        "blocked_reason",
        "blocked_reason_type",
    ):
        assert key not in saved_meta, f"{key} should have been deleted on exit 0"
    conn.close()


def _running_task_conn(
    db_path: str | Path = ":memory:", *, worker_columns: bool = False
):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            metadata TEXT,
            updated_at INTEGER,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            actor TEXT,
            action TEXT,
            details TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
        """
    )
    if worker_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN blocked_reason TEXT")
    return conn


def _insert_live_reaper_task(
    conn: sqlite3.Connection,
    task_id: str,
    pid: int,
    now: int,
    metadata_patch: dict | None = None,
) -> dict:
    metadata = {
        "worker_pid": pid,
        "worker_execution_id": f"exec-{task_id}",
        "started_at": now - 100,
        "sessions": [
            {
                "session_id": f"session-{task_id}",
                "status": "ongoing",
                "started_at": now - 100,
            }
        ],
    }
    metadata.update(metadata_patch or {})
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, 'running', 'zf-builder', ?, ?, ?)",
        (task_id, task_id, json.dumps(metadata), now - 100, now - 100),
    )
    conn.commit()
    return metadata


def test_exit_zero_defers_when_stop_marker_access_fails(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 7000
    metadata = _insert_live_reaper_task(
        conn, "t-marker-read-error", 7151, now, {"worker_failure_retries": 2}
    )
    proc = MagicMock()
    proc.pid = 7151
    proc.poll.return_value = 0
    _register_test_worker(conn, "t-marker-read-error", proc, db_path=tmp_path / "board.db")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch(
                "dispatcher.reaper._has_deliberate_stop",
                side_effect=OSError("marker store unavailable"),
            ),
            patch("dispatcher.state_machine.terminate_task_worker") as stop_worker,
        ):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now, db_path=tmp_path / "board.db"
                )
                == 0
            )
        stop_worker.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-marker-read-error'"
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert _active_workers["t-marker-read-error"] is proc
    finally:
        _active_workers.pop("t-marker-read-error", None)
        conn.close()


def test_exit_zero_deliberate_stop_marker_survives_scheduler_rollback(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 7100
    task_id = "t-deliberate-exit-zero"
    pid = 7161
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {
            "worker_failure_retries": 2,
            "last_worker_failure": {"retcode": 130, "failed_at": now - 50},
        },
    )
    conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
    conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = 0
    _, identity = _register_test_worker(
        conn, task_id, proc, db_path=tmp_path / "board.db"
    )
    metadata = _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    mark_deliberate_stop(
        task_id,
        pid,
        db_path=tmp_path / "board.db",
        execution_id=f"exec-{task_id}",
    )
    marker_path = _stop_marker_path(task_id, db_path=tmp_path / "board.db")

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch("dispatcher.reaper.cleanup_process_artifacts"),
            patch("dispatcher.reaper._cleanup_reaped_worker"),
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=tmp_path / "board.db"
            ) == 1

        conn.rollback()
        assert marker_path.exists()
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["worker_pid"] == pid
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchall() == []

        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch("dispatcher.reaper.cleanup_process_artifacts"),
            patch("dispatcher.reaper._cleanup_reaped_worker"),
        ):
            assert reap_active_workers(
                conn.cursor(), now=now + 1, db_path=tmp_path / "board.db"
            ) == 1

        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["worker_pid"] is None
        saved_metadata = json.loads(row["metadata"])
        assert saved_metadata["worker_failure_retries"] == 2
        assert saved_metadata["last_worker_failure"] == metadata["last_worker_failure"]
        assert saved_metadata["last_worker_stop"]["pid"] == pid
        assert saved_metadata["sessions"][0]["status"] == "stopped"
        assert marker_path.exists()
        actions = [
            row[0]
            for row in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
            )
        ]
        assert actions == ["worker_stopped"]
        conn.commit()
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_deliberate_stop_marker_survives_row_cas_conflict_until_committed(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 7120
    task_id = "t-deliberate-stop-row-cas"
    pid = 7162
    _insert_live_reaper_task(conn, task_id, pid, now)
    conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
    conn.execute(
        "UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id)
    )
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = 0
    _, identity = _register_test_worker(
        conn, task_id, proc, db_path=tmp_path / "board.db"
    )
    _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    mark_deliberate_stop(
        task_id,
        pid,
        db_path=tmp_path / "board.db",
        execution_id=f"exec-{task_id}",
    )
    marker_path = _stop_marker_path(task_id, db_path=tmp_path / "board.db")

    def edit_metadata_before_row_update(*_args, **_kwargs):
        raw = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()[0]
        edited = json.loads(raw)
        edited["operator_note"] = "concurrent edit"
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(edited), task_id),
        )
        return True

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch(
                "dispatcher.reaper._has_deliberate_stop",
                side_effect=edit_metadata_before_row_update,
            ),
        ):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now, db_path=tmp_path / "board.db"
                )
                == 0
            )

        assert marker_path.exists()
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["worker_pid"] == pid
        assert saved["worker_pid"] == pid
        assert saved["operator_note"] == "concurrent edit"
        assert saved["worker_process_identity"]["pid"] == pid
        assert conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchall() == []

        with patch("dispatcher.terminate_worker_process", return_value=True):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now + 1, db_path=tmp_path / "board.db"
                )
                == 1
            )

        assert marker_path.exists()
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["worker_pid"] is None
        assert saved["operator_note"] == "concurrent edit"
        assert saved["last_worker_stop"]["pid"] == pid
        assert conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchall()[0]["action"] == "worker_stopped"
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_exited_worker_transition_does_not_attempt_teardown_again(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 7200
    _insert_live_reaper_task(conn, "t-failed-exit", 7171, now)
    proc = MagicMock()
    proc.pid = 7171
    proc.poll.return_value = 1
    _, identity = _register_test_worker(conn, "t-failed-exit", proc, db_path=tmp_path / "board.db")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True) as terminate_worker,
            patch("dispatcher.reaper.consume_deliberate_stop", return_value=False),
            patch("dispatcher.state_machine.terminate_task_worker") as stop_worker,
        ):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now, db_path=tmp_path / "board.db"
                )
                == 1
            )
        terminate_worker.assert_called_once_with(
            proc,
            7171,
            task_id="t-failed-exit",
            db_path=(tmp_path / "board.db").resolve(),
            identity=identity,
            cleanup_only=True,
            execution_id="exec-t-failed-exit",
            defer_cleanup=True,
        )
        stop_worker.assert_not_called()
    finally:
        _active_workers.pop("t-failed-exit", None)
        conn.close()


@pytest.mark.parametrize(
    ("retcode", "action"), [(1, "worker_failed"), (None, "worker_timeout")]
)
def test_fenced_reaper_parks_native_review_failure_without_reaping_legacy(
    retcode, action, tmp_path, monkeypatch
):
    import dispatcher
    from dispatcher import legacy_checkout_fence

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    legacy_checkout_fence.activate()
    task_id, legacy_id, now = "native-review-reaper", "legacy-review-reaper", 7300
    with closing(_running_task_conn(tmp_path / "board.db")) as conn:
        for offset, owner in enumerate((task_id, legacy_id)):
            _insert_live_reaper_task(conn, owner, 7181 + offset, now)
        conn.execute("UPDATE tasks SET assignee = 'zf-reviewer'")
        conn.execute("CREATE TABLE native_publications (task_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO native_publications VALUES (?)", (task_id,))
        conn.commit()
        select = "SELECT * FROM tasks WHERE id = ?"
        legacy = conn.execute(select, (legacy_id,)).fetchone()
        try:
            for offset, owner in enumerate((task_id, legacy_id)):
                proc = MagicMock(pid=7181 + offset)
                proc.poll.return_value = retcode
                _register_test_worker(conn, owner, proc)
            if retcode is None:
                monkeypatch.setattr(
                    dispatcher,
                    "_compute_stuck_state",
                    lambda **_: (True, "timed out", 0),
                )
            with patch(
                "dispatcher.terminate_worker_process", return_value=True
            ) as stop:
                assert reap_active_workers(conn.cursor(), now=now) == 1
            stop.assert_called_once()
            assert stop.call_args.kwargs["task_id"] == task_id
            review = conn.execute(select, (task_id,)).fetchone()
            assert (review["status"], review["assignee"]) == ("blocked", "human")
            assert conn.execute(select, (legacy_id,)).fetchone() == legacy
            assert conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ? AND action = ? "
                "AND instr(details, ?) > 0",
                (task_id, action, legacy_checkout_fence.REFUSAL),
            ).fetchone()
        finally:
            for owner in (task_id, legacy_id):
                _active_workers.pop(owner, None)


@pytest.mark.parametrize("missing_worker", [False, True], ids=["nonzero-exit", "lost-worker"])
def test_worker_retry_does_not_clear_replacement_attached_after_observation(
    tmp_path: Path, monkeypatch, missing_worker: bool
):
    from dispatcher.state_machine import transition_task as apply_transition

    conn = _running_task_conn()
    now = 7220
    task_id = "t-replacement-after-reaper-observation"
    pid = 7221
    db_path = tmp_path / "board.db"
    _insert_live_reaper_task(conn, task_id, pid, now)
    if missing_worker:
        identity = _worker_identity(pid, db_path, "missing-reaper-worker")
    else:
        proc = MagicMock()
        proc.pid = pid
        proc.poll.return_value = 1
        _, identity = _register_test_worker(conn, task_id, proc, db_path=db_path)
    initial_metadata = _persist_worker_identity(conn, task_id, identity)
    initial_raw_metadata = conn.execute(
        "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()["metadata"]
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    def attach_replacement_then_transition(*args, **kwargs):
        replacement = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        replacement.update(
            worker_pid=pid + 1,
            worker_execution_id="exec-replacement",
            worker_process_identity=_worker_identity(
                pid + 1, db_path, "replacement-worker"
            ),
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(replacement), task_id),
        )
        return apply_transition(*args, **kwargs)

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch("dispatcher.reaper.consume_deliberate_stop", return_value=False),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper.transition_task",
                side_effect=attach_replacement_then_transition,
            ) as transition,
        ):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now, db_path=db_path
                )
                == 0
            )

        snapshot = transition.call_args.kwargs["worker_teardown_snapshot"]
        assert snapshot["status"] == "running"
        assert snapshot["assignee"] == "zf-builder"
        assert snapshot["metadata"] == initial_raw_metadata
        assert transition.call_args.kwargs["worker_execution_id"] == initial_metadata[
            "worker_execution_id"
        ]
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["assignee"] == "zf-builder"
        assert saved["worker_pid"] == pid + 1
        assert saved["worker_execution_id"] == "exec-replacement"
        assert saved.get("worker_failure_retries", 0) == initial_metadata.get(
            "worker_failure_retries", 0
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


@pytest.mark.parametrize(
    ("operator_status", "operator_assignee"),
    [("todo", "zf-builder"), ("done", "human")],
    ids=["operator-requeue", "operator-completion"],
)
def test_nonzero_worker_exit_preserves_operator_transition_metadata(
    tmp_path: Path,
    monkeypatch,
    operator_status: str,
    operator_assignee: str,
):
    conn = _running_task_conn()
    now = 7230
    task_id = f"t-operator-{operator_status}-during-exit"
    pid = 7231
    db_path = tmp_path / "board.db"
    _insert_live_reaper_task(conn, task_id, pid, now)
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = 1
    _, identity = _register_test_worker(conn, task_id, proc, db_path=db_path)
    _persist_worker_identity(conn, task_id, identity)
    operator_metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]
    )
    operator_metadata["operator_note"] = f"operator moved task to {operator_status}"
    operator_metadata["worker_execution_id"] = "exec-operator-owned"
    operator_raw_metadata = json.dumps(operator_metadata)
    operator_updated_at = now + 1
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    def apply_operator_transition(*_args, **_kwargs):
        conn.execute(
            "UPDATE tasks SET status = ?, assignee = ?, metadata = ?, updated_at = ? "
            "WHERE id = ?",
            (
                operator_status,
                operator_assignee,
                operator_raw_metadata,
                operator_updated_at,
                task_id,
            ),
        )
        conn.commit()
        return False

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper._has_deliberate_stop",
                side_effect=apply_operator_transition,
            ),
            patch("dispatcher.reaper.cleanup_process_artifacts"),
        ):
            assert (
                reap_active_workers(conn.cursor(), now=now, db_path=db_path) == 1
            )

        row = conn.execute(
            "SELECT status, assignee, metadata, updated_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert row["status"] == operator_status
        assert row["assignee"] == operator_assignee
        assert row["metadata"] == operator_raw_metadata
        assert row["updated_at"] == operator_updated_at
        saved_metadata = json.loads(row["metadata"])
        assert saved_metadata["operator_note"] == (
            f"operator moved task to {operator_status}"
        )
        assert saved_metadata["worker_execution_id"] == "exec-operator-owned"
    finally:
        _active_workers.pop(task_id, None)
        conn.close()



def test_timeout_transition_does_not_repeat_worker_teardown(
    tmp_path: Path, monkeypatch
):
    import dispatcher

    conn = _running_task_conn()
    now = 7300
    _insert_live_reaper_task(conn, "t-timeout", 7181, now)
    proc = MagicMock()
    proc.pid = 7181
    proc.poll.return_value = None
    _register_test_worker(conn, "t-timeout", proc, db_path=tmp_path / "board.db")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        dispatcher, "_compute_stuck_state", lambda **kwargs: (True, "timed out", 0)
    )

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True) as stop,
            patch("dispatcher.state_machine.terminate_task_worker") as duplicate_stop,
        ):
            assert (
                reap_active_workers(
                    conn.cursor(), now=now, db_path=tmp_path / "board.db"
                )
                == 1
            )
        stop.assert_called_once()
        duplicate_stop.assert_not_called()
    finally:
        _active_workers.pop("t-timeout", None)
        conn.close()


def test_timeout_intent_survives_metadata_edit_after_successful_stop(
    tmp_path: Path, monkeypatch
):
    marker_db = tmp_path / "board.db"
    now = 7350
    task_id = "t-timeout-cas"
    pid = 7182
    execution_id = f"exec-{task_id}"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        "dispatcher._compute_stuck_state", lambda **kwargs: (True, "timed out", 0)
    )
    with closing(_running_task_conn(marker_db)) as conn:
        _insert_live_reaper_task(conn, task_id, pid, now)
        proc = MagicMock(pid=pid, _zerofactory_worker_execution_id=execution_id)
        proc.poll.side_effect = [None, -9]
        _register_test_worker(conn, task_id, proc)

        def stop_and_edit_metadata(*args, cleanup_only=False, **kwargs):
            if not cleanup_only:
                with closing(sqlite3.connect(marker_db)) as other, other:
                    raw = other.execute(
                        "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()[0]
                    meta = json.loads(raw)
                    assert meta["pending_worker_timeout"] == {
                        "pid": pid,
                        "worker_execution_id": execution_id,
                        "reason": "timed out",
                        "timed_out_at": now,
                    }
                    mark_deliberate_stop(
                        task_id, pid, db_path=marker_db, execution_id=execution_id
                    )
                    meta["operator_note"] = "edited during teardown"
                    other.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps(meta), task_id),
                    )
            return True

        callbacks = []
        try:
            with patch(
                "dispatcher.terminate_worker_process", side_effect=stop_and_edit_metadata
            ) as stop:
                assert (
                    reap_active_workers(
                        conn.cursor(), now, post_commit_callbacks=callbacks
                    )
                    == 0
                )
                assert callbacks == []
                assert conn.execute("SELECT status FROM tasks").fetchone()[0] == "running"
                assert (
                    reap_active_workers(
                        conn.cursor(), now + 1, post_commit_callbacks=callbacks
                    )
                    == 1
                )
            assert [
                call.kwargs.get("cleanup_only", False) for call in stop.call_args_list
            ] == [False, True]
            conn.commit()
            for callback in callbacks:
                callback()
            row = conn.execute("SELECT status, metadata FROM tasks").fetchone()
            assert row["status"] == "todo"
            saved = json.loads(row["metadata"])
            assert saved["operator_note"] == "edited during teardown"
            assert saved["worker_failure_retries"] == 1
            assert saved["last_worker_failure"]["reason"] == "timed out"
            assert saved["sessions"][0]["status"] == "timed_out"
            assert "pending_worker_timeout" not in saved
            assert "last_worker_stop" not in saved
            assert conn.execute(
                "SELECT action FROM task_activity ORDER BY id"
            ).fetchall()[-1][0] == "worker_timeout"
        finally:
            _active_workers.pop(task_id, None)


def test_timeout_intent_waits_for_owning_transaction_commit(tmp_path: Path, monkeypatch):
    now = 7360
    task_id = "t-timeout-uncommitted"
    pid = 7183
    exec_id = f"exec-{task_id}"
    monkeypatch.setattr(
        "dispatcher._compute_stuck_state", lambda **kwargs: (True, "timed out", 0)
    )
    with closing(_running_task_conn(tmp_path / "board.db")) as conn:
        original = _insert_live_reaper_task(conn, task_id, pid, now)
        proc = MagicMock(pid=pid, _zerofactory_worker_execution_id=exec_id)
        proc.poll.return_value = None
        _register_test_worker(conn, task_id, proc)

        def stored_meta():
            return json.loads(conn.execute("SELECT metadata FROM tasks").fetchone()[0])

        try:
            with patch("dispatcher.terminate_worker_process", return_value=False) as stop:
                conn.execute("BEGIN")
                assert reap_active_workers(conn.cursor(), now) == 0
                assert "pending_worker_timeout" in stored_meta()
                assert reap_active_workers(conn.cursor(), now + 1) == 0
                stop.assert_not_called()
                conn.rollback()
                assert stored_meta() == original

                conn.execute("BEGIN")
                assert reap_active_workers(conn.cursor(), now + 2) == 0
                stop.assert_not_called()
                conn.commit()
                conn.execute("BEGIN")
                assert reap_active_workers(conn.cursor(), now + 3) == 0
                stop.assert_called_once()
                assert stored_meta()["pending_worker_timeout"]["timed_out_at"] == now + 2
        finally:
            _active_workers.pop(task_id, None)


@pytest.mark.parametrize("conflict", ["snapshot", "storage", "legacy"])
def test_timeout_does_not_signal_without_an_exact_stored_intent(conflict, monkeypatch):
    now = 7370
    task_id = "t-timeout-no-intent"
    pid = 7184
    with closing(_running_task_conn()) as conn:
        metadata = _insert_live_reaper_task(
            conn,
            task_id,
            pid,
            now,
            {"worker_execution_id": None} if conflict == "legacy" else None,
        )
        proc = MagicMock(pid=pid)
        proc.poll.return_value = None
        _register_test_worker(conn, task_id, proc)
        if conflict == "storage":
            conn.execute(
                "CREATE TRIGGER reject_intent BEFORE UPDATE OF metadata ON tasks "
                "BEGIN SELECT RAISE(ABORT, 'timeout intent write failed'); END"
            )

        def compute_stuck_state(**kwargs):
            if conflict == "snapshot":
                conn.execute("UPDATE tasks SET assignee = 'zf-reviewer'")
                conn.commit()
            return True, "timed out", 0

        monkeypatch.setattr("dispatcher._compute_stuck_state", compute_stuck_state)
        try:
            with patch("dispatcher.terminate_worker_process") as stop:
                assert reap_active_workers(conn.cursor(), now) == 0
            stop.assert_not_called()
            row = conn.execute("SELECT status, metadata FROM tasks").fetchone()
            assert row["status"] == "running"
            assert json.loads(row["metadata"]) == metadata
            assert not conn.in_transaction
        finally:
            _active_workers.pop(task_id, None)


def test_timeout_retry_is_accounted_after_delayed_worker_exit(
    tmp_path: Path, monkeypatch
):
    import dispatcher

    conn = _running_task_conn()
    now = 7400
    task_id = "t-delayed-timeout-exit"
    pid = 7191
    _insert_live_reaper_task(conn, task_id, pid, now)
    marker_db = tmp_path / "board.db"
    proc = MagicMock()
    proc.pid = pid
    proc._zerofactory_worker_execution_id = f"exec-{task_id}"
    proc.poll.side_effect = [None, -9]
    _register_test_worker(conn, task_id, proc, db_path=marker_db)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        dispatcher, "_compute_stuck_state", lambda **kwargs: (True, "timed out", 0)
    )

    post_commit_cleanup = []
    try:
        with (
            patch(
                "dispatcher.terminate_worker_process",
                side_effect=[False, True],
            ) as stop,
            patch(
                "dispatcher.reaper.consume_deliberate_stop"
            ) as consume_stop,
        ):
            assert (
                reap_active_workers(
                    conn.cursor(),
                    now=now,
                    db_path=marker_db,
                    post_commit_callbacks=post_commit_cleanup,
                )
                == 0
            )
            pending_row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert pending_row["status"] == "running"
            assert json.loads(pending_row["metadata"])["pending_worker_timeout"] == {
                "pid": pid,
                "worker_execution_id": "exec-t-delayed-timeout-exit",
                "reason": "timed out",
                "timed_out_at": now,
            }
            assert (
                reap_active_workers(
                    conn.cursor(),
                    now=now + 1,
                    db_path=marker_db,
                    post_commit_callbacks=post_commit_cleanup,
                )
                == 1
            )
            conn.commit()
            for cleanup in post_commit_cleanup:
                cleanup()

        assert stop.call_count == 2
        consume_stop.assert_called_once_with(
            task_id,
            pid,
            db_path=marker_db,
            execution_id="exec-t-delayed-timeout-exit",
        )
        assert all(call.args[:2] == (proc, pid) for call in stop.call_args_list)
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "todo"
        saved_metadata = json.loads(row["metadata"])
        assert saved_metadata["worker_failure_retries"] == 1
        assert saved_metadata["last_worker_failure"] == {
            "retcode": -9,
            "reason": "timed out",
            "failed_at": now + 1,
        }
        assert "pending_worker_timeout" not in saved_metadata
        assert saved_metadata["sessions"][0]["status"] == "timed_out"
        actions = [
            activity[0]
            for activity in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
            )
        ]
        assert actions == ["status_change", "worker_timeout"]
        assert task_id not in _active_workers
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_current_worker_handle_rejects_handle_from_earlier_worker():
    """Regression (zf-jae-035201b6): a dispatcher that still held the *finished*
    handle of a task's previous worker booked that worker's exit 0 as the result of
    the newly spawned reviewer and gated the task a minute into its review."""
    from dispatcher.config import _active_workers
    db_path = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    stale = MagicMock()
    stale.pid = 42960
    stale.poll.return_value = 0
    _active_workers["t-rerouted"] = stale
    try:
        proc, pid = _current_worker_handle(
            "t-rerouted", {"worker_pid": 42152}, db_path
        )
        assert proc is None
        assert pid == 42152
        assert _active_workers["t-rerouted"] is stale
    finally:
        _active_workers.pop("t-rerouted", None)

    live = MagicMock()
    live.pid = 42152
    live.poll.return_value = None
    identity = _worker_identity(42152, db_path, "test-t-rerouted-42152")
    assert _register_active_worker(
        "t-rerouted", live, db_path, identity=identity
    )
    try:
        proc, pid = _current_worker_handle(
            "t-rerouted",
            {"worker_pid": 42152, "worker_process_identity": identity},
            db_path,
        )
        assert proc is live
        assert pid == 42152
        assert _active_workers["t-rerouted"] is live
    finally:
        _active_workers.pop("t-rerouted", None)


def test_current_worker_handle_rejects_stale_registry_token_for_replacement():
    db_path = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    task_id = "t-replaced-token"
    pid = 42153
    stale = MagicMock()
    stale.pid = pid
    stale.poll.return_value = 0
    old_identity = _worker_identity(pid, db_path, "old-worker-token")
    replacement_identity = _worker_identity(pid, db_path, "replacement-worker-token")
    assert _register_active_worker(
        task_id, stale, db_path, identity=old_identity
    )
    try:
        proc, found_pid = _current_worker_handle(
            task_id,
            {"worker_pid": pid, "worker_process_identity": replacement_identity},
            db_path,
        )
        assert proc is None
        assert found_pid == pid
        assert stale.poll.called is False
        assert _active_workers[task_id] is stale
    finally:
        _active_workers.pop(task_id, None)


def test_current_worker_handle_preserves_foreign_database_registry_entry():
    from dispatcher.config import _active_workers

    task_id = "t-foreign-db-handle"
    pid = 42155
    db_path = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    foreign_db_path = db_path.parent / "foreign-board.db"
    stale = MagicMock()
    stale.pid = pid
    stale.poll.return_value = 0
    foreign_identity = _worker_identity(pid, foreign_db_path, "foreign-db-token")
    persisted_identity = _worker_identity(pid, db_path, "foreign-db-token")
    assert _register_active_worker(
        task_id, stale, foreign_db_path, identity=foreign_identity
    )
    try:
        proc, found_pid = _current_worker_handle(
            task_id,
            {"worker_pid": pid, "worker_process_identity": persisted_identity},
            db_path,
        )
        assert proc is None
        assert found_pid == pid
        assert stale.poll.called is False
        assert _active_workers[task_id] is stale
    finally:
        _active_workers.pop(task_id, None)


def test_current_worker_handle_does_not_borrow_handle_for_workerless_task(
    tmp_path: Path,
):
    task_id = "t-workerless-with-foreign-handle"
    db_path = tmp_path / "board.db"
    foreign_db_path = db_path.parent / "foreign-board.db"
    proc = MagicMock()
    proc.pid = 42961
    proc.poll.return_value = 0
    identity = _worker_identity(proc.pid, foreign_db_path, "workerless-foreign-handle")
    assert _register_active_worker(task_id, proc, foreign_db_path, identity=identity)
    try:
        found_proc, found_pid = _current_worker_handle(task_id, {}, db_path)
        assert found_proc is None
        assert found_pid is None
        proc.poll.assert_not_called()
        assert _active_workers[task_id] is proc
    finally:
        _active_workers.pop(task_id, None)


def test_windows_identity_reaps_after_restart_and_consumes_residual_marker(
    tmp_path, monkeypatch
):
    import dispatcher.process_manager as process_manager

    conn = _running_task_conn()
    task_id = "t-windows-restarted-worker"
    now = 8475
    pid = 8476
    db_path = tmp_path / "board.db"
    identity = {
        "version": _WORKER_WINDOWS_IDENTITY_VERSION,
        "boot_id": "1234567890abcdef",
        "platform": "windows",
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "token": "c" * 32,
        "creation_time": 132456789012345678,
    }
    _insert_live_reaper_task(
        conn, task_id, pid, now, {"worker_process_identity": identity, "builder_completion_reported": f"exec-{task_id}"}
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    exit_path = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    exit_path.write_text("0\n", encoding="utf-8")
    done_path = process_manager._windows_job_done_path(identity["token"], db_path)
    done_path.parent.mkdir(parents=True, exist_ok=True)
    done_path.write_text(
        f"{identity['token']}\n{identity['boot_id']}", encoding="ascii"
    )
    assert process_manager._windows_job_done_marker_confirmed(
        identity["token"], db_path=db_path
    )
    process_manager.mark_residual_group_cleanup(task_id, pid, db_path=db_path)
    monkeypatch.setattr(process_manager, "IS_WINDOWS", True)
    monkeypatch.setattr(
        process_manager, "_windows_boot_identity", lambda: identity["boot_id"]
    )
    monkeypatch.setattr(
        process_manager, "_windows_open_job_object", lambda *_args: None
    )
    monkeypatch.setattr(process_manager, "is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(
        process_manager, "_windows_process_has_exited", lambda _pid: True
    )

    post_commit_cleanup = []
    try:
        assert reap_active_workers(
            conn.cursor(),
            now=now,
            db_path=db_path,
            post_commit_callbacks=post_commit_cleanup,
        ) == 1
        conn.commit()
        for cleanup in post_commit_cleanup:
            cleanup()
        assert process_manager.consume_residual_group_cleanup(
            task_id, pid, db_path=db_path
        ) is False
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert saved["awaiting_pr"] is True
        assert "worker_process_identity" not in saved
        assert "worker_pid" not in saved
        assert not exit_path.exists()
    finally:
        conn.close()


def test_crashed_worker_applies_pending_verdict_before_timeout_retry(
    tmp_path, monkeypatch
):
    conn = _running_task_conn()
    now = 8485
    task_id = "t-crashed-pending-verdict"
    pid = 8486
    db_path = tmp_path / "board.db"
    identity = _worker_identity(pid, db_path, "crashed-pending-verdict")
    pending = {
        "status": "blocked",
        "blocked_reason": "Reviewer requests human decision",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "actor": "zf-reviewer",
        "comment": "Decision required",
        "worker_execution_id": "exec-crashed-pending-verdict",
    }
    _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {
            "worker_process_identity": identity,
            "pending_worker_transition": pending,
            "pending_worker_timeout": {
                "pid": pid,
                "reason": "timed out",
                "worker_execution_id": pending["worker_execution_id"],
            },
            "worker_execution_id": pending["worker_execution_id"],
        },
    )
    conn.execute("UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?", (task_id,))
    conn.commit()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                return_value=False,
            ),
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 1

        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "blocked"
        assert row["assignee"] == "human"
        assert saved["blocked_reason_type"] == "human-gate"
        assert "pending_worker_transition" not in saved
        assert "pending_worker_timeout" not in saved
        assert "worker_process_identity" not in saved
        assert "worker_pid" not in saved
        assert saved.get("worker_failure_retries", 0) == 0
    finally:
        conn.close()


def test_successful_timeout_stop_applies_pending_verdict_instead_of_retry(
    tmp_path, monkeypatch
):
    import dispatcher

    conn = _running_task_conn()
    now = 8487
    task_id = "t-timeout-pending-verdict"
    pid = 8488
    db_path = tmp_path / "board.db"
    pending = {
        "status": "blocked",
        "blocked_reason": "Reviewer requests human decision",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "actor": "zf-reviewer",
        "comment": "Decision required",
        "worker_execution_id": "exec-timeout-pending-verdict",
    }
    _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {
            "worker_execution_id": pending["worker_execution_id"],
            "pending_worker_transition": pending,
        },
    )
    conn.execute("UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?", (task_id,))
    conn.commit()
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    proc._zerofactory_worker_execution_id = pending["worker_execution_id"]
    _, identity = _register_test_worker(conn, task_id, proc, db_path=db_path)
    _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        dispatcher, "_compute_stuck_state", lambda **kwargs: (True, "timed out", 0)
    )
    try:
        with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 1

        stop.assert_called_once()
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "blocked"
        assert row["assignee"] == "human"
        assert saved["blocked_reason_type"] == "human-gate"
        assert "pending_worker_transition" not in saved
        assert "worker_process_identity" not in saved
        assert "worker_pid" not in saved
        assert saved.get("worker_failure_retries", 0) == 0
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_reaper_discards_verdict_from_superseded_execution():
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-stale-pending-verdict"
    current_execution_id = "exec-current"
    old_execution_id = "exec-old"
    now = 8600
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8601,
        now,
        {
            "worker_execution_id": current_execution_id,
            "pending_worker_transition": {
                "status": "blocked",
                "actor": "zf-reviewer",
                "metadata_patch": {"blocked_reason_type": "human-gate"},
                "worker_execution_id": old_execution_id,
            },
            "pending_worker_timeout": {
                "pid": 8601,
                "reason": "stale timeout",
                "worker_execution_id": old_execution_id,
            },
        },
    )
    conn.execute("UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?", (task_id,))
    conn.commit()
    try:
        with patch("dispatcher.reaper.transition_task") as transition:
            assert (
                _apply_pending_worker_transition(conn, task_id, metadata) is False
            )

        transition.assert_not_called()
        saved = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
        )
        assert saved["worker_execution_id"] == current_execution_id
        assert "pending_worker_transition" not in saved
        assert "pending_worker_timeout" not in saved
    finally:
        conn.close()


def test_reaper_discards_pending_reviewer_verdict_after_assignee_changes():
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-review-verdict-assignee-changed"
    execution_id = f"exec-{task_id}"
    now = 8610
    pending = {
        "status": "blocked",
        "actor": "zf-reviewer",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "worker_execution_id": execution_id,
    }
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8611,
        now,
        {
            "worker_execution_id": execution_id,
            "pending_worker_transition": pending,
        },
    )
    conn.execute("UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?", (task_id,))
    conn.commit()
    conn.execute("UPDATE tasks SET assignee = 'zf-builder' WHERE id = ?", (task_id,))
    conn.commit()

    try:
        with patch("dispatcher.reaper.transition_task") as transition:
            assert _apply_pending_worker_transition(conn, task_id, metadata) is False

        transition.assert_not_called()
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["assignee"] == "zf-builder"
        assert "pending_worker_transition" not in saved
        assert saved["worker_execution_id"] == execution_id
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("worker_role", "replacement_assignee"),
    [("zf-reviewer", "zf-builder"), ("zf-builder", "zf-reviewer")],
)
def test_pending_worker_verdict_uses_assignee_cas_and_discards_race(
    worker_role: str, replacement_assignee: str
):
    from dispatcher.process_manager import WorkerTeardownUnconfirmed
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = f"t-{worker_role}-verdict-assignee-race"
    execution_id = f"exec-{task_id}"
    now = 8612
    pending = {
        "status": "blocked",
        "actor": worker_role,
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "worker_execution_id": execution_id,
    }
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8613,
        now,
        {
            "worker_execution_id": execution_id,
            "pending_worker_transition": pending,
        },
    )
    conn.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (worker_role, task_id))
    conn.commit()

    def change_assignment_then_reject(*_args, **_kwargs):
        conn.execute(
            "UPDATE tasks SET assignee = ? WHERE id = ?",
            (replacement_assignee, task_id),
        )
        raise WorkerTeardownUnconfirmed(
            f"{worker_role} assignment changed"
        )

    try:
        with patch(
            "dispatcher.reaper.transition_task",
            side_effect=change_assignment_then_reject,
        ) as transition:
            assert _apply_pending_worker_transition(conn, task_id, metadata) is False

        assert transition.call_args.kwargs["expected_assignee"] == worker_role
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["assignee"] == replacement_assignee
        assert "pending_worker_transition" not in saved
    finally:
        conn.close()


def test_reaper_applies_exact_orchestrator_triage_after_teardown():
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-orchestrator-triage"
    execution_id = "exec-orchestrator-triage"
    pending = {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": "Human review required",
        "worker_execution_id": execution_id,
    }
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8489,
        8485,
        {
            "worker_execution_id": execution_id,
            "pending_worker_transition": pending,
        },
    )
    conn.execute(
        "UPDATE tasks SET assignee = 'zf-orchestrator' WHERE id = ?", (task_id,)
    )
    conn.commit()

    with patch("dispatcher.reaper.transition_task") as transition:
        assert _apply_pending_worker_transition(conn, task_id, metadata) is True

    transition.assert_called_once()
    args, kwargs = transition.call_args
    assert args[:3] == (conn, task_id, "triage")
    assert kwargs["target_assignee"] == "human"
    assert kwargs["metadata_patch"] == {}
    assert kwargs["actor"] == "zf-orchestrator"
    assert kwargs["worker_execution_id"] == execution_id
    assert kwargs["expected_assignee"] == "zf-orchestrator"
    conn.close()


def test_reaper_rejects_triage_pending_on_nonrunning_row():
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-nonrunning-orchestrator-triage"
    execution_id = "exec-nonrunning-orchestrator-triage"
    pending = {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": "Human review required",
        "worker_execution_id": execution_id,
    }
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8487,
        8484,
        {
            "worker_execution_id": execution_id,
            "pending_worker_transition": pending,
        },
    )
    conn.execute(
        "UPDATE tasks SET status = 'blocked', assignee = 'zf-orchestrator' "
        "WHERE id = ?",
        (task_id,),
    )
    conn.commit()

    with patch("dispatcher.reaper.transition_task") as transition:
        assert _apply_pending_worker_transition(conn, task_id, metadata) is False

    transition.assert_not_called()
    assert conn.execute(
        "SELECT status FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()[0] == "blocked"
    conn.close()


@pytest.mark.parametrize(
    ("assignee", "pending_patch"),
    [
        ("zf-orchestrator", {"target_assignee": "zf-builder"}),
        ("zf-orchestrator", {"actor": "zf-reviewer"}),
        ("zf-orchestrator", {"blocked_reason": "unexpected"}),
        ("zf-orchestrator", {"metadata_patch": {"blocked_reason": "injected"}}),
        ("zf-orchestrator", {"worker_execution_id": "exec-stale"}),
        ("zf-reviewer", {}),
    ],
)
def test_reaper_rejects_noncanonical_orchestrator_triage(
    assignee: str, pending_patch: dict
):
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-invalid-orchestrator-triage"
    execution_id = "exec-invalid-orchestrator-triage"
    pending = {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": "Human review required",
        "worker_execution_id": execution_id,
    }
    pending.update(pending_patch)
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        8491,
        8486,
        {
            "worker_execution_id": execution_id,
            "pending_worker_transition": pending,
        },
    )
    conn.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (assignee, task_id))
    conn.commit()

    with patch("dispatcher.reaper.transition_task") as transition:
        assert _apply_pending_worker_transition(conn, task_id, metadata) is False

    transition.assert_not_called()
    saved = json.loads(
        conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()[0]
    )
    assert saved.get("worker_execution_id") == execution_id
    assert saved.get("pending_worker_transition") in (None, pending)
    conn.close()


def test_check_stuck_tasks_snapshots_persisted_worker_pid_column(
    tmp_path, monkeypatch
):
    from dispatcher.reaper import check_stuck_tasks

    db_file = _reaper_db_file(tmp_path)
    now = 90_000
    task_id = "t-stuck-pid-column-snapshot"
    metadata_pid = 8560
    column_pid = 8561
    _insert_stuck_reaper_task(db_file, task_id, metadata_pid, now)
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ? WHERE id = ?", (column_pid, task_id)
        )
    monkeypatch.setattr("time.time", lambda: float(now))
    with (
        patch("dispatcher.get_task_timeout_seconds", return_value=3600),
        patch("dispatcher.get_inactivity_timeout_seconds", return_value=3600),
        patch("dispatcher._compute_stuck_state", return_value=(True, "timed out", 0)),
        patch(
            "dispatcher.reaper._current_worker_handle",
            return_value=(None, metadata_pid),
        ),
        patch("dispatcher.reaper._worker_process_identity", return_value=None),
        sqlite3.connect(db_file) as conn,
    ):
        conn.row_factory = sqlite3.Row
        result = check_stuck_tasks(conn.cursor(), db_path=db_file)

    item = next(item for item in result if item["id"] == task_id)
    assert item["worker_pid"] == column_pid


def test_manual_reap_requires_both_quarantined_and_current_worker_stops(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-distinct-worker-executions"
    quarantine_pid = 8520
    current_pid = 8522
    quarantine_execution_id, quarantine_identity = _insert_quarantined_reaper_worker(
        db_file, task_id, quarantine_pid, now
    )
    current_execution_id = "exec-current-A"
    current_identity = _worker_identity(
        current_pid, db_file, "current-worker-A"
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["worker_pid"] = current_pid
        metadata["worker_execution_id"] = current_execution_id
        metadata["worker_process_identity"] = current_identity
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, metadata = ? WHERE id = ?",
            (current_pid, json.dumps(metadata), task_id),
        )
    _remove_reaper_quarantine_marker(db_file, task_id)
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            {
                **_manual_quarantine_stuck_item(task_id, current_execution_id),
                "worker_pid": current_pid,
                "worker_process_identity": current_identity,
            }
        ],
    )

    with (
        patch("dispatcher.terminate_worker_process", side_effect=[True, True]) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker"),
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 1
    assert stop.call_count == 2
    assert stop.call_args_list[0].args == (None, quarantine_pid)
    assert stop.call_args_list[0].kwargs["identity"] == quarantine_identity
    assert stop.call_args_list[0].kwargs["execution_id"] == quarantine_execution_id
    assert stop.call_args_list[1].args == (None, current_pid)
    assert stop.call_args_list[1].kwargs["identity"] == current_identity
    assert stop.call_args_list[1].kwargs["execution_id"] == current_execution_id
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row[2])
    assert row[0:2] == ("blocked", None)
    assert "worker_pid" not in saved
    assert "worker_process_identity" not in saved
    assert "superseded_worker_stop_pending" not in saved
    assert ledger_count == 0


@pytest.mark.parametrize(
    ("pending_key", "matching_execution", "matching_pid"),
    [
        ("pending_worker_transition", False, True),
        ("pending_worker_timeout", False, True),
        ("pending_worker_timeout", True, False),
        ("pending_worker_transition", True, True),
        ("pending_worker_timeout", True, True),
    ],
)
def test_manual_reap_requires_exact_target_for_pending_outcome(
    tmp_path, monkeypatch, pending_key, matching_execution, matching_pid
):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-quarantine-pending-outcome"
    quarantine_pid = 8535
    execution_id, identity = _insert_quarantined_reaper_worker(
        db_file, task_id, quarantine_pid, int(time.time())
    )
    pending_execution = execution_id if matching_execution else "exec-current"
    pending = {"worker_execution_id": pending_execution}
    if pending_key == "pending_worker_timeout":
        pending["pid"] = quarantine_pid if matching_pid else quarantine_pid + 1
    select_task = "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?"
    select_quarantine = (
        "SELECT pid, identity FROM superseded_worker_stops "
        "WHERE task_id = ? AND worker_execution_id = ?"
    )
    with sqlite3.connect(db_file) as conn:
        metadata = json.loads(conn.execute(select_task, (task_id,)).fetchone()[2])
        metadata[pending_key] = pending
        serialized_metadata = json.dumps(metadata)
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (serialized_metadata, task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )

    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker"),
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    with sqlite3.connect(db_file) as conn:
        row = conn.execute(select_task, (task_id,)).fetchone()
        quarantine = conn.execute(
            select_quarantine, (task_id, execution_id)
        ).fetchone()
    if matching_execution and matching_pid:
        assert result["reaped_count"] == 1
        stop.assert_called_once()
        assert stop.call_args.args == (None, quarantine_pid)
        assert stop.call_args.kwargs["execution_id"] == execution_id
        assert row[0:2] == ("blocked", None)
        assert pending_key not in json.loads(row[2])
        assert quarantine is None
    else:
        assert result["reaped_count"] == 0
        assert result["deferred_count"] == 1
        stop.assert_not_called()
        assert row == ("running", None, serialized_metadata)
        assert quarantine[0] == quarantine_pid
        assert json.loads(quarantine[1]) == identity


@pytest.mark.parametrize("marker_mismatch", ["pid", "identity"])
def test_manual_reap_preserves_quarantine_evidence_when_marker_does_not_match_ledger(
    tmp_path, monkeypatch, marker_mismatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = f"t-manual-marker-ledger-mismatch-{marker_mismatch}"
    quarantine_pid = 8532
    execution_id, quarantine_identity = _insert_quarantined_reaper_worker(
        db_file, task_id, quarantine_pid, now
    )
    marker_pid = quarantine_pid + 1 if marker_mismatch == "pid" else quarantine_pid
    marker_identity = _worker_identity(
        marker_pid, db_file, f"marker-{marker_mismatch}"
    )
    pending_marker = {
        "pid": marker_pid,
        "identity": marker_identity,
        "worker_execution_id": execution_id,
    }
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["superseded_worker_stop_pending"] = pending_marker
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )

    with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    stop.assert_not_called()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        ledger = conn.execute(
            "SELECT pid, identity FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()
    saved = json.loads(row[2])
    assert row[0:2] == ("running", None)
    assert saved["superseded_worker_stop_pending"] == pending_marker
    assert ledger[0] == quarantine_pid
    assert json.loads(ledger[1]) == quarantine_identity

def test_manual_reap_defers_same_execution_with_missing_pid_and_different_identity(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-same-execution-incomplete-current"
    quarantine_pid = 8530
    quarantine_execution_id, quarantine_identity = _insert_quarantined_reaper_worker(
        db_file, task_id, quarantine_pid, now
    )
    current_identity = _worker_identity(8531, db_file, "retained-current-worker")
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["worker_process_identity"] = current_identity
        metadata["worker_execution_id"] = quarantine_execution_id
        conn.execute(
            "UPDATE tasks SET worker_pid = NULL, metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            _manual_quarantine_stuck_item(task_id, quarantine_execution_id)
        ],
    )

    with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    stop.assert_called_once()
    assert stop.call_args.args == (None, quarantine_pid)
    assert stop.call_args.kwargs["identity"] == quarantine_identity
    assert stop.call_args.kwargs["execution_id"] == quarantine_execution_id
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        quarantine = conn.execute(
            "SELECT pid, identity FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, quarantine_execution_id),
        ).fetchone()
    saved = json.loads(row[2])
    assert row[0:2] == ("running", None)
    assert saved["worker_execution_id"] == quarantine_execution_id
    assert saved["worker_process_identity"] == current_identity
    assert saved["superseded_worker_stop_pending"] == {
        "pid": quarantine_pid,
        "identity": quarantine_identity,
        "worker_execution_id": quarantine_execution_id,
    }
    assert quarantine[0] == quarantine_pid
    assert json.loads(quarantine[1]) == quarantine_identity


@pytest.mark.parametrize(
    ("stop_results", "expected_calls"),
    [([True, False], 2), ([False, True], 1)],
)
def test_manual_reap_preserves_both_execution_evidence_unless_all_stops_proven(
    tmp_path, monkeypatch, stop_results, expected_calls
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-distinct-worker-stop-failure"
    quarantine_pid = 8524
    current_pid = 8525
    quarantine_execution_id, _quarantine_identity = (
        _insert_quarantined_reaper_worker(db_file, task_id, quarantine_pid, now)
    )
    current_execution_id = "exec-current-A-failsafe"
    current_identity = _worker_identity(
        current_pid, db_file, "current-worker-A-failsafe"
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["worker_pid"] = current_pid
        metadata["worker_execution_id"] = current_execution_id
        metadata["worker_process_identity"] = current_identity
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, metadata = ? WHERE id = ?",
            (current_pid, json.dumps(metadata), task_id),
        )
    _remove_reaper_quarantine_marker(db_file, task_id)
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            {
                **_manual_quarantine_stuck_item(task_id, current_execution_id),
                "worker_pid": current_pid,
                "worker_process_identity": current_identity,
            }
        ],
    )

    with patch(
        "dispatcher.terminate_worker_process", side_effect=stop_results
    ) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    assert stop.call_count == expected_calls
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, quarantine_execution_id),
        ).fetchone()[0]
    saved = json.loads(row[2])
    assert row[0] == "running"
    assert row[1] == current_pid
    assert saved["worker_execution_id"] == current_execution_id
    assert saved["worker_process_identity"] == current_identity
    assert "superseded_worker_stop_pending" not in saved
    assert ledger_count == 1


def test_manual_reap_defers_when_worker_pid_changes_since_probe(tmp_path, monkeypatch):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-worker-pid-changed-after-probe"
    pid = 8562
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    identity = _worker_identity(pid, db_file, "pid-changed-after-probe")
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
        conn.row_factory = sqlite3.Row
        _persist_worker_identity(conn, task_id, identity)

    def probe_then_replace_column(*, cursor, **_kwargs):
        cursor.execute(
            "UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid + 1, task_id)
        )
        return [
            {
                "id": task_id,
                "title": task_id,
                "worker_pid": pid,
                "worker_process_identity": identity,
                "worker_execution_id": f"exec-{task_id}",
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100,
            }
        ]

    monkeypatch.setattr("dispatcher.check_stuck_tasks", probe_then_replace_column)
    with patch("dispatcher.terminate_worker_process") as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1


def test_manual_reap_clears_retained_worker_evidence_without_moving_nonrunning_task(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-nonrunning-retained-worker"
    pid = 8564
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    identity = _worker_identity(pid, db_file, "nonrunning-retained-worker")
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'human', "
            "worker_pid = ? WHERE id = ?",
            (pid, task_id),
        )
        conn.row_factory = sqlite3.Row
        _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])

    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker"),
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 1
    stop.assert_called_once()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    saved = json.loads(row[3])
    assert row[0:3] == ("blocked", "human", None)
    assert "worker_pid" not in saved
    assert "worker_process_identity" not in saved
    assert "worker_execution_id" not in saved
    assert activity_count == 0


def test_manual_reap_clears_worker_pid_column_and_metadata_identity(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-clears-identity"
    pid = 8490
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    identity = _worker_identity(pid, db_file, "manual-clears-identity")
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
        conn.row_factory = sqlite3.Row
        raw_metadata = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()[0]
        metadata = json.loads(raw_metadata)
        metadata.pop("worker_pid")
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            {
                "id": task_id,
                "title": task_id,
                "worker_pid": pid,
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100,
            }
        ],
    )
    with patch("dispatcher.terminate_worker_process", return_value=True) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["ok"] is True
    assert result["reaped_count"] == 1
    stop.assert_called_once_with(
        None,
        pid,
        task_id=task_id,
        db_path=db_file.resolve(),
        identity=identity,
        execution_id="exec-t-manual-clears-identity",
        defer_cleanup=True,
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row[2])
    assert row[0] == "blocked"
    assert row[1] is None
    assert "worker_pid" not in saved
    assert "worker_process_identity" not in saved

def test_manual_reap_resolves_exact_durable_worker_quarantine(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-quarantined-worker"
    pid = 8520
    execution_id, identity = _insert_quarantined_reaper_worker(
        db_file, task_id, pid, now
    )
    _remove_reaper_quarantine_marker(db_file, task_id)
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )
    cleanup_observations = []

    def cleanup_after_commit(*args, **kwargs):
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ?",
                (task_id, execution_id),
            ).fetchone()[0]
        assert row == ("blocked", None)
        assert ledger_count == 0
        cleanup_observations.append((args, kwargs))

    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch(
            "dispatcher.reaper._cleanup_reaped_worker",
            side_effect=cleanup_after_commit,
        ),
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 1
    stop.assert_called_once_with(
        None,
        pid,
        task_id=task_id,
        db_path=db_file.resolve(),
        identity=identity,
        execution_id=execution_id,
        defer_cleanup=True,
    )
    assert len(cleanup_observations) == 1



def test_manual_reap_discovers_nonrunning_quarantine_only_ledger_record(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-quarantine-only"
    pid = 8527
    execution_id, identity = _insert_quarantined_reaper_worker(
        db_file, task_id, pid, now
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        for key in (
            "worker_pid",
            "worker_process_identity",
            "worker_execution_id",
            "superseded_worker_stop_pending",
        ):
            metadata.pop(key, None)
        conn.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'human', "
            "worker_pid = NULL, metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])
    cleanup_observations = []

    def cleanup_after_commit(*args, **kwargs):
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ?",
                (task_id, execution_id),
            ).fetchone()[0]
        assert row == ("blocked", None)
        assert ledger_count == 0
        cleanup_observations.append((args, kwargs))

    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch(
            "dispatcher.reaper._cleanup_reaped_worker",
            side_effect=cleanup_after_commit,
        ),
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 1
    stop.assert_called_once_with(
        None,
        pid,
        task_id=task_id,
        db_path=db_file.resolve(),
        identity=identity,
        execution_id=execution_id,
        defer_cleanup=True,
    )
    assert len(cleanup_observations) == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    assert row[0:2] == ("blocked", None)
    assert not {
        "worker_pid",
        "worker_process_identity",
        "worker_execution_id",
        "superseded_worker_stop_pending",
    }.intersection(json.loads(row[2]))
    assert ledger_count == 0


def test_manual_reap_defers_quarantine_only_record_with_malformed_identity(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-quarantine-only-malformed"
    execution_id, _identity = _insert_quarantined_reaper_worker(
        db_file, task_id, 8528, now
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        for key in (
            "worker_pid",
            "worker_process_identity",
            "worker_execution_id",
            "superseded_worker_stop_pending",
        ):
            metadata.pop(key, None)
        conn.execute(
            "UPDATE tasks SET status = 'blocked', worker_pid = NULL, metadata = ? "
            "WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.execute(
            "UPDATE superseded_worker_stops SET identity = ? "
            "WHERE task_id = ? AND worker_execution_id = ?",
            ("not-json", task_id, execution_id),
        )
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])

    with patch("dispatcher.terminate_worker_process") as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()[0]
    assert row[0] == "blocked"
    assert ledger_count == 1

def test_manual_reap_defers_when_quarantine_identity_is_missing(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-quarantine-missing"
    execution_id, _identity = _insert_quarantined_reaper_worker(
        db_file, task_id, 8521, now, with_ledger=False
    )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )
    with patch("dispatcher.terminate_worker_process") as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row[0] == "running"
    assert json.loads(row[1])["superseded_worker_stop_pending"][
        "worker_execution_id"
    ] == execution_id


def test_manual_reap_commit_failure_preserves_worker_cleanup_evidence(
    tmp_path, monkeypatch
):
    import dispatcher.reaper as reaper_module

    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-quarantine-commit-failure"
    execution_id, quarantine_identity = _insert_quarantined_reaper_worker(
        db_file, task_id, 8522, now
    )
    _remove_reaper_quarantine_marker(db_file, task_id)
    current_pid = 8526
    current_execution_id = "exec-current-manual-commit"
    current_identity = _worker_identity(
        current_pid, db_file, "manual-current-commit"
    )
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata["worker_pid"] = current_pid
        metadata["worker_execution_id"] = current_execution_id
        metadata["worker_process_identity"] = current_identity
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, metadata = ? WHERE id = ?",
            (current_pid, json.dumps(metadata), task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            {
                **_manual_quarantine_stuck_item(task_id, current_execution_id),
                "worker_pid": current_pid,
                "worker_process_identity": current_identity,
            }
        ],
    )

    class CommitFailureConnection:
        def __init__(self, conn):
            object.__setattr__(self, "_conn", conn)

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def __setattr__(self, name, value):
            setattr(self._conn, name, value)

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self._conn.__exit__(exc_type, exc, traceback)

        def commit(self):
            object.__setattr__(
                self,
                "ledger_count_at_failed_commit",
                self._conn.execute(
                    "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0],
            )
            raise RuntimeError("commit injected")

    real_open = reaper_module._open_reaper_conn
    opened_connections = []

    def open_commit_failure(path):
        wrapped = CommitFailureConnection(real_open(path))
        opened_connections.append(wrapped)
        return wrapped

    with (
        patch(
            "dispatcher.reaper._open_reaper_conn",
            side_effect=open_commit_failure,
        ),
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker") as cleanup,
        pytest.raises(RuntimeError, match="commit injected"),
    ):
        reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert stop.call_count == 2
    assert stop.call_args_list[0].args == (None, 8522)
    assert stop.call_args_list[0].kwargs["identity"] == quarantine_identity
    assert stop.call_args_list[0].kwargs["execution_id"] == execution_id
    assert stop.call_args_list[1].args == (None, current_pid)
    assert stop.call_args_list[1].kwargs["identity"] == current_identity
    assert stop.call_args_list[1].kwargs["execution_id"] == current_execution_id
    cleanup.assert_not_called()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row[2])
    assert row[0] == "running"
    assert row[1] == current_pid
    assert saved["worker_execution_id"] == current_execution_id
    assert saved["worker_process_identity"] == current_identity
    assert ledger_count == 1
    assert opened_connections[0].ledger_count_at_failed_commit == 0

def test_manual_reap_ledger_only_quarantine_cas_failure_preserves_ledger(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-ledger-only-cas-failure"
    execution_id, _identity = _insert_quarantined_reaper_worker(
        db_file, task_id, 8523, now
    )
    _remove_reaper_quarantine_marker(db_file, task_id)
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [_manual_quarantine_stuck_item(task_id, execution_id)],
    )

    def replace_execution_after_stop(*args, **kwargs):
        with sqlite3.connect(db_file) as conn:
            raw_metadata = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
            metadata = json.loads(raw_metadata)
            metadata["worker_execution_id"] = "exec-replacement"
            metadata["worker_pid"] = 8524
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, metadata = ? WHERE id = ?",
                (8524, json.dumps(metadata), task_id),
            )
        return True

    with patch(
        "dispatcher.terminate_worker_process",
        side_effect=replace_execution_after_stop,
    ) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_called_once()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()[0]
    assert row[0] == "running"
    assert row[1] == 8524
    assert json.loads(row[2])["worker_execution_id"] == "exec-replacement"
    assert ledger_count == 1


def test_manual_reap_does_not_clear_replaced_worker_pid_evidence(
    tmp_path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-replaced-worker"
    pid = 8510
    replacement_pid = 8511
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    identity = _worker_identity(pid, db_file, "manual-replaced-worker")
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
        conn.row_factory = sqlite3.Row
        _persist_worker_identity(conn, task_id, identity)

    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **kwargs: [
            {
                "id": task_id,
                "title": task_id,
                "worker_pid": pid,
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100,
            }
        ],
    )

    def replace_worker_evidence(*args, **kwargs):
        with sqlite3.connect(db_file) as conn:
            raw_metadata = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
            metadata = json.loads(raw_metadata)
            metadata["worker_pid"] = replacement_pid
            metadata["worker_execution_id"] = "exec-replacement"
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, metadata = ? WHERE id = ?",
                (replacement_pid, json.dumps(metadata), task_id),
            )
        return True

    with (
        patch(
            "dispatcher.terminate_worker_process",
            side_effect=replace_worker_evidence,
        ) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker") as cleanup,
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_called_once()
    assert stop.call_args.kwargs["defer_cleanup"] is True
    cleanup.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    metadata = json.loads(row[2])
    assert row[0] == "running"
    assert row[1] == replacement_pid
    assert metadata["worker_pid"] == replacement_pid
    assert metadata["worker_execution_id"] == "exec-replacement"
    assert activity_count == 0


def test_windows_identity_reads_its_token_scoped_exit_artifact(tmp_path, monkeypatch):
    from dispatcher.process_manager import get_process_exit_code
    from dispatcher.reaper import _valid_worker_identity

    conn = _running_task_conn()
    task_id = "t-windows-exit-artifact"
    now = 8460
    pid = 8461
    db_path = tmp_path / "board.db"
    identity = {
        "platform": "windows",
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "version": _WORKER_WINDOWS_IDENTITY_VERSION,
        "boot_id": "1234567890abcdef",
        "token": "a" * 32,
        "creation_time": 132456789012345678,
    }
    _insert_live_reaper_task(
        conn, task_id, pid, now, {"worker_process_identity": identity, "builder_completion_reported": f"exec-{task_id}"}
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    exit_path = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    exit_path.write_text("0\n", encoding="utf-8")

    try:
        assert _valid_worker_identity(identity, pid, db_path) == identity
        assert get_process_exit_code(
            task_id, pid, identity=identity, db_path=db_path
        ) == (ProcessState.COMPLETED, 0)

        replacement = {**identity, "token": "b" * 32}
        with patch("dispatcher.process_manager.is_pid_alive", return_value=False):
            assert get_process_exit_code(
                task_id, pid, identity=replacement, db_path=db_path
            ) == (ProcessState.CRASHED, -1)

        with (
            patch("dispatcher.terminate_worker_process", return_value=True),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                return_value=False,
            ),
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 1

        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"])["awaiting_pr"] is True
        assert not exit_path.exists()
    finally:
        conn.close()

def test_reap_does_not_book_stale_handle_exit_as_new_worker_result():
    """A running task whose recorded worker is still out there is left alone even if
    this process holds a finished handle for an earlier worker of the same task."""
    from dispatcher.config import _active_workers

    now = 5000
    conn = _running_task_conn()
    conn.execute(
        "INSERT INTO tasks VALUES ('t-rerouted', 'Re-routed', 'running', 'zf-reviewer', ?, ?, ?)",
        (
            json.dumps(
                {
                    "worker_pid": 42152,
                    "worker_execution_id": "exec-t-rerouted",
                    "started_at": now - 60,
                    "sessions": [
                        {
                            "session_id": "s-r",
                            "status": "ongoing",
                            "started_at": now - 60,
                        }
                    ],
                }
            ),
            now - 60,
            now - 600,
        ),
    )
    conn.commit()

    stale = MagicMock()
    stale.pid = 42960
    stale.poll.return_value = 0
    _active_workers["t-rerouted"] = stale
    from dispatcher.process_manager import ProcessState

    running = (ProcessState.RUNNING, None)

    import dispatcher

    try:
        with (
            patch.object(dispatcher, "terminate_worker_process") as mock_term,
            patch(
                "dispatcher.reaper.get_process_exit_code", return_value=running
            ) as mock_exit,
            patch("dispatcher.is_pid_alive", return_value=True, create=True),
            patch("dispatcher.process_manager.is_pid_alive", return_value=True),
            patch("dispatcher.reaper.cleanup_process_artifacts") as mock_cleanup,
        ):
            reaped = reap_active_workers(conn.cursor(), now=now)
            conn.commit()
    finally:
        _active_workers.pop("t-rerouted", None)

    assert reaped == 0
    assert stale.poll.called is False
    assert mock_exit.call_args[0][1] == 42152
    mock_cleanup.assert_not_called()
    mock_term.assert_not_called()
    row = conn.execute(
        "SELECT status, assignee FROM tasks WHERE id = 't-rerouted'"
    ).fetchone()
    assert (row["status"], row["assignee"]) == ("running", "zf-reviewer")
    assert not conn.execute(
        "SELECT 1 FROM task_comments WHERE task_id = 't-rerouted'"
    ).fetchall()
def test_reap_active_workers_excludes_requested_task_without_mutation():
    conn = _running_task_conn()
    now = 8000
    task_id = "t-excluded-from-reaper"
    metadata = _insert_live_reaper_task(conn, task_id, 8001, now)
    proc = MagicMock()
    proc.pid = 8001
    proc.poll.return_value = 0
    _active_workers[task_id] = proc

    try:
        assert (
            reap_active_workers(
                conn.cursor(), now=now, excluded_task_ids={task_id}
            )
            == 0
        )
        proc.poll.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def _insert_missing_worker_with_pid_column(
    conn: sqlite3.Connection, task_id: str, pid: int, now: int
) -> dict:
    metadata = _insert_live_reaper_task(conn, task_id, pid, now)
    conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN blocked_reason TEXT")
    conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
    conn.commit()
    return metadata


def test_missing_worker_loss_tears_down_process_group_before_retry():
    conn = _running_task_conn()
    now = 8100
    task_id = "t-missing-worker-group-teardown"
    _insert_missing_worker_with_pid_column(conn, task_id, 8101, now)
    identity = _worker_identity(
        8101, database_path_for_connection(conn), "missing-8101"
    )
    _persist_worker_identity(conn, task_id, identity)
    teardown_observations = []

    def record_teardown_before_status_change(proc, pid, **kwargs):
        stopped_task_id = kwargs["task_id"]
        status = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (stopped_task_id,)
        ).fetchone()["status"]
        teardown_observations.append((stopped_task_id, pid, status))
        return True

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.reaper.consume_deliberate_stop", return_value=False),
            patch(
                "dispatcher.terminate_worker_process",
                side_effect=record_teardown_before_status_change,
            ),
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 1

        assert teardown_observations == [(task_id, 8101, "running")]
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "todo"
    finally:
        conn.close()


def test_missing_worker_loss_defers_if_process_group_teardown_is_unconfirmed():
    conn = _running_task_conn()
    now = 8200
    task_id = "t-missing-worker-deferred"
    _insert_missing_worker_with_pid_column(conn, task_id, 8201, now)
    identity = _worker_identity(
        8201, database_path_for_connection(conn), "missing-8201"
    )
    metadata = _persist_worker_identity(conn, task_id, identity)

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.reaper.consume_deliberate_stop", return_value=False),
            patch(
                "dispatcher.terminate_worker_process",
                side_effect=StopMarkerError("stop marker unavailable"),
            ),
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 0

        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("deliberate_stop", [False, True])
def test_missing_process_applies_persisted_timeout_policy(deliberate_stop: bool):
    conn = _running_task_conn()
    now = 8300
    task_id = f"t-pending-timeout-{deliberate_stop}"
    pid = 8301
    _insert_missing_worker_with_pid_column(conn, task_id, pid, now)
    identity = _worker_identity(
        pid, database_path_for_connection(conn), f"timeout-{pid}"
    )
    _persist_worker_identity(conn, task_id, identity)
    metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]
    )
    metadata["worker_execution_id"] = f"exec-{task_id}"
    metadata["pending_worker_timeout"] = {
        "pid": pid,
        "worker_execution_id": f"exec-{task_id}",
        "reason": "Exceeded running timeout (1s)",
        "timed_out_at": now - 1,
    }
    conn.execute(
        "UPDATE tasks SET metadata = ? WHERE id = ?",
        (json.dumps(metadata), task_id),
    )
    conn.commit()

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                return_value=deliberate_stop,
            ),
            patch("dispatcher.terminate_worker_process", return_value=True) as teardown,
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 1

        teardown.assert_called_once_with(
            None,
            pid,
            task_id=task_id,
            db_path=Path(identity["db_path"]),
            identity=identity,
            cleanup_only=True,
            execution_id=f"exec-{task_id}",
            defer_cleanup=True,
        )
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "todo"
        saved_metadata = json.loads(row["metadata"])
        assert "pending_worker_timeout" not in saved_metadata
        assert saved_metadata["worker_failure_retries"] == 1
        assert saved_metadata["last_worker_failure"]["reason"] == (
            "Exceeded running timeout (1s)"
        )
        assert saved_metadata["sessions"][0]["status"] == "timed_out"
        assert "last_worker_stop" not in saved_metadata
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
            )
        ]
        assert "worker_timeout" in actions
        assert "worker_stopped" not in actions
    finally:
        conn.close()


def test_live_descendant_after_wrapper_exit_defers_without_confirmed_group_teardown(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 8400
    task_id = "t-exited-group-unconfirmed"
    pid = 8401
    metadata = _insert_live_reaper_task(conn, task_id, pid, now)
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = 1
    owner, identity = _register_test_worker(conn, task_id, proc)
    metadata = _persist_worker_identity(conn, task_id, identity)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=False) as teardown,
            patch("dispatcher.reaper.consume_deliberate_stop") as consume_stop,
            patch("dispatcher.reaper.cleanup_process_artifacts") as cleanup,
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=owner
            ) == 0

        teardown.assert_called_once_with(
            proc,
            pid,
            task_id=task_id,
            db_path=owner,
            identity=identity,
            cleanup_only=True,
            execution_id=f"exec-{task_id}",
            defer_cleanup=True,
        )
        consume_stop.assert_not_called()
        cleanup.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert _active_workers[task_id] is proc
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        _active_workers.pop(task_id, None)
        conn.close()




def test_natural_exit_artifact_survives_descendant_cleanup_classification(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 8450
    task_id = "t-natural-exit-with-descendant-cleanup"
    pid = 8451
    db_path = tmp_path / "board.db"
    identity = _worker_identity(pid, db_path, "natural-exit-8451")
    _insert_live_reaper_task(
        conn, task_id, pid, now, {"worker_process_identity": identity, "builder_completion_reported": f"exec-{task_id}"}
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    exit_path = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    exit_path.write_text("0\n", encoding="utf-8")

    post_commit_cleanup = []
    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True) as teardown,
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ) as consume_cleanup,
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                return_value=False,
            ) as consume_stop,
        ):
            assert reap_active_workers(
                conn.cursor(),
                now=now,
                db_path=db_path,
                post_commit_callbacks=post_commit_cleanup,
            ) == 1
            conn.commit()
            for cleanup in post_commit_cleanup:
                cleanup()

        teardown.assert_called_once_with(
            None,
            pid,
            task_id=task_id,
            db_path=db_path,
            identity=identity,
            cleanup_only=True,
            execution_id=f"exec-{task_id}",
            defer_cleanup=True,
        )
        consume_cleanup.assert_called_once_with(task_id, pid, db_path=db_path)
        consume_stop.assert_called_once_with(
            task_id,
            pid,
            db_path=db_path,
            execution_id=f"exec-{task_id}",
        )
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        saved = json.loads(row["metadata"])
        assert saved["awaiting_pr"] is True
        assert "last_worker_stop" not in saved
        assert not exit_path.exists()
    finally:
        conn.close()



def test_pending_worker_block_transition_applies_after_confirmed_exit(
    tmp_path: Path, monkeypatch
):
    from dispatcher.state_machine import transition_task as apply_transition

    conn = _running_task_conn()
    now = 8470
    task_id = "t-pending-worker-block"
    pid = 8471
    db_path = tmp_path / "board.db"
    identity = _worker_identity(pid, db_path, "pending-block-8471")
    pending = {
        "status": "blocked",
        "blocked_reason": "Worker needs human input",
        "target_assignee": "human",
        "metadata_patch": {
            "blocked_reason_type": "human-gate",
            "sessions": [{"session_id": "stale-worker-session", "status": "ongoing"}],
        },
        "actor": "zf-builder",
        "comment": "Please answer the worker's question",
        "worker_execution_id": "exec-pending-worker-block",
    }
    _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {
            "worker_process_identity": identity,
            "worker_execution_id": pending["worker_execution_id"],
            "pending_worker_transition": pending,
            "reviewer_handoff_pending": {"phase": "stopping"},
            "last_reviewer_handoff_error": "could not stop the prior worker",
            "reviewer_handoff_worker_stop_unconfirmed": True,
        },
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    exit_path = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    exit_path.write_text("-1\n", encoding="utf-8")

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=True) as teardown,
            patch(
                "dispatcher.reaper.transition_task", wraps=apply_transition
            ) as apply,
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup",
                return_value=True,
            ),
            patch(
                "dispatcher.reaper.consume_deliberate_stop",
                return_value=False,
            ),
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 1

        teardown.assert_called_once_with(
            None,
            pid,
            task_id=task_id,
            db_path=db_path,
            identity=identity,
            cleanup_only=True,
            execution_id=pending["worker_execution_id"],
            defer_cleanup=True,
        )
        assert apply.call_args.kwargs["worker_execution_id"] == pending[
            "worker_execution_id"
        ]
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert row["status"] == "blocked"
        assert row["assignee"] == "human"
        saved = json.loads(row["metadata"])
        assert "pending_worker_transition" not in saved
        assert "reviewer_handoff_pending" not in saved
        assert "last_reviewer_handoff_error" not in saved
        assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
        assert "worker_pid" not in saved
        assert saved["blocked_reason_type"] == "human-gate"
        assert "worker_execution_id" not in saved
        assert "worker_process_identity" not in saved
        assert len(saved["sessions"]) == 1
        session = saved["sessions"][0]
        assert session["session_id"] == f"session-{task_id}"
        assert session["status"] == "finished"
        assert session["ended_at"] >= now
        activity = conn.execute(
            "SELECT actor, action FROM task_activity WHERE task_id = ? ORDER BY id", (task_id,)
        )
        assert [tuple(item) for item in activity] == [
            ("zf-builder", "status_change"),
            ("zf-builder", "blocked"),
        ]
        comment = conn.execute(
            "SELECT author, body FROM task_comments WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        assert tuple(comment) == (
            "zf-builder",
            "Please answer the worker's question",
        )
    finally:
        conn.close()

@pytest.mark.parametrize("has_handle", [True, False])
def test_worker_poll_probes_do_not_write_deliberate_stop_markers(
    tmp_path: Path, has_handle: bool
):
    from dispatcher.reaper import _probe_worker

    proc = MagicMock() if has_handle else None
    if proc is not None:
        proc.poll.return_value = None
    with (
        patch(
            "dispatcher.reaper.get_process_exit_code",
            return_value=(ProcessState.RUNNING, None),
        ) as exit_probe,
        patch("dispatcher.reaper.mark_deliberate_stop", create=True) as mark,
        patch("dispatcher.reaper.forget_deliberate_stop", create=True) as forget,
    ):
        result = _probe_worker(
            "t-ordinary-probe",
            proc,
            8473,
            tmp_path / "board.db",
            None,
        )

    assert result == (None, ProcessState.RUNNING)
    mark.assert_not_called()
    forget.assert_not_called()
    if has_handle:
        exit_probe.assert_not_called()
        proc.poll.assert_called_once_with()
    else:
        exit_probe.assert_called_once()

def test_pending_worker_block_uses_attached_sessions_from_current_row(tmp_path: Path):
    from dispatcher.reaper import _apply_pending_worker_transition

    conn = _running_task_conn()
    task_id = "t-pending-before-attach"
    execution_id = "exec-before-attach"
    pid = 8472
    identity = _worker_identity(pid, tmp_path / "board.db", "attached-session")
    pending = {
        "status": "blocked",
        "blocked_reason": "Worker needs human input",
        "target_assignee": "human",
        "metadata_patch": {
            "blocked_reason_type": "human-gate",
            "sessions": [{"session_id": "stale-session", "status": "ongoing"}],
        },
        "actor": "zf-builder",
        "worker_execution_id": execution_id,
    }
    stale_meta = {
        "worker_execution_id": execution_id,
        "pending_worker_transition": pending,
        "sessions": [],
    }
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, 'running', 'zf-builder', ?, ?, ?)",
        (task_id, task_id, json.dumps(stale_meta), 1000, 1000),
    )
    conn.commit()

    current_meta = {
        **stale_meta,
        "worker_pid": pid,
        "worker_process_identity": identity,
        "sessions": [
            {
                "session_id": "current-attached-session",
                "status": "ongoing",
                "started_at": 1200,
            }
        ],
    }
    conn.execute(
        "UPDATE tasks SET metadata = ? WHERE id = ?",
        (json.dumps(current_meta), task_id),
    )
    conn.commit()

    try:
        assert _apply_pending_worker_transition(conn, task_id, stale_meta)
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "blocked"
        assert len(saved["sessions"]) == 1
        session = saved["sessions"][0]
        assert session["session_id"] == "current-attached-session"
        assert session["status"] == "finished"
        assert session["started_at"] == 1200
        assert isinstance(session["ended_at"], int)
        assert session["ended_at"] >= 1200
        assert "stale-session" not in json.dumps(saved["sessions"])
        assert "worker_pid" not in saved
        assert "worker_execution_id" not in saved
        assert "worker_process_identity" not in saved
    finally:
        conn.close()


def test_pending_worker_transition_is_retained_when_cleanup_is_unconfirmed(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 8480
    task_id = "t-pending-worker-block-unconfirmed"
    pid = 8481
    db_path = tmp_path / "board.db"
    identity = _worker_identity(pid, db_path, "pending-block-unconfirmed")
    pending = {
        "status": "blocked",
        "blocked_reason": "Worker needs human input",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "actor": "zf-builder",
        "comment": "Please answer the worker's question",
    }
    _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {
            "worker_process_identity": identity,
            "pending_worker_transition": pending,
        },
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    get_exit_file_path(task_id, identity=identity, db_path=db_path).write_text(
        "-1\n", encoding="utf-8"
    )

    try:
        with (
            patch("dispatcher.terminate_worker_process", return_value=False),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup"
            ) as consume_cleanup,
            patch(
                "dispatcher.reaper.consume_deliberate_stop"
            ) as consume_stop,
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 0

        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        saved = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert row["assignee"] == "zf-builder"
        assert saved["worker_pid"] == pid
        assert saved["worker_process_identity"] == identity
        assert saved["pending_worker_transition"] == pending
        consume_cleanup.assert_not_called()
        consume_stop.assert_not_called()
        assert conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)
        ).fetchone() is None
    finally:
        conn.close()

@pytest.mark.parametrize(
    "pending_key", ["pending_worker_transition", "pending_worker_timeout"]
)
@pytest.mark.parametrize("stale_registry", [False, True])
def test_reaper_defers_pending_outcome_without_worker_stop_target(
    pending_key, stale_registry
):
    conn = _running_task_conn()
    now = 9000
    task_id = f"t-pending-outcome-without-stop-target-{pending_key}"
    execution_id = f"exec-{task_id}"
    pending_transition = {
        "status": "blocked",
        "actor": "zf-builder",
        "target_assignee": "human",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "worker_execution_id": execution_id,
    }
    pending_timeout = {
        "pid": 9001,
        "worker_execution_id": execution_id,
        "reason": "persisted timeout",
        "timed_out_at": now - 1,
    }
    metadata = {
        "worker_execution_id": execution_id,
        "started_at": now - 100_000,
        "sessions": [
            {
                "session_id": f"session-{task_id}",
                "status": "ongoing",
                "started_at": now - 100_000,
            }
        ],
        pending_key: (
            pending_transition
            if pending_key == "pending_worker_transition"
            else pending_timeout
        ),
    }
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at, created_at) "
        "VALUES (?, ?, 'running', 'zf-builder', ?, ?, ?)",
        (task_id, task_id, json.dumps(metadata), now - 100_000, now - 100_000),
    )
    conn.commit()
    proc = MagicMock()
    proc.pid = pending_timeout["pid"]
    proc.poll.return_value = 0
    proc._zerofactory_worker_execution_id = "exec-prior"
    if stale_registry:
        _register_test_worker(conn, task_id, proc)

    try:
        with (
            patch("dispatcher.reaper._probe_worker", return_value=(None, None)) as probe,
            patch(
                "dispatcher._compute_stuck_state",
                return_value=(True, "Exceeded running timeout (1s)", 100_000),
            ),
            patch("dispatcher.terminate_worker_process", return_value=True) as stop,
            patch("dispatcher.reaper.transition_task") as transition,
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 0

        probe.assert_not_called()
        proc.poll.assert_not_called()
        if stale_registry:
            assert _active_workers[task_id] is proc
        stop.assert_not_called()
        transition.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_reaper_defers_new_timeout_without_worker_stop_target():
    conn = _running_task_conn()
    now = 200_000
    started_at = now - 100_000
    task_id = "t-new-timeout-without-stop-target"
    metadata = {
        "worker_execution_id": f"exec-{task_id}",
        "started_at": started_at,
        "sessions": [
            {
                "session_id": f"session-{task_id}",
                "status": "ongoing",
                "started_at": started_at,
            }
        ],
    }
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at, created_at) "
        "VALUES (?, ?, 'running', 'zf-builder', ?, ?, ?)",
        (task_id, task_id, json.dumps(metadata), started_at, started_at),
    )
    conn.commit()

    try:
        select_task = "SELECT * FROM tasks WHERE id = ?"
        before = conn.execute(select_task, (task_id,)).fetchone()
        with (
            patch("dispatcher.reaper._current_worker_handle", return_value=(None, None)),
            patch("dispatcher.reaper._probe_worker", return_value=(None, None)),
            patch(
                "dispatcher._compute_stuck_state",
                return_value=(True, "Exceeded running timeout (1s)", 100_000),
            ) as compute_stuck,
            patch("dispatcher.terminate_worker_process", return_value=True) as stop,
            patch("dispatcher.reaper.transition_task") as transition,
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 0

        compute_stuck.assert_called_once()
        stop.assert_not_called()
        transition.assert_not_called()
        assert conn.execute(select_task, (task_id,)).fetchone() == before
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_persisted_timeout_defers_until_process_group_teardown_is_confirmed():
    conn = _running_task_conn()
    now = 8500
    task_id = "t-persisted-timeout-group-unconfirmed"
    pid = 8501
    _insert_missing_worker_with_pid_column(conn, task_id, pid, now)
    identity = _worker_identity(
        pid, database_path_for_connection(conn), "persisted-timeout-8501"
    )
    _persist_worker_identity(conn, task_id, identity)
    metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]
    )
    metadata["worker_execution_id"] = f"exec-{task_id}"
    metadata["pending_worker_timeout"] = {
        "pid": pid,
        "worker_execution_id": f"exec-{task_id}",
        "reason": "Exceeded running timeout (1s)",
        "timed_out_at": now - 1,
    }
    conn.execute(
        "UPDATE tasks SET metadata = ? WHERE id = ?",
        (json.dumps(metadata), task_id),
    )
    conn.commit()

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.terminate_worker_process", return_value=False) as teardown,
            patch("dispatcher.reaper.consume_deliberate_stop") as consume_stop,
        ):
            assert reap_active_workers(conn.cursor(), now=now) == 0

        teardown.assert_called_once_with(
            None,
            pid,
            task_id=task_id,
            db_path=Path(identity["db_path"]),
            identity=identity,
            cleanup_only=True,
            execution_id=f"exec-{task_id}",
            defer_cleanup=True,
        )
        consume_stop.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_single_reaper_stop_marker_alias_error_is_structured_deferral(
    tmp_path: Path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-single-marker-alias"
    pid = 8601
    metadata = _insert_stuck_reaper_task(db_file, task_id, pid, now)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr("dispatcher.get_task_timeout_seconds", lambda cursor: 1)
    monkeypatch.setattr(
        "dispatcher.get_inactivity_timeout_seconds", lambda cursor: 1
    )
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        _owner, identity = _register_test_worker(
            conn, task_id, proc, db_path=db_file
        )
        metadata = json.dumps(_persist_worker_identity(conn, task_id, identity))

    class PackageAliasStopMarkerError(OSError):
        is_stop_marker_error = True

    def fail_stop_marker(*args, **kwargs):
        raise PackageAliasStopMarkerError("stop marker store is unavailable")

    monkeypatch.setattr("dispatcher.terminate_worker_process", fail_stop_marker)
    try:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

        assert result["ok"] is True
        assert result["reaped_count"] == 0
        assert result["reaped_tasks"] == []
        assert result["deferred_count"] == 1
        assert result["deferred_tasks"] == [
            {
                "id": task_id,
                "reason": "stop marker store is unavailable",
            }
        ]
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            activity_count = conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
        assert row == ("running", metadata)
        assert activity_count == 0
        assert _active_workers[task_id] is proc
    finally:
        _active_workers.pop(task_id, None)


def test_stale_mismatched_exit_file_never_signals_recycled_pid(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 9000
    task_id = "t-stale-mismatched-exit"
    pid = 9101
    db_a = tmp_path / "board-a.db"
    db_b = tmp_path / "board-b.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    foreign_identity = _worker_identity(pid, db_b, "foreign-worker")
    metadata = _insert_live_reaper_task(
        conn,
        task_id,
        pid,
        now,
        {"worker_process_identity": foreign_identity},
    )
    foreign_exit = get_exit_file_path(
        task_id, identity=foreign_identity, db_path=db_b
    )
    legacy_exit = get_exit_file_path(task_id, db_path=db_a)
    foreign_exit.write_text("0", encoding="utf-8")
    legacy_exit.write_text("0", encoding="utf-8")

    try:
        with patch("dispatcher.terminate_worker_process") as terminate:
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_a
            ) == 0

        terminate.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert foreign_exit.read_text(encoding="utf-8") == "0"
        assert legacy_exit.read_text(encoding="utf-8") == "0"
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_same_task_id_in_another_database_keeps_its_handle_and_exit_artifact(
    tmp_path: Path, monkeypatch
):
    conn_a = _running_task_conn()
    conn_b = _running_task_conn()
    now = 9100
    task_id = "t-shared-task-id"
    pid_a = 9201
    pid_b = 9202
    db_a = tmp_path / "board-a.db"
    db_b = tmp_path / "board-b.db"
    identity_a = _worker_identity(pid_a, db_a, "db-a-worker")
    metadata_a = _insert_live_reaper_task(
        conn_a,
        task_id,
        pid_a,
        now,
        {"worker_process_identity": identity_a},
    )
    _insert_live_reaper_task(conn_b, task_id, pid_b, now)
    proc_b = MagicMock()
    proc_b.pid = pid_b
    proc_b.poll.return_value = 0
    owner_b, identity_b = _register_test_worker(
        conn_b, task_id, proc_b, db_path=db_b
    )
    assert owner_b == db_b.resolve()
    _persist_worker_identity(conn_b, task_id, identity_b)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("ZEROFACTORY_TASK_TIMEOUT_SECONDS", "3600")
    monkeypatch.setenv("ZEROFACTORY_INACTIVITY_TIMEOUT_SECONDS", "3600")
    foreign_exit = get_exit_file_path(
        task_id, identity=identity_b, db_path=db_b
    )
    foreign_exit.write_text("0", encoding="utf-8")

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.RUNNING, None),
            ),
            patch("dispatcher.terminate_worker_process") as terminate,
        ):
            assert reap_active_workers(
                conn_a.cursor(), now=now, db_path=db_a
            ) == 0

        proc_b.poll.assert_not_called()
        terminate.assert_not_called()
        row = conn_a.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata_a
        assert _active_workers[task_id] is proc_b
        assert foreign_exit.read_text(encoding="utf-8") == "0"
        assert conn_a.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        if _active_workers.get(task_id) is proc_b:
            _active_workers.pop(task_id, None)
        conn_a.close()
        conn_b.close()


def test_worker_loss_transition_deferral_preserves_identity_and_exit_evidence(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    now = 9200
    task_id = "t-transition-unconfirmed"
    pid = 9301
    db_path = tmp_path / "board.db"
    identity = _worker_identity(pid, db_path, "transition-unconfirmed")
    metadata = _insert_live_reaper_task(
        conn, task_id, pid, now, {"worker_process_identity": identity}
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    exit_file = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    exit_file.write_text("-1", encoding="utf-8")

    class WorkerTeardownUnconfirmed(RuntimeError):
        is_worker_teardown_unconfirmed = True

    try:
        with (
            patch(
                "dispatcher.reaper.get_process_exit_code",
                return_value=(ProcessState.CRASHED, -1),
            ),
            patch("dispatcher.terminate_worker_process", return_value=True) as teardown,
            patch("dispatcher.reaper.consume_deliberate_stop", return_value=False),
            patch(
                "dispatcher.reaper.transition_task",
                side_effect=WorkerTeardownUnconfirmed(
                    "process-group exit was not confirmed"
                ),
            ) as transition,
            patch("dispatcher.reaper.cleanup_process_artifacts") as cleanup,
        ):
            assert reap_active_workers(
                conn.cursor(), now=now, db_path=db_path
            ) == 0

        teardown.assert_called_once_with(
            None,
            pid,
            task_id=task_id,
            db_path=db_path,
            identity=identity,
            cleanup_only=True,
            execution_id=f"exec-{task_id}",
            defer_cleanup=True,
        )
        transition.assert_called_once()
        cleanup.assert_not_called()
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "running"
        assert json.loads(row["metadata"]) == metadata
        assert exit_file.read_text(encoding="utf-8") == "-1"
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_reaper_preserves_ambiguous_legacy_worker_row(tmp_path: Path, monkeypatch):
    conn = _running_task_conn()
    task_id = "t-ambiguous-legacy-worker"
    pid = 990000003
    now = 5000
    metadata = _insert_live_reaper_task(conn, task_id, pid, now)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        "dispatcher.reaper.get_process_exit_code",
        lambda *_args, **_kwargs: (ProcessState.CRASHED, -1),
    )

    with patch("dispatcher.terminate_worker_process") as terminate_worker:
        assert reap_active_workers(conn.cursor(), now=now) == 0

    terminate_worker.assert_not_called()
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert json.loads(row["metadata"]) == metadata
    assert conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
    ).fetchone()[0] == 0
    conn.close()


def test_reaper_defers_conflicting_legacy_pids_before_probing(
    tmp_path: Path, monkeypatch
):
    conn = _running_task_conn()
    task_id = "t-conflicting-legacy-worker-pids"
    dead_metadata_pid = 990000006
    live_column_pid = 990000007
    now = 5000
    metadata = _insert_live_reaper_task(conn, task_id, dead_metadata_pid, now)
    conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
    conn.execute("ALTER TABLE tasks ADD COLUMN blocked_reason TEXT")
    conn.execute(
        "UPDATE tasks SET worker_pid = ? WHERE id = ?",
        (live_column_pid, task_id),
    )
    conn.commit()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    with (
        patch(
            "dispatcher.reaper.get_process_exit_code",
            return_value=(ProcessState.CRASHED, -1),
        ) as probe,
        patch("dispatcher.terminate_worker_process") as terminate_worker,
    ):
        assert reap_active_workers(conn.cursor(), now=now) == 0

    probe.assert_not_called()
    terminate_worker.assert_not_called()
    row = conn.execute(
        "SELECT status, metadata, worker_pid FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert json.loads(row["metadata"]) == metadata
    assert row["worker_pid"] == live_column_pid
    assert conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
    ).fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    ("pending_key", "pending_value"),
    [
        (
            "pending_worker_transition",
            {
                "status": "blocked",
                "actor": "zf-reviewer",
                "worker_execution_id": "exec-pending-verdict",
            },
        ),
        (
            "pending_worker_timeout",
            {
                "pid": 990000010,
                "reason": "timed out",
                "worker_execution_id": "exec-pending-timeout",
            },
        ),
    ],
)
def test_manual_reaper_defers_unidentified_worker_with_pending_outcomes(
    tmp_path: Path, monkeypatch, pending_key: str, pending_value: dict
):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = f"t-manual-legacy-pending-{pending_key}"
    pid = 990000010
    started_at = now - 100_000
    metadata = json.loads(_insert_stuck_reaper_task(db_file, task_id, pid, now))
    metadata[pending_key] = pending_value
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ? "
            "WHERE id = ?",
            (pid, started_at, json.dumps(metadata), task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **_kwargs: [
            {
                "id": task_id,
                "title": task_id,
                "worker_pid": pid,
                "worker_execution_id": metadata["worker_execution_id"],
                "started_at": started_at,
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100,
            }
        ],
    )

    with patch("dispatcher.terminate_worker_process") as terminate_worker:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    terminate_worker.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, started_at, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    assert row == ("running", pid, started_at, json.dumps(metadata))
    assert activity_count == 0


def test_manual_reap_cas_includes_started_at(tmp_path: Path, monkeypatch):
    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-start-timestamp-race"
    pid = 990000011
    started_at = now - 100_000
    replacement_started_at = started_at + 1
    metadata = json.loads(_insert_stuck_reaper_task(db_file, task_id, pid, now))
    identity = _worker_identity(pid, db_file, task_id)
    metadata["worker_process_identity"] = identity
    raw_metadata = json.dumps(metadata)
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ? WHERE id = ?",
            (pid, started_at, raw_metadata, task_id),
        )
    monkeypatch.setattr(
        "dispatcher.check_stuck_tasks",
        lambda **_kwargs: [
            {
                "id": task_id,
                "title": task_id,
                "worker_pid": pid,
                "worker_execution_id": f"exec-{task_id}",
                "started_at": started_at,
                "is_stuck": True,
                "stuck_reason": "timed out",
                "running_seconds": 100,
            }
        ],
    )

    def change_started_at(*_args, **_kwargs):
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                "UPDATE tasks SET started_at = ? WHERE id = ?",
                (replacement_started_at, task_id),
            )
        return True

    with patch(
        "dispatcher.terminate_worker_process",
        side_effect=change_started_at,
    ) as stop:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)
    stop.assert_called_once()

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, started_at, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    assert row == ("running", pid, replacement_started_at, raw_metadata)
    assert activity_count == 0


def test_manual_reap_uses_raw_started_at_probe_snapshot(tmp_path: Path, monkeypatch):
    from dispatcher.reaper import check_stuck_tasks

    db_file = _reaper_db_file(tmp_path)
    now = int(time.time())
    task_id = "t-manual-raw-start-snapshot"
    pid = 990000012
    raw_started_at = now - 100_000
    updated_at = raw_started_at + 5_000
    metadata = json.loads(_insert_stuck_reaper_task(db_file, task_id, pid, now))
    metadata.pop("started_at")
    identity = _worker_identity(pid, db_file, task_id)
    metadata["worker_process_identity"] = identity
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, started_at = ?, updated_at = ?, "
            "metadata = ? WHERE id = ?",
            (pid, raw_started_at, updated_at, json.dumps(metadata), task_id),
        )

    monkeypatch.setattr("time.time", lambda: float(now))
    probed_items = []

    def capture_probe(**kwargs):
        items = check_stuck_tasks(**kwargs)
        probed_items.extend(items)
        return items

    monkeypatch.setattr("dispatcher.check_stuck_tasks", capture_probe)
    with (
        patch(
            "dispatcher._compute_stuck_state",
            return_value=(True, "timed out", 0),
        ),
        patch("dispatcher.is_pid_alive", return_value=False),
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker"),
    ):
        result = reap_stuck_tasks(db_path=db_file)

    assert probed_items[0]["started_at"] == updated_at
    assert probed_items[0]["snapshot_started_at_column"] == raw_started_at
    stop.assert_called_once()
    assert stop.call_args.kwargs["identity"] == identity
    assert result["reaped_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, started_at, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert row[0] == "blocked"
    assert row[1] is None
    assert row[2] == raw_started_at
    assert "worker_pid" not in json.loads(row[3])


def test_manual_reaper_defers_numeric_only_worker(tmp_path: Path, monkeypatch):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-numeric-only-worker"
    pid = 990000004
    now = int(time.time())
    metadata = json.loads(_insert_stuck_reaper_task(db_file, task_id, pid, now))
    metadata.pop("worker_execution_id")
    raw_metadata = json.dumps(metadata)
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ? WHERE id = ?",
            (pid, metadata["started_at"], raw_metadata, task_id),
        )
    monkeypatch.setattr(
        "dispatcher._compute_stuck_state", lambda **_kwargs: (True, "timed out", 0)
    )

    with patch("dispatcher.terminate_worker_process") as terminate_worker:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    terminate_worker.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_tasks"] == [
        {"id": task_id, "reason": "Worker stop identity is missing"}
    ]
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, started_at, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert row == ("running", pid, metadata["started_at"], raw_metadata)
        assert conn.execute("SELECT COUNT(*) FROM task_activity").fetchone()[0] == 0


def test_manual_reaper_preserves_ambiguous_legacy_worker_row(tmp_path: Path):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-ambiguous-legacy-worker"
    pid = 990000005
    now = int(time.time())
    metadata = _insert_stuck_reaper_task(db_file, task_id, pid, now)
    with patch("dispatcher.terminate_worker_process") as terminate_worker:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    terminate_worker.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    assert row == ("running", metadata)
    assert activity_count == 0


def test_manual_reaper_defers_conflicting_legacy_pids(tmp_path: Path):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-conflicting-legacy-pids"
    dead_metadata_pid = 990000008
    live_column_pid = 990000009
    now = int(time.time())
    metadata = _insert_stuck_reaper_task(db_file, task_id, dead_metadata_pid, now)
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute(
            "UPDATE tasks SET worker_pid = ? WHERE id = ?",
            (live_column_pid, task_id),
        )
    with patch("dispatcher.terminate_worker_process") as terminate_worker:
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    terminate_worker.assert_not_called()
    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, metadata, worker_pid FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    assert row == ("running", metadata, live_column_pid)
    assert activity_count == 0


def _insert_blocked_reviewer_handoff_reaper_task(
    db_file: Path, task_id: str, now: int
) -> tuple[int, str, dict]:
    pid = 8601
    execution_id = f"exec-{task_id}"
    identity = _worker_identity(pid, db_file, f"blocked-handoff-{task_id}")
    _insert_stuck_reaper_task(db_file, task_id, pid, now)
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row[0])
        metadata.update(
            {
                "worker_pid": pid,
                "worker_execution_id": execution_id,
                "worker_process_identity": identity,
                "worker_teardown_unconfirmed": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "awaiting_pr": True,
                "reviewer_handoff_pending": True,
                "last_reviewer_handoff_error": "worker teardown was unconfirmed",
                "sessions": [
                    {
                        "session_id": f"session-{task_id}",
                        "status": "ongoing",
                        "started_at": now - 10,
                    }
                ],
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'human', "
            "worker_pid = ?, metadata = ? WHERE id = ?",
            (pid, json.dumps(metadata), task_id),
        )
    return pid, execution_id, identity


def test_manual_reap_blocked_reviewer_handoff_releases_occupancy_markers(
    tmp_path: Path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-blocked-handoff-release"
    pid, execution_id, identity = _insert_blocked_reviewer_handoff_reaper_task(
        db_file, task_id, int(time.time())
    )
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])

    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker") as cleanup,
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 1
    stop.assert_called_once_with(
        None,
        pid,
        task_id=task_id,
        db_path=db_file.resolve(),
        identity=identity,
        execution_id=execution_id,
        defer_cleanup=True,
    )
    cleanup.assert_called_once()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    saved = json.loads(row[3])
    assert row[0:3] == ("blocked", "human", None)
    assert "worker_pid" not in saved
    assert "worker_execution_id" not in saved
    assert "worker_process_identity" not in saved
    assert "worker_teardown_unconfirmed" not in saved
    assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
    assert saved["awaiting_pr"] is True
    assert saved["reviewer_handoff_pending"] is True
    assert saved["last_reviewer_handoff_error"] == (
        "worker teardown was unconfirmed"
    )
    session = saved["sessions"][0]
    assert session["status"] == "finished"
    assert isinstance(session["ended_at"], int)
    assert session["ended_at"] >= session["started_at"]


def test_manual_reap_blocked_reviewer_handoff_keeps_evidence_when_stop_unconfirmed(
    tmp_path: Path, monkeypatch
):
    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-blocked-handoff-stop-unconfirmed"
    pid, execution_id, identity = _insert_blocked_reviewer_handoff_reaper_task(
        db_file, task_id, int(time.time())
    )
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])

    with (
        patch("dispatcher.terminate_worker_process", return_value=False) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker") as cleanup,
    ):
        result = reap_stuck_tasks(task_id=task_id, db_path=db_file)

    assert result["reaped_count"] == 0
    assert result["deferred_count"] == 1
    stop.assert_called_once()
    cleanup.assert_not_called()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    saved = json.loads(row[2])
    assert row[0:2] == ("blocked", pid)
    assert saved["worker_execution_id"] == execution_id
    assert saved["worker_process_identity"] == identity
    assert saved["worker_teardown_unconfirmed"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["awaiting_pr"] is True
    assert saved["reviewer_handoff_pending"] is True
    assert saved["sessions"][0]["status"] == "ongoing"


def test_manual_reap_blocked_reviewer_handoff_keeps_evidence_on_commit_failure(
    tmp_path: Path, monkeypatch
):
    import dispatcher.reaper as reaper_module

    db_file = _reaper_db_file(tmp_path)
    task_id = "t-manual-blocked-handoff-commit-failure"
    pid, execution_id, identity = _insert_blocked_reviewer_handoff_reaper_task(
        db_file, task_id, int(time.time())
    )
    monkeypatch.setattr("dispatcher.check_stuck_tasks", lambda **kwargs: [])

    class CommitFailureConnection:
        def __init__(self, conn):
            object.__setattr__(self, "_conn", conn)

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def __setattr__(self, name, value):
            setattr(self._conn, name, value)

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self._conn.__exit__(exc_type, exc, traceback)

        def commit(self):
            raise RuntimeError("commit injected")

    real_open = reaper_module._open_reaper_conn
    monkeypatch.setattr(
        reaper_module,
        "_open_reaper_conn",
        lambda path: CommitFailureConnection(real_open(path)),
    )
    with (
        patch("dispatcher.terminate_worker_process", return_value=True) as stop,
        patch("dispatcher.reaper._cleanup_reaped_worker") as cleanup,
        pytest.raises(RuntimeError, match="commit injected"),
    ):
        reap_stuck_tasks(task_id=task_id, db_path=db_file)

    stop.assert_called_once()
    cleanup.assert_not_called()
    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    saved = json.loads(row[2])
    assert row[0:2] == ("blocked", pid)
    assert saved["worker_execution_id"] == execution_id
    assert saved["worker_process_identity"] == identity
    assert saved["worker_teardown_unconfirmed"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["awaiting_pr"] is True
    assert saved["reviewer_handoff_pending"] is True
    assert saved["sessions"][0]["status"] == "ongoing"


@pytest.mark.parametrize("session_history", [False, True])
@pytest.mark.parametrize("already_detached", [False, True])
def test_reaper_preserves_legacy_packaging_attachment_state(
    tmp_path: Path, monkeypatch, session_history: bool, already_detached: bool
):
    from dispatcher.scheduler import _count_running_agent_tasks

    task_id = "t-legacy-packaging-worker"
    pid = 990000004
    now = 5000
    started_at = now - 400
    metadata = {
        "awaiting_pr": True,
        "worker_pid": pid,
        "started_at": started_at,
        "spawning_at": started_at,
        "session_id": "packaging-session",
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "worker_failure_retries": 1,
        "packaging_retries": 2,
        "packaging_notes": "keep",
    }
    if session_history:
        metadata["sessions"] = [
            {
                "session_id": "packaging-session",
                "pid": pid,
                "started_at": started_at,
                "status": "finished" if already_detached else "ongoing",
            }
        ]
        if already_detached:
            metadata["sessions"][0]["ended_at"] = now
    if already_detached:
        for key in (
            "worker_pid",
            "started_at",
            "spawning_at",
            "session_id",
            "reviewer_handoff_worker_stop_unconfirmed",
        ):
            metadata.pop(key)
        metadata["legacy_packaging_worker_detached"] = True
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    column_pid = None if already_detached else pid
    column_started_at = None if already_detached else started_at
    db_path = tmp_path / "board.db"

    with closing(_running_task_conn(db_path)) as conn:
        for column in ("worker_pid INTEGER", "started_at INTEGER", "pr_url TEXT"):
            conn.execute("ALTER TABLE tasks ADD COLUMN " + column)
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at, "
            "created_at, worker_pid, started_at, pr_url) "
            "VALUES (?, ?, 'running', 'zf-builder', ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                task_id,
                json.dumps(metadata),
                started_at,
                started_at,
                column_pid,
                column_started_at,
                "https://example.test/pull/1",
            ),
        )
        conn.commit()
        occupancy = int(not already_detached)
        assert _count_running_agent_tasks(conn.cursor(), db_path=db_path) == occupancy
        with (
            patch("dispatcher.terminate_worker_process") as terminate_worker,
            patch("dispatcher.reaper.get_process_exit_code") as exit_probe,
            patch("os.kill") as signal_pid,
            patch("os.killpg", create=True) as signal_group,
        ):
            # Even after spawn grace, neither PID-only evidence nor an existing
            # detached marker should cause a requeue or a new detachment.
            assert reap_active_workers(
                conn.cursor(), now=now + 10_000, db_path=db_path
            ) == 0
            conn.commit()
            terminate_worker.assert_not_called()
            exit_probe.assert_not_called()
            signal_pid.assert_not_called()
            signal_group.assert_not_called()

        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == "zf-builder"
        assert row["pr_url"] == "https://example.test/pull/1"
        assert row["worker_pid"] == column_pid
        assert row["started_at"] == column_started_at
        assert _count_running_agent_tasks(conn.cursor(), db_path=db_path) == occupancy
        assert json.loads(row["metadata"]) == metadata
        assert conn.execute("SELECT COUNT(*) FROM task_activity").fetchone()[0] == 0


_FINAL_ANSWER_BAR = "─" * 40


def _answer_block(body: str) -> str:
    """Model the Hermes CLI answer framing: opening bar, label, body, bar."""
    return f"{_FINAL_ANSWER_BAR}\n☤ Hermes\n{body}\n{_FINAL_ANSWER_BAR}\n"


_ANSWER_LOG_SECTIONS = {
    # A boxed tool-output echo is not the verdict; the final answer block's
    # marker is the one that parks the task.
    "blocked": "│ ZF_WORKER_STATUS: BLOCKED - stale echo │\n"
    + _answer_block(
        "Approval for the protected file timed out.\n"
        "ZF_WORKER_STATUS: BLOCKED - protected file approval required\n"
    ),
    # Longer than the final-status window: the dispatch separator sits outside
    # it and only the latest execution header can vouch.
    "complete": "tool output\n" * 6000
    + _answer_block("Implementation handed off.\nZF_WORKER_STATUS: COMPLETE\n"),
    "prose": "hermes: 'zerofactory' is not a `hermes` command.\n"
    + _answer_block("Blocked pending approval.\n"),
    "stale": "",
    # Regression (review round 2): an earlier COMPLETE in an earlier answer
    # block is not final — the last response is blocked prose without a
    # marker, so exit 0 must not infer completion.
    "echo_complete_then_prose": _answer_block(
        "Implementation looks done.\nZF_WORKER_STATUS: COMPLETE\n"
    )
    + "tool output\n"
    + _answer_block("Blocked pending human approval.\n"),
    # Regression (review round 2): an earlier BLOCKED marker must not leak
    # through a later final outcome; the last response completes.
    "blocked_then_complete": _answer_block(
        "Approval timed out; retrying.\nZF_WORKER_STATUS: BLOCKED - approval timeout\n"
    )
    + "tool output\n"
    + _answer_block("Completed the handoff.\nZF_WORKER_STATUS: COMPLETE\n"),
    # External ZEROFACTORY_WORKER_COMMAND adapters write plain stdout with no
    # Hermes answer frame; their marker is read from the last non-empty line
    # of the current execution.
    "adapter_complete": "Ran precommit: 2999 passed.\nZF_WORKER_STATUS: COMPLETE\n",
    "adapter_blocked": (
        "Board handoff failed: hermes: 'zerofactory' is not a `hermes` command.\n"
        "ZF_WORKER_STATUS: BLOCKED - adapter blocked on human approval\n"
    ),
    # An unframed COMPLETE followed by prose is not final; the last non-empty
    # line decides.
    "adapter_complete_then_prose": (
        "ZF_WORKER_STATUS: COMPLETE\nBlocked pending human approval.\n"
    ),
}


@pytest.mark.parametrize(
    "final_status",
    [
        "blocked",
        "complete",
        "prose",
        "stale",
        "echo_complete_then_prose",
        "blocked_then_complete",
        "adapter_complete",
        "adapter_blocked",
        "adapter_complete_then_prose",
    ],
)
def test_builder_exit0_only_uses_the_current_dispatch_status(
    tmp_path: Path, monkeypatch, final_status: str
):
    """A builder's machine-readable final status must come from its final
    assistant response, or from the last non-empty line for unframed
    external-adapter output, never from progress or tool output echoed
    earlier in the same run."""
    import dispatcher.reaper as reaper_module

    now = 5000
    conn = _spawn_grace_conn(
        "t-blocked-final",
        {
            "worker_pid": 4242,
            "worker_execution_id": "exec-t-blocked-final",
            "session_id": "sess-blocked",
            "started_at": now - 60,
            "sessions": [{"session_id": "sess-blocked", "status": "ongoing"}],
        },
        now,
    )
    log_path = tmp_path / "worker.log"
    separator = reaper_module.WORKER_LOG_DISPATCH_SEPARATOR
    log_path.write_text(
        f"\n{separator} previous-execution\nZF_WORKER_STATUS: BLOCKED - old dispatch\n"
        + ("" if final_status == "stale" else f"\n{separator} exec-t-blocked-final\n")
        + _ANSWER_LOG_SECTIONS[final_status],
        encoding="utf-8",
    )
    monkeypatch.setattr(reaper_module, "_worker_log_path", lambda _task_id: log_path)

    proc = MagicMock()
    proc.pid = 4242
    proc.poll.return_value = 0
    _, identity = _register_test_worker(conn, "t-blocked-final", proc)
    _persist_worker_identity(conn, "t-blocked-final", identity)
    try:
        with patch("dispatcher.terminate_worker_process", return_value=True):
            assert reap_active_workers(conn.cursor(), now=now) == 1
    finally:
        _active_workers.pop("t-blocked-final", None)

    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't-blocked-final'"
    ).fetchone()
    metadata = json.loads(row["metadata"])
    assert "worker_execution_id" not in metadata
    assert "worker_process_identity" not in metadata
    if final_status in {"complete", "blocked_then_complete", "adapter_complete"}:
        assert (row["status"], row["assignee"]) == ("running", "zf-builder")
        assert metadata["awaiting_pr"] is True
        return
    if final_status in {
        "prose",
        "stale",
        "echo_complete_then_prose",
        "adapter_complete_then_prose",
    }:
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert "awaiting_pr" not in metadata
        assert (
            "without a completion handoff" in metadata["last_worker_failure"]["reason"]
        )
        return
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert metadata["blocked_reason_type"] == "human-gate"
    assert "awaiting_pr" not in metadata
    expected_reason = {
        "blocked": "protected file approval required",
        "adapter_blocked": "adapter blocked on human approval",
    }[final_status]
    comment = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = 't-blocked-final'"
    ).fetchone()[0]
    assert expected_reason in comment
