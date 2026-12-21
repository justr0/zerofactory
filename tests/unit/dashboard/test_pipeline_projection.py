"""Pipeline display is a projection, not a second task-state machine."""

import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from dashboard import pipeline_status
from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import project
from dispatcher import pipeline_observation as observation
from dispatcher.scheduler import (
    _ensure_superseded_worker_stop_table,
    _handle_packaging_failure,
)
from dispatcher.worktree import _handle_precommit_failure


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
            "awaiting_packaging",
            "Awaiting packaging",
            None,
        ),
        (
            "packaging",
            "running",
            {"last_precommit_error": "raw failure"},
            False,
            True,
            "packaging_active",
            "Packaging in progress",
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
        (
            "blocked",
            "blocked",
            {},
            False,
            False,
            "human_gate",
            "Human action required",
            None,
        ),
        (
            "blocked",
            "blocked",
            {"blocked_reason_type": "changes-requested"},
            False,
            False,
            "check_pr",
            "Check PR",
            None,
        ),
        (
            "awaiting_merge",
            "blocked",
            {"blocked_reason_type": "approved"},
            False,
            False,
            "check_pr",
            "Check PR",
            None,
        ),
        (
            "blocked",
            "blocked",
            {"blocked_reason_type": "changes-requested", "operator_pr_hold": True},
            False,
            False,
            "human_gate",
            "Human action required",
            None,
        ),
        (
            "blocked",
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
    result = project(task, 100, worker=worker, packaging=packaging)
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
    if stage == "packaging":
        assert result["reason"] is None
    assert "raw failure" not in str(result)


def test_fixed_blocker_reason_and_dependency_precedence():
    task = dict(
        stage="blocked",
        status="blocked",
        blocking_parent_count=2,
        metadata={"blocked_reason_type": "human-gate", "conflict_retries": 1},
        blocked_reason="Resolve the conflict before publishing.",
    )
    status = project(task, 100)
    assert status["key"] == "human_gate"
    assert status["reason"] == "This task is parked for human attention."
    assert status["next_action"] == "Inspect the task activity."
    task["blocked_reason"] = "password=private-value"
    assert "private-value" not in str(project(task, 100))
    task.update(stage="building", status="todo")
    assert project(task, 100)["key"] == "dependencies"


@pytest.mark.parametrize(
    "metadata,key,reason",
    [
        pytest.param(
            {"blocked_reason_type": "stuck", "precommit_retries": 4},
            "blocked",
            "The task could not proceed.",
            id="precommit-exhausted",
        ),
        pytest.param(
            {"blocked_reason_type": "stuck", "permanently_blocked": True},
            "blocked",
            "The task could not proceed.",
            id="packaging-exhausted",
        ),
        pytest.param(
            {"blocked_reason_type": "human-gate", "review_cap_reached": True},
            "human_gate",
            "This task is parked for human attention.",
            id="review-cap",
        ),
    ],
)
def test_blocked_diagnosis_status_matrix(metadata, key, reason):
    task = dict(
        stage="blocked",
        status="blocked",
        assignee="human",
        pr_url="https://github.com/org/repo/pull/1",
        metadata=metadata,
    )
    result = project(task, 100)
    assert (result["key"], result["reason"], result["next_action"]) == (
        key,
        reason,
        "Inspect the task activity.",
    )


@pytest.mark.parametrize("pending", [True, {"phase": "stopping"}])
def test_packaging_handoff_takes_precedence_over_live_attempt(pending):
    task = dict(
        stage="packaging",
        status="running",
        workspace_path="/checkout",
        pr_url="https://github.com/org/repo/pull/2",
        metadata={
            "reviewer_handoff_pending": pending,
        },
    )
    assert project(task, 100, packaging=True)["label"] == "Reviewer handoff pending"


def _open_pr(url, **overrides):
    return {
        "url": url,
        "id": "PR_example",
        "headRefOid": "a" * 40,
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        **overrides,
    }


@pytest.mark.parametrize(
    "queue_pending, github, head_approved, key, label",
    [
        (False, {}, True, "waiting_for_merge", "Waiting for Merge"),
        (True, {}, True, "github_queue", "Queued for GitHub merge"),
        (
            None,
            {"reviewDecision": "CHANGES_REQUESTED"},
            False,
            "merge_blocked",
            "GitHub merge blocked",
        ),
        (False, {}, False, "check_pr", "Check PR"),
    ],
)
def test_pr_projection_expires_and_fences_audit(
    initialized_db, monkeypatch, queue_pending, github, head_approved, key, label
):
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
        with monkeypatch.context() as poll_clock:
            poll_clock.setattr(observation.time, "time", lambda: 100)
            fact = observation.pr_observation(
                row,
                tasks[0]["metadata"],
                _open_pr(row["pr_url"], **github),
                head_approved=head_approved,
                probe_queue=lambda: queue_pending,
            )
        observation.publish_pr_observation("park", initialized_db, fence, fact)

        def at(now):
            monkeypatch.setattr(pipeline_status, "time", lambda: now)
            facts = pipeline_status.read_facts(conn.cursor(), tasks, initialized_db)
            pipeline_status.apply_status(tasks, facts, initialized_db)
            status = tasks[0]["pipeline_status"]
            return status["key"], status["label"], status["valid_until"]

        neutral = ("check_pr", "Check PR", None)
        assert at(189) == (key, label, 190 if key != "check_pr" else None)
        assert at(190) == neutral
        conn.executescript("""
            INSERT INTO tasks (id, title, status, created_at, updated_at)
            VALUES ('parent', 'Blocking task', 'todo', 1, 1);
            INSERT INTO task_links (parent_id, child_id, link_type, created_at)
            VALUES ('parent', 'park', 'blocks', 1);
        """)
        assert at(189) == ("dependencies", "Waiting on dependencies", None)
        conn.executescript("UPDATE tasks SET status = 'done' WHERE id = 'parent';")
        assert at(189) == (key, label, 190 if key != "check_pr" else None)
        conn.executescript(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES ('park', 'user', 'comment', 100);"
        )
        assert at(189) == neutral


def _read_task_pipeline_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    facts = pipeline_status.read_facts(conn.cursor(), tasks, db_path)
    pipeline_status.apply_status(tasks, facts, db_path)
    return task["pipeline_status"]


@pytest.mark.parametrize(
    "reason,drained,explanation",
    [
        (
            "native_previous_boot",
            0,
            "This execution was bound to a previous host boot. The reboot does not confirm that it drained.",
        ),
        (
            "native_packaged_binding_lost",
            1,
            "The package is preserved, but its original execution cgroup is missing or was replaced.",
        ),
        ("private broker diagnostic", 0, None),
    ],
)
def test_native_held_dashboard_status(
    initialized_db, api_client, default_board, reason, drained, explanation
):
    metadata = json.dumps({"blocked_reason_type": "human-gate"})
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at) VALUES (?, ?, 'Held', 'blocked', 'human', ?, 1, 1)",
            [(task_id, default_board, metadata) for task_id in ("native", "legacy")],
        )
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, drained, reason, created_at) "
            "VALUES ('native', ?, '/private/workspace', '/private/state', '/private/cgroup', "
            "'private-incarnation', 1, '[]', '[]', 'held', ?, ?, 1)",
            (default_board, drained, reason),
        )

    url = "/api/plugins/zerofactory/tasks"
    board_tasks = {
        task["id"]: task
        for task in api_client.get(url).raise_for_status().json()["tasks"]
    }
    detail = api_client.get(f"{url}/native").raise_for_status().json()["task"]
    expected = {
        "key": "native_held",
        "label": "Native execution held",
        "reason": explanation,
        "next_action": (
            "Review the preserved evidence. Do not resume or retry this job."
            if explanation
            else None
        ),
        "activity": None,
        "active_session_id": None,
        "valid_until": None,
    }
    assert board_tasks["legacy"]["pipeline_status"]["key"] == "human_gate"
    for task in (board_tasks["native"], detail):
        assert task["pipeline_status"] == expected
        assert not {
            "native_reason",
            "native_phase",
            "_native_phase",
            "drained",
            "runner_start_lock",
        }.intersection(task)
        serialized = json.dumps(task)
        assert all(
            private not in serialized
            for private in (reason, "private-incarnation", "/private/")
        )


