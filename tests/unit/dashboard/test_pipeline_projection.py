"""Pipeline display is a projection, not a second task-state machine."""

import json
import sqlite3
from contextlib import closing
from time import time
from typing import Any

import pytest

from dashboard import pipeline_status
from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import project
from dispatcher import pipeline_observation as observation
from dispatcher.block_reason import park_task_with_reason
from dispatcher.scheduler import (
    _ensure_superseded_worker_stop_table,
    _handle_packaging_failure,
    _package_and_open_pr,
)
from dispatcher.worktree import _handle_local_merge_conflict, _handle_precommit_failure


@pytest.mark.parametrize(
    "stage,status,metadata,worker,packaging,key,label,activity",
    [
        ("triage", "triage", {}, False, False, "triage", "Triage", None),
        (
            "interview",
            "triage",
            {},
            False,
            False,
            "interview",
            "Waiting for your answer",
            None,
        ),
        (
            "spec_approval",
            "triage",
            {},
            False,
            False,
            "spec_approval",
            "Waiting for spec approval",
            None,
        ),
        (
            "grill",
            "todo",
            {},
            False,
            False,
            "grill_queued",
            "Interview preparation queued",
            None,
        ),
        (
            "spec_draft",
            "running",
            {},
            True,
            False,
            "spec_draft_active",
            "Drafting specification",
            "worker",
        ),
        (
            "spec_audit",
            "todo",
            {},
            False,
            False,
            "spec_audit_queued",
            "Spec audit queued",
            None,
        ),
        (
            "recovery",
            "running",
            {},
            True,
            False,
            "recovery_active",
            "Diagnosing failure",
            "worker",
        ),
        (
            "building",
            "todo",
            {},
            False,
            False,
            "building_queued",
            "Queued for implementation",
            None,
        ),
        (
            "building",
            "running",
            {},
            False,
            False,
            "worker_unconfirmed",
            "No active worker confirmed",
            None,
        ),
        (
            "building",
            "running",
            {},
            True,
            False,
            "building_active",
            "Implementing",
            "worker",
        ),
        (
            "building",
            "running",
            {"pending_worker_timeout": {}},
            False,
            False,
            "worker_unconfirmed",
            "No active worker confirmed",
            None,
        ),
        (
            "packaging",
            "running",
            {},
            True,
            False,
            "awaiting_packaging",
            "Awaiting packaging",
            None,
        ),
        (
            "packaging",
            "running",
            {},
            False,
            True,
            "packaging_active",
            "Packaging in progress",
            "dispatcher",
        ),
        (
            "packaging",
            "running",
            {"last_precommit_error": "raw failure"},
            False,
            False,
            "packaging_failed",
            "Packaging failed",
            None,
        ),
        (
            "packaging",
            "running",
            {"last_packaging_error": "raw failure", "packaging_retries": 1},
            False,
            False,
            "packaging_failed",
            "Packaging failed",
            None,
        ),
        (
            "packaging",
            "running",
            {"last_packaging_error": "raw failure"},
            False,
            True,
            "packaging_active",
            "Retrying packaging",
            "dispatcher",
        ),
        ("review", "todo", {}, False, False, "review_queued", "Review queued", None),
        (
            "review",
            "running",
            {},
            True,
            False,
            "review_active",
            "Reviewing PR",
            "worker",
        ),
        (
            "review",
            "todo",
            {"reviewer_orphan_recovered": True},
            False,
            False,
            "verdict_pending",
            "Waiting for PR verdict",
            None,
        ),
        ("blocked", "blocked", {}, False, False, "blocked", "Blocked", None),
        (
            "blocked",
            "blocked",
            {"blocked_reason_type": "changes-requested"},
            False,
            False,
            "changes_requested",
            "Changes requested",
            None,
        ),
        (
            "awaiting_merge",
            "blocked",
            {"blocked_reason_type": "approved"},
            False,
            False,
            "approved",
            "Approved · check PR",
            None,
        ),
        (
            "awaiting_merge",
            "blocked",
            {"blocked_reason_type": "human-gate"},
            False,
            False,
            "human_gate",
            "Human action required",
            None,
        ),
        ("done", "done", {}, True, True, "done", "Done", None),
        (None, "running", [], True, True, "unknown", "Status unconfirmed", None),
    ],
)
def test_status_matrix(
    stage, status, metadata, worker, packaging, key, label, activity
):
    task = dict(
        stage=stage,
        status=status,
        metadata=metadata,
        assignee="human",
        pr_url="https://github.com/org/repo/pull/1",
    )
    result = project(task, [], 100, worker=worker, packaging=packaging)
    assert (result["key"], result["label"], result["activity"]) == (
        key,
        label,
        activity,
    )
    assert set(result) == set(
        "key label reason next_action activity active_session_id valid_until".split()
    )
    assert result["active_session_id"] is None
    assert result["valid_until"] == (115 if activity else None)
    assert "raw failure" not in str(result)


