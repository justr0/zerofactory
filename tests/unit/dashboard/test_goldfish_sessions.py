"""Regression coverage for Goldfish session discovery and cleanup."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from dashboard import session_service
from dashboard.routes import agents as agents_routes
from dashboard.routes import tasks as tasks_routes


def _make_state_db(path: Path, session_id: str, *, title: str, cwd: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE sessions (
                id TEXT PRIMARY KEY, model TEXT, started_at REAL, ended_at REAL,
                last_activity_at REAL, last_activity_description TEXT,
                message_count INTEGER, tool_call_count INTEGER, cwd TEXT, title TEXT,
                profile_name TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'test-model', 100, NULL, 100, NULL, 0, 0, ?, ?, 'zf-goldfish')",
            (session_id, cwd, title),
        )
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, tool_name TEXT, tool_calls TEXT, content TEXT, reasoning_content TEXT, timestamp REAL)"
        )


def test_goldfish_session_discovered_for_task_and_all_sessions(tmp_path, monkeypatch):
    state_db = tmp_path / "goldfish.db"
    _make_state_db(
        state_db, "gold-session", title="Task ID: zf-gold-task", cwd="/ws/zf-gold-task"
    )
    monkeypatch.setattr(
        session_service,
        "_resolve_profile_state_db_dyn",
        lambda role: state_db if role == "zf-goldfish" else None,
    )

    task_sessions = session_service.resolve_task_all_sessions(
        {"id": "zf-gold-task", "title": "Goldfish task", "status": "done"}
    )
    assert [session["session_id"] for session in task_sessions] == ["gold-session"]

    all_sessions = session_service.list_all_sessions(role="zf-goldfish")
    assert [session["session_id"] for session in all_sessions["sessions"]] == [
        "gold-session"
    ]
    assert all_sessions["sessions"][0]["agent"] == "zf-goldfish"


def test_goldfish_standalone_session_stop_updates_state_db(tmp_path, monkeypatch):
    state_db = tmp_path / "goldfish.db"
    _make_state_db(state_db, "gold-session", title="Standalone", cwd="/tmp")
    monkeypatch.setattr(agents_routes, "init_db", lambda: None)
    monkeypatch.setattr(
        agents_routes,
        "_resolve_profile_state_db_dyn",
        lambda role: state_db if role == "zf-goldfish" else None,
    )

    @contextmanager
    def empty_kanban_db():
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE tasks (id TEXT, metadata TEXT)")
        try:
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(agents_routes, "get_db_conn", empty_kanban_db)
    result = agents_routes.stop_session("gold-session")

    assert result["ok"] is True
    with sqlite3.connect(state_db) as conn:
        assert conn.execute(
            "SELECT ended_at FROM sessions WHERE id = 'gold-session'"
        ).fetchone()[0]


def test_goldfish_task_without_worker_session_stop_updates_state_db(
    tmp_path, monkeypatch
):
    state_db = tmp_path / "goldfish.db"
    _make_state_db(state_db, "gold-session", title="Task", cwd="/tmp")
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    import dispatcher

    stop_worker_calls = []
    monkeypatch.setattr(
        dispatcher,
        "stop_task_worker",
        lambda *args, **kwargs: stop_worker_calls.append((args, kwargs)) or True,
    )

    monkeypatch.setattr(tasks_routes, "init_db", lambda: None)
    monkeypatch.setattr(
        tasks_routes,
        "resolve_profile_state_db",
        lambda role: state_db if role == "zf-goldfish" else None,
    )
    monkeypatch.setattr(tasks_routes, "transition_task", None)

    @contextmanager
    def kanban_db():
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, assignee TEXT, metadata TEXT, updated_at INTEGER, blocked_reason TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('task-1', 'running', 'zf-goldfish', ?, 1, 'old gate')",
            (json.dumps({"session_id": "gold-session"}),),
        )
        conn.execute(
            "CREATE TABLE task_activity (task_id TEXT, actor TEXT, action TEXT, details TEXT, created_at INTEGER)"
        )
        conn.execute(
            "CREATE TABLE task_comments (task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
        )
        # The route starts its own transaction with BEGIN IMMEDIATE.
        conn.commit()
        try:
            yield conn
            row = conn.execute(
                "SELECT status, blocked_reason, metadata, updated_at FROM tasks WHERE id = 'task-1'"
            ).fetchone()
            assert row["status"] == "blocked"
            reason = "AI session stopped by user"
            assert row["blocked_reason"] == reason
            assert json.loads(row["metadata"])["blocked_reason"] == reason
            assert [
                tuple(event)
                for event in conn.execute(
                    "SELECT actor, action, details, created_at FROM task_activity WHERE task_id = 'task-1' ORDER BY rowid"
                )
            ] == [
                ("user", "blocked", reason, row["updated_at"]),
                ("user", "session_aborted", reason, row["updated_at"]),
            ]
        finally:
            conn.close()

    monkeypatch.setattr(tasks_routes, "get_db_conn", kanban_db)
    result = tasks_routes.stop_task_session("task-1")

    assert result["ok"] is True
    assert stop_worker_calls == []
    with sqlite3.connect(state_db) as conn:
        assert conn.execute(
            "SELECT ended_at FROM sessions WHERE id = 'gold-session'"
        ).fetchone()[0]


def test_profile_resolver_failure_preserves_worker_cleanup_and_dispatch(monkeypatch):
    import dispatcher
    from dispatcher import process_manager

    monkeypatch.delenv("ZEROFACTORY_SKIP_DISPATCHER", raising=False)
    monkeypatch.delenv("ZEROFACTORY_DISABLE_DISPATCHER", raising=False)
    monkeypatch.setattr(tasks_routes, "init_db", lambda: None)

    def fail_profile_resolver(_role):
        raise RuntimeError("state DB unavailable")

    monkeypatch.setattr(tasks_routes, "resolve_profile_state_db", fail_profile_resolver)
    monkeypatch.setattr(tasks_routes, "transition_task", None)

    stop_calls = []
    events = []

    def stop_worker(*args, **kwargs):
        stop_calls.append((args, kwargs))
        return True

    def cleanup_worker(task_id, pid, *, cursor, **kwargs):
        assert task_id == "task-cleanup"
        assert pid == 4242
        assert cursor.connection.in_transaction is False
        row = cursor.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert row["status"] == "todo"
        events.append("worker-cleanup")

    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(
        process_manager, "cleanup_stopped_task_worker", cleanup_worker
    )
    monkeypatch.setattr(
        tasks_routes,
        "_trigger_async_dispatch",
        lambda _context: events.append("dispatch"),
    )

    @contextmanager
    def kanban_db():
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tasks ("
            "id TEXT PRIMARY KEY, status TEXT, assignee TEXT, metadata TEXT, "
            "updated_at INTEGER, worker_pid INTEGER, started_at INTEGER, blocked_reason TEXT)"
        )
        metadata = {
            "session_id": "gold-session",
            "worker_pid": 4242,
            "worker_process_identity": {"pid": 4242, "start_time": 100},
            "worker_execution_id": "execution-task-cleanup",
        }
        conn.execute(
            "INSERT INTO tasks VALUES (?, 'running', 'zf-goldfish', ?, 1, 4242, 100, 'old gate')",
            ("task-cleanup", json.dumps(metadata)),
        )
        conn.execute(
            "CREATE TABLE task_activity ("
            "task_id TEXT, actor TEXT, action TEXT, details TEXT, created_at INTEGER)"
        )
        conn.execute(
            "CREATE TABLE task_comments ("
            "task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
        )
        conn.commit()
        try:
            yield conn
            assert conn.execute(
                "SELECT status, blocked_reason FROM tasks WHERE id = 'task-cleanup'"
            ).fetchone()[:] == ("todo", None)
        finally:
            conn.close()

    monkeypatch.setattr(tasks_routes, "get_db_conn", kanban_db)
    result = tasks_routes.stop_task_session("task-cleanup", to_status="todo")

    assert result["ok"] is True
    assert result["status"] == "todo"
    assert len(stop_calls) == 1
    assert events == ["worker-cleanup", "dispatch"]


@pytest.mark.parametrize(
    "result",
    [
        "confirmed",
        "reassigned",
        "fallback",
        "ambiguous_profile",
        "ambiguous_across_profiles",
        "unconfirmed",
        "rollback",
        "human-confirmed",
        "human-unconfirmed",
        "human-rollback",
    ],
)
def test_stop_and_human_hold_finalize_only_a_late_session_of_the_confirmed_execution(
    api_client, default_board, initialized_db, tmp_path, monkeypatch, result
):
    import dispatcher
    from dispatcher import process_manager
    from dispatcher.worker_handoff import with_execution_token

    human_hold = result.startswith("human-")
    result = result.removeprefix("human-")

    task_id = "zf-late-goldfish"
    execution_id = "1" * 32
    another_execution_id = "2" * 32
    pid = 4242
    started_at = int(time.time()) - 10
    title = f"Task ID: {task_id}"
    cwd = f"/workspace/{task_id}"
    current_prompt = with_execution_token(title, execution_id)
    state_db = tmp_path / "goldfish.db"
    other_state_db = tmp_path / "reviewer.db"
    _make_state_db(state_db, "current", title=title, cwd=cwd)
    _make_state_db(other_state_db, "other-profile", title=title, cwd=cwd)
    with sqlite3.connect(state_db) as conn:
        conn.execute(
            "UPDATE sessions SET started_at = ?, last_activity_at = ?",
            (started_at, started_at),
        )
        prompts = {
            "current": None,  # Its dispatch header appears while Stop runs.
            "same-task-different-execution": with_execution_token(
                title, another_execution_id
            ),
            "quoted-header": f"Example prompt:\n{current_prompt}",
            "resumed": current_prompt,
        }
        if result == "ambiguous_profile":
            prompts["duplicate"] = current_prompt
        for sid, prompt in prompts.items():
            if sid != "current":
                conn.execute(
                    "INSERT INTO sessions SELECT ?, model, started_at + 1, ended_at, "
                    "last_activity_at, last_activity_description, message_count, "
                    "tool_call_count, cwd, title, profile_name FROM sessions WHERE id = 'current'",
                    (sid,),
                )
            if prompt is not None:
                conn.execute(
                    "INSERT INTO messages (session_id, role, content) VALUES (?, 'user', ?)",
                    (sid, prompt),
                )
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES ('resumed', 'user', ?)",
            (with_execution_token(title, another_execution_id),),
        )
    with sqlite3.connect(other_state_db) as conn:
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES ('other-profile', 'user', ?)",
            (
                current_prompt
                if result != "fallback"
                else with_execution_token(title, another_execution_id),
            ),
        )

    reassign = result in ("reassigned", "fallback", "ambiguous_across_profiles")
    has_attachment = result not in ("fallback", "ambiguous_across_profiles")
    attached_session = {
        "session_id": None,
        "status": "ongoing",
        "pid": pid if has_attachment else pid + 1,
        "started_at": started_at,
        "agent": "zf-goldfish",
    }
    metadata = {
        "worker_execution_id": execution_id,
        "worker_process_identity": {"pid": pid},
        "started_at": started_at,
        "sessions": [attached_session],
    }
    pr_url = None
    if human_hold:
        pr_url = "https://github.com/o/r/pull/17"
        metadata.update(
            awaiting_pr=True,
            reviewer_handoff_pending=True,
            reviewer_handoff_worker_stop_unconfirmed=True,
            worker_process_identity={
                "version": 2,
                "pid": pid,
                "pgid": pid,
                "pid_namespace": [4, 9],
                "start_time": 10,
                "boot_id": "test-boot",
                "token": "a" * 32,
                "db_path": str(initialized_db),
            },
        )
    metadata = json.dumps(metadata)
    with sqlite3.connect(initialized_db) as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at, worker_pid, started_at, pr_url) "
            "VALUES (?, ?, ?, 'running', 'zf-goldfish', ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                default_board,
                title,
                metadata,
                started_at,
                started_at,
                pid,
                started_at,
                pr_url,
            ),
        )

    def task_state():
        with sqlite3.connect(initialized_db) as conn:
            return conn.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()

    profiles = {"zf-goldfish": state_db, "zf-reviewer": other_state_db}
    monkeypatch.setattr(session_service, "_resolve_profile_state_db_dyn", profiles.get)
    profile_reads = []

    def resolve_after_commit(role):
        assert task_state()[:2] == ("blocked", None)
        profile_reads.append(role)
        return profiles.get(role)

    monkeypatch.setattr(tasks_routes, "resolve_profile_state_db", resolve_after_commit)

    def stop_with_late_transcript(*args, **kwargs):
        with sqlite3.connect(state_db) as conn:
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES ('current', 'user', ?)",
                (current_prompt,),
            )
        return result != "unconfirmed"

    stop_worker = Mock(side_effect=stop_with_late_transcript)
    cleanup_worker = Mock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup_worker)
    transition = Mock(wraps=tasks_routes.transition_task)
    if result == "rollback":
        transition.side_effect = RuntimeError("task transition failed")
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    def request_stop():
        if human_hold:
            return api_client.post(
                task_url + "/move", json={"status": "human", "actor": "user"}
            )
        return api_client.post(task_url + "/stop")

    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    for suffix in ("/session", "/sessions"):
        response = api_client.get(task_url + suffix)
        assert response.status_code == 200, response.text
        assert any(
            sess["session_id"] == "current" and sess["status"] == "ongoing"
            for sess in response.json()["sessions"]
        )
    assert task_state() == ("running", pid, metadata)
    assert profile_reads == []
    if reassign:
        response = api_client.patch(task_url, json={"assignee": "zf-reviewer"})
        assert response.status_code == 200, response.text
        with sqlite3.connect(initialized_db) as conn:
            assert conn.execute(
                "SELECT assignee, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone() == ("zf-reviewer", pid, metadata)

    if result in ("unconfirmed", "rollback"):
        if human_hold and result == "unconfirmed":
            response = request_stop()
            assert response.status_code == 409, response.text
        else:
            with pytest.raises(
                RuntimeError, match="Cannot complete task stop|task transition failed"
            ):
                request_stop()
        assert task_state() == ("running", pid, metadata)
        assert profile_reads == []
        cleanup_worker.assert_not_called()
    else:
        response = request_stop()
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert task_state()[:2] == ("blocked", None)
        assert profile_reads == (
            ["zf-goldfish"] if has_attachment else list(tasks_routes.AGENT_ROLES)
        )
        cleanup_worker.assert_called_once()
        assert cleanup_worker.call_args.kwargs["execution_id"] == execution_id

    stop_worker.assert_called_once()
    assert stop_worker.call_args.args == (task_id,)
    assert stop_worker.call_args.kwargs["pid"] == pid
    assert stop_worker.call_args.kwargs["execution_id"] == execution_id
    assert stop_worker.call_args.kwargs["worker_teardown_snapshot"]["metadata"] == metadata
    if result == "unconfirmed":
        transition.assert_not_called()
    else:
        transition.assert_called_once()
        assert transition.call_args.kwargs["worker_execution_id"] == execution_id
        assert transition.call_args.kwargs["worker_teardown_done"] is True

    with sqlite3.connect(state_db) as conn:
        ended = {
            sid
            for (sid,) in conn.execute(
                "SELECT id FROM sessions WHERE ended_at IS NOT NULL"
            )
        }
    assert ended == (
        {"current"} if result in ("confirmed", "reassigned", "fallback") else set()
    )
    with sqlite3.connect(other_state_db) as conn:
        assert conn.execute("SELECT ended_at FROM sessions").fetchone()[0] is None
