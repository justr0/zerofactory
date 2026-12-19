"""Unit tests for dispatcher-initiated worker stops not being booked as crashes.

The dispatcher stops workers on purpose when it re-routes their task (new review
round, PR merged, verdict recorded). Those processes exit with a signal status
and the reaper used to spend the task's failure budget on them, retrying the
same role and parking the task after three stops.
"""

import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import dispatcher.process_manager as process_manager
from dispatcher.config import _active_workers
from dispatcher.legacy_checkout_fence import REFUSAL, active
from dispatcher.process_manager import (
    ProcessGroupSignalSentUnconfirmed,
    ProcessState,
    StopMarkerError,
    _ensure_stop_marker_dir,
    _pid_is_ancestor,
    _stop_marker_path,
    _stop_marker_locations,
    _sweep_stale_stop_markers,
    consume_deliberate_stop,
    forget_deliberate_stop,
    get_exit_file_path,
    mark_deliberate_stop,
    terminate_process_group,
    terminate_task_worker,
    terminate_worker_process,
)
from dispatcher.reaper import reap_active_workers
from dispatcher.state_machine import InvalidStateTransitionError, transition_task

TASK_ID = "zf-jz-stop0001"
MALFORMED_MARKER_TASK_ID = "zf-jz-stop0002"
EXECUTION_ID = "exec-current"


def _termination_that_signaled(*args, **kwargs):
    kwargs["_signal_started"][0] = True
    return True


def _worker_identity(pid: int, db_path=None) -> dict[str, object]:
    namespace = process_manager._pid_namespace_identity(os.getpid()) or (1, 2)
    return {
        "version": 2,
        "db_path": str(process_manager._effective_marker_db_path(db_path)),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": process_manager._kernel_boot_id() or "test-boot",
        "token": uuid.uuid4().hex,
        "pid_namespace": list(namespace),
    }


def _set_task_identity(conn: sqlite3.Connection, db_path=None):
    row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()
    metadata = json.loads(row["metadata"])
    identity = _worker_identity(int(metadata["worker_pid"]), db_path)
    metadata["worker_process_identity"] = identity
    conn.execute(
        "UPDATE tasks SET metadata = ? WHERE id = ?",
        (json.dumps(metadata), TASK_ID),
    )
    return identity


def _attach_worker_handle(proc, db_path=None, identity=None):
    identity = identity or _worker_identity(int(proc.pid), db_path)
    process_manager._set_active_worker_db_identity(proc, db_path, identity)
    return identity


@pytest.fixture(autouse=True)
def _clean_registries(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    _active_workers.pop(MALFORMED_MARKER_TASK_ID, None)
    yield
    _active_workers.pop(TASK_ID, None)
    _active_workers.pop(MALFORMED_MARKER_TASK_ID, None)


@pytest.fixture
def _synthetic_pid_namespace(monkeypatch):
    """Make fake worker PIDs testable as absent in the current procfs view."""
    namespace = process_manager._pid_namespace_identity(os.getpid()) or (1, 2)
    monkeypatch.setattr(
        process_manager, "_pid_namespace_identity", lambda _pid: namespace
    )

    import dispatcher

    monkeypatch.setattr(
        dispatcher, "terminate_worker_process", lambda *_args, **_kwargs: True
    )


def _board_db(
    status: str = "running", assignee: str = "zf-reviewer"
) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT,
            assignee TEXT,
            metadata TEXT,
            updated_at INTEGER,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            actor TEXT,
            action TEXT,
            details TEXT,
            created_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            author TEXT,
            body TEXT,
            created_at INTEGER
        )
        """
    )
    now = 9000
    meta = {
        "worker_pid": 7171,
        "worker_execution_id": EXECUTION_ID,
        "worker_process_identity": _worker_identity(7171),
        "session_id": "sess-stop",
        "started_at": now - 100,
        "sessions": [
            {
                "session_id": "sess-stop",
                "agent": assignee,
                "status": "ongoing",
                "started_at": now - 100,
            }
        ],
    }
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'Stop Task', ?, ?, ?, ?, ?)",
        (TASK_ID, status, assignee, json.dumps(meta), now - 100, now - 100),
    )
    conn.commit()
    return conn


def _activity(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [
        (row[0], row[1])
        for row in conn.execute(
            "SELECT action, details FROM task_activity WHERE task_id = ? ORDER BY id",
            (TASK_ID,),
        ).fetchall()
    ]


# --- marker helpers -------------------------------------------------------


def test_mark_and_consume_deliberate_stop_matches_pid_and_execution():
    mark_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID)
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID) is True
    # Consumed: a second look must not exempt anything else.
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID) is False


def test_stale_marker_does_not_mask_a_later_workers_crash():
    mark_deliberate_stop(TASK_ID, 4242, execution_id="exec-old")
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID) is False
    # A different execution using the same PID cannot inherit old stop evidence.
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id="exec-old") is True


@pytest.mark.parametrize(
    "task_id,pid", [(None, 10), (TASK_ID, None), (TASK_ID, 0), (TASK_ID, -3)]
)
def test_mark_deliberate_stop_ignores_unusable_input(task_id, pid):
    mark_deliberate_stop(task_id, pid, execution_id=EXECUTION_ID)
    assert _stop_marker_path(TASK_ID).exists() is False
    assert consume_deliberate_stop(TASK_ID, 10, execution_id=EXECUTION_ID) is False


def test_marker_survives_the_process_that_wrote_it():
    """The dashboard or a CLI child stops the worker; the gateway's reaper reads it."""
    marker = _stop_marker_path(TASK_ID)
    code = (
        "from dispatcher.process_manager import mark_deliberate_stop;"
        f"mark_deliberate_stop({TASK_ID!r}, 31337, execution_id={EXECUTION_ID!r})"
    )
    subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert json.loads(marker.read_text())["pid"] == 31337
    assert (
        consume_deliberate_stop(TASK_ID, "31337", execution_id=EXECUTION_ID) is True
    )  # pid may come from metadata
    assert marker.exists() is False


