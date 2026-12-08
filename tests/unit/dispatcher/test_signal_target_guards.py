"""Signal-target guards: a stale or placeholder pid must never broadcast signals.

Regression tests for the ``os.killpg(1, ...)`` incident: ``killpg(p)`` equals
``kill(-p)``, so pgid 1 signals every process the caller may signal. These
tests pin the numeric refusal at every dispatcher kill site and prove that
identity-pinned signaling remains bounded to verified worker members.
"""

import signal
import sqlite3
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.process_manager import (
    ProcessGroupSignalSentUnconfirmed,
    WorkerTeardownUnconfirmed,
    is_process_group_alive,
    is_signal_safe_target,
    stop_task_worker,
    terminate_process_group,
)
from dispatcher.scanner import kill_board_scanner


def test_is_signal_safe_target_accepts_plain_ints_above_one():
    assert is_signal_safe_target(2) is True
    assert is_signal_safe_target(7171) is True
    assert is_signal_safe_target(10**6) is True


def test_is_signal_safe_target_refuses_non_pid_values():
    for value in (None, 0, 1, -1, True, "7", 7.5):
        assert is_signal_safe_target(value) is False, value


def test_terminate_process_group_refuses_unsafe_placeholder_pids():
    """pid 0/1/negative/None never become a killpg target, let alone killpg(1)."""
    with (
        patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg,
        patch("dispatcher.process_manager.os.kill") as mock_kill,
    ):
        for pid in (1, 0, -5, None):
            assert terminate_process_group(None, pid, grace=0.1) is False, pid
    mock_killpg.assert_not_called()
    mock_kill.assert_not_called()


def test_process_group_liveness_refuses_unsafe_pgid_targets():
    """The liveness gate never probes broadcast-class process groups."""
    with patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg:
        for pgid in (None, 0, 1, -1, True, "7171"):
            assert is_process_group_alive(pgid) is False, pgid
    mock_killpg.assert_not_called()


def test_terminate_process_group_refuses_pgid_one_identity():
    """A persisted PGID of one is rejected before any signal target is formed."""
    mock_proc = MagicMock()
    identity = {
        "version": 2,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 4242,
        "pgid": 1,
        "start_time": 77,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "pid_namespace": [1, 2],
    }
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch("dispatcher.process_manager._signal_owned_group") as signal_members,
        patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg,
    ):
        assert terminate_process_group(mock_proc, 4242, identity=identity) is False
    signal_members.assert_not_called()
    mock_killpg.assert_not_called()


def test_terminate_process_group_signals_only_verified_members():
    """The target set is token-verified and signaled through pidfd-bound members."""
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    identity = {
        "version": 2,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 7171,
        "pgid": 7171,
        "start_time": 77,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "pid_namespace": [1, 2],
    }
    members = [(7171, 77), (7172, 78)]
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch("dispatcher.process_manager.os.getsid", return_value=998, create=True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("owned", members, 7171),
        ),
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            return_value=True,
        ) as signal_member,
        patch(
            "dispatcher.process_manager._wait_for_worker_group_gone",
            return_value=True,
        ),
        patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg,
        patch("dispatcher.process_manager.os.kill") as mock_kill,
    ):
        assert (
            terminate_process_group(mock_proc, 7171, grace=0.05, identity=identity)
            is True
        )

    assert [entry.args for entry in signal_member.call_args_list] == [
        (identity, *member, signal.SIGTERM) for member in members
    ]
    mock_killpg.assert_not_called()
    mock_kill.assert_not_called()


def test_partial_group_signaling_is_reported_as_unconfirmed():
    identity = {
        "version": 2,
        "db_path": "/tmp/worker-board.sqlite",
        "pid": 7171,
        "pgid": 7171,
        "start_time": 77,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "pid_namespace": [1, 2],
    }
    members = [(7171, 77), (7172, 78)]
    signal_started = [False]
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch("dispatcher.process_manager.os.getsid", return_value=998, create=True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("owned", members, 7171),
        ),
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            side_effect=[True, False],
        ),
        patch(
            "dispatcher.process_manager._wait_for_worker_group_gone",
            return_value=False,
        ),
    ):
        with pytest.raises(ProcessGroupSignalSentUnconfirmed):
            terminate_process_group(
                None, 7171, identity=identity, grace=0, _signal_started=signal_started
            )
    assert signal_started == [True]


def _cursor_with_worker_pid(worker_pid, metadata):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid, metadata TEXT)")
    conn.execute(
        "INSERT INTO tasks (id, worker_pid, metadata) VALUES (?, ?, ?)",
        ("t-unsafe", worker_pid, metadata),
    )
    return conn.cursor()


def test_stop_task_worker_defers_unsafe_recorded_pids_from_db():
    """Placeholder/recycled pids in task evidence are preserved, never cleared."""
    cases = [
        (None, '{"worker_pid": 1}'),
        (0, '{"worker_pid": 1}'),
        (-3, "{}"),
        ("junk", "{}"),
    ]
    for worker_pid, metadata in cases:
        cursor = _cursor_with_worker_pid(worker_pid, metadata)
        with (
            patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg,
            patch("dispatcher.process_manager.os.kill") as mock_kill,
            patch(
                "dispatcher.process_manager.cleanup_process_artifacts"
            ) as mock_cleanup,
            pytest.raises(WorkerTeardownUnconfirmed) as raised,
        ):
            stop_task_worker("t-unsafe", cursor=cursor)
        assert raised.value.is_worker_teardown_unconfirmed
        mock_killpg.assert_not_called()
        mock_kill.assert_not_called()
        mock_cleanup.assert_not_called()


def test_kill_board_scanner_refuses_placeholder_pid(tmp_path):
    """pid 1 is retained without tree inspection, signaling, or artifact cleanup."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_b1.pid"
    pid_file.write_text("1\n")
    with (
        patch("dispatcher.scanner.get_hermes_home", return_value=tmp_path),
        patch("dispatcher.scanner.scanner_process_tree_state") as tree_state,
        patch("dispatcher.scanner.terminate_scanner_process") as terminate,
        patch("dispatcher.scanner.os.killpg", create=True) as mock_killpg,
        patch("dispatcher.scanner.os.kill") as mock_kill,
        patch("dispatcher.scanner.cleanup_process_artifacts") as mock_cleanup,
    ):
        assert kill_board_scanner("b1") is False
    assert pid_file.read_text() == "1\n"
    tree_state.assert_not_called()
    terminate.assert_not_called()
    mock_killpg.assert_not_called()
    mock_kill.assert_not_called()
    mock_cleanup.assert_not_called()