def test_fixed_blocker_reason_and_dependency_precedence():
    task = dict(
        stage="awaiting_merge",
        status="blocked",
        blocking_parent_count=2,
        metadata={"blocked_reason_type": "human-gate", "conflict_retries": 1},
        blocked_reason="Resolve the conflict before publishing.",
    )
    audit = dict(actor="user", action="blocked", details=task["blocked_reason"])
    status = project(task, [audit], 100)
    assert status["key"] == "human_gate"
    assert status["reason"] == "This task is parked for human attention."
    assert status["next_action"] == "Inspect the task activity."
    audit.update(actor="dispatcher")
    assert project(task, [audit], 100)["reason"] != task["blocked_reason"]
    diagnostic = dict(actor="dispatcher", action="conflict_unverifiable")
    assert project(task, [diagnostic], 100)["reason"] == (
        "This task is parked for human attention."
    )
    task["blocked_reason"] = "password=private-value"
    audit.update(actor="user", details=task["blocked_reason"])
    assert "private-value" not in str(project(task, [audit], 100))
    task.update(stage="building", status="todo")
    assert project(task, [], 100)["key"] == "dependencies"


def test_packaging_retry_and_handoff_do_not_inherit_pr_or_retry_proof(initialized_db):
    metadata: dict[str, Any] = {
        "last_packaging_error": "raw failure",
        "packaging_retries": 1,
    }
    task = dict(
        id="task",
        stage="packaging",
        status="running",
        workspace_path="/checkout",
        metadata=metadata,
        updated_at=100,
    )
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, created_at, updated_at) "
            "VALUES ('task', 'Task', 'running', 100, 100)"
        )
        observation.record_packaging_retry(conn.cursor(), task, metadata, 100)
        conn.row_factory = sqlite3.Row
        events = [dict(conn.execute("SELECT * FROM task_activity").fetchone())]
    assert project(task, events, 100)["key"] == "packaging_retry"
    assert project(dict(task, updated_at=101), events, 101)["key"] == "packaging_failed"
    metadata["reviewer_handoff_pending"] = True
    task["pr_url"] = "https://github.com/org/repo/pull/2"
    assert project(task, events, 101)["label"] == "Reviewer handoff pending"