def test_forget_deliberate_stop_removes_only_the_matching_marker():
    attempt_id = mark_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID)
    forget_deliberate_stop(
        TASK_ID, 9999, execution_id=EXECUTION_ID, attempt_id=attempt_id
    )
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID) is True
    attempt_id = mark_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID)
    forget_deliberate_stop(
        TASK_ID, 4242, execution_id=EXECUTION_ID, attempt_id=attempt_id
    )
    assert consume_deliberate_stop(TASK_ID, 4242, execution_id=EXECUTION_ID) is False


def test_same_database_markers_are_shared_across_hermes_profiles(tmp_path, monkeypatch):
    database = tmp_path / "board.db"
    shared_home = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(shared_home / "profiles" / "zf-reviewer"))
    mark_deliberate_stop(TASK_ID, 4242, db_path=database, execution_id=EXECUTION_ID)
    reviewer_marker = _stop_marker_path(TASK_ID, db_path=database)

    monkeypatch.setenv("HERMES_HOME", str(shared_home / "profiles" / "zf-goldfish"))
    assert _stop_marker_path(TASK_ID, db_path=database) == reviewer_marker
    assert (
        consume_deliberate_stop(
            TASK_ID, 4242, db_path=database, execution_id=EXECUTION_ID
        )
        is True
    )


def test_distinct_databases_have_isolated_stop_markers(tmp_path):
    first_db = tmp_path / "first.db"
    second_db = tmp_path / "second.db"
    mark_deliberate_stop(TASK_ID, 4242, db_path=first_db, execution_id=EXECUTION_ID)

    assert (
        _stop_marker_path(TASK_ID, first_db).parent
        != _stop_marker_path(TASK_ID, second_db).parent
    )
    assert (
        consume_deliberate_stop(
            TASK_ID, 4242, db_path=second_db, execution_id=EXECUTION_ID
        )
        is False
    )
    assert (
        consume_deliberate_stop(
            TASK_ID, 4242, db_path=first_db, execution_id=EXECUTION_ID
        )
        is True
    )


def test_explicit_lock_override_does_not_change_marker_namespace(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "HERMES_HOME", str(tmp_path / "hermes" / "profiles" / "zf-reviewer")
    )
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "lock-one"))
    marker_one = _stop_marker_path(TASK_ID, tmp_path / "board.db")
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "lock-two"))
    assert _stop_marker_path(TASK_ID, tmp_path / "board.db") == marker_one


