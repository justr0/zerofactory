"""Regression coverage for Goldfish session discovery and cleanup."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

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
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, assignee TEXT, metadata TEXT, updated_at INTEGER)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('task-1', 'running', 'zf-goldfish', ?, 1)",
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
            "updated_at INTEGER, worker_pid INTEGER, started_at INTEGER)"
        )
        metadata = {
            "session_id": "gold-session",
            "worker_pid": 4242,
            "worker_process_identity": {"pid": 4242, "start_time": 100},
            "worker_execution_id": "execution-task-cleanup",
        }
        conn.execute(
            "INSERT INTO tasks VALUES (?, 'running', 'zf-goldfish', ?, 1, 4242, 100)",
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
        finally:
            conn.close()

    monkeypatch.setattr(tasks_routes, "get_db_conn", kanban_db)
    result = tasks_routes.stop_task_session("task-cleanup", to_status="todo")

    assert result["ok"] is True
    assert result["status"] == "todo"
    assert len(stop_calls) == 1
    assert events == ["worker-cleanup", "dispatch"]
