"""Exercise pipeline projection with persisted worker and session identity."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from uuid import uuid4

import pytest

from dashboard import pipeline_status
from dashboard.db import row_to_dict
from dispatcher import process_manager as pm
from dispatcher.scheduler import _ensure_superseded_worker_stop_table

TASK_ID = "projection-worker"
EXECUTION_ID = "projection-execution"
SESSION_ID = "current-session"
STARTED_AT = 100


@pytest.fixture
def worker_identity(initialized_db):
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
                # The child does not spawn descendants, so it is safe to attach
                # it without the production launcher's suspended-start protocol.
                job = pm._windows_create_job_object(token)
                cleanup.callback(pm._windows_close_handle, job)
                assert pm._windows_assign_process_to_job(job, proc)
            identity = pm._worker_identity_for_process(proc, initialized_db, token)
            assert identity is not None
            if pm.IS_WINDOWS:
                identity["job_membership_confirmed"] = True
            yield identity
        finally:
            proc.communicate(timeout=5)


@pytest.mark.parametrize(
    "invalidation",
    [
        "quarantined_execution",
        pytest.param(
            "different_execution",
            marks=pytest.mark.skipif(
                sys.platform != "linux",
                reason="execution environment is read via procfs",
            ),
        ),
        "stop_marker",
    ],
)
def test_pipeline_projects_only_current_unstopped_worker(
    initialized_db, worker_identity, invalidation
):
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

        active = project()
        assert active["key"] == "review_active"
        assert active["activity"] == "worker"
        assert active["active_session_id"] == SESSION_ID

        if invalidation == "quarantined_execution":
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, identity, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (TASK_ID, EXECUTION_ID, pid, json.dumps(worker_identity), STARTED_AT),
            )
        elif invalidation == "different_execution":
            metadata["worker_execution_id"] = "replacement-execution"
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
