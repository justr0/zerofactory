"""A live session turn must not share its worktree with the next worker.

A worker session's turn can outlive the worker process: Hermes delivers a
background-process notification as a follow-up turn in the same gateway-hosted
session after the turn-cap exit, the wrapper's exit artifact books the failure,
and the turn keeps editing the task worktree (incident 2026-12-10, task
zf-jz-3c534604: two follow-up turns ran for 35 minutes each while two retries
were spawned into the same worktree, and both failures were booked as
``attempt 1/3`` because the completion report erased the failure budget).

Hermes v1.0.0 has no supported cross-process interrupt for a gateway-hosted
turn, so the dispatcher waits: no requeue, no attachment and no packaging while
the one live-turn definition holds, and a park for a human once the bounded
wait expires. The liveness tests read a fixture ``sessions`` table with the
columns ``id``, ``ended_at``, ``last_activity_at`` and ``cwd`` — never a live
profile database.
"""

import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import dispatcher
import dispatcher.process_manager as process_manager
import dispatcher.session_turns as session_turns
import dispatcher.worker_spawner as worker_spawner
from dashboard.db import get_db_conn
from dispatcher.config import StepTracker, _active_workers
from dispatcher.reaper import reap_active_workers
from dispatcher.session_turns import (
    LIVE_TURN_WAIT_SECONDS,
    execution_turn_is_live,
    find_execution_session,
)
from dispatcher.worker_handoff import with_execution_token
from dispatcher.worker_spawner import (
    WorkerSpawnRejected,
    ensure_previous_turn_is_over,
)

T0 = 1_800_000_000
EXECUTION_ID = "a" * 32


@pytest.fixture
def create_task(api_client, default_board):
    def create(title, **fields):
        response = api_client.post(
            "/api/plugins/zerofactory/tasks",
            json={"title": title, "board_slug": default_board, **fields},
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

    return create


def _persisted_task(task_id):
    with get_db_conn() as conn:
        return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def _persisted_meta(task_id):
    return json.loads(_persisted_task(task_id)["metadata"])


def _task_comments(task_id):
    with get_db_conn() as conn:
        return [
            row["body"]
            for row in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        ]


def _activity_actions(task_id):
    with get_db_conn() as conn:
        return [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        ]


def _worker_identity(pid: int) -> dict:
    namespace = process_manager._pid_namespace_identity(_current_pid()) or (1, 2)
    return {
        "version": process_manager._WORKER_IDENTITY_VERSION,
        "db_path": str(process_manager._effective_marker_db_path(None)),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": process_manager._kernel_boot_id() or "test-boot",
        "token": uuid.uuid4().hex,
        "pid_namespace": list(namespace),
    }


def _current_pid() -> int:
    import os

    return os.getpid()


def _attach_builder_worker(task_id, execution_id, pid=7171, extra_metadata=None):
    """Persist a running builder task owned by ``execution_id`` with a dead worker.

    Merges into the task's current metadata the way the dispatcher's claim does,
    so keys the previous dispatch booked (``worker_failure_retries``,
    ``last_worker_failure``) survive a re-attach.
    """
    identity = _worker_identity(pid)
    metadata = {
        "worker_execution_id": execution_id,
        "worker_pid": pid,
        "worker_process_identity": identity,
        # The incident state: the task's own session entry already reads
        # failed with its end time, while the Hermes row stays open.
        "sessions": [
            {
                "session_id": None,
                "agent": "zf-builder",
                "status": "failed",
                "started_at": T0 - 3600,
                "ended_at": T0 - 60,
                "pid": pid,
            }
        ],
        **(extra_metadata or {}),
    }
    with get_db_conn() as conn, conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        try:
            current = json.loads(row["metadata"]) if row and row["metadata"] else {}
        except (TypeError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        current.update(metadata)
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = ?, started_at = ?, metadata = ? WHERE id = ?",
            (pid, T0 - 3600, json.dumps(current), task_id),
        )
    return identity


def _reap_builder_exit(task_id, identity, now, pid=7171):
    """Let the real reaper observe the worker's exit code 1."""
    mock_proc = MagicMock()
    mock_proc.pid = pid
    mock_proc.poll.return_value = 1
    _active_workers[task_id] = mock_proc
    process_manager._set_active_worker_db_identity(mock_proc, None, identity)
    with get_db_conn() as conn, conn:
        return reap_active_workers(conn.cursor(), now=now)


@pytest.fixture
def _clean_worker_registry():
    with patch.dict(_active_workers, clear=True):
        yield


@pytest.fixture
def _synthetic_pid_namespace(monkeypatch):
    namespace = process_manager._pid_namespace_identity(_current_pid()) or (1, 2)
    monkeypatch.setattr(
        process_manager, "_pid_namespace_identity", lambda _pid: namespace
    )
    monkeypatch.setattr(
        dispatcher, "terminate_worker_process", lambda *_args, **_kwargs: True
    )


def _write_fixture_state_db(
    tmp_path,
    execution_id,
    *,
    ended_at=None,
    last_activity_at=None,
    cwd="/task/worktree",
):
    """A fixture profile state.db: sessions(id, ended_at, last_activity_at, cwd)."""
    db = tmp_path / "profiles" / "zf-builder" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    with conn:
        # IF NOT EXISTS: several installs share one fixture db per test
        # (e.g. a closed row plus a second dispatch's open row).
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "id TEXT PRIMARY KEY, ended_at REAL, last_activity_at REAL, cwd TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "session_id TEXT, role TEXT, content TEXT)"
        )
        session_id = f"local-{uuid.uuid4().hex}"
        conn.execute(
            "INSERT INTO sessions (id, ended_at, last_activity_at, cwd) "
            "VALUES (?, ?, ?, ?)",
            (session_id, ended_at, last_activity_at, cwd),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES (?, 'user', ?)",
            (session_id, with_execution_token("Task prompt", execution_id)),
        )
    conn.close()
    return db