def test_explicit_database_path_is_used_for_stop_and_reaping(
    tmp_path, monkeypatch, _synthetic_pid_namespace
):
    env_db = tmp_path / "environment.db"
    explicit_db = tmp_path / "explicit.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(env_db))
    conn = _board_db()
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.poll.return_value = 130
    _active_workers[TASK_ID] = mock_proc
    identity = _set_task_identity(conn, explicit_db)
    _attach_worker_handle(mock_proc, explicit_db, identity)

    mark_deliberate_stop(TASK_ID, 7171, db_path=explicit_db, execution_id=EXECUTION_ID)
    assert _stop_marker_path(TASK_ID, explicit_db).exists()
    assert not _stop_marker_path(TASK_ID, env_db).exists()

    reaped = reap_active_workers(conn.cursor(), now=9000, db_path=explicit_db)
    conn.commit()
    assert reaped == 1
    actions = _activity(conn)
    assert [action for action, _details in actions] == ["worker_stopped"]
    assert "not counted as a failure" in actions[0][1]
    assert _stop_marker_path(TASK_ID, explicit_db).exists()
    conn.close()


def test_stop_evidence_cleanup_waits_for_owner_commit(
    tmp_path, _synthetic_pid_namespace
):
    explicit_db = tmp_path / "explicit.sqlite"
    conn = _board_db()
    proc = MagicMock()
    proc.pid = 7171
    proc.poll.return_value = 130
    _active_workers[TASK_ID] = proc
    identity = _set_task_identity(conn, explicit_db)
    _attach_worker_handle(proc, explicit_db, identity)
    conn.commit()
    original_metadata = conn.execute(
        "SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)
    ).fetchone()["metadata"]
    marker = _stop_marker_path(TASK_ID, explicit_db)
    marker.parent.mkdir(parents=True, exist_ok=True)
    mark_deliberate_stop(TASK_ID, 7171, db_path=explicit_db, execution_id=EXECUTION_ID)
    exit_file = get_exit_file_path(TASK_ID, identity=identity, db_path=explicit_db)
    exit_file.parent.mkdir(parents=True, exist_ok=True)
    exit_file.write_text("130\n", encoding="utf-8")

    rollback_callbacks = []
    assert (
        reap_active_workers(
            conn.cursor(),
            now=9000,
            db_path=explicit_db,
            post_commit_callbacks=rollback_callbacks,
        )
        == 1
    )
    assert rollback_callbacks
    assert marker.exists()
    assert exit_file.exists()
    assert _active_workers[TASK_ID] is proc
    conn.rollback()
    assert marker.exists()
    assert exit_file.exists()
    assert _active_workers[TASK_ID] is proc
    assert (
        conn.execute("SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()[
            "metadata"
        ]
        == original_metadata
    )

    commit_callbacks = []
    assert (
        reap_active_workers(
            conn.cursor(),
            now=9000,
            db_path=explicit_db,
            post_commit_callbacks=commit_callbacks,
        )
        == 1
    )
    assert marker.exists()
    assert exit_file.exists()
    assert _active_workers[TASK_ID] is proc
    conn.commit()
    for callback in commit_callbacks:
        callback()

    assert not marker.exists()
    assert not exit_file.exists()
    assert TASK_ID not in _active_workers
    conn.close()


def test_stale_marker_cleanup_preserves_unrelated_and_malformed_files(tmp_path):
    database = tmp_path / "board.db"
    mark_deliberate_stop(TASK_ID, 4242, db_path=database, execution_id=EXECUTION_ID)
    marker = _stop_marker_path(TASK_ID, database)
    unrelated = marker.parent / "unrelated.stop"
    unrelated.write_text("keep")
    malformed = marker.parent / f"task-{'0' * 64}.stop"
    malformed.write_text("not a marker record")
    os.utime(marker, (0, 0))
    os.utime(unrelated, (0, 0))
    os.utime(malformed, (0, 0))

    _sweep_stale_stop_markers(database)

    assert not marker.exists()
    assert unrelated.read_text() == "keep"
    assert malformed.read_text() == "not a marker record"


@pytest.fixture
def running_task_with_worker_pid():
    with closing(_board_db()) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN started_at INTEGER")
        conn.execute("ALTER TABLE tasks ADD COLUMN blocked_reason TEXT")
        conn.execute("UPDATE tasks SET worker_pid = 7171 WHERE id = ?", (TASK_ID,))
        conn.commit()
        yield conn


def test_obstructed_marker_root_refuses_requeue_before_teardown(
    tmp_path, running_task_with_worker_pid
):
    conn = running_task_with_worker_pid
    before = conn.total_changes
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    root = hermes_home / "zerofactory-stop-markers"
    root.write_text("obstructed")

    with (
        patch("dispatcher.state_machine.terminate_task_worker") as teardown,
        pytest.raises(InvalidStateTransitionError) as exc_info,
    ):
        transition_task(conn, TASK_ID, "todo", actor="zf-reviewer")

    assert str(exc_info.value) == REFUSAL
    teardown.assert_not_called()
    assert conn.total_changes == before
    assert root.read_text() == "obstructed"


