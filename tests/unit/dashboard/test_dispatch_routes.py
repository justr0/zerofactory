"""Unit tests for dashboard dispatcher start/stop and setup status routes."""

from __future__ import annotations

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_client() -> TestClient:
    from dashboard.plugin_api import router

    app = FastAPI()
    app.include_router(router, prefix="/api/plugins/zerofactory")
    return TestClient(app)


def test_dispatch_start_rejects_when_profiles_missing(tmp_path, monkeypatch):
    import profile_manager
    from dispatcher import scheduler as sched

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "zf.db"))
    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )

    started_calls = []
    monkeypatch.setattr(
        sched, "start_background_dispatcher", lambda: started_calls.append(True) or True
    )

    client = _make_client()
    resp = client.post("/api/plugins/zerofactory/dispatch/start")
    assert resp.status_code == 400
    assert "hermes zerofactory setup" in resp.json()["detail"]
    assert started_calls == []


def test_dispatch_start_and_stop_lifecycle(tmp_path, monkeypatch):
    import profile_manager
    from dashboard.routes import cron as cron_routes
    from dispatcher import scheduler as sched

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "zf.db"))
    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    monkeypatch.setattr(cron_routes, "ensure_builtin_cron_jobs", lambda: None)
    monkeypatch.setattr(sched, "run_dispatch_cycle", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(sched, "is_worker_or_child_process", lambda: False)

    profile_manager.ensure_zf_profiles()

    client = _make_client()
    try:
        # Initially stopped
        status_before = client.get("/api/plugins/zerofactory/setup/status").json()
        assert status_before["dispatcher_running"] is False
        assert status_before["dispatcher_in_process"] is False

        # Start from UI endpoint
        start_resp = client.post("/api/plugins/zerofactory/dispatch/start")
        assert start_resp.status_code == 200
        start_data = start_resp.json()
        assert start_data["ok"] is True
        assert start_data["started"] is True
        assert start_data["dispatcher_running"] is True
        assert start_data["dispatcher_in_process"] is True

        # Setup status reflects in-process running dispatcher
        status_running = client.get("/api/plugins/zerofactory/setup/status").json()
        assert status_running["dispatcher_running"] is True
        assert status_running["dispatcher_in_process"] is True

        # Second start is idempotent
        start_again = client.post("/api/plugins/zerofactory/dispatch/start").json()
        assert start_again["ok"] is True
        assert start_again["started"] is False

        # Stop from UI endpoint
        stop_resp = client.post("/api/plugins/zerofactory/dispatch/stop")
        assert stop_resp.status_code == 200
        stop_data = stop_resp.json()
        assert stop_data["ok"] is True
        assert stop_data["stopped"] is True
        assert stop_data["dispatcher_running"] is False

        # Setup status reflects stopped dispatcher
        status_after = client.get("/api/plugins/zerofactory/setup/status").json()
        assert status_after["dispatcher_running"] is False
        assert status_after["dispatcher_in_process"] is False
    finally:
        sched.stop_background_dispatcher()
def test_single_task_reap_reports_deferred_worker_stop(tmp_path, monkeypatch):
    import dispatcher
    from dashboard.routes import dispatch as dispatch_routes

    task_id = "t-still-running"
    monkeypatch.setattr(dispatch_routes, "get_db_path", lambda: tmp_path / "zf.db")
    monkeypatch.setattr(
        dispatcher,
        "reap_stuck_tasks",
        lambda **kwargs: {
            "ok": True,
            "reaped_tasks": [],
            "deferred_tasks": [
                {"id": task_id, "reason": "Stop marker store unavailable; task remains running"}
            ],
        },
    )

    response = _make_client().post(
        f"/api/plugins/zerofactory/tasks/{task_id}/reap"
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "status": "deferred",
        "task_id": task_id,
        "reason": "Stop marker store unavailable; task remains running",
    }


def _seed_running_worker_task(
    board_slug: str, task_id: str, worker_execution_id: str, assignee: str = "zf-builder"
) -> None:
    import json

    from dashboard.db import get_db_conn

    metadata = json.dumps(
        {"worker_pid": 4242, "worker_execution_id": worker_execution_id}
    )
    with get_db_conn() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                id, board_slug, title, status, assignee, metadata,
                created_at, updated_at
            ) VALUES (?, ?, 'Worker report', 'running', ?, ?, 1, 1)
            """,
            (task_id, board_slug, assignee, metadata),
        )
        conn.commit()


@pytest.mark.parametrize("current_execution", [True, False], ids=["current", "stale"])
def test_move_route_validates_explicit_worker_id_without_session_token(
    api_client, default_board, monkeypatch, current_execution
):
    import json
    import uuid
    from unittest.mock import MagicMock

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-explicit-worker-id-{uuid.uuid4().hex}"
    stored_execution_id = uuid.uuid4().hex
    execution_id = stored_execution_id if current_execution else uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, stored_execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    resolve_execution = MagicMock(
        wraps=tasks_routes.resolve_worker_execution_id
    )
    transition = MagicMock()
    monkeypatch.setattr(
        tasks_routes, "resolve_worker_execution_id", resolve_execution
    )
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-builder",
            "reason": "changes-requested",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    resolve_execution.assert_called_once_with(execution_id, actor="zf-builder")
    body = response.json()
    if current_execution:
        assert body["status"] == "blocked"
        transition.assert_called_once()
        assert transition.call_args.kwargs["worker_execution_id"] == execution_id
        assert transition.call_args.kwargs["operator_action"] is False
        return

    assert body["ignored"] is True
    assert body["status"] == "running"
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, blocked_reason FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        blocked_events = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'blocked'",
            (task_id,),
        ).fetchone()[0]
    assert row["status"] == "running"
    assert row["blocked_reason"] is None
    assert blocked_events == 0
    assert json.loads(row["metadata"])["worker_execution_id"] == stored_execution_id



def test_move_route_classifies_profile_actor_as_operator(api_client, default_board, monkeypatch):
    import uuid
    from unittest.mock import MagicMock

    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-profile-operator-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    transition = MagicMock()
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "blocked", "actor": "ro"},
    )

    assert response.status_code == 200, response.text
    transition.assert_called_once()
    assert transition.call_args.kwargs["actor"] == "ro"
    assert transition.call_args.kwargs["operator_action"] is True



@pytest.mark.parametrize("actor", ["system", "dispatcher"])
def test_move_route_keeps_reserved_actor_on_automated_legality_path(
    api_client, default_board, monkeypatch, actor
):
    import uuid
    from unittest.mock import MagicMock

    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-reserved-actor-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, uuid.uuid4().hex)
    transition = MagicMock()
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "blocked", "actor": actor},
    )

    assert response.status_code == 200, response.text
    transition.assert_called_once()
    assert transition.call_args.kwargs["operator_action"] is False
    assert transition.call_args.kwargs["expected_assignee"] == "zf-builder"


def test_move_fallback_records_exact_block_reason_history(
    api_client, default_board, monkeypatch
):
    import json
    from types import SimpleNamespace

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    monkeypatch.setattr(tasks_routes, "transition_task", None)
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    task_id = "task-fallback-block-history"
    move_url = f"/api/plugins/zerofactory/tasks/{task_id}/move"
    first_at = now = 1_800_000_000
    monkeypatch.setattr(tasks_routes, "time", SimpleNamespace(time=lambda: now))
    first_reason = "First reason\nwith trailing space "
    changes = (
        ("operator-a", first_reason),
        ("operator-b", None),
        ("zf-orchestrator", ""),
        ("zf-orchestrator", first_reason),
        ("operator-b", first_reason),
    )
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, created_at, updated_at) "
            "VALUES (?, ?, 'Fallback history', 'todo', 'zf-builder', 1, 1)",
            (task_id, default_board),
        )
        conn.commit()
        task_query = "SELECT * FROM tasks WHERE id = ?"

        for actor, reason in changes:
            payload = {"status": "blocked", "actor": actor}
            if reason is not None:
                payload["reason"] = reason
            response = api_client.post(move_url, json=payload)
            assert response.status_code == 200, response.text
            assert response.json()["outcome"] == "blocked"
            row = conn.execute(task_query, (task_id,)).fetchone()
            assert (row["status"], row["blocked_reason"]) == ("blocked", first_reason)
            metadata = json.loads(row["metadata"])
            assert metadata["blocked_reason"] == first_reason
            assert metadata["blocked_reason_type"] == "human-gate"
            if reason:
                assert row["updated_at"] == now
            now += 1

        response = api_client.post(
            move_url, json={"status": "todo", "actor": "operator-a", "reason": None}
        )
        assert response.status_code == 200, response.text
        row = conn.execute(task_query, (task_id,)).fetchone()
        assert (row["status"], row["blocked_reason"]) == ("todo", None)
        metadata = json.loads(row["metadata"])
        assert not {"blocked_reason", "blocked_reason_type"} & metadata.keys()

        history = conn.execute(
            "SELECT actor, details, created_at FROM task_activity "
            "WHERE task_id = ? AND action = 'blocked' ORDER BY id",
            (task_id,),
        ).fetchall()
    assert [tuple(row) for row in history] == [
        ("operator-a", first_reason, first_at),
        ("zf-orchestrator", first_reason, first_at + 3),
        ("operator-b", first_reason, first_at + 4),
    ]


def test_move_passes_original_row_snapshot_to_stop_helper(
    api_client, default_board, monkeypatch
):
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-stop-snapshot-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, uuid.uuid4().hex)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    expected_snapshot = {
        key: row[key]
        for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
    }
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    stop_worker.assert_called_once()
    assert (
        stop_worker.call_args.kwargs["worker_teardown_snapshot"] == expected_snapshot
    )
    transition.assert_called_once()
    assert (
        transition.call_args.kwargs["worker_teardown_snapshot"] == expected_snapshot
    )
    assert (
        transition.call_args.kwargs["expected_assignee"] == "zf-builder"
    )

def test_move_does_not_use_unrelated_quarantine_for_unconfirmed_stop(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-unconfirmed-stop-quarantine-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, "worker-execution")
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata.pop("worker_execution_id", None)
        metadata.update(
            {
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
                "pr_number": 314,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', metadata = ?, pr_url = ? "
            "WHERE id = ?",
            (
                json.dumps(metadata),
                "https://github.com/example/repo/pull/314",
                task_id,
            ),
        )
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
            "VALUES (?, ?, ?, ?, 1)",
            (task_id, "unrelated-execution", 4243, json.dumps({"pid": 4243})),
        )
        conn.commit()

    stop_worker = MagicMock(return_value=True)
    resolve_quarantine = MagicMock(
        return_value=(4243, {"pid": 4243}, "unrelated-execution")
    )
    transition = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(
        process_manager, "resolve_quarantined_worker_stop", resolve_quarantine
    )
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", MagicMock())
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "user"},
    )

    assert response.status_code == 409, response.text
    result = response.json()
    assert result["ok"] is False
    assert result["outcome"] == "unconfirmed"
    stop_worker.assert_not_called()
    resolve_quarantine.assert_not_called()
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, pr_url FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        quarantine_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row["metadata"])
    assert row["status"] == "blocked"
    assert row["pr_url"] == "https://github.com/example/repo/pull/314"
    assert saved["reviewer_handoff_pending"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["worker_teardown_unconfirmed"] is True
    assert quarantine_count == 1


@pytest.mark.parametrize("route", ["stop", "move"])
@pytest.mark.parametrize("quarantine_conflict", ["exact", "pid", "identity"])
def test_pending_stop_requires_exact_quarantine_identity(
    api_client, default_board, monkeypatch, route, quarantine_conflict
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn

    task_id = f"task-pending-stop-identity-{uuid.uuid4().hex}"
    execution_id = f"execution-{uuid.uuid4().hex}"
    pending_pid = 4242
    pending_identity = {"pid": pending_pid, "start_time": 10}
    quarantine_pid = pending_pid
    quarantine_identity = dict(pending_identity)
    if quarantine_conflict == "pid":
        quarantine_pid += 1
        quarantine_identity["pid"] = quarantine_pid
    elif quarantine_conflict == "identity":
        quarantine_identity["start_time"] += 1

    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata.pop("worker_execution_id", None)
        metadata.update(
            {
                "superseded_worker_stop_pending": {
                    "pid": pending_pid,
                    "identity": pending_identity,
                    "worker_execution_id": execution_id,
                    "assignee": "zf-builder",
                },
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', worker_pid = NULL, metadata = ? "
            "WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS superseded_worker_stops ("
            "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
            "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
            "created_at INTEGER NOT NULL, board_slug TEXT, "
            "state TEXT NOT NULL DEFAULT 'quarantined', "
            "PRIMARY KEY (task_id, worker_execution_id))"
        )
        conn.execute(
            "INSERT INTO superseded_worker_stops "
            "(task_id, worker_execution_id, pid, identity, assignee, "
            "created_at, board_slug, state) "
            "VALUES (?, ?, ?, ?, 'zf-builder', 1, ?, 'quarantined')",
            (
                task_id,
                execution_id,
                quarantine_pid,
                json.dumps(quarantine_identity),
                default_board,
            ),
        )
        conn.commit()

    stop_worker = MagicMock(return_value=True)
    cleanup_worker = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(
        process_manager,
        "resolve_quarantined_worker_stop",
        MagicMock(
            return_value=(quarantine_pid, quarantine_identity, execution_id)
        ),
    )
    monkeypatch.setattr(
        process_manager, "cleanup_stopped_task_worker", cleanup_worker
    )

    if route == "stop":
        response = api_client.post(
            f"/api/plugins/zerofactory/tasks/{task_id}/stop"
        )
    else:
        response = api_client.post(
            f"/api/plugins/zerofactory/tasks/{task_id}/move",
            json={"status": "todo", "actor": "user"},
        )

    exact_match = quarantine_conflict == "exact"
    if route == "move" and not exact_match:
        assert response.status_code == 409, response.text
    else:
        assert response.status_code == 200, response.text
    result = response.json()
    assert result["ok"] is exact_match
    if exact_match:
        stop_worker.assert_called_once()
        assert stop_worker.call_args.kwargs["pid"] == pending_pid
        assert stop_worker.call_args.kwargs["identity"] == pending_identity
    else:
        assert result["outcome"] == "unconfirmed"
        stop_worker.assert_not_called()
        cleanup_worker.assert_not_called()

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        quarantine_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row["metadata"])
    if exact_match:
        assert row["status"] == ("blocked" if route == "stop" else "todo")
        assert "superseded_worker_stop_pending" not in saved
        assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
        assert "worker_teardown_unconfirmed" not in saved
        assert quarantine_count == 0
    else:
        assert row["status"] == "blocked"
        assert saved["superseded_worker_stop_pending"] == {
            "pid": pending_pid,
            "identity": pending_identity,
            "worker_execution_id": execution_id,
            "assignee": "zf-builder",
        }
        assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
        assert saved["worker_teardown_unconfirmed"] is True
        assert quarantine_count == 1





def test_manual_move_to_todo_confirms_pending_worker_outcomes(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import state_machine

    task_id = f"task-stop-pending-outcome-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "pending_worker_transition": {
                    "status": "blocked",
                    "worker_execution_id": execution_id,
                },
                "pending_worker_timeout": {
                    "worker_execution_id": execution_id,
                },
                "unrelated_worker_evidence": {"keep": True},
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()
        original = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        expected_snapshot = {
            key: original[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }

    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock(wraps=state_machine.transition_task)
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "todo"
    stop_worker.assert_called_once()
    transition.assert_called_once()
    transition_kwargs = transition.call_args.kwargs
    assert transition_kwargs["worker_execution_id"] == execution_id
    assert transition_kwargs["worker_teardown_done"] is True
    assert transition_kwargs["worker_teardown_snapshot"] == expected_snapshot

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "todo"
    assert saved["unrelated_worker_evidence"] == {"keep": True}
    assert "pending_worker_transition" not in saved
    assert "pending_worker_timeout" not in saved

def test_manual_move_to_todo_clears_confirmed_handoff_stop_flags(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import state_machine

    task_id = f"task-confirmed-handoff-stop-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "worker_process_identity": {"pid": 4242},
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
                "pr_number": 314,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', metadata = ?, pr_url = ? "
            "WHERE id = ?",
            (
                json.dumps(metadata),
                "https://github.com/example/repo/pull/314",
                task_id,
            ),
        )
        conn.commit()
        original = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        expected_snapshot = {
            key: original[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }

    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock(wraps=state_machine.transition_task)
    cleanup = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "todo"
    stop_worker.assert_called_once()
    transition.assert_called_once()
    transition_kwargs = transition.call_args.kwargs
    assert transition_kwargs["worker_teardown_done"] is True
    assert transition_kwargs["worker_teardown_snapshot"] == expected_snapshot

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, pr_url FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "todo"
    assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
    assert "worker_teardown_unconfirmed" not in saved
    assert saved["reviewer_handoff_pending"] is True
    assert saved["pr_number"] == 314
    assert row["pr_url"] == "https://github.com/example/repo/pull/314"
    cleanup.assert_called_once()


def test_builder_done_route_keeps_execution_token_until_worker_detaches(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-builder-done-attached-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert metadata["awaiting_pr"] is True
    assert metadata["worker_pid"] == 4242
    assert metadata["worker_execution_id"] == execution_id


def test_block_route_reports_pending_worker_teardown(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-pending-block-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    endpoint = f"/api/plugins/zerofactory/tasks/{task_id}/move"
    report = {
        "status": "blocked",
        "actor": "zf-builder",
        "reason": "changes-requested",
        "worker_execution_id": execution_id,
    }
    response = api_client.post(endpoint, json=report)
    repeated_response = api_client.post(endpoint, json=report)

    for pending_response in (response, repeated_response):
        assert pending_response.status_code == 200, pending_response.text
        body = pending_response.json()
        assert body["status"] == "running"
        assert body["prev_status"] == "running"
        assert body["outcome"] == "pending"
        assert body["pending_transition"] is True

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert metadata["pending_worker_transition"]["worker_execution_id"] == execution_id


def test_block_route_ignores_worker_report_without_execution_id(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-missing-block-execution-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-builder",
            "reason": "changes-requested",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ignored"] is True
    assert body["outcome"] == "ignored"
    assert body["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert json.loads(row["metadata"])["worker_execution_id"] == execution_id
 
def test_orchestrator_triage_route_persists_execution_bound_pending_transition(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    from dashboard.db import get_db_conn
    from dispatcher import state_machine

    task_id = f"task-orchestrator-triage-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(
        default_board, task_id, execution_id, assignee="zf-orchestrator"
    )
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    terminate = MagicMock()
    monkeypatch.setattr(state_machine, "terminate_task_worker", terminate)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "triage",
            "actor": "zf-orchestrator",
            "assignee": "human",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "running"
    assert result["prev_status"] == "running"
    assert result["outcome"] == "pending"
    assert result["pending_transition"] is True
    terminate.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["assignee"] == "zf-orchestrator"
    assert metadata["worker_pid"] == 4242
    assert metadata["worker_execution_id"] == execution_id
    assert metadata["pending_worker_transition"] == {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": None,
        "worker_execution_id": execution_id,
    }


@pytest.mark.parametrize(
    ("reported_execution_id", "target_assignee"),
    [(None, "human"), ("stale", "human"), ("current", "zf-builder")],
)
def test_orchestrator_triage_route_ignores_unmatched_execution_or_assignee(
    api_client,
    default_board,
    monkeypatch,
    reported_execution_id,
    target_assignee,
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-invalid-orchestrator-triage-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(
        default_board, task_id, execution_id, assignee="zf-orchestrator"
    )
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    report = {
        "status": "triage",
        "actor": "zf-orchestrator",
        "assignee": target_assignee,
    }
    if reported_execution_id is not None:
        report["worker_execution_id"] = (
            execution_id if reported_execution_id == "current" else reported_execution_id
        )

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move", json=report
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["ignored"] is True
    assert result["outcome"] == "ignored"
    assert result["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["assignee"] == "zf-orchestrator"
    assert metadata["worker_execution_id"] == execution_id
    assert "pending_worker_transition" not in metadata


@pytest.mark.parametrize(
    ("status", "outcome_key", "ledger_state", "conflict"),
    [
        ("running", "pending_worker_transition", None, True),
        ("triage", "pending_worker_timeout", None, True),
        ("running", None, "reserved", True),
        ("running", None, "quarantined", True),
        ("running", None, "stopped", True),
        ("blocked", None, None, False),
        ("blocked", "pending_worker_transition", "reserved", False),
    ],
)
def test_recover_serializes_with_current_worker_ownership(
    api_client,
    default_board,
    initialized_db,
    monkeypatch,
    status,
    outcome_key,
    ledger_state,
    conflict,
):
    import json
    import sqlite3
    from contextlib import closing

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    task_id = "zf-recover-pre-attach"
    execution_id = "current-execution"
    evidence_execution_id = execution_id if conflict else "superseded-execution"
    metadata = {"worker_execution_id": execution_id, "precommit_retries": 1}
    if status == "running":
        metadata["spawning_at"] = 1
    if outcome_key:
        metadata[outcome_key] = {
            "worker_execution_id": evidence_execution_id,
            **(
                {"status": "blocked"}
                if outcome_key == "pending_worker_transition"
                else {"pid": 4242}
            ),
        }

    def snapshot(conn):
        return (
            tuple(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            ),
            [tuple(row) for row in conn.execute("SELECT * FROM superseded_worker_stops")],
            conn.execute(
                "SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchone()[0],
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
            ).fetchone()[0],
        )

    with get_db_conn() as conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at) VALUES (?, ?, 'Recover task', ?, ?, ?, 1, 1)",
            (
                task_id,
                default_board,
                status,
                "zf-orchestrator" if status == "triage" else "zf-builder",
                json.dumps(metadata),
            ),
        )
        if ledger_state:
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, created_at, state) "
                "VALUES (?, ?, ?, 1, ?)",
                (
                    task_id,
                    evidence_execution_id,
                    0 if ledger_state == "reserved" else 4242,
                    ledger_state,
                ),
            )
        conn.commit()
        before = snapshot(conn)

    original_row_to_dict = tasks_routes.row_to_dict
    locks_checked = []

    def assert_ownership_read_locked(row):
        with closing(sqlite3.connect(initialized_db, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN IMMEDIATE")
        locks_checked.append(row["id"])
        return original_row_to_dict(row)

    dispatches = []
    monkeypatch.setattr(tasks_routes, "row_to_dict", assert_ownership_read_locked)
    monkeypatch.delenv("ZEROFACTORY_SKIP_DISPATCHER", raising=False)
    monkeypatch.delenv("ZEROFACTORY_DISABLE_DISPATCHER", raising=False)
    monkeypatch.setattr(tasks_routes, "_trigger_async_dispatch", dispatches.append)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/recover",
        json={"actor": "zf-orchestrator", "guidance": "Operator retry"},
    )

    assert locks_checked == [task_id]
    with get_db_conn() as conn:
        if conflict:
            assert response.status_code == 409, response.text
            assert "worker's outcome or teardown is pending" in response.json()["detail"]
            assert snapshot(conn) == before
            assert dispatches == []
        else:
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "todo"
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            saved = json.loads(row["metadata"])
            assert row["status"] == "todo"
            assert saved["orchestrator_guidance"] == "Operator retry"
            assert saved["orchestrator_recovery_count"] == 1
            assert "precommit_retries" not in saved
            assert dispatches == ["task_recovered"]
            assert snapshot(conn)[1] == before[1]


@pytest.mark.parametrize(
    ("route", "starting_status", "evidence"),
    [
        ("recover", "running", "exact"),
        ("recover", "running", "missing_proof"),
        ("recover", "running", "worker_pid"),
        ("recover", "running", "new_claim"),
        ("recover", "running", "ongoing"),
        ("recover", "running", "unconfirmed"),
        ("recover", "running", "ledger"),
        ("recover", "todo", "exact"),
        ("move", "running", "exact"),
        ("move", "running", "missing_proof"),
        ("move", "running", "ongoing"),
        ("move", "running", "unconfirmed"),
        ("move", "todo", "exact"),
        ("move", "todo", "missing_proof"),
        ("move", "todo", "aborted"),
    ],
)
def test_requeue_clears_only_the_reaper_proven_legacy_handoff(
    api_client, default_board, monkeypatch, route, starting_status, evidence
):
    import json
    from unittest.mock import Mock

    import dispatcher
    from dashboard.db import get_db_conn
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    stop_worker = Mock(side_effect=AssertionError("No worker stop expected"))
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)

    task_id = "zf-requeue-legacy-handoff"
    pr_url = "https://github.com/justr0/zerofactory/pull/164"
    metadata = {
        "awaiting_pr": True,
        "legacy_packaging_worker_detached": True,
        "reviewer_handoff_pending": True,
        "last_reviewer_handoff_error": "Previously unable to complete the handoff.",
    }
    if starting_status == "todo":
        metadata.pop("awaiting_pr")
    worker_pid = None
    if evidence == "missing_proof":
        metadata.pop("legacy_packaging_worker_detached")
    elif evidence == "worker_pid":
        worker_pid = 4242
    elif evidence == "new_claim":
        metadata.update(worker_execution_id="new-execution", spawning_at=2)
    elif evidence in {"ongoing", "aborted"}:
        metadata["sessions"] = [{"status": evidence, "pid": 4242}]
    elif evidence == "unconfirmed":
        metadata["reviewer_handoff_worker_stop_unconfirmed"] = True

    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at, pr_url, worker_pid) "
            "VALUES (?, ?, 'Legacy packaging', ?, 'zf-builder', ?, 1, 1, ?, ?)",
            (
                task_id,
                default_board,
                starting_status,
                json.dumps(metadata),
                pr_url,
                worker_pid,
            ),
        )
        if evidence == "ledger":
            _ensure_superseded_worker_stop_table(conn.cursor())
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, created_at, state) "
                "VALUES (?, 'unresolved-execution', 4242, 1, 'quarantined')",
                (task_id,),
            )
        conn.commit()

    payload = {"actor": "user"}
    if route == "move":
        payload["status"] = "todo"
    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/{route}", json=payload
    )
    stop_worker.assert_not_called()
    unconfirmed_move = route == "move" and evidence == "unconfirmed"
    assert response.status_code == (409 if unconfirmed_move else 200), response.text
    expected_status = starting_status if unconfirmed_move else "todo"
    assert response.json()["status"] == expected_status

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata, pr_url, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert (row["status"], row["assignee"]) == (expected_status, "zf-builder")
        assert (row["pr_url"], row["worker_pid"], row["started_at"]) == (
            pr_url,
            worker_pid,
            None,
        )
        saved = json.loads(row["metadata"])
        if unconfirmed_move:
            assert saved == metadata
            return
        assert "awaiting_pr" not in saved
        if evidence == "exact":
            for key in (
                "legacy_packaging_worker_detached",
                "reviewer_handoff_pending",
                "last_reviewer_handoff_error",
                "reviewer_handoff_worker_stop_unconfirmed",
                "sessions",
            ):
                assert key not in saved
        else:
            retained_keys = set(metadata) - {"awaiting_pr"}
            if route == "move" and evidence == "ongoing":
                # Ordinary requeue may close a session record; it must not
                # mistake that change for prior evidence of detachment.
                assert saved["sessions"][0]["status"] == "aborted"
                retained_keys.remove("sessions")
            assert {key: saved[key] for key in retained_keys} == {
                key: metadata[key] for key in retained_keys
            }
        if evidence == "ledger":
            assert conn.execute(
                "SELECT state FROM superseded_worker_stops WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0] == "quarantined"


@pytest.mark.parametrize(
    ("next_step", "linked_matches"),
    [
        ("move", True),
        ("recover", True),
        ("move", False),
        ("stop-fails", True),
        ("missing-identity", True),
    ],
)
def test_human_hold_of_unconfirmed_accepted_pr_handoff(
    api_client, default_board, initialized_db, monkeypatch, next_step, linked_matches
):
    import json
    import sqlite3
    from unittest.mock import Mock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import process_manager
    from dispatcher.worker_handoff import with_execution_token

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    task_id = "zf-hold-accepted-pr"
    pr_url = "https://github.com/justr0/zerofactory/pull/164"
    pid, started_at = 4242, 20
    execution_id = "1" * 32
    identity = {
        "version": 2,
        "pid": pid,
        "pgid": pid,
        "pid_namespace": [4, 9],
        "start_time": 10,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "db_path": str(initialized_db),
    }
    active = {
        "status": "ongoing",
        "agent": "zf-builder",
        "pid": pid,
        "started_at": started_at,
        "ended_at": None,
        "session_id": "active-session",
    }
    earlier = {
        **active,
        "status": "finished",
        "started_at": 2,
        "ended_at": 8,
        "session_id": "earlier-session",
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "last_reviewer_handoff_error": "Could not stop the builder.",
        "blocked_reason_type": "changes-requested",
        "pr_number": 164,
        "worker_pid": pid,
        "worker_execution_id": execution_id,
        "started_at": started_at,
        "session_id": active["session_id"],
        "sessions": [earlier, active],
    }
    if next_step != "missing-identity":
        metadata["worker_process_identity"] = identity
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at, pr_url, worker_pid, started_at) "
            "VALUES (?, ?, 'Accepted PR', 'running', 'zf-builder', ?, 1, 1, ?, ?, ?)",
            (task_id, default_board, json.dumps(metadata), pr_url, pid, started_at),
        )
        conn.commit()

    def snapshot():
        with get_db_conn() as conn:
            return dict(
                conn.execute(
                    "SELECT status, assignee, metadata, worker_pid, started_at, pr_url "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            )

    profile_paths = {
        profile: initialized_db.parent / f"{profile}-state.db"
        for profile in ("zf-builder", "zf-reviewer")
    }
    linked_id = active["session_id"]
    exact_id = linked_id if linked_matches else "actual-builder-session"
    for path in profile_paths.values():
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, ended_at INTEGER)")
            conn.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT)"
            )
            prompts = {linked_id: execution_id if linked_matches else "2" * 32}
            prompts[exact_id] = execution_id
            for session_id, token in prompts.items():
                conn.execute("INSERT INTO sessions (id) VALUES (?)", (session_id,))
                conn.execute(
                    "INSERT INTO messages VALUES (?, 'user', ?)",
                    (session_id, with_execution_token("Accepted PR", token)),
                )

    def resolve_profile(profile):
        assert snapshot()["status"] == "blocked"
        return profile_paths.get(profile)

    def ended_ids(profile):
        with sqlite3.connect(profile_paths[profile]) as conn:
            return {
                session_id
                for (session_id,) in conn.execute(
                    "SELECT id FROM sessions WHERE ended_at IS NOT NULL"
                )
            }

    monkeypatch.setattr(tasks_routes, "resolve_profile_state_db", resolve_profile)

    before = snapshot()
    terminate = Mock(return_value=next_step != "stop-fails")
    saved_at_cleanup = []
    cleanup = Mock(side_effect=lambda *_a, **_kw: saved_at_cleanup.append(snapshot()))
    stop = Mock(wraps=dispatcher.stop_task_worker)
    monkeypatch.setattr(process_manager, "terminate_worker_process", terminate)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup)
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop)
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    hold = api_client.post(f"{task_url}/move", json={"status": "human", "actor": "user"})
    if next_step == "missing-identity":
        stop.assert_not_called()
        terminate.assert_not_called()
    else:
        stop.assert_called_once()
        stop_args = stop.call_args.kwargs
        assert stop_args["pid"] == pid
        assert stop_args["identity"] == identity
        assert stop_args["execution_id"] == execution_id
        assert stop_args["defer_cleanup"] is True
        assert stop_args["worker_teardown_snapshot"] == {
            key: value for key, value in before.items() if key != "pr_url"
        }
        terminate.assert_called_once()

    if next_step in {"stop-fails", "missing-identity"}:
        assert hold.status_code == 409, hold.text
        assert hold.json()["outcome"] == "unconfirmed"
        assert snapshot() == before
        cleanup.assert_not_called()
        assert ended_ids("zf-builder") == set()
        assert ended_ids("zf-reviewer") == set()
        return

    assert hold.status_code == 200, hold.text
    assert hold.json()["status"] == "blocked"
    held = snapshot()
    assert (held["status"], held["assignee"]) == ("blocked", "human")
    assert (held["worker_pid"], held["started_at"], held["pr_url"]) == (None, None, pr_url)
    held_meta = json.loads(held["metadata"])
    just_stopped = held_meta["sessions"][1]
    assert just_stopped["ended_at"] >= started_at
    assert ended_ids("zf-builder") == {exact_id}
    assert ended_ids("zf-reviewer") == set()
    assert held_meta == {
        "pr_number": 164,
        "operator_pr_hold": True,
        "blocked_reason_type": "human-gate",
        "sessions": [
            earlier,
            {**active, "status": "aborted", "ended_at": just_stopped["ended_at"]},
        ],
    }
    cleanup.assert_called_once()
    assert saved_at_cleanup == [held]

    patch_hold = api_client.patch(
        task_url, json={"metadata": {"operator_pr_hold": False}}
    )
    assert patch_hold.status_code == 400, patch_hold.text
    assert snapshot() == held

    payload = {"actor": "user"}
    if next_step == "move":
        payload["status"] = "todo"
    automated = api_client.post(
        f"{task_url}/{next_step}", json={**payload, "actor": "zf-orchestrator"}
    )
    assert automated.status_code == 409, automated.text
    assert snapshot() == held
    requeue = api_client.post(f"{task_url}/{next_step}", json=payload)
    assert requeue.status_code == 200, requeue.text
    queued = snapshot()
    assert (queued["status"], queued["assignee"]) == ("todo", "zf-builder")
    assert (queued["worker_pid"], queued["started_at"], queued["pr_url"]) == (
        None,
        None,
        pr_url,
    )
    queued_meta = json.loads(queued["metadata"])
    assert queued_meta["sessions"] == held_meta["sessions"]
    assert queued_meta["pr_number"] == 164
    for key in (
        "awaiting_pr",
        "reviewer_handoff_pending",
        "reviewer_handoff_worker_stop_unconfirmed",
        "last_reviewer_handoff_error",
        "operator_pr_hold",
    ):
        assert key not in queued_meta
    terminate.assert_called_once()
    cleanup.assert_called_once()