def _set_row_activity(db, stamp):
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sessions SET last_activity_at = ?", (stamp,))


def _set_row_ended(db, stamp):
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sessions SET ended_at = ?", (stamp,))


@pytest.fixture
def live_turn_profile(tmp_path, monkeypatch):
    """Install a fixture profile state.db and point the turn lookup at it."""
    holder: dict = {}

    def install(execution_id, **row):
        db = _write_fixture_state_db(tmp_path, execution_id, **row)
        holder["db"] = db
        return db

    monkeypatch.setattr(
        session_turns,
        "resolve_profile_state_db",
        lambda profile: holder.get("db"),
    )
    return install


# ---------------------------------------------------------------------------
# The one live-turn definition (fixture sessions table, never a live profile)
# ---------------------------------------------------------------------------


def test_live_turn_definition_reads_the_fixture_sessions_table(
    tmp_path, live_turn_profile
):
    # Open row with activity later than the anchor minus the cycle: live.
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    assert find_execution_session(EXECUTION_ID, "zf-builder") is not None
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is True
    # The same row with only older activity is idle and must not block.
    _set_row_activity(db, T0 - 300)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False


def test_live_turn_definition_ignores_closed_and_foreign_rows(live_turn_profile):
    # A closed session row is a turn that is over.
    live_turn_profile(EXECUTION_ID, ended_at=T0 - 1, last_activity_at=T0 - 2)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False
    # Another dispatch's token never blocks this task.
    live_turn_profile(uuid.uuid4().hex, last_activity_at=T0 - 1)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False
    # Without any readable profile transcript there is no live turn either.
    assert execution_turn_is_live(uuid.uuid4().hex, "zf-builder", T0, now=T0) is False


# ---------------------------------------------------------------------------
# Stop before retry: the exit failure acts on the turn before the task moves
# ---------------------------------------------------------------------------