def test_marker_write_failure_prevents_signal_and_state_transition(
    running_task_with_worker_pid,
):
    conn = running_task_with_worker_pid
    before = conn.total_changes
    assert not active()
    marker = _stop_marker_path(TASK_ID, None)
    write_error = PermissionError("cannot replace stop marker")

    with (
        patch("dispatcher.process_manager.os.replace", side_effect=write_error),
        patch("dispatcher.process_manager.is_pid_alive") as is_alive,
        patch("dispatcher.process_manager.inspect_process_identity") as inspect,
        patch("dispatcher.process_manager._worker_process_group_gone") as group_probe,
        patch("dispatcher.process_manager.terminate_process_group") as terminate,
        pytest.raises(process_manager.WorkerTeardownUnconfirmed) as exc_info,
    ):
        transition_task(conn, TASK_ID, "todo", actor="zf-reviewer")

    assert exc_info.value.is_worker_teardown_unconfirmed
    assert exc_info.value.is_stop_marker_error
    assert isinstance(exc_info.value.__cause__, StopMarkerError)
    assert exc_info.value.__cause__.__cause__ is write_error
    is_alive.assert_not_called()
    inspect.assert_not_called()
    group_probe.assert_not_called()
    terminate.assert_not_called()
    assert conn.total_changes == before
    assert not marker.exists()


def test_database_path_inside_reserved_marker_root_is_rejected(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    reserved_database = hermes_home / "zerofactory-stop-markers" / "board.db"

    with pytest.raises(ValueError, match="reserved stop-marker directory"):
        mark_deliberate_stop(
            TASK_ID,
            4242,
            db_path=reserved_database,
            execution_id=EXECUTION_ID,
        )

    assert not reserved_database.parent.exists()


@pytest.mark.parametrize("managed_entry", ["root", "namespace"])
def test_marker_store_rejects_windows_junctions_at_both_levels(
    tmp_path, monkeypatch, managed_entry
):
    database = tmp_path / "board.db"
    root, namespace = _stop_marker_locations(database)
    if managed_entry == "root":
        root.mkdir(parents=True)
        junction = root
    else:
        namespace.mkdir(parents=True)
        junction = namespace

    monkeypatch.setattr(process_manager, "_is_junction", lambda path: path == junction)
    with pytest.raises(NotADirectoryError):
        _ensure_stop_marker_dir(database)


def test_windows_junction_detector_recognizes_mount_point_reparse_tag(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        process_manager.os,
        "lstat",
        lambda _path: SimpleNamespace(st_reparse_tag=0xA0000003),
    )
    assert process_manager._is_junction(Path("junction"))


def _pause_marker_sweep_in_child(database, sweep_reading, allow_sweep):
    original_read = process_manager._read_marker_record

    def gated_read(marker, task_hash):
        sweep_reading.set()
        if not allow_sweep.wait(5):
            raise RuntimeError("test did not release the stale marker sweep")
        return original_read(marker, task_hash)

    process_manager._read_marker_record = gated_read
    _sweep_stale_stop_markers(database)


def _write_marker_in_child(database, producer_home, lock_attempt, done):
    os.environ["HERMES_HOME"] = str(producer_home)
    original_flock = process_manager._marker_flock

    def tracked_flock(fd, operation):
        if operation == process_manager._MARKER_LOCK_EX:
            lock_attempt.set()
        return original_flock(fd, operation)

    process_manager._marker_flock = tracked_flock
    mark_deliberate_stop(TASK_ID, 5252, db_path=database, execution_id=EXECUTION_ID)
    done.set()


@pytest.mark.skipif(
    os.name == "nt", reason="cross-process flock regression is POSIX-only"
)
def test_cross_profile_sweep_and_write_locking_is_process_shared(tmp_path, monkeypatch):
    # The reviewer specialist and default gateway share this marker root. A distinct
    # process must not replace a marker while the sweeper holds the root lock.
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("fork multiprocessing context is unavailable")
    context = multiprocessing.get_context("fork")
    hermes_base = tmp_path / "hermes"
    profile_homes = {
        "stale-marker-sweeper": hermes_base / "profiles" / "zf-reviewer",
        # The production gateway uses the base Hermes home, not a specialist profile.
        "marker-producer": hermes_base,
    }
    for home in profile_homes.values():
        home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(profile_homes["stale-marker-sweeper"]))
    database = tmp_path / "board.db"
    mark_deliberate_stop(TASK_ID, 4242, db_path=database, execution_id=EXECUTION_ID)
    marker = _stop_marker_path(TASK_ID, database)
    os.utime(marker, (0, 0))

    sweep_reading = context.Event()
    allow_sweep = context.Event()
    producer_lock_attempt = context.Event()
    producer_done = context.Event()
    sweeper = context.Process(
        target=_pause_marker_sweep_in_child,
        args=(database, sweep_reading, allow_sweep),
    )
    producer = None
    sweeper.start()
    try:
        assert sweep_reading.wait(5)
        producer = context.Process(
            target=_write_marker_in_child,
            args=(
                database,
                profile_homes["marker-producer"],
                producer_lock_attempt,
                producer_done,
            ),
        )
        producer.start()
        assert producer_lock_attempt.wait(5)
        assert not producer_done.wait(0.1)
    finally:
        allow_sweep.set()
        sweeper.join(5)
        if producer is not None:
            producer.join(5)
        if sweeper.is_alive():
            sweeper.terminate()
            sweeper.join(5)
        if producer is not None and producer.is_alive():
            producer.terminate()
            producer.join(5)

    assert sweeper.exitcode == 0
    assert producer is not None and producer.exitcode == 0
    assert producer_done.is_set()
    assert (
        consume_deliberate_stop(
            TASK_ID, 5252, db_path=database, execution_id=EXECUTION_ID
        )
        is True
    )