@pytest.mark.parametrize(
    "status,assignee,metadata,pending_key,pending_label",
    [
        pytest.param(
            "todo",
            "zf-reviewer",
            {"reviewer_orphan_recovered": True},
            "verdict_pending",
            "Waiting for PR verdict",
            id="recovered-reviewer",
        ),
        pytest.param(
            "running",
            "zf-builder",
            {"awaiting_pr": True, "reviewer_handoff_pending": True},
            "reviewer_handoff",
            "Reviewer handoff pending",
            id="pending-handoff",
        ),
        pytest.param(
            "blocked",
            "human",
            {"blocked_reason_type": "approved"},
            "check_pr",
            "Check PR",
            id="approved-park",
        ),
        pytest.param(
            "blocked",
            "zf-builder",
            {"blocked_reason_type": "changes-requested"},
            "check_pr",
            "Check PR",
            id="changes-requested",
        ),
    ],
)
def test_pr_link_patch_pauses_and_restores_pr_projection(
    initialized_db, api_client, status, assignee, metadata, pending_key, pending_label
):
    original_pr = "https://github.com/org/repo/pull/1"
    replacement_pr = "https://github.com/org/repo/pull/2/files?diff=split"
    endpoint = "/api/plugins/zerofactory/tasks/task"
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, metadata, "
                "created_at, updated_at) VALUES ('task', 'Pending review', ?, ?, ?, ?, 1, 1)",
                (status, assignee, original_pr, json.dumps(metadata)),
            )

        linked = _read_task_pipeline_status(conn, initialized_db)
        assert (linked["key"], linked["label"]) == (pending_key, pending_label)
        missing = {
            "key": "pr_link_missing",
            "label": "PR link missing",
            "reason": None,
            "next_action": "Restore the PR link on this task.",
            "activity": None,
            "active_session_id": None,
            "valid_until": None,
        }
        invalid = {**missing, "key": "pr_link_invalid", "label": "PR link invalid"}
        for pr_url, expected in (
            ("https://github.com/org/repo/issues/2", invalid),
            (" \t ", missing),
            ("", missing),
            (replacement_pr, linked),
        ):
            response = api_client.patch(endpoint, json={"pr_url": pr_url})
            assert response.status_code == 200, response.text
            row = conn.execute(
                "SELECT status, pr_url, metadata FROM tasks WHERE id = 'task'"
            ).fetchone()
            assert (row["status"], row["pr_url"]) == (status, pr_url)
            saved_metadata = json.loads(row["metadata"])
            assert all(saved_metadata[key] == value for key, value in metadata.items())
            assert _read_task_pipeline_status(conn, initialized_db) == expected


