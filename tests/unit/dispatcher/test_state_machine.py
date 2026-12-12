"""Unit tests for dispatcher/state_machine.py: task lifecycle transitions and process teardown."""

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.config import _active_workers
from dispatcher.process_manager import (
    _WORKER_JOB_HANDLE_ATTR,
    WorkerTeardownUnconfirmed,
    get_exit_file_path,
)
from dispatcher.state_machine import (
    VALID_TRANSITIONS,
    InvalidStateTransitionError,
    transition_task,
)


@pytest.fixture
def db_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            board_slug TEXT,
            title TEXT NOT NULL,
            description TEXT,
            priority TEXT,
            status TEXT NOT NULL,
            assignee TEXT,
            target_branch TEXT,
            repo_alias TEXT,
            workspace_path TEXT,
            branch_name TEXT,
            pr_url TEXT,
            tags TEXT,
            metadata TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            worker_pid INTEGER DEFAULT NULL,
            started_at INTEGER DEFAULT NULL,
            blocked_reason TEXT DEFAULT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            created_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
        """
    )
    yield conn
    conn.close()


def test_transition_valid_triage_to_todo(db_conn):
    """Verify triage -> todo transition."""
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, created_at, updated_at)
        VALUES ('t1', 'Title 1', 'triage', 'zf-orchestrator', 1000, 1000)
        """
    )
    db_conn.commit()

    res = transition_task(
        db_conn,
        "t1",
        "todo",
        target_assignee="zf-builder",
        actor="human",
        comment="Spec approved",
    )
    assert res["status"] == "todo"
    assert res["prev_status"] == "triage"
    assert res["assignee"] == "zf-builder"

    cur = db_conn.cursor()
    cur.execute("SELECT status, assignee FROM tasks WHERE id = 't1'")
    row = cur.fetchone()
    assert row["status"] == "todo"
    assert row["assignee"] == "zf-builder"

    cur.execute("SELECT actor, action, details FROM task_activity WHERE task_id = 't1'")
    act = cur.fetchone()
    assert act["actor"] == "human"
    assert act["action"] == "status_change"
    assert act["details"] == "triage -> todo"

    cur.execute("SELECT author, body FROM task_comments WHERE task_id = 't1'")
    cmt = cur.fetchone()
    assert cmt["author"] == "human"
    assert cmt["body"] == "Spec approved"


def test_transition_invalid_raises(db_conn):
    """Verify invalid transition raises InvalidStateTransitionError."""
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, created_at, updated_at)
        VALUES ('t2', 'Title 2', 'todo', 'zf-builder', 1000, 1000)
        """
    )
    db_conn.commit()

    with pytest.raises(InvalidStateTransitionError):
        transition_task(db_conn, "t2", "done")


@pytest.mark.parametrize("actor", ["system", "dispatcher"])
def test_reserved_automation_actor_cannot_override_transition_legality(
    db_conn, actor
):
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, created_at, updated_at)
        VALUES ('t-reserved-actor', 'Title', 'done', 'zf-builder', 1000, 1000)
        """
    )
    db_conn.commit()

    with pytest.raises(InvalidStateTransitionError):
        transition_task(
            db_conn,
            "t-reserved-actor",
            "todo",
            actor=actor,
            operator_action=True,
        )

    row = db_conn.execute(
        "SELECT status FROM tasks WHERE id = 't-reserved-actor'"
    ).fetchone()
    assert row["status"] == "done"


def test_recovered_reviewer_marker_clears_on_ownership_change(db_conn):
    db_conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) VALUES ('t-reviewer', 'Recovered reviewer', 'todo', 'zf-reviewer', ?, 1000, 1000)",
        (json.dumps({"reviewer_orphan_recovered": True}),),
    )

    transition_task(
        db_conn,
        "t-reviewer",
        "todo",
        target_assignee="zf-builder",
        actor="human",
    )

    row = db_conn.execute(
        "SELECT assignee, metadata FROM tasks WHERE id = 't-reviewer'"
    ).fetchone()
    assert row["assignee"] == "zf-builder"
    assert "reviewer_orphan_recovered" not in json.loads(row["metadata"])


def test_transition_exiting_running_terminates_worker(db_conn):
    """Verify exiting running triggers terminate_task_worker and clears worker_pid/started_at."""
    meta = json.dumps(
        {
            "worker_pid": 1234,
            "started_at": 1000,
            "worker_execution_id": "exec-t3",
        }
    )
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at, metadata, created_at, updated_at)
        VALUES ('t3', 'Title 3', 'running', 'zf-builder', 1234, 1000, ?, 1000, 1000)
        """,
        (meta,),
    )
    db_conn.commit()

    with (
        patch("dispatcher.state_machine.terminate_task_worker") as mock_term,
        patch("dispatcher.state_machine.cleanup_stopped_task_worker") as cleanup,
    ):
        res = transition_task(
            db_conn, "t3", "blocked", blocked_reason="precommit_failed"
        )
        assert res["status"] == "blocked"
        assert res["worker_pid"] is None
        assert res["started_at"] is None
        assert res["blocked_reason"] == "precommit_failed"
        mock_term.assert_called_once_with(
            "t3",
            1234,
            db_path=Path(os.environ["ZEROFACTORY_DB"]).resolve(),
            identity=None,
            execution_id="exec-t3",
            defer_cleanup=True,
        )
        cleanup.assert_called_once()
        assert db_conn.execute(
            "SELECT status FROM tasks WHERE id = 't3'"
        ).fetchone()[0] == "blocked"

    cur = db_conn.cursor()
    cur.execute(
        "SELECT worker_pid, started_at, blocked_reason, metadata FROM tasks WHERE id = 't3'"
    )
    row = cur.fetchone()
    assert row["worker_pid"] is None
    assert row["started_at"] is None
    assert row["blocked_reason"] == "precommit_failed"
    saved_meta = json.loads(row["metadata"])
    assert "worker_pid" not in saved_meta
    assert "started_at" not in saved_meta


def test_transition_aborts_when_worker_teardown_is_unconfirmed(db_conn):
    identity = {
        "version": 1,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 1234,
        "pgid": 1234,
        "start_time": 55,
        "boot_id": "boot-id",
        "token": "a" * 32,
    }
    original_meta = {
        "worker_pid": 1234,
        "started_at": 1000,
        "worker_process_identity": identity,
        "worker_execution_id": "exec-unconfirmed",
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-unconfirmed', 'Title', 'running', 'zf-builder', 1234, 1000,
                ?, 1000, 1000)
        """,
        (json.dumps(original_meta),),
    )
    db_conn.commit()

    with (
        patch(
            "dispatcher.state_machine.terminate_task_worker",
            side_effect=WorkerTeardownUnconfirmed("group remains unconfirmed"),
        ) as terminate,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-unconfirmed",
            "todo",
            actor="dispatcher",
        )

    terminate.assert_called_once_with(
        "t-unconfirmed",
        1234,
        db_path=Path(os.environ["ZEROFACTORY_DB"]).resolve(),
        identity=identity,
        execution_id="exec-unconfirmed",
        defer_cleanup=True,
    )
    row = db_conn.execute(
        "SELECT status, worker_pid, started_at, metadata FROM tasks "
        "WHERE id = 't-unconfirmed'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 1234
    assert row["started_at"] == 1000
    assert json.loads(row["metadata"]) == original_meta
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-unconfirmed'"
    ).fetchone()[0] == 0