def test_tilde_database_override_matches_the_reaper_connection_identity(
    tmp_path, monkeypatch, _synthetic_pid_namespace
):
    from dashboard.db import get_db_conn

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("ZEROFACTORY_DB", "~/board.db")
    actual_db = (fake_home / "board.db").resolve()

    source = _board_db()
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.poll.return_value = 130
    _active_workers[TASK_ID] = mock_proc

    with get_db_conn() as conn:
        source.backup(conn)
        identity = _set_task_identity(conn, actual_db)
        _attach_worker_handle(mock_proc, actual_db, identity)
        mark_deliberate_stop(TASK_ID, 7171, execution_id=EXECUTION_ID)
        marker = _stop_marker_path(TASK_ID, db_path=actual_db)
        assert marker.exists()

        monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "other.db"))
        reaped = reap_active_workers(conn.cursor(), now=9000)
        conn.commit()

        assert reaped == 1
        assert marker.exists()
        actions = conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ?", (TASK_ID,)
        ).fetchall()
        assert [row[0] for row in actions] == ["worker_stopped"]
    source.close()


# --- where the marker is set ---------------------------------------------


def test_terminate_task_worker_marks_the_stop_when_it_signals():
    identity = _worker_identity(9876)
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=_termination_that_signaled,
        ) as term,
        patch("dispatcher.process_manager.cleanup_process_artifacts"),
    ):
        terminate_task_worker(
            TASK_ID, 9876, identity=identity, execution_id=EXECUTION_ID
        )
    term.assert_called_once_with(None, 9876, identity=identity, _signal_started=[True])
    assert consume_deliberate_stop(TASK_ID, 9876, execution_id=EXECUTION_ID) is True


def test_terminate_worker_process_marks_only_after_a_signal_was_sent():
    identity = _worker_identity(9876)
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=_termination_that_signaled,
        ) as term,
    ):
        assert terminate_worker_process(
            None,
            9876,
            task_id=TASK_ID,
            identity=identity,
            execution_id=EXECUTION_ID,
        )
    term.assert_called_once_with(None, 9876, identity=identity, _signal_started=[True])
    assert consume_deliberate_stop(TASK_ID, 9876, execution_id=EXECUTION_ID) is True

    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            return_value=False,
        ) as term,
    ):
        assert not terminate_worker_process(
            None,
            9876,
            task_id=TASK_ID,
            identity=identity,
            execution_id=EXECUTION_ID,
        )
    term.assert_called_once_with(None, 9876, identity=identity, _signal_started=[False])
    assert _stop_marker_path(TASK_ID).exists() is False


def test_partial_signal_keeps_deliberate_stop_marker():
    identity = _worker_identity(9876)
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=ProcessGroupSignalSentUnconfirmed("partial signal"),
        ),
    ):
        assert not terminate_worker_process(
            None,
            9876,
            task_id=TASK_ID,
            identity=identity,
            execution_id=EXECUTION_ID,
        )
    assert consume_deliberate_stop(TASK_ID, 9876, execution_id=EXECUTION_ID) is True