def test_pr_projection_expires_and_fences_audit(initialized_db, monkeypatch):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1);
            INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url,
                               metadata, created_at, updated_at)
            VALUES ('park', 'test', 'Parked', 'blocked', 'human',
                    'https://github.com/example/repo/pull/1',
                    '{"blocked_reason_type":"approved"}', 1, 1);
        """)
        row = conn.execute("SELECT * FROM tasks WHERE id = 'park'").fetchone()
        tasks = [row_to_dict(row)]
        fence = observation.begin_pr_observation(row, initialized_db)
        assert fence is not None
        observation.publish_pr_observation(
            "park",
            initialized_db,
            fence,
            dict(result="manual", node="PR_example", head="a" * 40, observed=100),
        )

        def at(now):
            monkeypatch.setattr(pipeline_status, "time", lambda: now)
            facts = pipeline_status.read_facts(conn.cursor(), tasks)
            pipeline_status.apply_status(tasks, facts, initialized_db)
            return tasks[0]["pipeline_status"]["key"]

        assert at(189) == "waiting_for_merge"
        assert at(190) == "approved"
        conn.executescript(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('park', 'user', 'comment', 100);"
        )
        assert at(189) == "approved"


def _read_task_pipeline_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    facts = pipeline_status.read_facts(conn.cursor(), tasks)
    pipeline_status.apply_status(tasks, facts, db_path)
    return task["pipeline_status"]


def _task_pipeline_status(conn, db_path):
    status = _read_task_pipeline_status(conn, db_path)
    return status["key"], status["label"]


@pytest.mark.parametrize(
    "route,queued_label",
    [
        ("precommit", "Precommit fixes queued"),
        ("review", "Changes requested"),
    ],
)
def test_build_route_survives_comments_and_cutoff_only_for_its_work(
    initialized_db, api_client, monkeypatch, route, queued_label
):
    monkeypatch.setenv("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "4")
    # Worker identity is checked separately; exercise which audit history may
    # explain an already confirmed worker, without spawning a process here.
    monkeypatch.setattr(
        pipeline_status, "worker_active", lambda task, _: task["status"] == "running"
    )
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.executescript("""
            INSERT INTO tasks (id, title, status, assignee, pr_url, metadata, created_at, updated_at)
            VALUES ('task', 'Build', 'running', 'zf-builder', 'https://github.com/org/repo/pull/1',
                    '{"awaiting_pr":true}', 99, 99),
                   ('other', 'Unrelated', 'todo', 'zf-builder', NULL, '{}', 99, 99);
        """)

        def audit(action, details="", *, actor="dispatcher", at=100):
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("task", actor, action, details, at),
            )

        def patch_task(**fields):
            conn.commit()
            response = api_client.patch(
                "/api/plugins/zerofactory/tasks/task", json=fields
            )
            assert response.status_code == 200, response.text

        def route_to_builder():
            if route == "precommit":
                _handle_precommit_failure(conn.cursor(), "task", "", "Lint failed", 100)
            else:
                conn.execute(
                    "UPDATE tasks SET status = 'todo', metadata = '{}' WHERE id = 'task'"
                )
                audit(
                    "changes_requested",
                    "Changes requested by reviewer, routed back to zf-builder",
                )

        route_to_builder()

        expected = ("building_queued", queued_label)
        assert _task_pipeline_status(conn, initialized_db) == expected
        audit("comment", actor="user")
        audit("review_comment", actor="reviewer")
        assert _task_pipeline_status(conn, initialized_db) == expected
        patch_task(title="Clarified title")
        assert _task_pipeline_status(conn, initialized_db) == expected
        patch_task(description="Clarified description")
        assert _task_pipeline_status(conn, initialized_db) == expected

        other_comments = (
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('other', 'user', 'comment', 101)"
        )
        conn.executemany(other_comments, [()] * 512)
        assert _task_pipeline_status(conn, initialized_db) == expected

        conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = 123, started_at = 101 "
            "WHERE id = 'task'"
        )
        audit(
            "start",
            "Agent zf-builder dispatched to work on task (PID: 123, Session: one)",
            at=101,
        )
        audit("comment", actor="user", at=101)
        patch_task(title="Builder title", description="Builder description")
        conn.executemany(other_comments, [()] * 512)
        assert _task_pipeline_status(conn, initialized_db) == (
            "building_active",
            "Implementing fixes",
        )

        # A different attachment cannot inherit the first start, even if its
        # audit is not visible yet. Once published, the old start is a fence.
        conn.execute("UPDATE tasks SET worker_pid = 456 WHERE id = 'task'")
        ordinary = ("building_active", "Implementing")
        assert _task_pipeline_status(conn, initialized_db) == ordinary
        audit(
            "start",
            "Agent zf-builder dispatched to work on task (PID: 456, Session: two)",
            at=101,
        )
        assert _task_pipeline_status(conn, initialized_db) == ordinary

        # With no start after the fresh route, only the lifecycle audit can
        # retire it while the task still has the same PR and failure metadata.
        conn.execute(
            "UPDATE tasks SET worker_pid = NULL, started_at = NULL WHERE id = 'task'"
        )
        route_to_builder()
        assert _task_pipeline_status(conn, initialized_db) == expected
        for before, after in (("todo", "triage"), ("triage", "todo")):
            conn.execute("UPDATE tasks SET status = ? WHERE id = 'task'", (after,))
            audit("status_change", f"{before} -> {after}", actor="user")
        conn.executemany(other_comments, [()] * 512)
        ordinary_queued = ("building_queued", "Queued for implementation")
        assert _task_pipeline_status(conn, initialized_db) == ordinary_queued

        route_to_builder()
        assert _task_pipeline_status(conn, initialized_db) == expected
        patch_task(title="Replacement PR", pr_url="https://github.com/org/repo/pull/2")
        assert _task_pipeline_status(conn, initialized_db) == ordinary_queued

        route_to_builder()
        assert _task_pipeline_status(conn, initialized_db) == expected
        # Before PATCH emitted an explicit marker, this audit could also
        # represent a title edit that moved checkout ownership.
        audit("update", "title updated", actor="user")
        assert _task_pipeline_status(conn, initialized_db) == ordinary_queued


def test_packaging_retry_survives_activity_tail_cutoff(initialized_db):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO tasks (id, title, status, workspace_path, metadata, created_at, updated_at)
            VALUES ('task', 'Packaging', 'running', '/checkout', '{"awaiting_pr":true}', 99, 99),
                   ('other', 'Unrelated', 'todo', NULL, '{}', 99, 99);
        """)
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone()
        metadata = {
            "awaiting_pr": True,
            "last_packaging_error": "raw failure",
            "packaging_retries": 1,
        }
        conn.execute(
            "UPDATE tasks SET metadata = ?, updated_at = 100 WHERE id = 'task'",
            (json.dumps(metadata),),
        )
        observation.record_packaging_retry(conn.cursor(), row, metadata, 100)

        other_comment = (
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('other', 'user', 'comment', 100)"
        )
        expected = ("packaging_retry", "Packaging retry queued")
        conn.executemany(other_comment, [()] * 511)
        assert _task_pipeline_status(conn, initialized_db) == expected
        conn.execute(other_comment)
        assert _task_pipeline_status(conn, initialized_db) == expected

        # A newer same-task audit invalidates the proof even without changing
        # the row fingerprint, and even when that audit is outside the tail.
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('task', 'user', 'comment', 100)"
        )
        conn.executemany(other_comment, [()] * 512)
        assert _task_pipeline_status(conn, initialized_db) == (
            "packaging_failed",
            "Packaging failed",
        )