def test_numeric_legacy_worker_cannot_be_cleared_with_only_a_row_snapshot(db_conn):
    metadata = {"worker_pid": 1234, "legacy_state": "preserve"}
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-legacy-cleanup', 'Legacy task', 'running', 'zf-builder',
                1234, 1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()
    snapshot = {
        "status": "running",
        "assignee": "zf-builder",
        "worker_pid": 1234,
        "started_at": 1000,
        "metadata": raw_metadata,
    }

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-legacy-cleanup",
            "todo",
            worker_teardown_done=True,
            worker_teardown_snapshot=snapshot,
        )

    unchanged = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks "
        "WHERE id = 't-legacy-cleanup'"
    ).fetchone()
    assert unchanged["status"] == "running"
    assert unchanged["worker_pid"] == 1234
    assert json.loads(unchanged["metadata"]) == metadata

    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-legacy-cleanup'"
    ).fetchone()[0] == 0


def test_worker_block_is_persisted_until_worker_teardown_is_confirmed(db_conn):
    identity = {
        "version": 1,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 1234,
        "pgid": 1234,
        "start_time": 55,
        "boot_id": "boot-id",
        "token": "a" * 32,
    }
    original_meta = {
        "worker_pid": 1234,
        "started_at": 1000,
        "worker_process_identity": identity,
        "worker_execution_id": "b" * 32,
        "worker_evidence": {"attempt": "last"},
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           blocked_reason, metadata, created_at, updated_at)
        VALUES ('t-pending-block', 'Title', 'running', 'zf-builder', 1234, 1000,
                NULL, ?, 1000, 1000)
        """,
        (json.dumps(original_meta),),
    )
    db_conn.commit()

    with patch(
        "dispatcher.state_machine.terminate_task_worker"
    ) as terminate:
        result = transition_task(
            db_conn,
            "t-pending-block",
            "blocked",
            blocked_reason="worker_requested_block",
            metadata_patch={"worker_failure_retries": 2},
            actor="zf-builder",
            comment="Waiting for external input",
            worker_execution_id="b" * 32,
        )

    assert result["status"] == "running"
    assert result["pending_transition"] is True
    assert result["worker_pid"] == 1234
    assert result["started_at"] == 1000
    terminate.assert_not_called()
    row = db_conn.execute(
        "SELECT status, assignee, worker_pid, started_at, blocked_reason, metadata "
        "FROM tasks WHERE id = 't-pending-block'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-builder"
    assert row["worker_pid"] == 1234
    assert row["started_at"] == 1000
    assert row["blocked_reason"] is None
    saved_meta = json.loads(row["metadata"])
    assert saved_meta["worker_process_identity"] == identity
    assert saved_meta["worker_evidence"] == {"attempt": "last"}
    assert saved_meta["pending_worker_transition"] == {
        "status": "blocked",
        "blocked_reason": "worker_requested_block",
        "target_assignee": None,
        "metadata_patch": {},
        "actor": "zf-builder",
        "comment": "Waiting for external input",
        "worker_execution_id": "b" * 32,
    }
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-pending-block'"
    ).fetchone()[0] == 0
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_comments WHERE task_id = 't-pending-block'"
    ).fetchone()[0] == 0



def test_orchestrator_triage_is_execution_bound_until_teardown(db_conn):
    identity = {
        "version": 1,
        "db_path": "/tmp/board.sqlite",
        "pid": 1234,
        "pgid": 1234,
        "start_time": 7,
        "boot_id": "boot",
        "token": "f" * 32,
    }
    execution_id = "e" * 32
    original_meta = {
        "worker_pid": 1234,
        "worker_process_identity": identity,
        "worker_execution_id": execution_id,
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-pending-triage', 'Title', 'running', 'zf-orchestrator',
                1234, 1000, ?, 1000, 1000)
        """,
        (json.dumps(original_meta),),
    )
    db_conn.commit()

    with patch("dispatcher.state_machine.terminate_task_worker") as terminate:
        result = transition_task(
            db_conn,
            "t-pending-triage",
            "triage",
            target_assignee="human",
            actor="zf-orchestrator",
            worker_execution_id=execution_id,
        )

    assert result["status"] == "running"
    assert result["pending_transition"] is True
    assert result["worker_pid"] == 1234
    terminate.assert_not_called()
    row = db_conn.execute(
        "SELECT status, assignee, worker_pid, metadata FROM tasks "
        "WHERE id = 't-pending-triage'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-orchestrator"
    assert row["worker_pid"] == 1234
    saved_meta = json.loads(row["metadata"])
    assert saved_meta["worker_process_identity"] == identity
    assert saved_meta["worker_execution_id"] == execution_id
    assert saved_meta["pending_worker_transition"] == {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": None,
        "worker_execution_id": execution_id,
    }


@pytest.mark.parametrize(
    ("current_assignee", "target_assignee", "reported_execution_id"),
    [
        ("zf-builder", "human", "a" * 32),
        ("zf-orchestrator", "zf-builder", "a" * 32),
        ("zf-orchestrator", "human", "b" * 32),
    ],
)
def test_orchestrator_triage_rejects_wrong_owner_target_or_execution(
    db_conn, current_assignee, target_assignee, reported_execution_id
):
    execution_id = "a" * 32
    original_meta = {
        "worker_pid": 1234,
        "worker_execution_id": execution_id,
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-invalid-pending-triage', 'Title', 'running', ?, 1234, 1000,
                ?, 1000, 1000)
        """,
        (current_assignee, json.dumps(original_meta)),
    )
    db_conn.commit()

    with (
        patch("dispatcher.state_machine.terminate_task_worker") as terminate,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-invalid-pending-triage",
            "triage",
            target_assignee=target_assignee,
            actor="zf-orchestrator",
            worker_execution_id=reported_execution_id,
        )

    terminate.assert_not_called()
    row = db_conn.execute(
        "SELECT status, assignee, worker_pid, metadata FROM tasks "
        "WHERE id = 't-invalid-pending-triage'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == current_assignee
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == original_meta


def test_explicit_execution_id_identifies_worker_verdict_without_actor_inference(
    db_conn,
):
    execution_id = "d" * 32
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-explicit-block', 'Title', 'running', 'zf-builder', 1234, 1000,
                ?, 1000, 1000)
        """,
        (
            json.dumps(
                {
                    "worker_execution_id": execution_id,
                    "worker_process_identity": {
                        "version": 1,
                        "db_path": "/tmp/board.sqlite",
                        "pid": 1234,
                        "pgid": 1234,
                        "start_time": 7,
                        "boot_id": "boot",
                        "token": "e" * 32,
                    },
                }
            ),
        ),
    )
    db_conn.commit()

    with patch("dispatcher.state_machine.terminate_task_worker") as terminate:
        result = transition_task(
            db_conn,
            "t-explicit-block",
            "blocked",
            blocked_reason="worker_requested_block",
            actor="system",
            worker_execution_id=execution_id,
        )

    assert result["pending_transition"] is True
    assert result["worker_pid"] == 1234
    terminate.assert_not_called()


