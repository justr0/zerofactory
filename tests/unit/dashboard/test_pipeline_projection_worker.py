"""Exercise pipeline projection with persisted worker and session identity."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from dashboard import pipeline_status
from dashboard.db import row_to_dict
from dispatcher import process_manager as pm
from dispatcher.scheduler import _ensure_superseded_worker_stop_table

TASK_ID = "projection-worker"
EXECUTION_ID = "projection-execution"
SESSION_ID = "current-session"
REPLACEMENT_EXECUTION = "replacement-execution"
STARTED_AT = 100


@pytest.fixture
def worker_identity(initialized_db, monkeypatch):
    if not pm.worker_identity_capture_supported():
        pytest.skip("requires managed worker identity support")

    # Linux requires a detached leader and reads its environment at exec time.
    # Use a child that exits on stdin EOF, without signaling any process.
    token = uuid4().hex
    env = {
        **os.environ,
        pm._WORKER_GROUP_TOKEN_ENV: token,
        "ZEROFACTORY_WORKER_EXECUTION_ID": EXECUTION_ID,
    }
    with (
        ExitStack() as cleanup,
        subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
            stdin=subprocess.PIPE,
            start_new_session=not pm.IS_WINDOWS,
            env=env,
        ) as proc,
    ):
        try:
            if pm.IS_WINDOWS:
                # The child cannot spawn descendants, so attaching post-launch
                # is safe here without the production suspended-start protocol.
                job = pm._windows_create_job_object(token)
                cleanup.callback(pm._windows_close_handle, job)
                assert pm._windows_assign_process_to_job(job, proc)
            identity = pm._worker_identity_for_process(proc, initialized_db, token)
            assert identity is not None
            if pm.IS_WINDOWS:
                identity["job_membership_confirmed"] = True
                proc._zerofactory_worker_execution_id = EXECUTION_ID
                pm._set_active_worker_db_identity(proc, initialized_db, identity)
                monkeypatch.setitem(pm._active_workers, TASK_ID, proc)
            yield identity
        finally:
            proc.communicate(timeout=5)


@contextmanager
def _running_worker(initialized_db, worker_identity):
    pid = worker_identity["pid"]
    metadata = {
        "worker_execution_id": EXECUTION_ID,
        "worker_process_identity": worker_identity,
        "worker_pid": pid,
        "started_at": STARTED_AT,
        "sessions": [
            {
                "session_id": SESSION_ID,
                "status": "ongoing",
                "pid": pid,
                "started_at": STARTED_AT,
            },
            {
                "session_id": "previous-session",
                "status": "ongoing",
                "pid": pid,
                "started_at": STARTED_AT - 1,
            },
        ],
    }
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('projection', 1, 1)"
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, worker_pid, "
            "started_at, metadata, created_at, updated_at) "
            "VALUES (?, 'projection', 'Projection worker', 'running', 'zf-reviewer', ?, ?, ?, 1, 100)",
            (TASK_ID, pid, STARTED_AT, json.dumps(metadata)),
        )

        def project():
            task = row_to_dict(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()
            )
            tasks = [task]
            facts = pipeline_status.read_facts(conn.cursor(), tasks, initialized_db)
            pipeline_status.apply_status(tasks, facts, initialized_db)
            return task["pipeline_status"]

        yield conn, metadata, project


@pytest.mark.parametrize(
    "invalidation", ["quarantined_execution", "different_execution", "stop_marker"]
)
def test_pipeline_projects_only_current_unstopped_worker(
    initialized_db, worker_identity, invalidation
):
    pid = worker_identity["pid"]
    with _running_worker(initialized_db, worker_identity) as (conn, metadata, project):
        active = project()
        assert active["key"] == "review_active"
        assert active["activity"] == "worker"
        assert active["active_session_id"] == SESSION_ID
        assert active["worker_execution_id"] == EXECUTION_ID

        if invalidation == "quarantined_execution":
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, identity, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (TASK_ID, EXECUTION_ID, pid, json.dumps(worker_identity), STARTED_AT),
            )
        elif invalidation == "different_execution":
            metadata["worker_execution_id"] = REPLACEMENT_EXECUTION
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(metadata), TASK_ID),
            )
        else:
            assert pm.mark_deliberate_stop(
                TASK_ID, pid, db_path=initialized_db, execution_id=EXECUTION_ID
            )

        inactive = project()
        assert inactive["key"] == "worker_unconfirmed"
        assert inactive["activity"] is None
        assert inactive["active_session_id"] is None
        assert "worker_execution_id" not in inactive


def test_windows_live_worker_needs_execution_pin_and_is_not_quarantined(
    initialized_db, monkeypatch
):
    monkeypatch.setattr(pm, "IS_WINDOWS", True)
    monkeypatch.delitem(pm._active_workers, TASK_ID, raising=False)
    pid = 1729
    identity = {
        "version": pm._WORKER_WINDOWS_IDENTITY_VERSION,
        "platform": "windows",
        "db_path": str(initialized_db.resolve()),
        "pid": pid,
        "token": uuid4().hex,
        "creation_time": 1000,
        "boot_id": "a" * 16,
        "job_membership_confirmed": True,
    }
    monkeypatch.setattr(
        pm, "observe_windows_worker", lambda p, i: p == pid and i == identity
    )
    proc = SimpleNamespace(pid=pid, _zerofactory_worker_execution_id=EXECUTION_ID)
    pm._set_active_worker_db_identity(proc, initialized_db, identity)
    with _running_worker(initialized_db, identity) as (conn, metadata, project):

        def assert_unconfirmed():
            assert pm.observe_windows_worker(pid, identity)
            status = project()
            assert (status["key"], status["label"]) == (
                "worker_unconfirmed",
                "No active worker confirmed",
            )
            assert status["activity"] is None
            assert status["active_session_id"] is None

        def set_execution(execution):
            metadata["worker_execution_id"] = execution
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(metadata), TASK_ID),
            )

        # A separate dashboard process cannot see the launcher's handle.
        assert_unconfirmed()
        monkeypatch.setitem(pm._active_workers, TASK_ID, proc)
        active = project()
        assert active["key"] == "review_active"
        assert active["active_session_id"] == SESSION_ID

        set_execution(REPLACEMENT_EXECUTION)
        assert_unconfirmed()
        # The ledger may have serialized the identity without extra Job data.
        quarantine_identity = dict(identity)
        del quarantine_identity["job_membership_confirmed"]
        conn.execute(
            "INSERT INTO superseded_worker_stops "
            "(task_id, worker_execution_id, pid, identity, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (TASK_ID, EXECUTION_ID, pid, json.dumps(quarantine_identity), STARTED_AT),
        )
        assert_unconfirmed()

        # With the launcher's execution restored, only the process pin can tie
        # a quarantine filed under another execution to this live worker.
        set_execution(EXECUTION_ID)
        conn.execute(
            "UPDATE superseded_worker_stops SET worker_execution_id = ? WHERE task_id = ?",
            (REPLACEMENT_EXECUTION, TASK_ID),
        )
        assert_unconfirmed()

        quarantine_identity["creation_time"] -= 1
        conn.execute(
            "UPDATE superseded_worker_stops SET identity = ? WHERE task_id = ?",
            (json.dumps(quarantine_identity), TASK_ID),
        )
        assert project()["active_session_id"] == SESSION_ID

        # An exact execution quarantine still wins independently of its PID pin.
        conn.execute(
            "UPDATE superseded_worker_stops SET worker_execution_id = ? WHERE task_id = ?",
            (EXECUTION_ID, TASK_ID),
        )
        assert_unconfirmed()