@pytest.mark.parametrize(
    "metadata",
    [{"worker_teardown_unconfirmed": True}, {"pending_precommit_failure": {}}],
    ids=["unconfirmed-stop", "deferred-gate-retry"],
)
def test_unconfirmed_worker_teardown_explains_awaiting_packaging(metadata):
    status = project(
        {
            "stage": "packaging",
            "status": "running",
            "metadata": {"awaiting_pr": True, **metadata},
        },
        100,
    )
    assert (
        status["key"],
        status["label"],
        status["reason"],
        status["next_action"],
    ) == (
        "awaiting_packaging",
        "Awaiting packaging",
        "The worker stop or transition is unconfirmed.",
        "Inspect the task activity.",
    )


def test_precommit_failure_does_not_identify_queued_or_active_builder(
    initialized_db, monkeypatch
):
    monkeypatch.setenv("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "4")
    # Exercise display for a confirmed builder without spawning a process.
    monkeypatch.setattr(
        pipeline_status, "worker_active", lambda task, _: task["status"] == "running"
    )
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
            "VALUES ('task', 'Build', 'running', 'zf-builder', '{\"awaiting_pr\":true}', 99, 99)"
        )
        _handle_precommit_failure(conn.cursor(), "task", "", "Lint failed", 100)
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == (
            "building_queued",
            "Queued for implementation",
            None,
        )

        conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = 123, started_at = 101 "
            "WHERE id = 'task'"
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES ('task', 'dispatcher', 'start', ?, 101)",
            ("Agent zf-builder dispatched to work on task (PID: 123, Session: one)",),
        )
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == (
            "building_active",
            "Implementing",
            None,
        )


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize(
    "prior_audit", [True, False], ids=["retained-audit", "no-audit"]
)
def test_live_packaging_uses_latest_same_task_audit(initialized_db, prior_audit):
    activity_sql = (
        "INSERT INTO task_activity (task_id, actor, action, created_at) "
        "VALUES (?, 'user', 'update', ?)"
    )
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, metadata, "
                "created_at, updated_at) "
                "VALUES ('task', 'Packaging', 'running', 'zf-builder', "
                "'{\"awaiting_pr\":true}', 1, 1), "
                "('other', 'Unrelated', 'todo', 'zf-builder', '{}', 1, 1)"
            )
            if prior_audit:
                conn.execute(activity_sql, ("task", 2))
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone()
        finish = observation.begin_packaging(row, initialized_db, conn)
        assert finish is not None
        try:
            assert (
                _read_task_pipeline_status(conn, initialized_db)["key"]
                == "packaging_active"
            )
            for unrelated_count in (511, 1):
                with conn:
                    conn.executemany(activity_sql, [("other", 3)] * unrelated_count)
                assert (
                    _read_task_pipeline_status(conn, initialized_db)["key"]
                    == "packaging_active"
                )

            with conn:
                # A newer audit ID invalidates the attempt even with an older
                # timestamp and another full tail of unrelated events.
                conn.execute(activity_sql, ("task", 1))
                conn.executemany(activity_sql, [("other", 3)] * 512)
            assert (
                _read_task_pipeline_status(conn, initialized_db)["key"]
                == "awaiting_packaging"
            )
        finally:
            finish()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize(
    "retain_newer_audit", [False, True], ids=["trailing", "interior"]
)
def test_recoverable_packaging_retry_requires_current_proof(
    initialized_db, api_client, monkeypatch, retain_newer_audit
):
    retry_at = 1_700_000_000
    rolled_back_at = retry_at - 2 * 86400
    original_pr = "https://github.com/org/repo/pull/1"
    replacement_pr = "https://github.com/org/repo/pull/2"
    endpoint = "/api/plugins/zerofactory/tasks/task"
    monkeypatch.setattr(pipeline_status, "time", lambda: retry_at)
    expected = {
        "key": "awaiting_packaging",
        "label": "Awaiting packaging",
        "reason": None,
        "next_action": None,
        "activity": None,
        "active_session_id": None,
        "valid_until": None,
    }
    queued = {
        **expected,
        "key": "packaging_retry",
        "label": "Packaging retry queued",
    }
    active = {
        **expected,
        "key": "packaging_active",
        "label": "Packaging in progress",
        "activity": "dispatcher",
        "valid_until": retry_at + pipeline_status.RUNTIME_TTL,
        "observed_at": retry_at,
    }
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, workspace_path, pr_url, "
            "metadata, created_at, updated_at) "
            "VALUES ('task', 'Packaging', 'running', 'zf-builder', '/checkout', ?, "
            '\'{"awaiting_pr":true,"last_packaging_error":"old error"}\', ?, ?)',
            (original_pr, retry_at - 1, retry_at - 1),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, created_at, updated_at) "
            "VALUES ('other', 'Unrelated', 'todo', ?, ?)",
            (retry_at, retry_at),
        )

        def append_retained_audit(count=1):
            with conn:
                conn.executemany(
                    "INSERT INTO task_activity (task_id, actor, action, created_at) "
                    "VALUES ('other', 'user', 'update', ?)",
                    [(retry_at,)] * count,
                )

        task_sql = "SELECT * FROM tasks WHERE id = 'task'"
        row = conn.execute(task_sql).fetchone()
        assert _read_task_pipeline_status(conn, initialized_db) == expected
        _handle_packaging_failure(
            conn.cursor(), row, "git push failed", retry_at, json.loads(row["metadata"])
        )
        conn.commit()
        retry_row = row_to_dict(conn.execute(task_sql).fetchone())
        assert retry_row["metadata"]["last_packaging_error"] == "git push failed"
        assert _read_task_pipeline_status(conn, initialized_db) == queued
        audit_sql = (
            "SELECT actor, action, details, created_at FROM task_activity "
            "WHERE task_id = 'task' ORDER BY id"
        )
        retry_audit = [tuple(row) for row in conn.execute(audit_sql)]
        assert retry_audit == [
            (
                "dispatcher",
                "pipeline_packaging_retry",
                observation.digest(retry_row),
                retry_at,
            )
        ]
        append_retained_audit(512)
        assert _read_task_pipeline_status(conn, initialized_db) == queued

        # A stale digest is insufficient even with no newer audit or gap.
        conn.execute("SAVEPOINT stale_retry")
        conn.execute("UPDATE tasks SET pr_url = ? WHERE id = 'task'", (replacement_pr,))
        assert _read_task_pipeline_status(conn, initialized_db) == expected
        conn.execute("ROLLBACK TO stale_retry")
        conn.execute("RELEASE stale_retry")

        finish = observation.begin_packaging(retry_row, initialized_db, conn)
        assert finish is not None
        try:
            assert _read_task_pipeline_status(conn, initialized_db) == active
            with conn:
                conn.execute(
                    "INSERT INTO task_activity (task_id, actor, action, created_at) "
                    "VALUES ('task', 'user', 'comment', ?)",
                    (rolled_back_at,),
                )
            assert _read_task_pipeline_status(conn, initialized_db) == expected
            # PATCH saves the restored task timestamp before sampling the clock
            # again for the audit. The newer comment and ownership audits are
            # eligible for retention while the original attempt holds its lock.
            with monkeypatch.context() as rollback:
                rollback.setattr(
                    "dashboard.routes.tasks.time",
                    SimpleNamespace(time=lambda: retry_at),
                )
                rollback.setattr(
                    "dashboard.db.time", SimpleNamespace(time=lambda: rolled_back_at)
                )
                for pr_url in (replacement_pr, original_pr):
                    response = api_client.patch(endpoint, json={"pr_url": pr_url})
                    assert response.status_code == 200, response.text
                    assert _read_task_pipeline_status(conn, initialized_db) == expected

            replayed_row = row_to_dict(conn.execute(task_sql).fetchone())
            assert observation.digest(replayed_row) == observation.digest(retry_row)
            updates = [
                tuple(row)
                for row in conn.execute(audit_sql)
                if row["action"] == "update"
            ]
            assert len(updates) == 2
            assert all(
                actor == "user"
                and action == "update"
                and "checkout ownership changed" in details
                and at == rolled_back_at
                for actor, action, details, at in updates
            )
            if retain_newer_audit:
                append_retained_audit()
            with conn, monkeypatch.context() as retention:
                retention.setattr("dashboard.db.time.time", lambda: retry_at + 1)
                assert prune_old_activity(conn, retention_days=1, vacuum=False) == 3
            assert [tuple(row) for row in conn.execute(audit_sql)] == retry_audit
            assert _read_task_pipeline_status(conn, initialized_db) == expected
        finally:
            finish()

        if not retain_newer_audit:
            finish = observation.begin_packaging(replayed_row, initialized_db, conn)
            assert finish is not None
            try:
                # The new lock has the same retained MAX(id), so it cannot
                # establish whether it was published before the missing tail.
                assert _read_task_pipeline_status(conn, initialized_db) == expected
            finally:
                finish()
            append_retained_audit()

        finish = observation.begin_packaging(replayed_row, initialized_db, conn)
        assert finish is not None
        try:
            assert _read_task_pipeline_status(conn, initialized_db) == active
        finally:
            finish()
        assert _read_task_pipeline_status(conn, initialized_db) == expected