@pytest.fixture
def conflict_park_db(initialized_db, monkeypatch, tmp_path):
    monkeypatch.setattr("dispatcher.clean_stale_git_locks", lambda _: None)
    monkeypatch.setattr("dispatcher.get_git_dir", lambda _: None)
    monkeypatch.setattr("dispatcher.get_status_files", lambda _: ([], []))
    monkeypatch.setattr(
        "dispatcher.check_unresolved_conflicts_safe",
        lambda _: (False, [], "git index unavailable"),
    )
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, workspace_path, metadata, created_at, updated_at) "
            "VALUES ('task', 'Packaging', 'running', 'zf-builder', ?, ?, 99, 99), "
            "('other', 'Unrelated', 'todo', 'zf-builder', NULL, '{}', 99, 99)",
            (str(tmp_path), '{"awaiting_pr":true}'),
        )
        conn.commit()
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone()
        _package_and_open_pr(
            conn,
            cursor,
            row,
            json.loads(row["metadata"]),
            row["workspace_path"],
            tmp_path,
            None,
            None,
            initialized_db,
            100,
        )
        yield conn, initialized_db


CONFLICT_STATUS = ("conflict", "Merge conflict")
OTHER_TASK_COMMENT = (
    "INSERT INTO task_activity (task_id, actor, action, created_at) "
    "VALUES ('other', 'user', 'comment', 100)"
)


def test_conflict_park_survives_activity_tail_cutoff(conflict_park_db):
    conn, db_path = conflict_park_db
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS
    conn.executemany(OTHER_TASK_COMMENT, ((),) * 511)
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS
    conn.execute(OTHER_TASK_COMMENT)
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS


def test_conflict_park_survives_commentary_and_safe_edits(conflict_park_db, api_client):
    conn, db_path = conflict_park_db
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS

    conn.execute(
        "INSERT INTO task_activity (task_id, actor, action, created_at) VALUES "
        "('task', 'user', 'comment', 100), ('task', 'dispatcher', 'review_comment', 100)"
    )
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS
    conn.commit()
    response = api_client.patch(
        "/api/plugins/zerofactory/tasks/task",
        json={"title": "Clarified title", "description": "Clarified description"},
    )
    assert response.status_code == 200, response.text
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS

    response = api_client.post(
        "/api/plugins/zerofactory/tasks/task/move", json={"status": "blocked"}
    )
    assert response.status_code == 200, response.text
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS


@pytest.mark.parametrize(
    "fence", ["new-park", "owner-edit", "legacy-edit", "lifecycle", "new-worktree"]
)
def test_conflict_park_does_not_reuse_stale_evidence(
    conflict_park_db, api_client, fence
):
    conn, db_path = conflict_park_db
    assert _task_pipeline_status(conn, db_path) == CONFLICT_STATUS
    if fence == "new-park":
        previous = conn.execute(
            "SELECT status, blocked_reason FROM tasks WHERE id = 'task'"
        ).fetchone()
        reason = "Paused for an unrelated problem"
        park_task_with_reason(
            conn.cursor(),
            "task",
            actor="human",
            now=100,
            previous_status=previous["status"],
            previous_reason=previous["blocked_reason"],
            reason=reason,
            metadata_json=json.dumps(
                {"blocked_reason": reason, "blocked_reason_type": "stuck"}
            ),
        )
    elif fence == "owner-edit":
        response = api_client.patch(
            "/api/plugins/zerofactory/tasks/task", json={"branch_name": "replacement"}
        )
        assert response.status_code == 200, response.text
    else:
        # These audits distinguish ownership/lifecycle changes even when the
        # final row still looks like the original conflict park.
        actor, action, details = {
            "legacy-edit": ("user", "update", "title updated"),
            "lifecycle": ("user", "status_change", "running -> blocked"),
            "new-worktree": ("dispatcher", "worktree_provisioned", "{}"),
        }[fence]
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES ('task', ?, ?, ?, 100)",
            (actor, action, details),
        )
    assert _task_pipeline_status(conn, db_path) == ("blocked", "Blocked")
    conn.executemany(OTHER_TASK_COMMENT, ((),) * 512)
    assert _task_pipeline_status(conn, db_path) == ("blocked", "Blocked")


def _prune_repark_but_keep_failure(conn, action):
    assert prune_old_activity(conn, retention_days=1, vacuum=False) > 0
    conn.commit()
    # Prove the reason-changing audit is gone while both pieces of the older
    # dispatcher park still survive. Their IDs, not their timestamps, sort first.
    latest = conn.execute(
        "SELECT actor, action FROM task_activity WHERE task_id = 'task' "
        "ORDER BY id DESC LIMIT 2"
    ).fetchall()
    assert [tuple(row) for row in latest] == [
        ("dispatcher", action),
        ("dispatcher", "blocked"),
    ]


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("stuck", ("blocked", "Blocked", "The task could not proceed.")),
        (
            "Merge conflict resolution exceeded 3 attempts in: different.py",
            (
                "human_gate",
                "Human action required",
                "This task is parked for human attention.",
            ),
        ),
    ],
)
def test_exhausted_conflict_retries_do_not_explain_an_operator_repark(
    initialized_db, api_client, monkeypatch, reason, expected
):
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    now = int(time())
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
            "VALUES ('task', 'Packaging', 'running', 'zf-builder', ?, 99, 99)",
            ('{"conflict_retries":3,"orchestrator_recovery_count":1}',),
        )
        conn.commit()
        _handle_local_merge_conflict(conn.cursor(), "task", ["file.py"], now=now)
        conn.commit()
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == (
            *CONFLICT_STATUS,
            "Conflict resolution needs attention.",
        )

        with monkeypatch.context() as rollback:
            rollback.setattr(
                "dashboard.routes.tasks.time.time", lambda: now - 2 * 86400
            )
            response = api_client.post(
                "/api/plugins/zerofactory/tasks/task/move",
                json={"status": "blocked", "reason": reason},
            )
        assert response.status_code == 200, response.text
        row = conn.execute(
            "SELECT blocked_reason, metadata FROM tasks WHERE id = 'task'"
        ).fetchone()
        assert row["blocked_reason"] == reason
        assert json.loads(row["metadata"])["conflict_retries"] == 4
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == expected
        _prune_repark_but_keep_failure(conn, "pr_conflict_failed")
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == expected


