"""A live session turn must not share its worktree with the next worker.

A worker session's turn can outlive the worker process: Hermes delivers a
background-process notification as a follow-up turn in the same gateway-hosted
session after the turn-cap exit, and the turn keeps editing the task worktree
(incident 2026-12-10, task zf-jz-3c534604). The dispatcher stops that turn
through the worker profile's own gateway — the owner-side ``session.interrupt``
RPC via ``connect_gateway``, verified against a real gateway with a faked
provider (the turn of a SIGKILLed worker client was interrupted and its tool
process reaped). Only a stop the gateway cannot confirm leaves the task waiting
out the one live-turn definition within a bounded time, parked for a human past
it; a positively identified live turn is kept as the durable turn fence, which
survives operator requeues and accepted completions. The liveness tests read a
fixture ``sessions`` table (``id``, ``ended_at``, ``last_activity_at``, ``cwd``)
— never a live profile database.
"""

import json
import os
import sqlite3
import sys
import uuid
from contextlib import asynccontextmanager, contextmanager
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
    TURN_FENCE_KEY,
    execution_turn_is_live,
)
from dispatcher.worker_handoff import HEADER_INSTRUCTION, with_execution_token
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
    return os.getpid()


def _attach_builder_worker(task_id, execution_id, pid=7171, extra_metadata=None):
    """Persist a running builder task owned by ``execution_id`` with a dead
    worker, merging metadata the way the dispatcher's claim does."""
    identity = _worker_identity(pid)
    _merge_task_metadata(
        task_id,
        {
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
        },
        worker_pid=pid,
        started_at=T0 - 3600,
    )
    return identity


def _merge_task_metadata(
    task_id,
    metadata,
    *,
    status="running",
    updated_at=None,
    worker_pid=None,
    started_at=None,
):
    """Merge metadata into the task the way the dispatcher's claim does."""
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
            "UPDATE tasks SET status = ?, assignee = 'zf-builder', "
            "worker_pid = ?, started_at = ?, updated_at = ?, metadata = ? "
            "WHERE id = ?",
            (
                status,
                worker_pid,
                started_at,
                updated_at if updated_at is not None else T0,
                json.dumps(current),
                task_id,
            ),
        )
    return current


def _attach_orphan_worker(task_id, execution_id, extra_metadata=None, updated_at=None):
    """A running builder row with no process evidence (the orphan branch's shape)."""
    return _merge_task_metadata(
        task_id,
        {"worker_execution_id": execution_id, **(extra_metadata or {})},
        updated_at=updated_at if updated_at is not None else T0 - 300,
    )


def _attach_detached_packaging(task_id, execution_id, extra_metadata=None):
    """Persist a detached packaging row: accepted handoff, no worker evidence."""
    return _merge_task_metadata(
        task_id,
        {
            "builder_completion_reported": execution_id,
            "awaiting_pr": True,
            **(extra_metadata or {}),
        },
    )


def _reap_builder_exit(task_id, identity, now, pid=7171, retcode=1):
    """Let the real reaper observe the worker's exit code."""
    mock_proc = MagicMock()
    mock_proc.pid = pid
    mock_proc.poll.return_value = retcode
    _active_workers[task_id] = mock_proc
    process_manager._set_active_worker_db_identity(mock_proc, None, identity)
    with get_db_conn() as conn, conn:
        return reap_active_workers(conn.cursor(), now=now)


class _FakeGatewaySession:
    """A gateway whose turns outlive their worker clients: ``running`` only
    flips when the dispatcher delivers ``session.interrupt``, and stops are
    tracked per session id so one fake serves several installs in a test."""

    def __init__(self, generation=4):
        self.generation = generation
        self.running = True
        self._stopped: set[str] = set()
        self.calls = []

    def is_running(self, session_id):
        return session_id not in self._stopped

    def stop(self, session_id):
        self._stopped.add(session_id)
        self.running = False


class _FakeGatewayClient:
    def __init__(self, session):
        self._session = session

    async def rpc(self, method, *, _timeout=None, **params):
        session = self._session
        session.calls.append((method, dict(params)))
        if method == "session.resume":
            return {
                "running": session.is_running(params["session_id"]),
                "execution_generation": session.generation,
            }
        if method == "session.interrupt":
            session.stop(params["session_id"])
            return {"execution_state": "running"}
        raise AssertionError(f"unexpected gateway RPC {method}")