def test_final_poll_signal_preserves_deliberate_stop_marker():
    identity = _worker_identity(9876)
    member = [(9876, identity["start_time"])]
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            side_effect=[
                ("owned", member, 9876),
                ("owned", member, 9876),
                ("owned", member, 9876),
                ("gone", [], None),
                ("gone", [], None),
            ],
        ),
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            side_effect=[None, None, True],
        ) as signal_member,
    ):
        assert terminate_worker_process(
            None,
            9876,
            task_id=TASK_ID,
            identity=identity,
            execution_id=EXECUTION_ID,
        )

    assert [entry.args[3] for entry in signal_member.call_args_list] == [
        process_manager.signal.SIGTERM,
        process_manager.signal.SIGKILL,
        process_manager.signal.SIGKILL,
    ]
    assert _stop_marker_path(TASK_ID).exists()
    assert process_manager._read_stop_marker(TASK_ID) == 9876


def test_terminate_worker_process_skips_mismatched_identity():
    identity = _worker_identity(9876, "/tmp/other-database.db")
    with patch("dispatcher.process_manager.terminate_process_group") as mock_term:
        assert not terminate_worker_process(
            None,
            9876,
            task_id=TASK_ID,
            identity=identity,
            execution_id=EXECUTION_ID,
        )
    mock_term.assert_not_called()
    assert _stop_marker_path(TASK_ID).exists() is False


def test_terminate_process_group_reports_own_process_group_as_unsignalled():
    # A worker that moves its own task (e.g. `block --reason ...`) must not
    # kill itself, and the refusal must not be booked as a deliberate stop.
    assert terminate_process_group(None, os.getpid()) is False


def test_terminate_process_group_reports_a_real_signal(tmp_path):
    namespace = process_manager._pid_namespace_identity(os.getpid())
    if namespace is None or process_manager._pid_namespace_identity(1) != namespace:
        pytest.skip("procfs PID namespace cannot be verified")
    token = uuid.uuid4().hex
    env = os.environ.copy()
    env[process_manager._WORKER_GROUP_TOKEN_ENV] = token
    proc = subprocess.Popen(
        ["sleep", "30"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    identity = process_manager._worker_identity_for_process(
        proc, tmp_path / "board.sqlite", token
    )
    try:
        assert identity is not None
        assert (
            terminate_process_group(proc, proc.pid, grace=1.0, identity=identity)
            is True
        )
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            stopped = terminate_process_group(
                proc, proc.pid, grace=0.1, identity=identity
            )
            if not stopped:
                proc.kill()
            proc.wait(timeout=10)


# --- reaper: deliberate stop is not a crash ------------------------------


def test_reaper_books_exit_of_dispatcher_stopped_worker_as_worker_stopped(
    _synthetic_pid_namespace,
):
    conn = _board_db()
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.poll.return_value = 130  # SIGINT status of a killed worker
    _active_workers[TASK_ID] = mock_proc
    persisted_identity = json.loads(
        conn.execute("SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()[
            "metadata"
        ]
    )["worker_process_identity"]
    _attach_worker_handle(mock_proc, identity=persisted_identity)
    mark_deliberate_stop(TASK_ID, 7171, execution_id=EXECUTION_ID)

    reaped = reap_active_workers(conn.cursor(), now=9000)
    conn.commit()

    assert reaped == 1
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (TASK_ID,)
    ).fetchone()
    # The dispatcher owns the follow-up transition (new review round, PR
    # merged, verdict recorded); the reaper must leave the task alone.
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    saved_meta = json.loads(row["metadata"])
    assert not saved_meta.get("worker_failure_retries")
    assert "blocked_reason" not in saved_meta
    assert saved_meta["last_worker_stop"]["pid"] == 7171
    assert saved_meta["sessions"][0]["status"] == "stopped"

    actions = _activity(conn)
    assert [a for a, _ in actions] == ["worker_stopped"]
    assert "not counted as a failure" in actions[0][1]
    comments = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = ?", (TASK_ID,)
    ).fetchall()
    assert comments == []
    conn.close()