@pytest.mark.parametrize(
    "source,error_key,reason",
    [
        ("precommit", "last_precommit_error", "Precommit checks failed."),
        ("packaging", "last_packaging_error", "PR packaging failed."),
    ],
)
def test_current_packaging_failure_does_not_explain_an_operator_repark(
    initialized_db, api_client, monkeypatch, source, error_key, reason
):
    monkeypatch.setenv("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "3")
    now = int(time())
    error = "raw failure " * 30
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at)
            VALUES ('task', 'Packaging', 'running', 'zf-builder',
                    '{"awaiting_pr":true,"precommit_retries":3,"packaging_retries":2,
                      "orchestrator_recovery_count":1,"last_precommit_error":"earlier precommit failure",
                      "last_packaging_error":"earlier packaging failure"}', 99, 99),
                   ('other', 'Unrelated', 'todo', 'zf-builder', '{}', 99, 99);
        """)
        cursor = conn.cursor()
        if source == "precommit":
            _handle_precommit_failure(cursor, "task", "", error, now)
        else:
            row = cursor.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone()
            _handle_packaging_failure(
                cursor, row, error, now, json.loads(row["metadata"])
            )
        conn.executemany(OTHER_TASK_COMMENT, ((),) * 512)
        conn.commit()
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == (
            "packaging_failed",
            "Packaging failed",
            reason,
        )

        with monkeypatch.context() as rollback:
            rollback.setattr(
                "dashboard.routes.tasks.time.time", lambda: now - 2 * 86400
            )
            response = api_client.post(
                "/api/plugins/zerofactory/tasks/task/move",
                json={"status": "blocked", "reason": "stuck"},
            )
        assert response.status_code == 200, response.text
        row = conn.execute(
            "SELECT blocked_reason, metadata FROM tasks WHERE id = 'task'"
        ).fetchone()
        assert row["blocked_reason"] == "stuck"
        assert json.loads(row["metadata"])[error_key] == error
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == (
            "blocked",
            "Blocked",
            "The task could not proceed.",
        )
        _prune_repark_but_keep_failure(conn, f"{source}_failed")
        assert _read_task_pipeline_status(conn, initialized_db) == status


@pytest.mark.parametrize("arbitration", [False, True], ids=["plain", "arbitrated"])
def test_review_cap_requires_retained_proof_of_the_current_park(
    initialized_db, api_client, arbitration
):
    delegated = "merge decision delegated to arbiter (arbitration attempt 1/1)"
    reason = (
        f"Review cap reached (2 rounds on commit aa11bb2); {delegated}."
        if arbitration
        else "Review cap reached (2 rounds); escalating to human review."
    )
    cap_detail = "Review cap reached (2 review rounds on PR); " + (
        delegated if arbitration else "escalating to human review and merge decision"
    )
    now = int(time())
    cap = ("review_cap", "Review cap")
    human_gate = ("human_gate", "Human action required")
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, pr_url, created_at, updated_at) "
            "VALUES ('task', 'Review', 'running', 'zf-reviewer', "
            "'https://github.com/org/repo/pull/1', 99, 99)"
        )

        def park(reason, previous_status, previous_reason=None):
            park_task_with_reason(
                conn.cursor(),
                "task",
                actor="dispatcher",
                now=now,
                previous_status=previous_status,
                previous_reason=previous_reason,
                reason=reason,
                metadata_json=json.dumps(
                    {
                        "blocked_reason": reason,
                        "blocked_reason_type": "human-gate",
                        "review_cap_reached": True,
                    }
                ),
            )

        park(reason, "running")
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES ('task', 'dispatcher', 'review_cap_reached', ?, ?)",
            (cap_detail, now),
        )
        assert _task_pipeline_status(conn, initialized_db) == cap
        if arbitration:
            old_reason = reason
            reason = (
                "Review cap reached; arbiter escalated to human: Check the feedback."
            )
            park(reason, "blocked", old_reason)
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES ('task', 'dispatcher', 'review_cap_arbitration', ?, ?)",
                ("Arbiter verdict ESCALATE: Check the feedback.", now),
            )
            assert _task_pipeline_status(conn, initialized_db) == cap
        conn.commit()

        def move(new_reason, expected):
            response = api_client.post(
                "/api/plugins/zerofactory/tasks/task/move",
                json={"status": "blocked", "reason": new_reason},
            )
            assert response.status_code == 200, response.text
            row = conn.execute(
                "SELECT blocked_reason, metadata FROM tasks WHERE id = 'task'"
            ).fetchone()
            assert row["blocked_reason"] == new_reason
            assert json.loads(row["metadata"])["review_cap_reached"] is True
            assert _task_pipeline_status(conn, initialized_db) == expected

        move(reason, cap)
        if not arbitration:
            move("Check an unrelated issue", human_gate)
            move(reason, human_gate)

        conn.execute("UPDATE task_activity SET created_at = 100 WHERE task_id = 'task'")
        assert prune_old_activity(conn, retention_days=1, vacuum=False) > 0
        conn.commit()
        assert _task_pipeline_status(conn, initialized_db) == human_gate
        move(reason, human_gate)


def test_cap_flag_and_reason_without_activity_are_only_a_human_gate():
    reason = "Review cap reached (2 rounds); escalating to human review."
    result = project(
        {
            "stage": "blocked",
            "status": "blocked",
            "assignee": "human",
            "blocked_reason": reason,
            "metadata": {
                "review_cap_reached": True,
                "blocked_reason": reason,
                "blocked_reason_type": "human-gate",
            },
        },
        [],
        100,
    )
    assert (result["key"], result["label"], result["reason"]) == (
        "human_gate",
        "Human action required",
        "This task is parked for human attention.",
    )


@pytest.mark.parametrize(
    "action,expected",
    [
        ("merged", ("merged", "Merged")),
        ("automerged", ("merged", "Merged")),
        ("closed", ("pr_closed", "PR closed")),
        ("completed_no_diff", ("no_changes", "Completed without changes")),
    ],
)
def test_completion_survives_activity_tail_cutoff(initialized_db, action, expected):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO tasks (id, title, status, created_at, updated_at)
            VALUES ('task', 'Completed', 'done', 100, 100),
                   ('other', 'Unrelated', 'todo', 100, 100);
        """)
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('task', 'dispatcher', ?, 100)",
            (action,),
        )
        other_comment = (
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('other', 'user', 'comment', 101)"
        )
        conn.executemany(other_comment, [()] * 511)
        assert _task_pipeline_status(conn, initialized_db) == expected
        conn.execute(other_comment)
        assert _task_pipeline_status(conn, initialized_db) == expected
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('task', 'user', 'comment', 101)"
        )
        assert _task_pipeline_status(conn, initialized_db) == expected