def test_blocked_checkout_patch_cannot_revive_dispatcher_diagnosis_after_prune(
    initialized_db, api_client, monkeypatch
):
    parked_at = 1_700_000_000
    rolled_back_at = parked_at - 2 * 86400
    original_pr = "https://github.com/org/repo/pull/1"
    replacement_pr = "https://github.com/org/repo/pull/2"
    diagnostic = "Merge conflict resolution exceeded 3 attempts in: file.py"
    metadata = {"blocked_reason_type": "stuck", "conflict_retries": 4}
    expected = ("blocked", "Blocked", "The task could not proceed.")
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, branch_name, "
                "metadata, blocked_reason, created_at, updated_at) "
                "VALUES ('task', 'Parked task', 'blocked', 'human', ?, 'original', ?, ?, ?, ?)",
                (original_pr, json.dumps(metadata), diagnostic, parked_at, parked_at),
            )
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES ('task', 'dispatcher', 'pr_conflict_failed', ?, ?)",
                (diagnostic, parked_at),
            )
        audit_sql = (
            "SELECT action, details, created_at FROM task_activity "
            "WHERE task_id = 'task' ORDER BY id"
        )

        with monkeypatch.context() as rollback:
            rollback.setattr("dashboard.routes.tasks.time.time", lambda: rolled_back_at)
            response = api_client.patch(
                "/api/plugins/zerofactory/tasks/task",
                json={"branch_name": "replacement", "pr_url": replacement_pr},
            )
        assert response.status_code == 200, response.text
        task = conn.execute(
            "SELECT blocked_reason, branch_name, pr_url FROM tasks WHERE id = 'task'"
        ).fetchone()
        assert tuple(task) == (diagnostic, "replacement", replacement_pr)
        _, (action, details, created_at) = conn.execute(audit_sql)
        assert (action, created_at) == ("update", rolled_back_at)
        assert "checkout ownership changed" in details
        status = _read_task_pipeline_status(conn, initialized_db)
        assert (status["key"], status["label"], status["reason"]) == expected

        with monkeypatch.context() as retention:
            retention.setattr("dashboard.db.time.time", lambda: parked_at + 1)
            assert prune_old_activity(conn, retention_days=1, vacuum=False) == 1
        assert [tuple(row) for row in conn.execute(audit_sql)] == [
            ("pr_conflict_failed", diagnostic, parked_at)
        ]
        assert _read_task_pipeline_status(conn, initialized_db) == status


