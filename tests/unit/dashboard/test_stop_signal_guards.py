"""Regression tests for fail-closed dashboard worker-stop handling.

Dashboard stop requests must use dispatcher marker support before signaling.
If that support is unavailable, or the managed marker directory is obstructed,
the route must not signal or persist a task transition.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import json
import os
import sqlite3
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

import dispatcher.process_manager as process_manager

from dashboard.db import get_db_conn, init_db
from dashboard.models import TaskMove
from dashboard.routes import tasks as tasks_routes
from dispatcher.config import _active_workers
from dispatcher.process_manager import _set_active_worker_db_identity


class _SignalRecorder:
    """Record kill attempts without forwarding signals to the host."""

    def __init__(self, live_pids=()):
        self.live_pids = set(live_pids)
        self.calls = []
        self.probes = []

    def kill(self, pid, sig):
        if sig == 0:
            self.probes.append((pid, sig))
            if pid not in self.live_pids:
                raise ProcessLookupError(errno.ESRCH, "No such process")
            return None
        self.calls.append(("kill", pid, sig))
        return None

    def killpg(self, pgid, sig):
        self.calls.append(("killpg", pgid, sig))
        return None


def _install_recorder(monkeypatch, live_pids=()):
    recorder = _SignalRecorder(live_pids)
    monkeypatch.setattr(tasks_routes.os, "kill", recorder.kill)
    if hasattr(tasks_routes.os, "killpg"):
        monkeypatch.setattr(tasks_routes.os, "killpg", recorder.killpg)
    return recorder


@pytest.fixture
def dispatcher_unavailable(monkeypatch):
    """Make both stop-worker imports fail so the route must fail closed."""
    monkeypatch.setitem(sys.modules, "dispatcher", None)


@pytest.fixture
def transitions(monkeypatch):
    """Record transitions so fail-closed assertions can reject any."""
    seen = []

    def _record(conn, task_id, target_status, **kwargs):
        seen.append((task_id, target_status, kwargs.get("metadata_patch")))
        return {"ok": True}

    monkeypatch.setattr(tasks_routes, "transition_task", _record)
    return seen


def _worker_identity(pid: int) -> dict[str, object]:
    identity: dict[str, object] = {
        "db_path": str(process_manager._effective_marker_db_path()),
        "pid": pid,
        "token": uuid.uuid4().hex,
    }
    if process_manager.IS_WINDOWS:
        identity.update(
            {
                "version": process_manager._WORKER_WINDOWS_IDENTITY_VERSION,
                "platform": "windows",
                "creation_time": 1,
            }
        )
    else:
        namespace = process_manager._pid_namespace_identity(os.getpid())
        if namespace is None:
            pytest.skip("PID namespace identity is unavailable")
        identity.update(
            {
                "version": process_manager._WORKER_IDENTITY_VERSION,
                "pgid": pid,
                "start_time": 1,
                "boot_id": process_manager._kernel_boot_id() or "test-boot",
                "pid_namespace": list(namespace),
            }
        )
    return identity


def _seed_task(
    task_id: str,
    worker_pid: object,
    *,
    status: str = "running",
    record_pid_column: bool = False,
    column_worker_pid: object | None = None,
) -> None:
    identity_pid = (
        column_worker_pid
        if record_pid_column and column_worker_pid is not None
        else worker_pid
    )
    metadata = {
        "worker_pid": worker_pid,
        "worker_execution_id": f"exec-{task_id}",
    }
    if type(identity_pid) is int and identity_pid > 1:
        metadata["worker_process_identity"] = _worker_identity(identity_pid)
    with get_db_conn() as conn:
        with conn:
            conn.execute(
                "INSERT INTO boards (slug, created_at, updated_at)"
                " VALUES ('guard-board', 1, 1)"
            )
            worker_pid_sql = ", worker_pid" if record_pid_column else ""
            worker_pid_value = ", ?" if record_pid_column else ""
            conn.execute(
                "INSERT INTO tasks (id, board_slug, title, status, assignee,"
                f" metadata, created_at, updated_at{worker_pid_sql})"
                f" VALUES (?, 'guard-board', 'guard task', ?, 'zf-builder', ?,"
                f" 1, 1{worker_pid_value})",
                (
                    task_id,
                    status,
                    json.dumps(metadata),
                    *(
                        [
                            column_worker_pid
                            if column_worker_pid is not None
                            else worker_pid
                        ]
                        if record_pid_column
                        else []
                    ),
                ),
            )


def _task_identity(task_id: str) -> dict | None:
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    return json.loads(row["metadata"]).get("worker_process_identity")


@pytest.mark.parametrize("probe", ["task", "session", "sessions"])
def test_task_liveness_get_is_read_only_and_does_not_classify_stop(
    initialized_db, monkeypatch, probe
):
    task_id = f"guard-read-only-liveness-{probe}"
    _seed_task(task_id, 4242)
    recorder = _install_recorder(monkeypatch, live_pids={4242})
    process = MagicMock()
    process.pid = 4242
    monkeypatch.setitem(_active_workers, task_id, process)

    with get_db_conn() as conn:
        before = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]

    with (
        patch("dispatcher.process_manager.mark_deliberate_stop") as mark_stop,
        patch("dispatcher.process_manager.consume_deliberate_stop") as consume_stop,
    ):
        if probe == "task":
            response = tasks_routes.get_task(task_id)
        elif probe == "session":
            response = tasks_routes.get_task_session(task_id)
        else:
            response = tasks_routes.get_task_sessions(task_id)

    progress = (
        response["task"]["session_progress"]
        if probe == "task"
        else response["session_progress"]
    )
    assert response["ok"] is True
    assert progress["worker_pid"] == 4242
    assert progress["is_alive"] is True
    assert recorder.probes
    assert all(probe == (4242, 0) for probe in recorder.probes)
    assert recorder.calls == []
    process.poll.assert_not_called()
    mark_stop.assert_not_called()
    consume_stop.assert_not_called()

    with get_db_conn() as conn:
        after = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]
    assert after == before
def test_stuck_tasks_health_get_does_not_write_deliberate_stop_marker(
    initialized_db, api_client, monkeypatch
):
    import dispatcher

    task_id = "guard-health-stuck-read-only"
    _seed_task(task_id, 4242)
    before = _task_identity(task_id)
    monkeypatch.setattr(dispatcher, "is_pid_alive", lambda pid: True)

    with (
        patch.object(process_manager, "mark_deliberate_stop") as mark_stop,
        patch.object(process_manager, "forget_deliberate_stop") as forget_stop,
    ):
        response = api_client.get(
            "/api/plugins/zerofactory/health/stuck-tasks"
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert any(task["id"] == task_id for task in body["tasks"])
    mark_stop.assert_not_called()
    forget_stop.assert_not_called()
    assert _task_identity(task_id) == before


@pytest.mark.parametrize("matches_stored_execution", [True, False])
def test_worker_block_requires_resolved_current_execution_for_transition(
    initialized_db, monkeypatch, matches_stored_execution
):
    task_id = f"guard-worker-block-{matches_stored_execution}"
    _seed_task(task_id, 4242)
    stored_execution_id = uuid.uuid4().hex
    resolved_execution_id = (
        stored_execution_id if matches_stored_execution else uuid.uuid4().hex
    )
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata["worker_execution_id"] = stored_execution_id
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()

    resolve_execution = MagicMock(return_value=resolved_execution_id)
    transition = MagicMock()
    monkeypatch.setattr(
        tasks_routes, "resolve_worker_execution_id", resolve_execution
    )
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = tasks_routes.move_task(
        task_id,
        TaskMove(
            status="blocked",
            actor="zf-builder",
            reason="changes-requested",
            worker_execution_id=resolved_execution_id,
        ),
    )

    resolve_execution.assert_called_once_with(
        resolved_execution_id, actor="zf-builder"
    )
    if matches_stored_execution:
        assert response["status"] == "blocked"
        transition.assert_called_once()
        assert transition.call_args.args[2] == "blocked"
        assert transition.call_args.kwargs["blocked_reason"] == "changes-requested"
        assert (
            transition.call_args.kwargs["metadata_patch"]["blocked_reason_type"]
            == "changes-requested"
        )
        assert (
            transition.call_args.kwargs["worker_execution_id"]
            == stored_execution_id
        )
    else:
        assert response["ignored"] is True
        transition.assert_not_called()
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        persisted = json.loads(row["metadata"])
        assert row["status"] == "running"
        assert persisted["worker_pid"] == 4242
        assert persisted["worker_execution_id"] == stored_execution_id


@pytest.mark.parametrize("metadata_pid", [99999, "junk"])
def test_move_uses_persisted_pid_over_metadata(initialized_db, metadata_pid):
    task_id = f"guard-move-persisted-pid-{metadata_pid!r}"
    _seed_task(
        task_id,
        metadata_pid,
        record_pid_column=True,
        column_worker_pid=4242,
    )

    expected_identity = _task_identity(task_id)

    with (
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch("dispatcher.process_manager.mark_deliberate_stop") as mark_stop,
        patch("dispatcher.process_manager.is_pid_alive", side_effect=[True, False]),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=True
        ) as terminate,
    ):
        result = tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    assert result["status"] == "todo"
    mark_stop.assert_called_once()
    assert mark_stop.call_args.args[:2] == (task_id, 4242)
    terminate.assert_called_once_with(
        None,
        4242,
        identity=expected_identity,
        defer_cleanup=True,
        _signal_started=[False],
    )

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "todo"
    assert row["worker_pid"] is None



def test_move_stops_persisted_pid_not_stale_registry_handle(initialized_db, monkeypatch):
    task_id = "guard-move-stale-registry-handle"
    _seed_task(
        task_id,
        5151,
        record_pid_column=True,
        column_worker_pid=4242,
    )
    stale_handle = MagicMock()
    stale_handle.pid = 1111
    monkeypatch.setitem(_active_workers, task_id, stale_handle)
    _set_active_worker_db_identity(stale_handle, initialized_db)

    expected_identity = _task_identity(task_id)

    with (
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch(
            "dispatcher.process_manager.mark_deliberate_stop", return_value="attempt"
        ),
        patch("dispatcher.process_manager.is_pid_alive", side_effect=[True, False]),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=True
        ) as terminate,
    ):
        result = tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    assert result["status"] == "todo"
    terminate.assert_called_once_with(
        None,
        4242,
        identity=expected_identity,
        defer_cleanup=True,
        _signal_started=[False],
    )

    assert _active_workers[task_id] is stale_handle
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "todo"
    assert row["worker_pid"] is None
    assert "worker_pid" not in json.loads(row["metadata"])


@pytest.mark.parametrize("owner_identity", ["unknown", "foreign"])
def test_move_preserves_registry_handle_without_matching_db_identity(
    initialized_db, monkeypatch, tmp_path, owner_identity
):
    task_id = "guard-move-foreign-registry-handle"
    _seed_task(task_id, 5151, record_pid_column=True, column_worker_pid=4242)
    foreign_handle = MagicMock()
    foreign_handle.pid = 5151
    monkeypatch.setitem(_active_workers, task_id, foreign_handle)
    if owner_identity == "foreign":
        _set_active_worker_db_identity(foreign_handle, tmp_path / "foreign.db")

    expected_identity = _task_identity(task_id)

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            return_value="attempt",
        ),
        patch("dispatcher.process_manager.is_pid_alive", return_value=True),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=True
        ) as terminate,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as cleanup,
    ):
        result = tasks_routes.move_task(
            task_id, TaskMove(status="todo", actor="user")
        )

    assert result["status"] == "todo"
    terminate.assert_called_once_with(
        None,
        4242,
        identity=expected_identity,
        defer_cleanup=True,
        _signal_started=[False],
    )
    assert _active_workers[task_id] is foreign_handle
    cleanup.assert_called_once_with(
        task_id, identity=expected_identity, db_path=initialized_db
    )



def test_move_does_not_transition_while_recorded_worker_remains_alive(initialized_db):
    task_id = "guard-move-worker-still-alive"
    _seed_task(task_id, 4242, record_pid_column=True)

    with (
        patch("dispatcher.process_manager.mark_deliberate_stop"),
        patch("dispatcher.process_manager.is_pid_alive", return_value=True),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as terminate,
        patch.object(tasks_routes, "transition_task") as transition,
        pytest.raises(HTTPException) as exc_info,
    ):
        tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    assert exc_info.value.status_code == 409
    assert "Could not confirm worker process-group teardown" in exc_info.value.detail
    terminate.assert_called_once_with(
        None,
        4242,
        identity=_task_identity(task_id),
        defer_cleanup=True,
        _signal_started=[False],
    )
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 4242


def test_move_stop_failure_does_not_commit_transition(initialized_db):
    task_id = "guard-move-stop-failure"
    _seed_task(task_id, 4242, record_pid_column=True)

    with (
        patch(
            "dispatcher.stop_task_worker",
            side_effect=OSError("worker termination failed"),
        ),
        patch.object(tasks_routes, "transition_task") as transition,
        pytest.raises(OSError, match="worker termination failed"),
    ):
        tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == 4242


def test_stop_route_tears_down_worker_once_before_transition(initialized_db):
    task_id = "guard-stop-once"
    _seed_task(task_id, 4242, record_pid_column=True)
    marker_calls = []
    events = []

    def mark_once_then_fail_on_duplicate(*args, **kwargs):
        marker_calls.append((args, kwargs))
        events.append("marker")
        if len(marker_calls) > 1:
            raise OSError("duplicate marker write failed")
        return "attempt"

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            mark_once_then_fail_on_duplicate,
        ),
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch("dispatcher.process_manager.is_pid_alive", side_effect=[True, False]),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=lambda *args, **kwargs: (
                events.append("terminate") or True
            ),
        ) as terminate,
    ):
        result = tasks_routes.stop_task_session(task_id)

    assert result["status"] == "blocked"
    assert len(marker_calls) == 1
    assert events == ["marker", "terminate"]
    terminate.assert_called_once()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "blocked"
    assert row["worker_pid"] is None



def test_stop_cleanup_runs_after_transition_commit(
    initialized_db, monkeypatch, tmp_path
):
    task_id = "guard-stop-cleanup-after-commit"
    _seed_task(task_id, 4242, record_pid_column=True)
    identity = _task_identity(task_id)
    proc = MagicMock(pid=4242)
    proc._zerofactory_worker_execution_id = f"exec-{task_id}"
    monkeypatch.setitem(_active_workers, task_id, proc)
    _set_active_worker_db_identity(proc, identity["db_path"], identity)

    home = tmp_path / "hermes"
    monkeypatch.setattr(process_manager, "get_hermes_home", lambda: home)
    exit_file = process_manager.get_exit_file_path(
        task_id, identity=identity, db_path=identity["db_path"]
    )
    temp_file = type(exit_file)(f"{exit_file}.tmp")
    exit_file.write_text("0\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")

    events = []
    real_cleanup = process_manager.cleanup_stopped_task_worker

    def cleanup_after_commit(task_id, pid, **kwargs):
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        assert row["status"] == "blocked"
        assert row["worker_pid"] is None
        events.append("cleanup")
        return real_cleanup(task_id, pid, **kwargs)

    monkeypatch.setattr(
        process_manager, "cleanup_stopped_task_worker", cleanup_after_commit
    )
    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            return_value="attempt",
        ),
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.is_pid_alive", side_effect=[True, False]
        ),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=lambda *_a, **_kw: events.append("terminate") or True,
        ),
    ):
        result = tasks_routes.stop_task_session(task_id)

    assert result["status"] == "blocked"
    assert events == ["terminate", "cleanup"]
    assert task_id not in _active_workers
    assert not exit_file.exists()
    assert not temp_file.exists()

@pytest.mark.parametrize("route", ["stop", "move"])
@pytest.mark.parametrize("source_status", ["running", "blocked"])
@pytest.mark.parametrize("current_stop_succeeds", [True, False])
@pytest.mark.parametrize("include_pending_marker", [True, False])
def test_dashboard_stop_resolves_durable_quarantined_worker_after_commit(
    initialized_db,
    monkeypatch,
    route,
    source_status,
    current_stop_succeeds,
    include_pending_marker,
):
    import dispatcher

    task_id = f"guard-quarantined-{route}"
    pid = 4243
    current_pid = 4246
    _seed_task(
        task_id,
        current_pid,
        status=source_status,
        record_pid_column=True,
        column_worker_pid=current_pid,
    )
    execution_id = f"exec-{task_id}"
    identity = _worker_identity(pid)
    current_identity = _worker_identity(current_pid)
    with get_db_conn() as conn:
        metadata = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        current_execution_id = f"current-{task_id}"
        metadata["worker_pid"] = current_pid
        metadata["worker_process_identity"] = current_identity
        metadata["worker_execution_id"] = current_execution_id
        if include_pending_marker:
            metadata["superseded_worker_stop_pending"] = {
                "pid": pid,
                "identity": identity,
                "worker_execution_id": execution_id,
                "assignee": "zf-builder",
            }
        else:
            metadata.pop("superseded_worker_stop_pending", None)
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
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
            (task_id, execution_id, pid, json.dumps(identity)),
        )
        conn.commit()

    cleanup_observations = []

    def cleanup_after_commit(cleanup_task_id, cleanup_pid, **kwargs):
        with get_db_conn() as check:
            row = check.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            ledger_count = check.execute(
                "SELECT COUNT(*) FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ?",
                (task_id, execution_id),
            ).fetchone()[0]
        assert row["status"] == ("blocked" if route == "stop" else "todo")
        assert row["worker_pid"] is None
        assert "superseded_worker_stop_pending" not in json.loads(row["metadata"])
        assert ledger_count == 0
        cleanup_observations.append((cleanup_task_id, cleanup_pid, kwargs))

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")

    def invoke_route():
        return (
            tasks_routes.stop_task_session(task_id)
            if route == "stop"
            else tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))
        )

    with (
        patch.object(dispatcher, "stop_task_worker") as stop,
        patch.object(
            process_manager,
            "cleanup_stopped_task_worker",
            side_effect=cleanup_after_commit,
        ) as cleanup,
        patch.object(
            tasks_routes,
            "transition_task",
            wraps=tasks_routes.transition_task,
        ) as transition,
    ):
        stop.side_effect = [True, current_stop_succeeds]
        if current_stop_succeeds:
            result = invoke_route()
        else:
            with pytest.raises(RuntimeError, match="current worker PID is alive"):
                invoke_route()
    assert [call.kwargs["pid"] for call in stop.call_args_list] == [
        pid,
        current_pid,
    ]
    assert [call.kwargs["identity"] for call in stop.call_args_list] == [
        identity,
        current_identity,
    ]
    assert [call.kwargs["execution_id"] for call in stop.call_args_list] == [
        execution_id,
        current_execution_id,
    ]
    assert all(
        call.kwargs["worker_teardown_snapshot"]["worker_pid"] == current_pid
        for call in stop.call_args_list
    )
    if not current_stop_succeeds:
        transition.assert_not_called()
        cleanup.assert_not_called()
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM superseded_worker_stops "
                "WHERE task_id = ? AND worker_execution_id = ?",
                (task_id, execution_id),
            ).fetchone()[0]
        saved_meta = json.loads(row["metadata"])
        assert row["status"] == source_status
        assert row["worker_pid"] == current_pid
        assert saved_meta["worker_execution_id"] == current_execution_id
        assert saved_meta["worker_process_identity"] == current_identity
        if include_pending_marker:
            assert saved_meta["superseded_worker_stop_pending"] == {
                "pid": pid,
                "identity": identity,
                "worker_execution_id": execution_id,
                "assignee": "zf-builder",
            }
        else:
            assert "superseded_worker_stop_pending" not in saved_meta
        assert ledger_count == 1
        return
    assert result["ok"] is True
    if route == "stop":
        assert transition.call_args.kwargs["worker_execution_id"] == current_execution_id
    snapshot = transition.call_args.kwargs["worker_teardown_snapshot"]
    assert snapshot["status"] == source_status
    assert json.loads(snapshot["metadata"])["worker_execution_id"] == (
        current_execution_id
    )
    assert json.loads(snapshot["metadata"])["worker_process_identity"] == (
        current_identity
    )
    assert transition.call_args.kwargs["caller_managed_transaction"] is True
    assert [
        (observed_pid, kwargs["identity"], kwargs["execution_id"])
        for _, observed_pid, kwargs in cleanup_observations
    ] == [
        (pid, identity, execution_id),
        (current_pid, current_identity, current_execution_id),
    ]


@pytest.mark.parametrize("route", ["stop", "move"])
def test_dashboard_stop_fails_closed_for_unresolvable_ledger_only_quarantines(
    initialized_db, monkeypatch, route
):
    import dispatcher

    task_id = f"guard-unresolvable-quarantine-{route}"
    current_pid = 4246
    _seed_task(
        task_id,
        current_pid,
        status="running",
        record_pid_column=True,
        column_worker_pid=current_pid,
    )
    current_identity = _worker_identity(current_pid)
    with get_db_conn() as conn:
        metadata = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        metadata["worker_pid"] = current_pid
        metadata["worker_process_identity"] = current_identity
        metadata["worker_execution_id"] = f"current-{task_id}"
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.execute(
            "CREATE TABLE superseded_worker_stops ("
            "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
            "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
            "created_at INTEGER NOT NULL, board_slug TEXT, "
            "state TEXT NOT NULL DEFAULT 'quarantined', "
            "PRIMARY KEY (task_id, worker_execution_id))"
        )
        for index, pid in enumerate((4243, 4244), start=1):
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, identity, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    task_id,
                    f"exec-{index}",
                    pid,
                    json.dumps(_worker_identity(pid)) if index == 1 else "{",
                    index,
                ),
            )
        conn.commit()

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with (
        patch.object(dispatcher, "stop_task_worker") as stop,
        patch.object(tasks_routes, "transition_task") as transition,
        pytest.raises(RuntimeError, match="quarantined.*missing or ambiguous"),
    ):
        if route == "stop":
            tasks_routes.stop_task_session(task_id)
        else:
            tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    stop.assert_not_called()
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    assert row["status"] == "running"
    assert row["worker_pid"] == current_pid
    assert count == 2


def test_task_commit_failure_does_not_end_profile_session(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-profile-session-commit-failure"
    _seed_task(task_id, 4242, record_pid_column=True, column_worker_pid=4242)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata["session_id"] = "profile-session"
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()

    state_db = initialized_db.parent / "profile-state.db"
    with sqlite3.connect(state_db) as pconn:
        pconn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, ended_at INTEGER)"
        )
        pconn.execute(
            "INSERT INTO sessions (id, ended_at) VALUES ('profile-session', NULL)"
        )
    monkeypatch.setattr(
        tasks_routes,
        "resolve_profile_state_db",
        lambda profile: state_db if profile == "zf-builder" else None,
    )

    real_get_db_conn = tasks_routes.get_db_conn

    class _CommitFailureConnection:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def commit(self):
            raise sqlite3.OperationalError("injected task commit failure")

    @contextmanager
    def failing_task_connection():
        with real_get_db_conn() as conn:
            yield _CommitFailureConnection(conn)

    monkeypatch.setattr(tasks_routes, "get_db_conn", failing_task_connection)
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with (
        patch.object(dispatcher, "stop_task_worker", return_value=True),
        patch.object(process_manager, "cleanup_stopped_task_worker") as cleanup,
        pytest.raises(sqlite3.OperationalError, match="injected task commit failure"),
    ):
        tasks_routes.stop_task_session(task_id)

    cleanup.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert json.loads(row["metadata"])["session_id"] == "profile-session"
    with sqlite3.connect(state_db) as pconn:
        ended_at = pconn.execute(
            "SELECT ended_at FROM sessions WHERE id = 'profile-session'"
        ).fetchone()[0]
    assert ended_at is None

@pytest.mark.parametrize("route", ["stop", "move"])
def test_quarantine_ledger_delete_failure_rolls_back_task_transition(
    initialized_db, monkeypatch, route
):
    import dispatcher

    task_id = f"guard-quarantine-delete-failure-{route}"
    pid = 4245
    current_pid = 4247
    _seed_task(
        task_id, current_pid, record_pid_column=True, column_worker_pid=current_pid
    )
    execution_id = f"quarantined-{task_id}"
    current_execution_id = f"current-{task_id}"
    identity = _worker_identity(pid)
    current_identity = _worker_identity(current_pid)
    with get_db_conn() as conn:
        metadata = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        metadata["worker_pid"] = current_pid
        metadata["worker_process_identity"] = current_identity
        metadata["worker_execution_id"] = current_execution_id
        metadata["superseded_worker_stop_pending"] = {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": execution_id,
            "assignee": "zf-builder",
        }
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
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
            (task_id, execution_id, pid, json.dumps(identity)),
        )
        conn.execute(
            "CREATE TRIGGER fail_quarantine_delete "
            "BEFORE DELETE ON superseded_worker_stops "
            "BEGIN SELECT RAISE(ABORT, 'injected quarantine ledger deletion failure'); END"
        )
        conn.commit()
        original_metadata = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["metadata"]

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with (
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(
            process_manager, "cleanup_stopped_task_worker"
        ) as cleanup,
        pytest.raises(
            sqlite3.IntegrityError, match="injected quarantine ledger deletion failure"
        ),
    ):
        if route == "stop":
            tasks_routes.stop_task_session(task_id)
        else:
            tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    assert [call.kwargs["pid"] for call in stop.call_args_list] == [pid, current_pid]
    assert [call.kwargs["identity"] for call in stop.call_args_list] == [
        identity,
        current_identity,
    ]
    assert [call.kwargs["execution_id"] for call in stop.call_args_list] == [
        execution_id,
        current_execution_id,
    ]
    cleanup.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()[0]
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
    assert row["status"] == "running"
    assert row["metadata"] == original_metadata
    assert "superseded_worker_stop_pending" in json.loads(row["metadata"])
    assert ledger_count == 1
    assert activity_count == 0


def test_stop_route_resolves_quarantine_without_current_execution_when_not_running(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-stop-quarantine-no-current-execution"
    pid = 4244
    _seed_task(
        task_id,
        None,
        status="blocked",
        record_pid_column=True,
        column_worker_pid=None,
    )
    execution_id = f"quarantined-{task_id}"
    identity = _worker_identity(pid)
    with get_db_conn() as conn:
        metadata = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        metadata.pop("worker_pid", None)
        metadata.pop("worker_execution_id", None)
        metadata["superseded_worker_stop_pending"] = {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": execution_id,
            "assignee": "zf-builder",
        }
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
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
            (task_id, execution_id, pid, json.dumps(identity)),
        )
        conn.commit()

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with (
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(process_manager, "cleanup_stopped_task_worker"),
    ):
        result = tasks_routes.stop_task_session(task_id)

    assert result["status"] == "blocked"
    assert stop.call_args.kwargs["execution_id"] == execution_id
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()[0]
    metadata = json.loads(row["metadata"])
    assert row["status"] == "blocked"
    assert "superseded_worker_stop_pending" not in metadata
    assert "worker_execution_id" not in metadata
    assert ledger_count == 0


def test_dashboard_stop_defers_when_quarantine_is_missing(
    initialized_db,
):
    import dispatcher

    task_id = "guard-quarantine-missing"
    _seed_task(task_id, None, record_pid_column=True, column_worker_pid=None)
    with get_db_conn() as conn:
        metadata = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()["metadata"]
        )
        metadata["superseded_worker_stop_pending"] = {
            "worker_execution_id": f"exec-{task_id}"
        }
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.execute(
            "CREATE TABLE superseded_worker_stops ("
            "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
            "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
            "created_at INTEGER NOT NULL, board_slug TEXT, "
            "state TEXT NOT NULL DEFAULT 'quarantined', "
            "PRIMARY KEY (task_id, worker_execution_id))"
        )
        conn.commit()

    with (
        patch.object(dispatcher, "stop_task_worker") as stop,
        pytest.raises(RuntimeError, match="quarantined identity"),
    ):
        tasks_routes.stop_task_session(task_id)

    stop.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert "superseded_worker_stop_pending" in json.loads(row["metadata"])


def test_stop_route_does_not_adopt_worker_attached_after_workerless_snapshot(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-stop-worker-attached-after-snapshot"
    _seed_task(task_id, None, record_pid_column=True, column_worker_pid=None)
    recorder = _install_recorder(monkeypatch, live_pids=[4242])
    real_stop = process_manager.stop_task_worker
    replacement_metadata = {
        "worker_pid": 4242,
        "worker_execution_id": "exec-attached-after-snapshot",
        "worker_process_identity": _worker_identity(4242),
    }
    seen_snapshots = []

    def attach_then_stop(task_id, *, cursor, worker_teardown_snapshot, **kwargs):
        seen_snapshots.append(dict(worker_teardown_snapshot))
        cursor.execute(
            """
            UPDATE tasks
            SET worker_pid = 4242, started_at = 2000, metadata = ?
            WHERE id = ?
            """,
            (json.dumps(replacement_metadata), task_id),
        )
        cursor.connection.commit()
        return real_stop(
            task_id,
            cursor=cursor,
            worker_teardown_snapshot=worker_teardown_snapshot,
            **kwargs,
        )

    monkeypatch.setattr(dispatcher, "stop_task_worker", attach_then_stop)

    with pytest.raises(RuntimeError, match="Cannot complete task stop"):
        tasks_routes.stop_task_session(task_id)

    assert len(seen_snapshots) == 1
    assert seen_snapshots[0] == {
        "status": "running",
        "assignee": "zf-builder",
        "metadata": json.dumps(
            {
                "worker_pid": None,
                "worker_execution_id": f"exec-{task_id}",
            }
        ),
        "worker_pid": None,
        "started_at": None,
    }
    assert recorder.calls == []
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-builder"
    assert row["worker_pid"] == 4242
    assert row["started_at"] == 2000
    assert json.loads(row["metadata"]) == replacement_metadata




@pytest.mark.parametrize("route", ["stop", "move"])
def test_operator_stop_preserves_replacement_execution_after_teardown_race(
    initialized_db, monkeypatch, tmp_path, route
):
    task_id = f"guard-stop-race-{route}"
    _seed_task(task_id, 4242, record_pid_column=True)
    identity = _task_identity(task_id)
    proc = MagicMock(pid=4242)
    proc._zerofactory_worker_execution_id = f"exec-{task_id}"
    monkeypatch.setitem(_active_workers, task_id, proc)
    _set_active_worker_db_identity(proc, identity["db_path"], identity)
    home = tmp_path / "hermes"
    monkeypatch.setattr(process_manager, "get_hermes_home", lambda: home)
    exit_file = process_manager.get_exit_file_path(
        task_id, identity=identity, db_path=identity["db_path"]
    )
    temp_file = type(exit_file)(f"{exit_file}.tmp")
    exit_file.write_text("old exit\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")

    replacement_metadata = {
        "worker_pid": 5151,
        "worker_execution_id": f"exec-replacement-{route}",
        "worker_process_identity": _worker_identity(5151),
    }
    real_stop = process_manager.stop_task_worker

    def replace_execution(task_id, *, cursor, **kwargs):
        stopped = real_stop(task_id, cursor=cursor, **kwargs)
        cursor.execute(
            """
            UPDATE tasks
            SET status = 'running', worker_pid = 5151, started_at = 2000,
                metadata = ?
            WHERE id = ?
            """,
            (json.dumps(replacement_metadata), task_id),
        )
        cursor.connection.commit()
        return stopped

    monkeypatch.setattr("dispatcher.stop_task_worker", replace_execution)

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            return_value="attempt",
        ),
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.is_pid_alive", side_effect=[True, False]
        ),
        patch(
            "dispatcher.process_manager.inspect_process_identity", return_value=True
        ),
        patch("dispatcher.process_manager.terminate_process_group", return_value=True),
    ):
        if route == "stop":
            with pytest.raises(process_manager.WorkerTeardownUnconfirmed):
                tasks_routes.stop_task_session(task_id)
        else:
            # The move route translates the typed teardown-snapshot refusal
            # (the replacement-worker race) into 409 with the refusal's own
            # message.
            with pytest.raises(HTTPException) as refusal:
                tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))
            assert refusal.value.status_code == 409
            assert "changed after teardown" in refusal.value.detail

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        activity_count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    assert row["status"] == "running"
    assert row["assignee"] == "zf-builder"
    assert row["worker_pid"] == 5151
    assert row["started_at"] == 2000
    assert json.loads(row["metadata"]) == replacement_metadata
    assert activity_count == 0
    assert _active_workers[task_id] is proc
    assert exit_file.read_text(encoding="utf-8") == "old exit\n"
    assert temp_file.read_text(encoding="utf-8") == "partial\n"
def test_triage_move_marker_failure_prevents_transition_and_signal(initialized_db):
    task_id = "guard-triage-move"
    _seed_task(task_id, 4242, status="triage", record_pid_column=True)

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            side_effect=OSError("marker unavailable"),
        ),
        patch("dispatcher.process_manager.is_pid_alive") as is_alive,
        patch("dispatcher.process_manager.inspect_process_identity") as inspect,
        patch("dispatcher.process_manager._worker_process_group_gone") as group_probe,
        patch("dispatcher.process_manager.terminate_process_group") as terminate,
        patch.object(tasks_routes, "transition_task") as transition,
        pytest.raises(
            process_manager.WorkerTeardownUnconfirmed
        ) as exc_info,
    ):
        tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    assert exc_info.value.is_worker_teardown_unconfirmed
    assert exc_info.value.is_stop_marker_error
    is_alive.assert_not_called()
    inspect.assert_not_called()
    group_probe.assert_not_called()
    transition.assert_not_called()
    terminate.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "triage"


@pytest.mark.parametrize(
    "worker_pid", [1, 0, -3, True, "junk", None, 4242, 99999]
)
def test_route_fails_closed_when_dispatcher_is_unavailable(
    initialized_db,
    dispatcher_unavailable,
    transitions,
    monkeypatch,
    worker_pid,
):
    task_id = f"guard-unavailable-{worker_pid!r}"
    _seed_task(task_id, worker_pid)
    recorder = _install_recorder(monkeypatch, live_pids={4242, 99999})

    with pytest.raises(RuntimeError, match="marker support"):
        tasks_routes.stop_task_session(task_id)

    assert recorder.calls == []
    assert transitions == []
    with get_db_conn() as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assert row["status"] == "running"


def test_obstructed_marker_directory_aborts_route_before_signal_or_transition(
    initialized_db, transitions, monkeypatch, tmp_path
):
    task_id = "guard-obstructed"
    _seed_task(task_id, 4242)
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    (hermes_home / "zerofactory-stop-markers").write_text("obstructed")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    recorder = _install_recorder(monkeypatch, live_pids={4242})

    with (
        patch("dispatcher.process_manager.is_pid_alive") as is_alive,
        patch("dispatcher.process_manager.inspect_process_identity") as inspect,
        patch("dispatcher.process_manager._worker_process_group_gone") as group_probe,
        patch("dispatcher.process_manager.terminate_process_group") as terminate,
        pytest.raises(
            process_manager.WorkerTeardownUnconfirmed
        ) as exc_info,
    ):
        tasks_routes.stop_task_session(task_id)

    assert exc_info.value.is_worker_teardown_unconfirmed
    assert exc_info.value.is_stop_marker_error
    is_alive.assert_not_called()
    inspect.assert_not_called()
    group_probe.assert_not_called()
    assert recorder.calls == []
    terminate.assert_not_called()
    assert transitions == []
    with get_db_conn() as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assert row["status"] == "running"


@pytest.mark.parametrize("symlink_alias", [False, True])
def test_db_initialization_rejects_reserved_marker_paths_before_open(
    tmp_path, monkeypatch, symlink_alias
):
    hermes_home = tmp_path / "hermes"
    marker_root = hermes_home / "zerofactory-stop-markers"
    reserved_database = marker_root / "board.db"
    if symlink_alias:
        marker_root.mkdir(parents=True)
        alias = tmp_path / "alias" / "board.db"
        alias.parent.mkdir()
        try:
            alias.symlink_to(reserved_database)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        configured_database = alias
    else:
        configured_database = reserved_database

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(configured_database))
    with pytest.raises(ValueError, match="reserved stop-marker directory"):
        init_db(force=True)

    assert not reserved_database.exists()
    if not symlink_alias:
        assert not marker_root.exists()


def test_stop_preserves_unconfirmed_handoff_without_exact_worker_target(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-stop-unconfirmed-handoff-without-target"
    _seed_task(task_id, None)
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
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()
        before = conn.execute(
            "SELECT status, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        before_values = tuple(before)

    with (
        patch.object(dispatcher, "stop_task_worker") as stop_worker,
        patch.object(tasks_routes, "transition_task") as transition,
    ):
        result = tasks_routes.stop_task_session(task_id)

    assert result["stopped"] is False
    assert result["outcome"] == "unconfirmed"
    stop_worker.assert_not_called()
    transition.assert_not_called()
    with get_db_conn() as conn:
        after = conn.execute(
            "SELECT status, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert tuple(after) == before_values
    saved = json.loads(after["metadata"])
    assert saved["reviewer_handoff_pending"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["worker_teardown_unconfirmed"] is True


def test_move_to_done_preserves_unconfirmed_handoff_without_exact_target(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-move-unconfirmed-handoff-without-target"
    _seed_task(task_id, None)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata.update(
            {
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()
        before = conn.execute(
            "SELECT status, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        before_values = tuple(before)

    with (
        patch.object(dispatcher, "stop_task_worker") as stop_worker,
        patch.object(tasks_routes, "transition_task") as transition,
    ):
        result = tasks_routes.move_task(
            task_id, TaskMove(status="done", actor="user", no_pr=True)
        )

    assert result["outcome"] == "unconfirmed"
    assert result["status"] == "running"
    stop_worker.assert_not_called()
    transition.assert_not_called()
    with get_db_conn() as conn:
        after = conn.execute(
            "SELECT status, worker_pid, started_at, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert tuple(after) == before_values
    saved = json.loads(after["metadata"])
    assert saved["reviewer_handoff_pending"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["worker_teardown_unconfirmed"] is True

def test_stop_clears_confirmed_worker_teardown_flags_and_preserves_handoff(
    initialized_db, monkeypatch
):
    import dispatcher

    task_id = "guard-stop-clears-handoff-flags"
    _seed_task(task_id, 4242, record_pid_column=True)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
                "awaiting_pr": True,
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()

    with (
        patch.object(dispatcher, "stop_task_worker", return_value=True),
        patch.object(process_manager, "cleanup_stopped_task_worker"),
    ):
        result = tasks_routes.stop_task_session(task_id)

    assert result["status"] == "blocked"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "blocked"
    assert row["worker_pid"] is None
    assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
    assert "worker_teardown_unconfirmed" not in saved
    assert saved["reviewer_handoff_pending"] is True
    assert saved["awaiting_pr"] is True


def test_failed_stop_preserves_worker_teardown_flags(initialized_db):
    import dispatcher

    task_id = "guard-stop-retains-handoff-flags"
    _seed_task(task_id, 4242, record_pid_column=True)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()

    with (
        patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
        patch.object(tasks_routes, "transition_task") as transition,
        pytest.raises(RuntimeError, match="current worker PID is alive"),
    ):
        tasks_routes.stop_task_session(task_id)

    stop.assert_called_once()
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["worker_pid"] == 4242
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["worker_teardown_unconfirmed"] is True
    assert saved["reviewer_handoff_pending"] is True


@pytest.mark.parametrize("route", ["stop", "move"])
@pytest.mark.parametrize("conflict", ["pid", "identity"])
def test_stop_routes_reject_conflicting_current_and_quarantined_identity(
    initialized_db, monkeypatch, route, conflict
):
    import dispatcher

    task_id = f"guard-quarantine-current-conflict-{route}-{conflict}"
    current_pid = 4242
    _seed_task(task_id, current_pid, record_pid_column=True)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        execution_id = metadata["worker_execution_id"]
        current_identity = metadata["worker_process_identity"]
        quarantine_pid = current_pid + 1 if conflict == "pid" else current_pid
        quarantine_identity = (
            _worker_identity(quarantine_pid)
            if conflict == "pid"
            else _worker_identity(current_pid)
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
            (
                task_id,
                execution_id,
                quarantine_pid,
                json.dumps(quarantine_identity),
            ),
        )
        conn.commit()

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with (
        patch.object(dispatcher, "stop_task_worker") as stop,
        patch.object(tasks_routes, "transition_task") as transition,
        patch.object(process_manager, "cleanup_stopped_task_worker") as cleanup,
        pytest.raises(RuntimeError, match="conflicts with quarantined worker identity"),
    ):
        if route == "stop":
            tasks_routes.stop_task_session(task_id)
        else:
            tasks_routes.move_task(task_id, TaskMove(status="todo", actor="user"))

    stop.assert_not_called()
    transition.assert_not_called()
    cleanup.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        quarantine = conn.execute(
            "SELECT pid, identity FROM superseded_worker_stops "
            "WHERE task_id = ? AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["worker_pid"] == current_pid
    assert saved["worker_execution_id"] == execution_id
    assert saved["worker_process_identity"] == current_identity
    assert quarantine["pid"] == quarantine_pid
    assert json.loads(quarantine["identity"]) == quarantine_identity