@pytest.mark.parametrize(
    "transition_events",
    [
        (
            ("status_change", "done -> triage"),
            ("status_change", "triage -> done"),
        ),
        (
            ("move", "Moved from done to triage"),
            ("move", "Moved from triage to done"),
        ),
        (
            (
                "triage_dispatched",
                "Dispatched task to zf-orchestrator for Grill-with-Docs triage",
            ),
            ("triage_split", "Separated into 2 Todo tasks: child-1, child-2"),
        ),
    ],
)
def test_completion_does_not_reuse_previous_lifecycle_outcome(
    initialized_db, transition_events
):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO tasks (id, title, status, created_at, updated_at)
            VALUES ('task', 'Completed', 'done', 100, 100);
            INSERT INTO task_activity (task_id, actor, action, created_at)
            VALUES ('task', 'dispatcher', 'merged', 100);
        """)
        assert _task_pipeline_status(conn, initialized_db) == ("merged", "Merged")

        # Reopen and complete within the same timestamp: audit IDs, not the
        # row's update time, distinguish these transitions from the old merge.
        for status, (action, details) in zip(
            ("triage", "done"), transition_events, strict=True
        ):
            conn.execute("UPDATE tasks SET status = ? WHERE id = 'task'", (status,))
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES ('task', 'user', ?, ?, 100)",
                (action, details),
            )
        assert _task_pipeline_status(conn, initialized_db) == ("done", "Done")