def test_exit_failure_waits_out_the_live_turn_before_requeueing(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
):
    """Modelled on the incident at 14:26:07: the metadata session entry already
    reads failed, the Hermes row is open and its activity is fresher than the
    failure time minus the cycle interval. The exit failure must act on the
    turn before the task becomes todo, and no retry may spawn until it is
    over. A fix that only wrote ``ended_at`` fails the running assertions."""
    task_id = create_task("Exit failure while a follow-up turn runs")
    identity = _attach_builder_worker(task_id, EXECUTION_ID)
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)

    assert _reap_builder_exit(task_id, identity, now=T0) == 0
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    meta = _persisted_meta(task_id)
    # The wait record fixes the bounded wait's anchor at the detection time.
    assert meta["last_worker_failure"]["failed_at"] == T0
    assert meta["last_worker_failure"]["worker_execution_id"] == EXECUTION_ID
    assert meta["last_worker_failure"]["profile"] == "zf-builder"
    assert not any("Retrying" in body for body in _task_comments(task_id))

    # The turn keeps working: the task must not become todo while it runs.
    _set_row_activity(db, T0 + 30)
    assert _reap_builder_exit(task_id, identity, now=T0 + 60) == 0
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    assert _persisted_meta(task_id)["last_worker_failure"]["failed_at"] == T0

    # The turn ends: only then does the failure book exactly as before.
    _set_row_ended(db, T0 + 80)
    assert _reap_builder_exit(task_id, identity, now=T0 + 90) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    assert _persisted_meta(task_id)["worker_failure_retries"] == 1
    assert any(
        "Retrying: Worker process exited with code 1 (attempt 1/3)" in body
        for body in _task_comments(task_id)
    )


def test_closed_row_or_stale_activity_keeps_today_s_retry(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    tmp_path,
    monkeypatch,
):
    """With the Hermes row closed, or open with only older activity, the retry
    behaves exactly as today: same status, comment and timing."""
    for label, row in (
        ("closed", {"ended_at": T0 - 40, "last_activity_at": T0 - 60}),
        ("stale", {"last_activity_at": T0 - 120}),
    ):
        task_id = create_task(f"Retry today when the row is {label}")
        execution_id = uuid.uuid4().hex
        identity = _attach_builder_worker(task_id, execution_id)
        db = _write_fixture_state_db(tmp_path, execution_id, **row)
        monkeypatch.setattr(
            session_turns,
            "resolve_profile_state_db",
            lambda profile, _db=db: _db,
        )
        assert _reap_builder_exit(task_id, identity, now=T0) == 1
        row_now = _persisted_task(task_id)
        assert (row_now["status"], row_now["assignee"]) == ("todo", "zf-builder")
        assert _persisted_meta(task_id)["worker_failure_retries"] == 1
        assert any(
            "Retrying: Worker process exited with code 1 (attempt 1/3)" in body
            for body in _task_comments(task_id)
        )


def test_live_turn_outlives_the_bounded_wait_and_parks(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
):
    task_id = create_task("Turn still live at the end of the wait")
    identity = _attach_builder_worker(
        task_id,
        EXECUTION_ID,
        extra_metadata={
            "worker_failure_retries": 0,
            "last_worker_failure": {
                "retcode": 1,
                "reason": "Worker process exited with code 1",
                "failed_at": T0 - LIVE_TURN_WAIT_SECONDS - 60,
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
            },
        },
    )
    live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)

    assert _reap_builder_exit(task_id, identity, now=T0) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    meta = _persisted_meta(task_id)
    assert meta["permanently_blocked"] is True
    assert meta["blocked_reason_type"] == "stuck"
    assert meta["worker_failure_retries"] == 1
    assert "session turn" in meta["blocked_reason"]
    assert "parked for human review" in meta["blocked_reason"]
    assert any("session turn" in body for body in _task_comments(task_id))


# ---------------------------------------------------------------------------
# The attach point refuses a worker while the previous turn is live
# ---------------------------------------------------------------------------


def test_spawn_refuses_to_attach_while_the_previous_turn_is_live(tmp_path, monkeypatch):
    task_meta = {
        "last_worker_failure": {
            "retcode": 1,
            "failed_at": T0 - 10,
            "worker_execution_id": "b" * 32,
            "profile": "zf-builder",
        }
    }
    db = _write_fixture_state_db(tmp_path, "b" * 32, last_activity_at=T0 - 5)
    monkeypatch.setattr(session_turns, "resolve_profile_state_db", lambda profile: db)
    with pytest.raises(WorkerSpawnRejected) as rejected:
        ensure_previous_turn_is_over("task-x", task_meta, "zf-builder")
    assert "session turn is still live" in str(rejected.value)

    # The same execution with its row closed attaches again.
    _set_row_ended(db, T0 - 1)
    ensure_previous_turn_is_over("task-x", task_meta, "zf-builder")