def test_worker_block_rejects_stale_execution_identity_without_teardown(db_conn):
    identity = {
        "version": 1,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 1234,
        "pgid": 1234,
        "start_time": 55,
        "boot_id": "boot-id",
        "token": "a" * 32,
    }
    original_meta = {
        "worker_pid": 1234,
        "worker_process_identity": identity,
        "worker_execution_id": "b" * 32,
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           blocked_reason, metadata, created_at, updated_at)
        VALUES ('t-stale-block', 'Title', 'running', 'zf-builder', 1234, 1000,
                NULL, ?, 1000, 1000)
        """,
        (json.dumps(original_meta),),
    )
    db_conn.commit()

    with (
        patch("dispatcher.state_machine.terminate_task_worker") as terminate,
        pytest.raises(WorkerTeardownUnconfirmed) as raised,
    ):
        transition_task(
            db_conn,
            "t-stale-block",
            "blocked",
            blocked_reason="worker_requested_block",
            actor="zf-builder",
            worker_execution_id="c" * 32,
        )

    assert raised.value.task_id == "t-stale-block"
    assert raised.value.pid == 1234
    assert raised.value.identity == identity
    terminate.assert_not_called()
    row = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks WHERE id = 't-stale-block'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == original_meta



def test_worker_verdict_rejects_missing_execution_identity_after_teardown(db_conn):
    execution_id = "exec-missing-identity"
    metadata = {
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, metadata,
                           created_at, updated_at)
        VALUES ('t-missing-execution', 'Title', 'running', 'zf-builder', 1234,
                ?, 1000, 1000)
        """,
        (json.dumps(metadata),),
    )
    db_conn.commit()

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-missing-execution",
            "blocked",
            actor="zf-builder",
            worker_teardown_done=True,
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks WHERE id = 't-missing-execution'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == metadata


@pytest.mark.parametrize("operator_actor", ["user", "ro"])
def test_operator_requeue_supersedes_pending_worker_verdict_after_confirmed_stop(
    db_conn, operator_actor
):
    execution_id = "exec-operator-override"
    identity = {"pid": 1234, "token": "old-worker"}
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": identity,
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
        "pending_worker_timeout": {
            "worker_execution_id": execution_id,
        },
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-operator-requeue', 'Title', 'running', 'zf-builder', 1234,
                1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    result = transition_task(
        db_conn,
        "t-operator-requeue",
        "todo",
        actor=operator_actor,
        worker_teardown_done=True,
        worker_execution_id=execution_id,
        worker_teardown_snapshot={
            "status": "running",
            "assignee": "zf-builder",
            "worker_pid": 1234,
            "started_at": 1000,
            "metadata": raw_metadata,
        },
    )

    assert result["status"] == "todo"
    assert result["worker_pid"] is None
    saved = json.loads(
        db_conn.execute(
            "SELECT metadata FROM tasks WHERE id = 't-operator-requeue'"
        ).fetchone()[0]
    )
    assert "worker_execution_id" not in saved
    assert "worker_process_identity" not in saved
    assert "pending_worker_transition" not in saved
    assert "pending_worker_timeout" not in saved


@pytest.mark.parametrize("operator_actor", ["user", "ro"])
def test_operator_requeue_supersedes_blocked_pending_outcome_after_confirmed_stop(
    db_conn, operator_actor
):
    execution_id = "exec-blocked-operator-override"
    identity = {"pid": 1234, "token": "blocked-worker"}
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": identity,
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
        "pending_worker_timeout": {
            "worker_execution_id": execution_id,
        },
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-blocked-operator-requeue', 'Title', 'blocked', 'human', 1234,
                1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    result = transition_task(
        db_conn,
        "t-blocked-operator-requeue",
        "todo",
        actor=operator_actor,
        worker_teardown_done=True,
        worker_execution_id=execution_id,
        worker_teardown_snapshot={
            "status": "blocked",
            "assignee": "human",
            "worker_pid": 1234,
            "started_at": 1000,
            "metadata": raw_metadata,
        },
    )

    assert result["status"] == "todo"
    assert result["worker_pid"] is None
    saved = json.loads(
        db_conn.execute(
            "SELECT metadata FROM tasks WHERE id = 't-blocked-operator-requeue'"
        ).fetchone()[0]
    )
    assert "worker_execution_id" not in saved
    assert "worker_process_identity" not in saved
    assert "pending_worker_transition" not in saved
    assert "pending_worker_timeout" not in saved


@pytest.mark.parametrize(
    ("actor", "target_status"),
    [("zf-builder", "todo"), ("user", "triage")],
)
def test_blocked_pending_outcome_cannot_be_cleared_without_teardown(
    db_conn, actor, target_status
):
    execution_id = "exec-blocked-unconfirmed"
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "retained"},
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
        "pending_worker_timeout": {
            "worker_execution_id": execution_id,
        },
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-blocked-unconfirmed', 'Title', 'blocked', 'human', 1234,
                1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-blocked-unconfirmed",
            target_status,
            actor=actor,
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, started_at, metadata "
        "FROM tasks WHERE id = 't-blocked-unconfirmed'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["worker_pid"] == 1234
    assert row["started_at"] == 1000
    assert json.loads(row["metadata"]) == metadata
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity "
        "WHERE task_id = 't-blocked-unconfirmed'"
    ).fetchone()[0] == 0


