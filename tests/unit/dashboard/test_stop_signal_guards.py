"""Regression tests for the dashboard stop-route fallback signal guards.

Incident zf-jz-e274ee61: when the dispatcher import failed, the stop route's
fallback signalled whatever ``worker_pid`` was recorded in task metadata via
``os.killpg(int(wpid), 15)``. A stale or placeholder pid such as ``1``
broadcast SIGTERM to every process the caller may signal
(``os.killpg(1, sig) == kill(-1, sig)``). These tests pin the numeric
validation and sig-0 liveness probe now guarding that path.
"""

from __future__ import annotations

import errno
import json
import sys

import pytest

from dashboard.db import get_db_conn
from dashboard.routes import tasks as tasks_routes


class _SignalRecorder:
    """Stands in for ``os.kill``/``os.killpg``; records real signal attempts.

    ``kill(pid, 0)`` is the route's liveness probe: it succeeds only for pids
    in ``live_pids`` and raises ``ProcessLookupError`` otherwise, so no real
    signal ever reaches the host during a test.
    """

    def __init__(self, live_pids=()):
        self.live_pids = set(live_pids)
        self.calls = []

    def kill(self, pid, sig):
        if sig == 0:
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
    monkeypatch.setattr(tasks_routes.os, "killpg", recorder.killpg)
    return recorder


@pytest.fixture
def forced_fallback(monkeypatch):
    """Force the route's per-call dispatcher imports to fail.

    ``stop_task_session`` resolves ``stop_task_worker`` on every call via both
    ``from ...dispatcher import ...`` and ``from dispatcher import ...``; a
    ``None`` entry in ``sys.modules`` makes both raise ``ImportError``,
    reproducing the environment the fallback branch exists for.
    """
    monkeypatch.setitem(sys.modules, "dispatcher", None)


@pytest.fixture
def transitions(monkeypatch):
    """Record the status transition so tests can prove cleanup still ran."""
    seen = []

    def _record(conn, task_id, target_status, **kwargs):
        seen.append((task_id, target_status, kwargs.get("metadata_patch")))
        return {"ok": True}

    monkeypatch.setattr(tasks_routes, "transition_task", _record)
    return seen


def _seed_task(task_id: str, worker_pid: object) -> None:
    with get_db_conn() as conn:
        with conn:
            conn.execute(
                "INSERT INTO boards (slug, created_at, updated_at)"
                " VALUES ('guard-board', 1, 1)"
            )
            conn.execute(
                "INSERT INTO tasks (id, board_slug, title, status, assignee,"
                " metadata, created_at, updated_at)"
                " VALUES (?, 'guard-board', 'guard task', 'running',"
                " 'zf-builder', ?, 1, 1)",
                (task_id, json.dumps({"worker_pid": worker_pid})),
            )


@pytest.mark.parametrize("worker_pid", [1, 0, -3, True, "junk", None])
def test_fallback_refuses_placeholder_worker_pids(
    initialized_db,
    forced_fallback,
    transitions,
    monkeypatch,
    worker_pid,
):
    """Placeholder pids get no probe and no signal; cleanup still runs."""
    task_id = f"guard-unsafe-{worker_pid!r}"
    _seed_task(task_id, worker_pid)
    recorder = _install_recorder(monkeypatch)

    result = tasks_routes.stop_task_session(task_id)

    assert result["ok"] is True
    assert result["stopped"] is True
    # Neither the sig-0 probe nor any real signal may fire for these values.
    assert recorder.calls == []
    assert transitions == [(task_id, "blocked", transitions[0][2])]
    patch = transitions[0][2]
    assert patch is not None
    assert "worker_pid" not in patch
    assert patch["blocked_reason"] == "AI session stopped by user"


def test_fallback_signals_live_worker_pid_via_killpg(
    initialized_db,
    forced_fallback,
    transitions,
    monkeypatch,
):
    """A numerically safe, provably live pid is still group-terminated."""
    _seed_task("guard-live", 4242)
    recorder = _install_recorder(monkeypatch, live_pids={4242})

    result = tasks_routes.stop_task_session("guard-live")

    assert result["ok"] is True
    assert recorder.calls == [("killpg", 4242, 15)]
    assert transitions[0][0] == "guard-live"
    assert "worker_pid" not in (transitions[0][2] or {})


def test_fallback_refuses_dead_worker_pid(
    initialized_db,
    forced_fallback,
    transitions,
    monkeypatch,
):
    """A pid the sig-0 probe cannot find is dropped; no signal, no error."""
    _seed_task("guard-dead", 99999)
    recorder = _install_recorder(monkeypatch)

    result = tasks_routes.stop_task_session("guard-dead")

    assert result["ok"] is True
    assert recorder.calls == []
    assert transitions[0][0] == "guard-dead"
    assert transitions[0][1] == "blocked"