def _install_fake_gateway(monkeypatch, session):
    """Point the dispatcher's stop at a fake gateway instead of Hermes."""

    @asynccontextmanager
    async def connect_gateway(endpoint=None, subject=None, *, max_size=None):
        yield _FakeGatewayClient(session)

    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.gateway_client",
        SimpleNamespace(connect_gateway=connect_gateway),
    )
    monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "hermes_scope",
        SimpleNamespace(
            push_state=lambda **kwargs: object(), pop_state=lambda token: None
        ),
    )
    return session


def _fixture_session_id(db, *, last=False):
    with sqlite3.connect(db) as conn:
        query = "SELECT id FROM sessions"
        query += " ORDER BY rowid DESC LIMIT 1" if last else " LIMIT 1"
        return conn.execute(query).fetchone()[0]


def _interrupt_call(db, session, *, last=False):
    """The interrupt RPC the dispatcher must deliver for this fixture row."""
    return (
        "session.interrupt",
        {
            "session_id": _fixture_session_id(db, last=last),
            "execution_generation": session.generation,
        },
    )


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


# The one live-turn definition (fixture sessions table, never a live profile)


def test_live_turn_definition(tmp_path, live_turn_profile):
    # Open row with activity later than the anchor minus the cycle: live.
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is True
    # The same row with only older activity is idle and must not block.
    _set_row_activity(db, T0 - 300)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False
    # A closed session row is a turn that is over.
    _set_row_ended(db, T0 - 1)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False
    # Another dispatch's token never blocks this task.
    live_turn_profile(uuid.uuid4().hex, last_activity_at=T0 - 1)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False
    # Without any readable profile transcript there is no live turn either.
    assert execution_turn_is_live(uuid.uuid4().hex, "zf-builder", T0, now=T0) is False


def test_lookup_fails_closed(tmp_path, monkeypatch, live_turn_profile):
    """Uncertainty never authorizes a worktree write: only a successful check
    with no live match, or an execution that cannot have a session, is clear.
    A batch of 51 newer malformed header-like messages must not hide the older
    valid one — the lookup iterates the cursor to the first valid header, so a
    batch bound can never clear a live row."""
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO messages (session_id, role, content) VALUES (?, 'user', ?)",
            [
                (
                    _fixture_session_id(db),
                    HEADER_INSTRUCTION + f"\nZEROFACTORY_WORKER_EXECUTION_ID=bad-{i}",
                )
                for i in range(51)
            ],
        )
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is True

    # Two open rows carrying the token are ambiguous: fail closed, never idle.
    _write_fixture_state_db(tmp_path, EXECUTION_ID, last_activity_at=T0 - 5)
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is True

    # A transcript that cannot be read is unverifiable: fail closed.
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    monkeypatch.setattr(
        session_turns, "resolve_profile_state_db", lambda profile: corrupt
    )
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is True

    # A readable but schema-less state.db carries no evidence of any dispatch:
    # a successful check with no live match, not an unreadable one.
    empty = tmp_path / "empty" / "state.db"
    empty.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(empty).close()
    monkeypatch.setattr(
        session_turns, "resolve_profile_state_db", lambda profile: empty
    )
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False

    # A missing transcript cannot host the execution's session: clear.
    monkeypatch.setattr(
        session_turns,
        "resolve_profile_state_db",
        lambda profile: tmp_path / "absent" / "state.db",
    )
    assert execution_turn_is_live(EXECUTION_ID, "zf-builder", T0, now=T0) is False