@pytest.mark.parametrize(
    ("actor", "execution_id", "include_snapshot"),
    [
        ("user", "exec-blocked-guard", False),
        ("user", "exec-wrong", True),
        ("zf-builder", "exec-blocked-guard", True),
    ],
)
def test_blocked_pending_outcome_requires_operator_snapshot_and_exact_execution(
    db_conn, actor, execution_id, include_snapshot
):
    expected_execution_id = "exec-blocked-guard"
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "guarded"},
        "worker_execution_id": expected_execution_id,
        "pending_worker_timeout": {
            "worker_execution_id": expected_execution_id,
        },
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-blocked-pending-guard', 'Title', 'blocked', 'human', 1234,
                1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()
    kwargs = {
        "actor": actor,
        "worker_teardown_done": True,
        "worker_execution_id": execution_id,
    }
    if include_snapshot:
        kwargs["worker_teardown_snapshot"] = {
            "status": "blocked",
            "assignee": "human",
            "worker_pid": 1234,
            "started_at": 1000,
            "metadata": raw_metadata,
        }

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-blocked-pending-guard",
            "todo",
            **kwargs,
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, metadata "
        "FROM tasks WHERE id = 't-blocked-pending-guard'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == metadata


@pytest.mark.parametrize("proof", ["exact", "incomplete-snapshot", "stale-execution"])
def test_finalize_unattached_builder_verdict_binds_exact_teardown(db_conn, proof):
    pid = 54321
    execution_id = "current-execution"
    patch_meta = {"blocked_reason_type": "changes-requested"}
    metadata = {
        "spawning_at": 1000,
        "worker_pid": pid,
        "worker_execution_id": execution_id,
        "worker_process_identity": {
            "version": 2,
            "pid": pid,
            "pgid": pid,
            "start_time": 123,
            "boot_id": "test-boot",
            "token": "0123456789abcdef0123456789abcdef",
            "pid_namespace": [1, 2],
        },
        "pending_worker_transition": {
            "actor": "zf-builder",
            "status": "blocked",
            "worker_execution_id": execution_id,
            "metadata_patch": patch_meta,
        },
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, worker_pid, metadata,"
        " created_at, updated_at) "
        "VALUES ('t-unattached', 'Title', 'running', 'zf-builder', ?, ?, 1000, 1000)",
        (pid, raw_metadata),
    )
    db_conn.commit()
    snapshot = {
        "status": "running",
        "assignee": "zf-builder",
        "worker_pid": pid,
        "started_at": None,
        "metadata": raw_metadata,
    }
    if proof == "incomplete-snapshot":
        del snapshot["worker_pid"]
    kwargs = {
        "actor": "zf-builder",
        "worker_teardown_done": True,
        "worker_teardown_snapshot": snapshot,
        "worker_execution_id": (
            "old-execution" if proof == "stale-execution" else execution_id
        ),
        "finalize_worker_session": True,
        "metadata_patch": patch_meta,
    }
    if proof != "exact":
        with pytest.raises(WorkerTeardownUnconfirmed):
            transition_task(db_conn, "t-unattached", "blocked", **kwargs)
    else:
        transition_task(db_conn, "t-unattached", "blocked", **kwargs)
    row = db_conn.execute(
        "SELECT status, worker_pid, started_at, metadata, updated_at FROM tasks "
        "WHERE id = 't-unattached'"
    ).fetchone()
    if proof != "exact":
        assert tuple(row) == ("running", pid, None, raw_metadata, 1000)
        return
    assert row["status"] == "blocked"
    assert row["worker_pid"] is row["started_at"] is None
    assert json.loads(row["metadata"]) == {
        **patch_meta,
        "previous_execution_turn": {
            "worker_execution_id": execution_id,
            "profile": "zf-builder",
            "anchor": row["updated_at"],
        },
        "sessions": [
            {
                "agent": "zf-builder",
                "session_id": None,
                "started_at": None,
                "status": "finished",
                "ended_at": row["updated_at"],
                "pid": pid,
                "worker_execution_id": execution_id,
            }
        ],
    }


def test_blocked_to_triage_without_pending_outcome_preserves_worker_evidence(
    db_conn,
):
    execution_id = "exec-blocked-triage-unconfirmed"
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "retained"},
        "worker_execution_id": execution_id,
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-blocked-triage-unconfirmed', 'Title', 'blocked', 'human',
                1234, 1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-blocked-triage-unconfirmed",
            "triage",
            target_assignee="human",
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, started_at, metadata "
        "FROM tasks WHERE id = 't-blocked-triage-unconfirmed'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["worker_pid"] == 1234
    assert row["started_at"] == 1000
    assert row["metadata"] == raw_metadata
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity "
        "WHERE task_id = 't-blocked-triage-unconfirmed'"
    ).fetchone()[0] == 0


def test_blocked_to_triage_accepts_exact_confirmed_worker_teardown(db_conn):
    execution_id = "exec-blocked-triage-confirmed"
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "stopped"},
        "worker_execution_id": execution_id,
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-blocked-triage-confirmed', 'Title', 'blocked', 'human',
                1234, 1000, ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    result = transition_task(
        db_conn,
        "t-blocked-triage-confirmed",
        "triage",
        target_assignee="human",
        worker_teardown_done=True,
        worker_execution_id=execution_id,
        worker_teardown_snapshot={
            "status": "blocked",
            "assignee": "human",
            "worker_pid": 1234,
            "started_at": 1000,
            "metadata": raw_metadata,
        },
    )

    assert result["status"] == "triage"
    assert result["worker_pid"] is None
    row = db_conn.execute(
        "SELECT status, worker_pid, started_at, metadata "
        "FROM tasks WHERE id = 't-blocked-triage-confirmed'"
    ).fetchone()
    assert row["status"] == "triage"
    assert row["worker_pid"] is None
    assert row["started_at"] is None
    saved = json.loads(row["metadata"])
    assert "worker_pid" not in saved
    assert "worker_process_identity" not in saved
    assert "worker_execution_id" not in saved

def test_operator_requeue_preserves_replacement_execution_after_teardown_race(
    db_conn,
):
    original_metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "original"},
        "worker_execution_id": "exec-original",
    }
    raw_original_metadata = json.dumps(original_metadata)
    replacement_metadata = {
        "worker_pid": 5678,
        "worker_process_identity": {"pid": 5678, "token": "replacement"},
        "worker_execution_id": "exec-replacement",
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t-operator-stop-race', 'Title', 'running', 'zf-builder',
                1234, 1000, ?, 1000, 1000)
        """,
        (raw_original_metadata,),
    )
    db_conn.commit()

    def replace_execution(*args, **kwargs):
        db_conn.execute(
            """
            UPDATE tasks
            SET worker_pid = 5678, started_at = 2000, metadata = ?
            WHERE id = 't-operator-stop-race'
            """,
            (json.dumps(replacement_metadata),),
        )
        db_conn.commit()
        return "zf-builder"

    with (
        patch(
            "dispatcher.state_machine.resolve_status_assignee",
            side_effect=replace_execution,
        ),
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-operator-stop-race",
            "todo",
            actor="user",
            worker_execution_id="exec-original",
            worker_teardown_done=True,
            worker_teardown_snapshot={
                "status": "running",
                "assignee": "zf-builder",
                "worker_pid": 1234,
                "started_at": 1000,
                "metadata": raw_original_metadata,
            },
        )

    row = db_conn.execute(
        "SELECT status, assignee, worker_pid, started_at, metadata "
        "FROM tasks WHERE id = 't-operator-stop-race'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-builder"
    assert row["worker_pid"] == 5678
    assert row["started_at"] == 2000
    assert json.loads(row["metadata"]) == replacement_metadata
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-operator-stop-race'"
    ).fetchone()[0] == 0


def test_expected_assignee_mismatch_rejects_pending_verdict(db_conn):
    metadata = {"worker_execution_id": "exec-assignee"}
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES ('t-assignee-mismatch', 'Title', 'running', 'zf-reviewer', ?, 1000, 1000)
        """,
        (json.dumps(metadata),),
    )
    db_conn.commit()

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-assignee-mismatch",
            "blocked",
            actor="zf-builder",
            worker_execution_id="exec-assignee",
            expected_assignee="zf-builder",
        )

    row = db_conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't-assignee-mismatch'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    assert json.loads(row["metadata"]) == metadata