@pytest.mark.parametrize("reason", ["approved", "changes-requested"])
def test_blocked_review_move_then_relink_projects_no_verdict(
    initialized_db, api_client, monkeypatch, reason
):
    parked_at = 1_700_000_000
    rolled_back_at = parked_at - 2 * 86400
    original_pr = "https://github.com/example/repo/pull/1"
    replacement_pr = "https://github.com/example/repo/pull/2"
    endpoint = "/api/plugins/zerofactory/tasks/task"
    monkeypatch.setattr(pipeline_status, "time", lambda: parked_at + 1)

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, created_at, updated_at) "
                "VALUES ('task', 'Review park', 'todo', 'zf-reviewer', ?, ?, ?)",
                (original_pr, parked_at - 1, parked_at - 1),
            )
        with monkeypatch.context() as park_clock:
            park_clock.setattr("dashboard.routes.tasks.time.time", lambda: parked_at)
            moved = api_client.post(
                endpoint + "/move",
                json={"status": "blocked", "assignee": "human", "reason": reason},
            )
        assert moved.status_code == 200, moved.text
        task_sql = "SELECT * FROM tasks WHERE id = 'task'"
        parked = conn.execute(task_sql).fetchone()
        assert (parked["status"], parked["assignee"], parked["blocked_reason"]) == (
            "blocked",
            "human" if reason == "approved" else "zf-builder",
            reason,
        )
        metadata = json.loads(parked["metadata"])
        assert metadata["blocked_reason_type"] == reason

        neutral = {
            "key": "check_pr",
            "label": "Check PR",
            "reason": None,
            "next_action": "Check the PR on GitHub.",
            "activity": None,
            "active_session_id": None,
            "valid_until": None,
        }
        assert _read_task_pipeline_status(conn, initialized_db) == neutral
        if reason == "approved":
            with monkeypatch.context() as poll_clock:
                poll_clock.setattr(observation.time, "time", lambda: parked_at)
                fact = observation.pr_observation(
                    parked,
                    metadata,
                    _open_pr(original_pr),
                    head_approved=True,
                    probe_queue=lambda: False,
                )
            fence = observation.begin_pr_observation(parked, initialized_db)
            assert fence is not None
            observation.publish_pr_observation("task", initialized_db, fence, fact)
            assert (
                _read_task_pipeline_status(conn, initialized_db)["key"]
                == "waiting_for_merge"
            )

        audit_sql = (
            "SELECT action, details, created_at FROM task_activity "
            "WHERE task_id = 'task' ORDER BY id"
        )
        park_audits = [tuple(row) for row in conn.execute(audit_sql)]
        assert ("blocked", reason, parked_at) in park_audits
        with monkeypatch.context() as rollback:
            rollback.setattr(
                "dashboard.routes.tasks.time", SimpleNamespace(time=lambda: parked_at)
            )
            rollback.setattr(
                "dashboard.db.time", SimpleNamespace(time=lambda: rolled_back_at)
            )
            relinked = api_client.patch(endpoint, json={"pr_url": replacement_pr})
        assert relinked.status_code == 200, relinked.text
        current = conn.execute(task_sql).fetchone()
        assert (current["status"], current["blocked_reason"], current["pr_url"]) == (
            "blocked",
            reason,
            replacement_pr,
        )
        assert json.loads(current["metadata"])["blocked_reason_type"] == reason
        audits = [tuple(row) for row in conn.execute(audit_sql)]
        [(action, details, at)] = audits[len(park_audits) :]
        assert action == "update"
        assert "checkout ownership changed" in details
        assert at == rolled_back_at
        assert _read_task_pipeline_status(conn, initialized_db) == neutral

        with monkeypatch.context() as rollback:
            rollback.setattr(
                "dashboard.routes.tasks.time", SimpleNamespace(time=lambda: parked_at)
            )
            rollback.setattr(
                "dashboard.db.time", SimpleNamespace(time=lambda: rolled_back_at)
            )
            restored = api_client.patch(endpoint, json={"pr_url": original_pr})
        assert restored.status_code == 200, restored.text
        restored_row = conn.execute(task_sql).fetchone()
        assert observation.digest(restored_row) == observation.digest(parked)
        assert _read_task_pipeline_status(conn, initialized_db) == neutral
        with conn, monkeypatch.context() as retention:
            retention.setattr("dashboard.db.time.time", lambda: parked_at + 1)
            assert prune_old_activity(conn, retention_days=1, vacuum=False) == 2
        assert [tuple(row) for row in conn.execute(audit_sql)] == park_audits
        assert _read_task_pipeline_status(conn, initialized_db) == neutral