def test_spawn_attach_ignores_idle_rows_and_unrecorded_failures(tmp_path, monkeypatch):
    # An open row whose activity is older than the failure window is idle.
    task_meta = {
        "last_worker_failure": {
            "retcode": 1,
            "failed_at": T0,
            "worker_execution_id": "c" * 32,
            "profile": "zf-builder",
        }
    }
    db = _write_fixture_state_db(tmp_path, "c" * 32, last_activity_at=T0 - 300)
    monkeypatch.setattr(session_turns, "resolve_profile_state_db", lambda profile: db)
    # The one live-turn definition calls the idle row idle.
    assert execution_turn_is_live("c" * 32, "zf-builder", T0, now=T0) is False

    # Spy on the guard's refusal log and on the turn lookup it consults.
    real_is_live = session_turns.execution_turn_is_live
    is_live_calls: list[tuple[str, str, int]] = []

    def spy_is_live(execution_id, profile, anchor_ts):
        is_live_calls.append((execution_id, profile, anchor_ts))
        return real_is_live(execution_id, profile, anchor_ts)

    monkeypatch.setattr(worker_spawner, "execution_turn_is_live", spy_is_live)
    refusals: list[str] = []
    monkeypatch.setattr(
        worker_spawner,
        "_log",
        SimpleNamespace(error=lambda *args: refusals.append("refused")),
    )

    # The idle row is consulted once, found not live, and the attach is left
    # untouched: no refusal is logged and the spawn is not blocked.
    ensure_previous_turn_is_over("task-x", task_meta, "zf-builder")
    assert is_live_calls == [("c" * 32, "zf-builder", T0)]
    assert refusals == []

    # No failure record: nothing to wait for, the guard never consults the
    # definition, so it neither refuses nor blocks the spawn.
    is_live_calls.clear()
    ensure_previous_turn_is_over("task-x", {}, "zf-builder")
    assert is_live_calls == []
    assert refusals == []


def test_spawn_agent_worker_refuses_to_attach_over_a_live_turn(tmp_path, monkeypatch):
    """The attach guard runs inside ``spawn_agent_worker`` itself: in the
    modelled incident state no process is created and the spawn fails with a
    logged reason."""
    db = _write_fixture_state_db(tmp_path, "b" * 32, last_activity_at=T0 - 5)
    monkeypatch.setattr(session_turns, "resolve_profile_state_db", lambda profile: db)
    task_meta = {
        "worker_execution_id": "e" * 32,
        "last_worker_failure": {
            "retcode": 1,
            "failed_at": T0 - 10,
            "worker_execution_id": "b" * 32,
            "profile": "zf-builder",
        },
    }
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        digest_reviewer_git_context=lambda *args, **kwargs: "",
    )
    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value=sys.executable),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(worker_spawner, "build_minimal_child_env", return_value={}),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(
            worker_spawner,
            "build_shell_wrapper",
            side_effect=lambda cmd, _prefix, **_kwargs: cmd,
        ),
        patch("paths.get_hermes_home", return_value=tmp_path / "hermes"),
        patch("profile_manager.ensure_plugin_symlinks"),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(
            os.environ, {"ZEROFACTORY_DB": str(tmp_path / "missing.db")}, clear=False
        ),
        patch.dict(worker_spawner._active_workers),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        with pytest.raises(WorkerSpawnRejected) as rejected:
            worker_spawner.spawn_agent_worker(
                task_id="task-live-turn",
                title="A live turn still holds the worktree",
                description="Task description",
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path / "worktree"),
                branch_name="task/live-turn",
                metadata=json.dumps(task_meta),
            )
    assert "session turn is still live" in str(rejected.value)
    mock_popen.assert_not_called()


# ---------------------------------------------------------------------------
# Consecutive failures accumulate through the real retry and re-dispatch path
# ---------------------------------------------------------------------------


def _redispatch(task_id, monkeypatch, session_id):
    monkeypatch.setattr(
        dispatcher,
        "spawn_agent_worker",
        MagicMock(return_value=(8000, session_id)),
    )
    monkeypatch.setattr(dispatcher, "reap_active_workers", MagicMock(return_value=0))
    result = dispatcher.run_dispatch_cycle(Path(os.environ["ZEROFACTORY_DB"]))
    assert result["ok"] and not result.get("skipped"), result
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    return json.loads(row["metadata"])["worker_execution_id"]