# Stop before retry: the exit failure acts on the turn before the task moves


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
    over; a fix that only wrote ``ended_at`` fails the running assertions."""
    task_id = create_task("Exit failure while a follow-up turn runs")
    identity = _attach_builder_worker(task_id, EXECUTION_ID)
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)

    assert _reap_builder_exit(task_id, identity, now=T0) == 0
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    meta = _persisted_meta(task_id)
    # The fence fixes the bounded wait's anchor at the detection time.
    assert meta[TURN_FENCE_KEY]["worker_execution_id"] == EXECUTION_ID
    assert meta[TURN_FENCE_KEY]["profile"] == "zf-builder"
    assert meta[TURN_FENCE_KEY]["anchor"] == T0
    assert not any("Retrying" in body for body in _task_comments(task_id))

    # The turn keeps working: the task must not become todo while it runs.
    _set_row_activity(db, T0 + 30)
    assert _reap_builder_exit(task_id, identity, now=T0 + 60) == 0
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    assert _persisted_meta(task_id)[TURN_FENCE_KEY]["anchor"] == T0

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


def test_confirmed_gateway_stop_books_the_failure_immediately(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
    monkeypatch,
):
    """The stop reaches the running turn: the fake gateway's writer only stops
    when the dispatcher delivers ``session.interrupt``, and the failure books
    the moment the writer stops. A fix that only wrote ``ended_at`` would never
    send the interrupt."""
    task_id = create_task("Exit failure stopped through the gateway")
    identity = _attach_builder_worker(task_id, EXECUTION_ID)
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    session = _install_fake_gateway(monkeypatch, _FakeGatewaySession())

    assert _reap_builder_exit(task_id, identity, now=T0) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    meta = _persisted_meta(task_id)
    assert meta["worker_failure_retries"] == 1
    assert any(
        "Retrying: Worker process exited with code 1 (attempt 1/3)" in body
        for body in _task_comments(task_id)
    )
    # The writer received the interrupt, aimed at the live session's row with
    # its current execution generation.
    assert _interrupt_call(db, session) in session.calls
    assert session.running is False
    # The confirmed stop cleared the fence together with the failure.
    assert TURN_FENCE_KEY not in meta


def test_closed_row_or_stale_activity_keeps_today_s_retry(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    tmp_path,
    monkeypatch,
):
    """Row closed, or open with only older activity: the retry runs as today."""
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
            TURN_FENCE_KEY: {
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
                "anchor": T0 - LIVE_TURN_WAIT_SECONDS - 60,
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
    # The park keeps the two-writers evidence in its own fence: an operator
    # Recover must not re-dispatch into the live worktree.
    assert meta[TURN_FENCE_KEY]["worker_execution_id"] == EXECUTION_ID


# Consecutive failures accumulate through the real retry and re-dispatch path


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
    api_client,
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
    # The retried builder's accepted completion report goes through the move
    # route: the handoff enters packaging without resetting the count.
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
    assert _persisted_meta(task_id)["worker_failure_retries"] == 1
    identity = _attach_builder_worker(task_id, execution_id)
    assert _reap_builder_exit(task_id, identity, now=T0 + 60) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    assert _persisted_meta(task_id)["worker_failure_retries"] == 2
    assert sum("attempt 2/3" in body for body in _task_comments(task_id)) == 1

    execution_id = _redispatch(task_id, monkeypatch, "session-3")
    assert _persisted_meta(task_id)["worker_failure_retries"] == 2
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


# Same stop on the successful handoff, before packaging


def _drive_packaging(task_id, tmp_path, precommit=(True, "", 0)):
    """Run the real packaging entry with the git plumbing mocked. Returns the
    precommit calls; ``pull_and_merge_main`` fails so a passing precommit stops
    the run before any push or PR."""
    import dispatcher
    from dispatcher.scheduler import _package_and_open_pr

    calls = []

    def _precommit(*args, **kwargs):
        calls.append(args)
        return precommit

    with get_db_conn() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        meta = json.loads(row["metadata"])
        with (
            patch.multiple(
                dispatcher,
                clean_stale_git_locks=MagicMock(),
                get_git_dir=MagicMock(return_value=None),
                get_status_files=MagicMock(return_value=([], [])),
                check_unresolved_conflicts_safe=MagicMock(return_value=(True, [], "")),
                run_deterministic_precommit=MagicMock(side_effect=_precommit),
                run_deterministic_slop_gate=MagicMock(return_value=(True, "", 0)),
                pull_and_merge_main=MagicMock(return_value=(False, [], "stop")),
                _handle_local_merge_conflict=MagicMock(),
            ),
            patch(
                "dispatcher.scheduler.subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            cursor = conn.cursor()
            _package_and_open_pr(
                conn,
                cursor,
                row,
                meta,
                row["workspace_path"],
                tmp_path,
                None,
                None,
                Path(os.environ["ZEROFACTORY_DB"]),
                T0,
            )
    return calls


def test_accepted_handoff_holds_packaging_until_the_turn_ends(
    create_task,
    api_client,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
    tmp_path,
    monkeypatch,
):
    """Through the accepted handoff and the reaper: successful reaping strips
    the lookup keys, the durable fence keeps the token and a fixed anchor even
    when the transcript row is clear at reap time, and packaging does not reach
    precommit until the turn ends — including one that starts in between."""
    task_id = create_task("Handed off, turn starts between reap and packaging")
    identity = _attach_builder_worker(task_id, EXECUTION_ID)
    db = live_turn_profile(EXECUTION_ID, ended_at=T0 - 40, last_activity_at=T0 - 60)
    (tmp_path / "worktree").mkdir()
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET workspace_path = ? WHERE id = ?",
            (str(tmp_path / "worktree"), task_id),
        )
    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": EXECUTION_ID,
        },
    )
    assert response.status_code == 200, response.text

    assert _reap_builder_exit(task_id, identity, now=T0, retcode=0) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    meta = _persisted_meta(task_id)
    # The handoff retired both lookup keys; the fence keeps the identity and
    # a fixed anchor even though the row was closed at reap time.
    assert "worker_execution_id" not in meta
    assert "builder_completion_reported" not in meta
    assert meta["awaiting_pr"] is True
    fence = meta[TURN_FENCE_KEY]
    assert fence["worker_execution_id"] == EXECUTION_ID
    assert fence["profile"] == "zf-builder"
    assert fence["anchor"] == T0

    # A follow-up turn starts on the row that was clear at reap time: without
    # a confirming stop, packaging defers and precommit never runs.
    _set_row_ended(db, None)
    _set_row_activity(db, T0 + 30)
    assert _drive_packaging(task_id, tmp_path) == []
    assert TURN_FENCE_KEY in _persisted_meta(task_id)

    # The gateway stop confirms the late turn's end: packaging proceeds.
    session = _install_fake_gateway(monkeypatch, _FakeGatewaySession())
    assert len(_drive_packaging(task_id, tmp_path)) == 1
    assert _interrupt_call(db, session) in session.calls
    assert session.running is False
    assert TURN_FENCE_KEY not in _persisted_meta(task_id)


def test_precommit_failure_after_the_fence_clears_is_recorded(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
    tmp_path,
):
    """The fence-clearing pass carries its refreshed snapshot: a precommit
    failure on that same pass is recorded, not dropped by a stale CAS."""
    task_id = create_task("Precommit fails on the fence-clearing pass")
    _attach_detached_packaging(
        task_id,
        EXECUTION_ID,
        extra_metadata={
            TURN_FENCE_KEY: {
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
                "anchor": T0,
            }
        },
    )
    live_turn_profile(EXECUTION_ID, ended_at=T0 - 40, last_activity_at=T0 - 60)
    (tmp_path / "worktree").mkdir()
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET workspace_path = ? WHERE id = ?",
            (str(tmp_path / "worktree"), task_id),
        )

    assert len(_drive_packaging(task_id, tmp_path, precommit=(False, "boom", 1))) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    meta = _persisted_meta(task_id)
    assert meta["precommit_retries"] == 1
    assert meta["last_precommit_error"] == "boom"
    # The gate's cleanup committed before precommit ran; the failure handler's
    # guarded write still matched the refreshed snapshot.
    assert TURN_FENCE_KEY not in meta
    assert any(
        "Deterministic Precommit Failed" in body and "Attempt 1/3" in body
        for body in _task_comments(task_id)
    )


def test_packaging_turn_past_the_bound_parks_with_the_fence(
    create_task,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
    tmp_path,
):
    task_id = create_task("Packaging turn outlived the wait")
    identity = _attach_builder_worker(
        task_id,
        EXECUTION_ID,
        extra_metadata={
            "builder_completion_reported": EXECUTION_ID,
            "awaiting_pr": True,
            TURN_FENCE_KEY: {
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
                "anchor": T0 - LIVE_TURN_WAIT_SECONDS - 1,
            },
        },
    )
    live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    (tmp_path / "worktree").mkdir()
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET workspace_path = ?, worker_pid = NULL, "
            "started_at = NULL WHERE id = ?",
            (str(tmp_path / "worktree"), task_id),
        )
    assert _drive_packaging(task_id, tmp_path) == []
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert "session turn" in row["blocked_reason"]
    fence = _persisted_meta(task_id)[TURN_FENCE_KEY]
    assert fence["worker_execution_id"] == EXECUTION_ID


def test_recover_keeps_the_turn_fence_and_dispatch_waits(
    create_task,
    api_client,
    initialized_db,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    live_turn_profile,
    tmp_path,
    monkeypatch,
):
    """Park -> Recover -> dispatch: the fence survives the requeue, and the
    dispatch cycle refuses before any worktree mutation while it is live."""
    task_id = create_task("Turn fence outlives the park and the recover")
    identity = _attach_builder_worker(
        task_id,
        EXECUTION_ID,
        extra_metadata={
            "worker_failure_retries": 0,
            TURN_FENCE_KEY: {
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
                "anchor": T0 - LIVE_TURN_WAIT_SECONDS - 60,
            },
        },
    )
    db = live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    assert _reap_builder_exit(task_id, identity, now=T0) == 1
    assert _persisted_task(task_id)["status"] == "blocked"

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/recover", json={"actor": "operator"}
    )
    assert response.status_code == 200, response.text
    assert _persisted_task(task_id)["status"] == "todo"
    meta = _persisted_meta(task_id)
    # The operator reset clears the failure bookkeeping but not the fence.
    assert "last_worker_failure" not in meta
    assert meta[TURN_FENCE_KEY]["worker_execution_id"] == EXECUTION_ID

    # The re-dispatch refuses at the shared gate ahead of checkout
    # provisioning, the pre-implementation merge and the worker.
    (tmp_path / "worktree").mkdir()
    spawn = MagicMock(return_value=(8000, "session-2"))
    setup_worktree = MagicMock(return_value=None)
    merge = MagicMock(return_value=(True, [], ""))
    monkeypatch.setattr(dispatcher, "spawn_agent_worker", spawn)
    monkeypatch.setattr(dispatcher, "setup_worktree", setup_worktree)
    monkeypatch.setattr(dispatcher, "pull_and_merge_main", merge)
    monkeypatch.setattr(dispatcher, "reap_active_workers", MagicMock(return_value=0))
    result = dispatcher.run_dispatch_cycle(Path(os.environ["ZEROFACTORY_DB"]))
    assert result["ok"] and not result.get("skipped"), result
    setup_worktree.assert_not_called()
    merge.assert_not_called()
    spawn.assert_not_called()
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")

    # Once the turn is over the same cycle dispatches normally.
    _set_row_ended(db, T0 - 1)
    result = dispatcher.run_dispatch_cycle(Path(os.environ["ZEROFACTORY_DB"]))
    assert result["ok"] and not result.get("skipped"), result
    spawn.assert_called_once()
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    assert json.loads(row["metadata"])["worker_execution_id"] != EXECUTION_ID


# The workerless orphan branch shares the common stop/wait decision


def test_orphan_waits_on_detection_parks_past_the_bound_and_stops(
    create_task,
    _clean_worker_registry,
    live_turn_profile,
    monkeypatch,
):
    """The orphan recovery shares the failure paths' stop/wait decision: an
    unconfirmed stop waits anchored on this detection — never on the row's
    age — and parks past the bound; a confirmed stop lets recovery proceed."""
    # First detection on an old row, stop unconfirmed: the task stays running
    # and the fence is anchored at this detection, not at the row's age.
    task_id = create_task("Orphan anchored on detection")
    execution_id = uuid.uuid4().hex
    _attach_orphan_worker(task_id, execution_id, updated_at=T0 - 3000)
    live_turn_profile(execution_id, last_activity_at=T0 - 5)
    with get_db_conn() as conn, conn:
        assert reap_active_workers(conn.cursor(), now=T0) == 0
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    fence = _persisted_meta(task_id)[TURN_FENCE_KEY]
    assert fence["worker_execution_id"] == execution_id
    assert fence["anchor"] == T0

    # The same live turn, its detection wait already past the bound: parked,
    # with the fence kept for any operator requeue.
    task_id = create_task("Orphan past the bound")
    _attach_orphan_worker(
        task_id,
        EXECUTION_ID,
        extra_metadata={
            TURN_FENCE_KEY: {
                "worker_execution_id": EXECUTION_ID,
                "profile": "zf-builder",
                "anchor": T0 - LIVE_TURN_WAIT_SECONDS - 60,
            }
        },
        updated_at=T0 - 3000,
    )
    live_turn_profile(EXECUTION_ID, last_activity_at=T0 - 5)
    with get_db_conn() as conn, conn:
        assert reap_active_workers(conn.cursor(), now=T0) == 1
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert "session turn" in row["blocked_reason"]
    assert (
        _persisted_meta(task_id)[TURN_FENCE_KEY]["worker_execution_id"] == EXECUTION_ID
    )

    # A confirmed stop lets the normal recovery proceed instead of waiting.
    task_id = create_task("Orphan with a stoppable live turn")
    stop_execution_id = uuid.uuid4().hex
    _attach_orphan_worker(task_id, stop_execution_id)
    db = live_turn_profile(stop_execution_id, last_activity_at=T0 - 5)
    session = _install_fake_gateway(monkeypatch, _FakeGatewaySession())
    with get_db_conn() as conn, conn:
        reap_active_workers(conn.cursor(), now=T0)
    assert _interrupt_call(db, session, last=True) in session.calls
    assert session.running is False
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
    assert TURN_FENCE_KEY not in _persisted_meta(task_id)
