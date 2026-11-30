"""Signal-target guards: a stale or placeholder pid must never broadcast signals.

Regression tests for the ``os.killpg(1, ...)`` incident: ``killpg(p)`` equals
``kill(-p)``, so pgid 1 signals every process the caller may signal. These
tests pin the numeric refusal at every dispatcher kill site and prove the
guards did not break termination of a real worker group.
"""

import signal
import sqlite3
import subprocess
from unittest.mock import MagicMock, patch

from dispatcher.process_manager import (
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
        patch("dispatcher.process_manager.os.killpg") as mock_killpg,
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


def test_terminate_process_group_refuses_pgid_one_from_getpgid():
    """Group 1 is the kill(-1) broadcast: refused even with a live handle."""
    mock_proc = MagicMock()
    mock_proc.pid = 4242
    with (
        patch("dispatcher.process_manager.os.getpgid", return_value=1),
        patch("dispatcher.process_manager.os.killpg") as mock_killpg,
        patch("dispatcher.process_manager.os.kill") as mock_kill,
    ):
        assert terminate_process_group(mock_proc, 4242, grace=0.1) is False
    mock_killpg.assert_not_called()
    mock_kill.assert_not_called()


def test_terminate_process_group_still_signals_a_safe_group():
    """Guards must not break real termination of a normal worker group."""
    mock_proc = MagicMock()
    mock_proc.pid = 7171
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="test", timeout=0.1)
    calls = []

    def mock_killpg(pgid, sig):
        calls.append((pgid, sig))

    with (
        patch("dispatcher.process_manager.os.getpgid", return_value=7171),
        patch("dispatcher.process_manager.os.getpid", return_value=999),
        patch("dispatcher.process_manager.os.getpgrp", return_value=998),
        patch("dispatcher.process_manager.os.getppid", return_value=997),
        patch("dispatcher.process_manager.is_pid_alive", return_value=True),
        patch("dispatcher.process_manager.os.killpg", side_effect=mock_killpg),
        patch("dispatcher.process_manager.time.sleep", return_value=None),
    ):
        assert terminate_process_group(mock_proc, 7171, grace=0.1) is True

    # Pre-flight probe (signal 0), then SIGTERM, then SIGKILL.
    assert (7171, 0) in calls
    assert (7171, signal.SIGTERM) in calls
    assert (7171, signal.SIGKILL) in calls


def _cursor_with_worker_pid(worker_pid, metadata):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid, metadata TEXT)")
    conn.execute(
        "INSERT INTO tasks (id, worker_pid, metadata) VALUES (?, ?, ?)",
        ("t-unsafe", worker_pid, metadata),
    )
    return conn.cursor()


def test_stop_task_worker_refuses_unsafe_recorded_pids_from_db():
    """Placeholder/recycled pids from tasks.worker_pid or metadata never signal."""
    cases = [
        (None, '{"worker_pid": 1}'),
        (0, '{"worker_pid": 1}'),
        (-3, "{}"),
        ("junk", "{}"),
    ]
    for worker_pid, metadata in cases:
        cursor = _cursor_with_worker_pid(worker_pid, metadata)
        with (
            patch("dispatcher.process_manager.os.killpg") as mock_killpg,
            patch("dispatcher.process_manager.os.kill") as mock_kill,
            patch(
                "dispatcher.process_manager.cleanup_process_artifacts"
            ) as mock_cleanup,
        ):
            stop_task_worker("t-unsafe", cursor=cursor)
        mock_killpg.assert_not_called()
        mock_kill.assert_not_called()
        mock_cleanup.assert_called_once_with("t-unsafe")


def test_kill_board_scanner_refuses_placeholder_pid(tmp_path):
    """pid 1 in a scanner pid file is never signalled even when it looks alive."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "scanner_b1.pid").write_text("1\n")
    with (
        patch("dispatcher.scanner.get_hermes_home", return_value=tmp_path),
        patch("dispatcher.scanner.is_pid_alive", return_value=True),
        patch("dispatcher.scanner.process_matches_identity", return_value=True),
        patch("dispatcher.scanner.os.killpg") as mock_killpg,
        patch("dispatcher.scanner.os.kill") as mock_kill,
        patch("dispatcher.scanner.cleanup_process_artifacts") as mock_cleanup,
    ):
        assert kill_board_scanner("b1") is True
    mock_killpg.assert_not_called()
    mock_kill.assert_not_called()
    mock_cleanup.assert_called_once_with("scanner_b1")