def test_expected_assignee_compare_and_set_preserves_concurrent_edit(db_conn):
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, created_at, updated_at)
        VALUES ('t-assignee-cas', 'Title', 'blocked', 'zf-builder', 1000, 1000)
        """
    )
    db_conn.commit()

    def replace_assignee(*args, **kwargs):
        db_conn.execute(
            "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = 't-assignee-cas'"
        )
        db_conn.commit()
        return "zf-builder"

    with (
        patch(
            "dispatcher.state_machine.resolve_status_assignee",
            side_effect=replace_assignee,
        ),
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-assignee-cas",
            "todo",
            target_assignee="zf-builder",
            expected_assignee="zf-builder",
        )

    row = db_conn.execute(
        "SELECT status, assignee FROM tasks WHERE id = 't-assignee-cas'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["assignee"] == "zf-reviewer"


def test_worker_teardown_snapshot_cas_preserves_concurrent_assignee_edit(db_conn):
    raw_metadata = "{}"
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES ('t-snapshot-assignee-race', 'Title', 'blocked', 'zf-builder', ?, 1000, 1000)
        """,
        (raw_metadata,),
    )
    db_conn.commit()

    def replace_assignee(*args, **kwargs):
        db_conn.execute(
            "UPDATE tasks SET assignee = 'zf-reviewer' "
            "WHERE id = 't-snapshot-assignee-race'"
        )
        db_conn.commit()
        return "zf-builder"

    with (
        patch(
            "dispatcher.state_machine.resolve_status_assignee",
            side_effect=replace_assignee,
        ),
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-snapshot-assignee-race",
            "todo",
            target_assignee="zf-builder",
            actor="user",
            worker_teardown_done=True,
            worker_teardown_snapshot={
                "status": "blocked",
                "assignee": "zf-builder",
                "metadata": raw_metadata,
            },
            expected_assignee="zf-builder",
            operator_action=True,
        )

    row = db_conn.execute(
        "SELECT status, assignee FROM tasks WHERE id = 't-snapshot-assignee-race'"
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["assignee"] == "zf-reviewer"

def test_human_requeue_does_not_allow_stale_worker_verdict_to_supersede(
    db_conn,
):
    execution_id = "exec-human-stale-report"
    metadata = {
        "worker_pid": 1234,
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, metadata,
                           created_at, updated_at)
        VALUES ('t-human-stale-report', 'Title', 'running', 'zf-builder', 1234,
                ?, 1000, 1000)
        """,
        (json.dumps(metadata),),
    )
    db_conn.commit()

    with pytest.raises(WorkerTeardownUnconfirmed):
        transition_task(
            db_conn,
            "t-human-stale-report",
            "todo",
            actor="zf-reviewer",
            worker_teardown_done=True,
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks WHERE id = 't-human-stale-report'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == metadata

def test_transition_skips_teardown_when_caller_already_stopped_worker(db_conn):
    execution_id = "exec-already-stopped"
    metadata = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "old"},
        "started_at": 1000,
        "worker_execution_id": execution_id,
        "pending_worker_transition": {"worker_execution_id": execution_id},
        "pending_worker_timeout": {"worker_execution_id": execution_id},
    }
    db_conn.execute(
        """
        INSERT INTO tasks (
            id, title, status, assignee, worker_pid, started_at, metadata,
            created_at, updated_at
        )
        VALUES (
            't-already-stopped', 'Title', 'running', 'zf-builder', 1234, 1000, ?,
            1000, 1000
        )
        """,
        (json.dumps(metadata),),
    )
    db_conn.commit()

    with patch("dispatcher.state_machine.terminate_task_worker") as terminate:
        result = transition_task(
            db_conn,
            "t-already-stopped",
            "todo",
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot={
                "status": "running",
                "assignee": "zf-builder",
                "worker_pid": 1234,
                "started_at": 1000,
                "metadata": json.dumps(metadata),
            },
        )

    assert result["status"] == "todo"
    assert result["worker_pid"] is None
    terminate.assert_not_called()
    saved_meta = json.loads(
        db_conn.execute(
            "SELECT metadata FROM tasks WHERE id = 't-already-stopped'"
        ).fetchone()[0]
    )
    assert "worker_execution_id" not in saved_meta
    assert "pending_worker_transition" not in saved_meta
    assert "pending_worker_timeout" not in saved_meta
    assert "worker_process_identity" not in saved_meta

def test_worker_verdict_cannot_apply_after_execution_changes_before_commit(db_conn):
    execution_id = "exec-original"
    original_meta = {
        "worker_pid": 1234,
        "worker_execution_id": execution_id,
        "pending_worker_transition": {
            "status": "blocked",
            "worker_execution_id": execution_id,
        },
    }
    raw_original_metadata = json.dumps(original_meta)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, metadata,
                           created_at, updated_at)
        VALUES ('t-execution-race', 'Title', 'running', 'zf-builder', 1234,
                ?, 1000, 1000)
        """,
        (raw_original_metadata,),
    )
    db_conn.commit()
    replacement_meta = {
        "worker_pid": 1234,
        "worker_execution_id": "exec-replacement",
    }

    def replace_execution(*args, **kwargs):
        db_conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = 't-execution-race'",
            (json.dumps(replacement_meta),),
        )
        db_conn.commit()
        return "human"

    with (
        patch(
            "dispatcher.state_machine.resolve_status_assignee",
            side_effect=replace_execution,
        ),
        patch("dispatcher.state_machine.terminate_task_worker") as terminate,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-execution-race",
            "blocked",
            blocked_reason="worker_requested_block",
            actor="zf-builder",
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot={
                "status": "running",
                "assignee": "zf-builder",
                "worker_pid": 1234,
                "started_at": None,
                "metadata": raw_original_metadata,
            },
        )

    terminate.assert_not_called()
    row = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks WHERE id = 't-execution-race'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 1234
    assert json.loads(row["metadata"]) == replacement_meta
    assert db_conn.execute(
        "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-execution-race'"
    ).fetchone()[0] == 0