def test_reaper_books_vanished_dispatcher_stopped_worker_as_worker_stopped(
    _synthetic_pid_namespace,
):
    """`stop_task_worker` pops the proc and deletes the exit file before the
    reaper looks, so the stop usually surfaces as "pid not found"."""
    conn = _board_db()
    with patch("dispatcher.is_pid_alive", return_value=False):
        mark_deliberate_stop(TASK_ID, 7171, execution_id=EXECUTION_ID)
        reaped = reap_active_workers(conn.cursor(), now=9000)
        conn.commit()

    assert reaped == 1
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = ?", (TASK_ID,)
    ).fetchone()
    assert row["status"] == "running"
    saved_meta = json.loads(row["metadata"])
    assert not saved_meta.get("worker_failure_retries")
    assert "blocked_reason" not in saved_meta
    actions = _activity(conn)
    assert [a for a, _ in actions] == ["worker_stopped"]
    conn.close()


def test_reaper_still_books_a_genuine_crash_as_a_failure(_synthetic_pid_namespace):
    conn = _board_db()
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.poll.return_value = 130
    _active_workers[TASK_ID] = mock_proc
    row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()
    persisted_identity = json.loads(row["metadata"])["worker_process_identity"]
    _attach_worker_handle(mock_proc, identity=persisted_identity)
    mark_deliberate_stop(
        TASK_ID, 7171, execution_id="exec-old"
    )  # same PID, earlier execution

    reaped = reap_active_workers(conn.cursor(), now=9000)
    conn.commit()

    assert reaped == 1
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = ?", (TASK_ID,)
    ).fetchone()
    assert row["status"] == "todo"
    saved_meta = json.loads(row["metadata"])
    assert saved_meta["worker_failure_retries"] == 1
    assert saved_meta["sessions"][0]["status"] == "failed"
    assert "worker_failed" in [a for a, _ in _activity(conn)]
    conn.close()


def test_legacy_marker_without_execution_id_does_not_mask_a_crash(
    _synthetic_pid_namespace,
):
    conn = _board_db()
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.poll.return_value = 130
    _active_workers[TASK_ID] = mock_proc
    row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)).fetchone()
    persisted_identity = json.loads(row["metadata"])["worker_process_identity"]
    _attach_worker_handle(mock_proc, identity=persisted_identity)
    marker = _stop_marker_path(TASK_ID)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {"task_hash": process_manager._task_marker_hash(TASK_ID), "pid": 7171}
        ),
        encoding="utf-8",
    )

    reaped = reap_active_workers(conn.cursor(), now=9000)
    conn.commit()

    assert reaped == 1
    row = conn.execute(
        "SELECT status, metadata FROM tasks WHERE id = ?", (TASK_ID,)
    ).fetchone()
    assert row["status"] == "todo"
    assert json.loads(row["metadata"])["worker_failure_retries"] == 1
    assert marker.exists()  # old evidence is not consumed as current execution proof
    conn.close()