def test_three_consecutive_exit_failures_accumulate(
    create_task,
    initialized_db,
    tmp_path,
    monkeypatch,
    _synthetic_pid_namespace,
    _clean_worker_registry,
):
    # No fixture transcript: the turn lookup degrades to "no session" instead
    # of reading any live profile database.
    monkeypatch.setattr(
        session_turns,
        "resolve_profile_state_db",
        lambda profile: tmp_path / "absent" / "state.db",
    )
    task_id = create_task("Three strikes through the real re-dispatch path")
    (tmp_path / "worktree").mkdir()
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET workspace_path = ? WHERE id = ?",
            (str(tmp_path / "worktree"), task_id),
        )

    identity = _attach_builder_worker(task_id, "1111" * 8)
    assert _reap_builder_exit(task_id, identity, now=T0) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    assert _persisted_meta(task_id)["worker_failure_retries"] == 1
    assert sum("attempt 1/3" in body for body in _task_comments(task_id)) == 1

    execution_id = _redispatch(task_id, monkeypatch, "session-2")
    assert execution_id != "1111" * 8
    identity = _attach_builder_worker(task_id, execution_id)
    assert _reap_builder_exit(task_id, identity, now=T0 + 60) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    assert _persisted_meta(task_id)["worker_failure_retries"] == 2
    assert sum("attempt 2/3" in body for body in _task_comments(task_id)) == 1

    execution_id = _redispatch(task_id, monkeypatch, "session-3")
    identity = _attach_builder_worker(task_id, execution_id)
    assert _reap_builder_exit(task_id, identity, now=T0 + 120) == 1
    row = _persisted_task(task_id)
    # The permanent-failure outcome: one orchestrator recovery attempt.
    assert (row["status"], row["assignee"]) == ("todo", "zf-orchestrator")
    meta = _persisted_meta(task_id)
    assert meta["worker_failure_retries"] == 3
    assert meta["triage_phase"] == "recovery"
    actions = _activity_actions(task_id)
    assert actions.count("worker_failed") == 2
    assert actions.count("worker_failed_permanently") == 1


# ---------------------------------------------------------------------------
# Same stop on the successful handoff, before packaging
# ---------------------------------------------------------------------------


def _packaging_task(create_task, execution_id):
    task_id = create_task("Handed off, turn still running")
    metadata = {
        "worker_execution_id": execution_id,
        "builder_completion_reported": execution_id,
        "awaiting_pr": True,
        "sessions": [
            {
                "session_id": None,
                "agent": "zf-builder",
                "status": "finished",
                "started_at": T0 - 3600,
                "ended_at": T0 - 60,
                "pid": 7171,
            }
        ],
    }
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = NULL, started_at = NULL, metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
    return task_id


def test_packaging_waits_for_the_live_turn_and_parks_past_the_bound(
    create_task, live_turn_profile
):
    from dispatcher.scheduler import _packaging_turn_is_clear

    steps = StepTracker("packaging-turn")
    row = None
    meta = None

    def gate(task_id, now):
        nonlocal row, meta
        row = _persisted_task(task_id)
        meta = _persisted_meta(task_id)
        with get_db_conn() as conn:
            return _packaging_turn_is_clear(
                conn, conn.cursor(), row, meta, task_id, "zf-builder", now, steps
            )

    task_id = _packaging_task(create_task, EXECUTION_ID)
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)

    assert gate(task_id, T0) is False
    assert _persisted_meta(task_id)["packaging_turn_wait_since"] == T0
    assert _persisted_task(task_id)["status"] == "running"

    # The turn ends: packaging proceeds and the wait marker is cleared.
    _set_row_ended(db, T0 - 1)
    assert gate(task_id, T0 + 30) is True
    assert "packaging_turn_wait_since" not in _persisted_meta(task_id)

    # A turn still live past the bound parks the task instead of committing.
    task_id = _packaging_task(create_task, "d" * 32)
    live_turn_profile("d" * 32, last_activity_at=T0 - 5)
    stale_meta = _persisted_meta(task_id)
    stale_meta["packaging_turn_wait_since"] = T0 - LIVE_TURN_WAIT_SECONDS - 1
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(stale_meta), task_id),
        )
    assert gate(task_id, T0) is False
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert "session turn" in row["blocked_reason"]