def test_pending_worker_verdict_cas_preserves_replacement_claim(db_conn):
    execution_id = "exec-pending-original"
    original_meta = {
        "worker_pid": 1234,
        "worker_process_identity": {"pid": 1234, "token": "old"},
        "worker_execution_id": execution_id,
    }
    replacement_meta = {
        "worker_pid": 5678,
        "worker_process_identity": {"pid": 5678, "token": "replacement"},
        "worker_execution_id": "exec-pending-replacement",
    }
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, metadata,
                           created_at, updated_at)
        VALUES ('t-pending-cas', 'Title', 'running', 'zf-builder', 1234,
                ?, 1000, 1000)
        """,
        (json.dumps(original_meta),),
    )
    db_conn.commit()

    def replace_claim():
        db_conn.execute(
            """
            UPDATE tasks
            SET worker_pid = 5678, metadata = ?
            WHERE id = 't-pending-cas'
            """,
            (json.dumps(replacement_meta),),
        )
        db_conn.commit()
        return 2000

    with (
        patch("dispatcher.state_machine.time.time", side_effect=replace_claim),
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            "t-pending-cas",
            "blocked",
            blocked_reason="worker requested help",
            actor="zf-builder",
            worker_execution_id=execution_id,
        )

    row = db_conn.execute(
        "SELECT status, worker_pid, metadata FROM tasks WHERE id = 't-pending-cas'"
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 5678
    assert json.loads(row["metadata"]) == replacement_meta


def _insert_block_reason_task(conn, status, reason, metadata, *, assignee=None):
    with conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, blocked_reason, metadata, created_at, updated_at) "
            "VALUES ('t4', 'Title 4', ?, ?, ?, ?, 1000, 1000)",
            (status, assignee, reason, json.dumps(metadata)),
        )


@pytest.mark.parametrize("target_status", ["todo", "triage", "running", "done"])
def test_transition_exiting_blocked_clears_blocked_state(db_conn, target_status):
    """Verify exiting blocked clears blocked_reason and failure retries from metadata."""
    _insert_block_reason_task(
        db_conn,
        "blocked",
        "crash",
        {
            "worker_failure_retries": 3,
            "last_worker_failure": "Crashed",
            "blocked_reason": "crash",
            "blocked_reason_type": "crash",
            "custom_key": "preserve_me",
        },
        assignee="human",
    )

    res = transition_task(
        db_conn, "t4", target_status, metadata_patch={"blocked_reason": "stale replacement"}
    )
    assert (res["status"], res["blocked_reason"], res["metadata"]) == (
        target_status, None, {"custom_key": "preserve_me"}
    )
    row = db_conn.execute(
        "SELECT blocked_reason, metadata FROM tasks WHERE id = 't4'"
    ).fetchone()
    assert (row["blocked_reason"], json.loads(row["metadata"])) == (None, res["metadata"])


@pytest.mark.parametrize(
    "status,target,reason", [("todo", "blocked", "new"), ("blocked", "todo", None)]
)
def test_failed_block_reason_write_aborts_transition(db_conn, status, target, reason):
    metadata = {"blocked_reason": "old"}
    _insert_block_reason_task(db_conn, status, "old", metadata)
    db_conn.create_function("reject", 0, MagicMock(side_effect=sqlite3.OperationalError))
    db_conn.execute(
        "CREATE TRIGGER reject_reason BEFORE UPDATE OF blocked_reason ON tasks "
        "BEGIN SELECT reject(); END"
    )
    db_conn.commit()

    with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
        transition_task(db_conn, "t4", target, blocked_reason=reason, comment="Move task")

    row = db_conn.execute("SELECT status, blocked_reason, metadata FROM tasks").fetchone()
    assert (row["status"], row["blocked_reason"], row["metadata"]) == (
        status, "old", json.dumps(metadata)
    )
    assert db_conn.execute("SELECT 1 FROM task_activity").fetchone() is None
    assert db_conn.execute("SELECT 1 FROM task_comments").fetchone() is None


@pytest.mark.parametrize("column_reason", [None, "Obsolete worker failure"])
@pytest.mark.parametrize("echo_reason", [False, True])
def test_blocked_bookkeeping_preserves_legacy_reasons(
    db_conn, column_reason, echo_reason
):
    approval_reason = "Reviewer approved; awaiting human merge"
    _insert_block_reason_task(
        db_conn,
        "blocked",
        column_reason,
        {"blocked_reason": approval_reason, "close_pr": True},
        assignee="human",
    )

    metadata_patch: dict[str, str | None] = {"close_pr": None}
    if echo_reason:
        metadata_patch["blocked_reason"] = approval_reason
    result = transition_task(
        db_conn, "t4", "blocked", actor="user", metadata_patch=metadata_patch
    )

    assert (result["status"], result["blocked_reason"], result["metadata"]) == (
        "blocked", column_reason, {"blocked_reason": approval_reason}
    )
    saved = db_conn.execute(
        "SELECT blocked_reason, metadata FROM tasks WHERE id = 't4'"
    ).fetchone()
    assert (saved["blocked_reason"], json.loads(saved["metadata"])) == (
        result["blocked_reason"], result["metadata"]
    )
    assert db_conn.execute(
        "SELECT 1 FROM task_activity WHERE task_id = 't4' AND action = 'blocked'"
    ).fetchone() is None


@pytest.mark.parametrize("departure", ["reason", "reason-type", "review-cap"])
def test_review_park_cleanup_survives_same_gate_but_not_departure(db_conn, departure):
    reason = "Review cap reached"
    pr_url = "https://github.com/example/repo/pull/1"
    metadata = {
        "blocked_reason": reason,
        "blocked_reason_type": "human-gate",
        "review_cap_reached": True,
        "legacy_review_park_pr": {"row_pr_url": pr_url, "pr_url": f"{pr_url}1"},
        "review_cap_arbitration": {
            "status": "fix-requested",
            "decision_pr_url": pr_url,
        },
        "review_park_cleanup": {"pr_url": pr_url, "checkout_revision": 1},
    }
    db_conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, pr_url, blocked_reason, "
        "metadata, created_at, updated_at) "
        "VALUES ('t4', 'Title 4', 'blocked', 'human', ?, ?, ?, 1000, 1000)",
        (pr_url, reason, json.dumps(metadata)),
    )
    db_conn.commit()

    def retirement_actors():
        return [
            row["actor"]
            for row in db_conn.execute(
                "SELECT actor FROM task_activity WHERE task_id = 't4' "
                "AND action = 'review_park_cleanup_retired' ORDER BY id"
            )
        ]

    for requested_reason in (None, reason):
        transition_task(
            db_conn, "t4", "blocked", blocked_reason=requested_reason, actor="user"
        )
        saved = db_conn.execute(
            "SELECT metadata FROM tasks WHERE id = 't4'"
        ).fetchone()[0]
        assert json.loads(saved) == metadata
        assert retirement_actors() == []

    options = {
        "reason": {"blocked_reason": "Different human gate"},
        "reason-type": {"metadata_patch": {"blocked_reason_type": "approved"}},
        "review-cap": {"metadata_patch": {"review_cap_reached": None}},
    }
    transition_task(db_conn, "t4", "blocked", actor="user", **options[departure])
    saved = db_conn.execute("SELECT metadata FROM tasks WHERE id = 't4'").fetchone()[0]
    retired = json.loads(saved)
    assert "review_park_cleanup" not in retired
    assert "legacy_review_park_pr" not in retired
    assert "review_cap_reached" not in retired
    assert retired["review_cap_arbitration"]["status"] == "void"
    assert "decision_pr_url" not in retired["review_cap_arbitration"]
    assert retired["operator_pr_hold"] is True
    assert retired["terminal_pr_cleanup"] is False
    assert retirement_actors() == ["user"]


def test_done_reopen_retires_terminal_intent_even_if_patch_omits_it(db_conn):
    meta = {
        "terminal_pr_cleanup": {"owner": {"pr_url": "original"}},
        "close_pr": {"pr_url": "original"},
    }
    db_conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
        "VALUES ('t4', 'Deferred cleanup', 'done', 'zf-builder', ?, 1000, 1000)",
        (json.dumps(meta),),
    )
    db_conn.commit()

    transition_task(
        db_conn,
        "t4",
        "todo",
        actor="user",
        metadata_patch={"terminal_pr_cleanup": None},
    )
    transition_task(db_conn, "t4", "done", actor="user")
    row = db_conn.execute("SELECT status, metadata FROM tasks WHERE id = 't4'").fetchone()
    assert row["status"] == "done"
    assert json.loads(row["metadata"]) == {"terminal_pr_cleanup": False}
    assert [
        row["actor"]
        for row in db_conn.execute(
            "SELECT actor FROM task_activity WHERE task_id = 't4' "
            "AND action = 'terminal_checkout_cleanup_retired'"
        )
    ] == ["user"]


def test_new_and_replaced_block_reasons_have_history(db_conn, monkeypatch):
    from types import SimpleNamespace

    from dispatcher import state_machine

    now = start = 1_800_000_000
    reason = "Review cap reached"
    monkeypatch.setattr(state_machine, "time", SimpleNamespace(time=lambda: now))
    _insert_block_reason_task(
        db_conn, "todo", "stale", {"blocked_reason": "stale"}, assignee="zf-reviewer"
    )
    first = transition_task(db_conn, "t4", "blocked", actor="dispatcher")
    assert first["blocked_reason"] is None
    assert "blocked_reason" not in first["metadata"]

    second = transition_task(
        db_conn, "t4", "blocked", actor="dispatcher", metadata_patch={"blocked_reason": reason}
    )
    assert second["blocked_reason"] == second["metadata"]["blocked_reason"] == reason
    transition_task(db_conn, "t4", "blocked", blocked_reason=reason, actor="dispatcher")
    for actor in ("operator-a", "operator-b"):
        now += 1
        transition_task(db_conn, "t4", "blocked", blocked_reason=reason, actor=actor)
    now += 1
    exact = transition_task(db_conn, "t4", "blocked", blocked_reason="", actor="user")
    assert exact["blocked_reason"] == exact["metadata"]["blocked_reason"] == ""
    transition_task(db_conn, "t4", "todo", actor="user")
    saved = db_conn.execute(
        "SELECT blocked_reason, metadata FROM tasks WHERE id = 't4'"
    ).fetchone()
    assert saved["blocked_reason"] is None
    assert "blocked_reason" not in json.loads(saved["metadata"])
    assert [
        tuple(row)
        for row in db_conn.execute(
            "SELECT actor, details, created_at FROM task_activity "
            "WHERE task_id = 't4' AND action = 'blocked' ORDER BY id"
        )
    ] == [
        ("dispatcher", "No reason provided", start),
        ("dispatcher", reason, start),
        ("operator-a", reason, start + 1),
        ("operator-b", reason, start + 2),
        ("user", "", start + 3),
    ]


def test_transition_to_todo_clears_interview_flags(db_conn):
    """Verify transitioning to todo clears interview flags."""
    meta = json.dumps({"awaiting_interview": True, "reply_interview": "Some reply"})
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES ('t5', 'Title 5', 'triage', 'zf-orchestrator', ?, 1000, 1000)
        """,
        (meta,),
    )
    db_conn.commit()

    res = transition_task(db_conn, "t5", "todo")
    assert "awaiting_interview" not in res["metadata"]
    assert "reply_interview" not in res["metadata"]