@pytest.mark.parametrize(
    "malformed_record",
    [
        "not a marker record",
        "[" * 2_000 + "0" + "]" * 2_000,
        '{"task_hash":"' + "0" * 64 + '","pid":' + "9" * 5_000 + "}",
    ],
)
def test_malformed_marker_defers_only_its_task_and_preserves_cycle_state(
    tmp_path, monkeypatch, malformed_record, _synthetic_pid_namespace
):
    from dashboard.db import init_db
    from dispatcher.scheduler import run_dispatch_cycle

    db_file = tmp_path / "board.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_file))
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    init_db(force=True)

    identities = {}
    with sqlite3.connect(str(db_file)) as conn:
        for task_id, worker_pid in (
            (TASK_ID, 7171),
            (MALFORMED_MARKER_TASK_ID, 7172),
        ):
            identity = _worker_identity(worker_pid, db_file)
            identities[task_id] = identity
            metadata = json.dumps(
                {
                    "worker_pid": worker_pid,
                    "worker_process_identity": identity,
                    "worker_execution_id": EXECUTION_ID,
                    "started_at": 8900,
                    "sessions": [{"status": "ongoing", "started_at": 8900}],
                }
            )
            conn.execute(
                """
                INSERT INTO tasks
                    (id, title, status, assignee, priority, metadata,
                     created_at, updated_at)
                VALUES (?, ?, 'running', 'zf-reviewer', 'P1', ?, 8900, 8900)
                """,
                (task_id, task_id, metadata),
            )

    mark_deliberate_stop(TASK_ID, 7171, db_path=db_file, execution_id=EXECUTION_ID)
    malformed_marker = _stop_marker_path(MALFORMED_MARKER_TASK_ID, db_path=db_file)
    malformed_marker.write_text(malformed_record, encoding="utf-8")
    os.utime(malformed_marker, (0, 0))
    _sweep_stale_stop_markers(db_file)
    assert malformed_marker.read_text(encoding="utf-8") == malformed_record
    valid_exit = get_exit_file_path(
        TASK_ID, identity=identities[TASK_ID], db_path=db_file
    )
    malformed_exit = get_exit_file_path(
        MALFORMED_MARKER_TASK_ID,
        identity=identities[MALFORMED_MARKER_TASK_ID],
        db_path=db_file,
    )
    valid_exit.write_text("130\n", encoding="utf-8")
    malformed_exit.write_text("130\n", encoding="utf-8")

    with (
        patch(
            "dispatcher.reaper.get_process_exit_code",
            return_value=(ProcessState.COMPLETED, 130),
        ),
        patch(
            "dispatcher.get_scanner_cron_config",
            return_value={"scan_on_idle": False},
        ),
    ):
        result = run_dispatch_cycle(db_file)

    assert result["ok"], result
    assert result["reaped"] == 1
    assert not _stop_marker_path(TASK_ID, db_path=db_file).exists()
    assert malformed_marker.read_text(encoding="utf-8") == malformed_record
    assert not valid_exit.exists()
    assert malformed_exit.exists()
    with sqlite3.connect(str(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        valid_meta = json.loads(
            conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (TASK_ID,)
            ).fetchone()["metadata"]
        )
        malformed_row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?",
            (MALFORMED_MARKER_TASK_ID,),
        ).fetchone()
        malformed_meta = json.loads(malformed_row["metadata"])
        actions = conn.execute(
            "SELECT task_id, action FROM task_activity ORDER BY id"
        ).fetchall()

    assert valid_meta["last_worker_stop"]["pid"] == 7171
    assert malformed_row["status"] == "running"
    assert malformed_meta["sessions"][0]["status"] == "ongoing"
    assert [(row["task_id"], row["action"]) for row in actions] == [
        (TASK_ID, "worker_stopped")
    ]


# --- a worker's own command must not kill its worker ----------------------


def test_pid_is_ancestor_walks_the_parent_chain():
    import os

    assert _pid_is_ancestor(os.getpid()) is True
    assert _pid_is_ancestor(os.getppid()) is True
    assert _pid_is_ancestor(1) is False  # init: never "ours" to signal
    assert _pid_is_ancestor(999_999_999) is False


def test_pid_is_ancestor_walks_windows_parent_snapshot_fail_closed():
    """Windows ancestry uses a defined process snapshot and refuses unknown state."""
    # Above any host's largest PID, so no assertion passes by accident.
    child, parent, grandparent = 2**22 + 1, 2**22 + 2, 2**22 + 3
    chain = {os.getpid(): child, child: parent, parent: grandparent}
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_parent_pid_map", return_value=chain
        ) as snapshot,
    ):
        assert _pid_is_ancestor(child) is True
        assert _pid_is_ancestor(grandparent) is True
        assert _pid_is_ancestor(2**22 + 4) is False
        snapshot.return_value = None
        assert _pid_is_ancestor(child) is True


def test_terminate_process_group_refuses_to_signal_its_own_worker():
    """``hermes zerofactory block <own task>`` runs inside the worker it transitions."""
    identity = _worker_identity(4242)
    with (
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=True),
        patch("dispatcher.process_manager._signal_owned_group") as signal_members,
        patch("dispatcher.process_manager.os.killpg", create=True) as killpg,
    ):
        assert terminate_process_group(None, 4242, identity=identity) is False
    signal_members.assert_not_called()
    killpg.assert_not_called()


def test_grandparent_worker_is_recognised_from_a_real_subprocess():
    """A tool command sits two levels below the worker (shell -> command)."""
    import textwrap

    code = textwrap.dedent(
        f"""
        import os, subprocess, sys
        outer = {os.getpid()}  # the process standing in for "the worker"
        inner = subprocess.run(
            [sys.executable, "-c",
             "import sys; from dispatcher.process_manager import _pid_is_ancestor;"
             f"sys.exit(0 if _pid_is_ancestor({{outer}}) else 1)"],
            start_new_session=True,
        )
        sys.exit(inner.returncode)
        """
    )
    done = subprocess.run([sys.executable, "-c", code], start_new_session=True)
    assert done.returncode == 0, "grandparent pid was not recognised as an ancestor"