def test_transition_running_to_running_handoff(db_conn):
    """Verify intra-state running -> running handoff terminates old worker if pid differs."""
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, worker_pid, started_at,
                           metadata, created_at, updated_at)
        VALUES ('t6', 'Title 6', 'running', 'zf-builder', 1111, 1000, ?, 1000, 1000)
        """,
        (json.dumps({"worker_execution_id": "exec-handoff"}),),
    )
    db_conn.commit()

    with patch("dispatcher.state_machine.terminate_task_worker") as mock_term:
        res = transition_task(
            db_conn,
            "t6",
            "running",
            target_assignee="zf-reviewer",
            worker_pid=2222,
            started_at=2000,
        )
        assert res["status"] == "running"
        assert res["assignee"] == "zf-reviewer"
        assert res["worker_pid"] == 2222
        assert res["started_at"] == 2000
        mock_term.assert_called_once_with(
            "t6",
            1111,
            db_path=Path(os.environ["ZEROFACTORY_DB"]).resolve(),
            identity=None,
            execution_id="exec-handoff",
            defer_cleanup=True,
        )
def test_blocked_to_triage_cas_failure_retains_exit_evidence(
    db_conn, monkeypatch, tmp_path
):
    task_id = "t-blocked-triage-cas"
    database = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    identity = {
        "version": 2,
        "db_path": str(database),
        "pid": 1234,
        "pgid": 1234,
        "start_time": 1,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "pid_namespace": [1, 2],
    }
    execution_id = "exec-blocked-triage-cas"
    metadata = {
        "worker_process_identity": identity,
        "worker_execution_id": execution_id,
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES (?, 'Title', 'blocked', 'zf-builder', ?, 1000, 1000)
        """,
        (task_id, raw_metadata),
    )
    db_conn.commit()

    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=identity, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.write_text("worker result\n", encoding="utf-8")
    temp_file.write_text("partial worker result\n", encoding="utf-8")

    def replace_assignee(*args, **kwargs):
        db_conn.execute(
            "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?", (task_id,)
        )
        db_conn.commit()
        return "zf-builder"

    with (
        patch(
            "dispatcher.state_machine.resolve_status_assignee",
            side_effect=replace_assignee,
        ),
        patch("dispatcher.state_machine.cleanup_process_artifacts") as cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        transition_task(
            db_conn,
            task_id,
            "triage",
            expected_assignee="zf-builder",
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot={
                "status": "blocked",
                "assignee": "zf-builder",
                "worker_pid": None,
                "started_at": None,
                "metadata": raw_metadata,
            },
        )

    cleanup.assert_not_called()
    assert exit_file.read_text(encoding="utf-8") == "worker result\n"
    assert temp_file.read_text(encoding="utf-8") == "partial worker result\n"


def test_blocked_to_triage_commit_failure_retains_exit_evidence(
    db_conn, monkeypatch, tmp_path
):
    task_id = "t-blocked-triage-commit"
    database = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    identity = {
        "version": 2,
        "db_path": str(database),
        "pid": 1234,
        "pgid": 1234,
        "start_time": 1,
        "boot_id": "test-boot",
        "token": "b" * 32,
        "pid_namespace": [1, 2],
    }
    execution_id = "exec-blocked-triage-commit"
    metadata = {
        "worker_process_identity": identity,
        "worker_execution_id": execution_id,
    }
    raw_metadata = json.dumps(metadata)
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES (?, 'Title', 'blocked', 'zf-builder', ?, 1000, 1000)
        """,
        (task_id, raw_metadata),
    )
    db_conn.commit()

    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=identity, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.write_text("worker result\n", encoding="utf-8")
    temp_file.write_text("partial worker result\n", encoding="utf-8")

    class CommitFailingConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            raise sqlite3.OperationalError("commit failed")

    with (
        patch("dispatcher.state_machine.cleanup_process_artifacts") as cleanup,
        pytest.raises(sqlite3.OperationalError, match="commit failed"),
    ):
        transition_task(
            CommitFailingConnection(db_conn),
            task_id,
            "triage",
            worker_teardown_done=True,
            worker_execution_id=execution_id,
            worker_teardown_snapshot={
                "status": "blocked",
                "assignee": "zf-builder",
                "worker_pid": None,
                "started_at": None,
                "metadata": raw_metadata,
            },
        )

    cleanup.assert_not_called()
    assert exit_file.read_text(encoding="utf-8") == "worker result\n"
    assert temp_file.read_text(encoding="utf-8") == "partial worker result\n"


def test_running_transition_commit_failure_keeps_windows_job_handle_and_evidence(
    db_conn, monkeypatch, tmp_path
):
    task_id = "t-running-job-commit-failure"
    pid = 4321
    database = Path(os.environ["ZEROFACTORY_DB"]).resolve()
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str(database),
        "pid": pid,
        "creation_time": 12345,
        "token": "c" * 32,
        "boot_id": "0123456789abcdef",
    }
    metadata = {
        "worker_process_identity": identity,
        "worker_execution_id": "exec-current",
    }
    db_conn.execute(
        """
        INSERT INTO tasks (
            id, title, status, assignee, worker_pid, started_at,
            metadata, created_at, updated_at
        )
        VALUES (?, 'Title', 'running', 'zf-builder', ?, 1000, ?, 1000, 1000)
        """,
        (task_id, pid, json.dumps(metadata)),
    )
    db_conn.commit()

    proc = MagicMock(pid=pid)
    proc.poll.return_value = None
    proc._zerofactory_worker_db_path = str(database)
    proc._zerofactory_worker_process_identity = identity
    proc._zerofactory_worker_job_handle = 0x1234
    monkeypatch.setitem(_active_workers, task_id, proc)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=identity, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.write_text("worker result\n", encoding="utf-8")
    temp_file.write_text("partial result\n", encoding="utf-8")

    class CommitFailingConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            raise sqlite3.OperationalError("commit failed")

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch(
            "dispatcher.process_manager._identity_group_state",
            return_value=("owned", pid),
        ),
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._windows_close_handle") as close,
        patch("dispatcher.state_machine.cleanup_stopped_task_worker") as cleanup,
        pytest.raises(sqlite3.OperationalError, match="commit failed"),
    ):
        transition_task(CommitFailingConnection(db_conn), task_id, "todo")

    terminate.assert_called_once_with(
        identity,
        proc,
        timeout=5.0,
        defer_cleanup=True,
        _signal_started=[False],
    )
    cleanup.assert_not_called()
    close.assert_not_called()
    assert getattr(proc, _WORKER_JOB_HANDLE_ATTR) == 0x1234
    assert _active_workers[task_id] is proc
    assert exit_file.read_text(encoding="utf-8") == "worker result\n"
    assert temp_file.read_text(encoding="utf-8") == "partial result\n"
    db_conn.rollback()
    row = db_conn.execute(
        "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == pid


def test_transition_nonexistent_task(db_conn):
    """Verify transition on nonexistent task raises ValueError."""
    with pytest.raises(ValueError, match="not found"):
        transition_task(db_conn, "nonexistent", "todo")


def test_transition_blocked_to_todo_without_target_assignee_assigns_builder(db_conn):
    """Verify blocked(human) -> todo without target_assignee assigns zf-builder and clears unapproved triage flags."""
    meta = json.dumps(
        {
            "awaiting_approval": True,
            "triage_phase": "human_approval",
        }
    )
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES ('t7', 'Title 7', 'blocked', 'human', ?, 1000, 1000)
        """,
        (meta,),
    )
    db_conn.commit()

    res = transition_task(db_conn, "t7", "todo")
    assert res["status"] == "todo"
    assert res["assignee"] == "zf-builder"
    assert "awaiting_approval" not in res["metadata"]
    assert "triage_phase" not in res["metadata"]


def test_transition_recovery_to_blocked_records_recovery_count(db_conn):
    """Verify transitioning from recovery to blocked clears triage_phase and sets orchestrator_recovery_count >= 1."""
    meta = json.dumps({"triage_phase": "recovery"})
    db_conn.execute(
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
        VALUES ('t8', 'Title 8', 'running', 'zf-orchestrator', ?, 1000, 1000)
        """,
        (meta,),
    )
    db_conn.commit()

    res = transition_task(db_conn, "t8", "blocked", blocked_reason="needs credentials")
    assert res["status"] == "blocked"
    assert res["assignee"] == "human"
    assert "triage_phase" not in res["metadata"]
    assert res["metadata"]["orchestrator_recovery_count"] == 1
