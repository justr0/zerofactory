"""Unit tests for dispatcher/process_manager.py: process group termination and worker cleanup."""

import ctypes
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

from dispatcher.config import _active_workers
from dispatcher.process_manager import (
    ProcessGroupSignalSentUnconfirmed,
    ProcessState,
    WorkerTeardownUnconfirmed,
    StopMarkerError,
    _PROC_STAT_UNKNOWN,
    _WORKER_GROUP_TOKEN_ENV,
    _snapshot_owned_process_group,
    _spawn_windows_job_process,
    _windows_create_job_object,
    _WORKER_JOB_HANDLE_ATTR,
    _windows_close_handle,
    _windows_job_active_processes,
    _windows_open_job_object,
    _windows_terminate_job_handle,
    _windows_assign_process_to_job,
    _effective_marker_db_path,
    _identity_group_state,
    _windows_pinned_process_has_exited,
    _windows_process_exit_is_stable,
    _kernel_boot_id,
    _open_windows_stop_marker_lock,
    _pid_namespace_identity,
    _pidfd_signal_verified_member,
    _proc_stat_identity,
    _procfs_mount_allows_complete_census,
    _stop_marker_locations,
    _stop_marker_path,
    _worker_identity_for_process,
    _windows_job_object_name,
    worker_identity_capture_supported,
    _worker_process_group_gone,
    _wait_for_worker_group_gone,
    build_shell_wrapper,
    capture_scanner_process_identity,
    cleanup_process_artifacts,
    cleanup_stopped_task_worker,
    consume_deliberate_stop,
    consume_residual_group_cleanup,
    forget_deliberate_stop,
    get_exit_file_path,
    get_process_exit_code,
    inspect_process_identity,
    is_pid_alive,
    mark_deliberate_stop,
    observe_windows_worker,
    process_matches_identity,
    scanner_process_tree_state,
    stop_task_worker,
    _register_active_worker,
    _set_active_worker_db_identity,
    terminate_process_group,
    terminate_task_worker,
    terminate_unidentified_spawned_process,
    terminate_worker_process,
)


def _identity_for_test(pid, db_path=None, *, token="d" * 32):
    database = _effective_marker_db_path(db_path)
    return {
        "version": 2,
        "db_path": str(database),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": "test-boot",
        "token": token,
        "pid_namespace": [1, 2],
    }


def _terminate_as_signalled(*_args, **kwargs):
    signal_started = kwargs.get("_signal_started")
    if signal_started is not None:
        signal_started[0] = True
    return True


def _spawn_test_process(command, *, isolated_session, env=None):
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=isolated_session and os.name != "nt",
    )



def _require_live_identity_inspection():
    """Skip live identity tests when complete process-group inspection is unavailable."""
    if os.name == "nt":
        if shutil.which("powershell") is None:
            pytest.skip("PowerShell process identity inspection is unavailable")
        return
    try:
        if not Path("/proc").is_dir() or not Path("/proc/self/cmdline").read_bytes():
            pytest.skip("live process identity inspection is unavailable")
        if _pid_namespace_identity(os.getpid()) is None:
            pytest.skip("procfs PID namespace cannot be verified for this process")
    except OSError:
        pytest.skip("live process identity inspection is unavailable")

def test_is_pid_alive():
    """Verify alive check for valid, non-existent, and invalid PIDs."""
    # Invalid PIDs
    assert is_pid_alive(None) is False
    assert is_pid_alive(0) is False
    assert is_pid_alive(-1) is False
    assert is_pid_alive("invalid") is False  # type: ignore

    # Current process PID must be alive
    assert is_pid_alive(os.getpid()) is True

    # High non-existent PID
    assert is_pid_alive(9999999) is False


def _procfs_host():
    """Pin a POSIX host with procfs so procfs-mocking tests are host-independent."""
    return (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch(
            "dispatcher.process_manager.Path.stat",
            return_value=MagicMock(st_mode=0o040755),
        ),
    )

def _linux_proc_stat_line(
    pid, start_time, pgid, sid, *, state=b"S", threads=b"1", comm=b"worker"
):
    fields = [b"0"] * 20
    fields[0] = state
    fields[2] = str(pgid).encode("ascii")
    fields[3] = str(sid).encode("ascii")
    fields[17] = threads
    fields[19] = str(start_time).encode("ascii")
    return str(pid).encode("ascii") + b" (" + comm + b") " + b" ".join(fields)


def test_proc_stat_identity_parses_non_ascii_comm_as_bytes(monkeypatch):
    data = _linux_proc_stat_line(123, 777, 321, 321, comm=b"worker)\xff")
    monkeypatch.setattr(Path, "read_bytes", lambda _path: data)

    assert _proc_stat_identity(123) == (777, 321, 321)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FileNotFoundError(), None),
        (PermissionError(), _PROC_STAT_UNKNOWN),
    ],
)
def test_proc_stat_identity_distinguishes_disappearance_from_read_error(
    monkeypatch, error, expected
):
    def unreadable(_path):
        raise error

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert _proc_stat_identity(123) is expected

_UNRESTRICTED_PROC_MOUNT = b"1 0 0:1 / /proc rw - proc proc rw\n"


@pytest.fixture
def _mock_procfs_mountinfo(monkeypatch):
    read_mountinfo = MagicMock(return_value=_UNRESTRICTED_PROC_MOUNT)
    read_bytes = Path.read_bytes
    proc_files = {
        Path("/proc/thread-self/gid_map"): b"0 0 4294967295\n",
        Path("/proc/thread-self/status"): b"Gid:\t44\t41\t45\t41\nGroups:\t43 65534\n",
        Path("/proc/sys/kernel/overflowgid"): b"65534\n",
    }

    def read_path(path):
        if path == Path("/proc/self/mountinfo"):
            return read_mountinfo()
        if path in proc_files:
            return proc_files[path]
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_path)
    return read_mountinfo



def test_snapshot_treats_changed_boot_as_gone_but_boot_read_failure_as_unknown(
    monkeypatch,
):
    identity = _identity_for_test(123)
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: "new-boot")
    assert _snapshot_owned_process_group(identity) == ("gone", [], 123)

    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: None)
    assert _snapshot_owned_process_group(identity) == ("unknown", [], 123)


@pytest.mark.parametrize(
    ("stat_result", "expected_state"),
    [(_PROC_STAT_UNKNOWN, "unknown"), (None, "gone")],
)
def test_snapshot_never_treats_unreadable_proc_stat_as_process_absence(
    monkeypatch, _mock_procfs_mountinfo, stat_result, expected_state
):
    identity = _identity_for_test(123)
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", lambda _pid: (1, 2)
    )
    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: "test-boot")
    monkeypatch.setattr(Path, "iterdir", lambda _path: [Path("/proc/456")])
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat",
        lambda pid: stat_result if pid == 456 else None,
    )

    state, members, pgid = _snapshot_owned_process_group(identity)

    assert (state, members, pgid) == (expected_state, [], 123)


def test_snapshot_uses_readable_self_namespace_without_reading_pid1(
    monkeypatch, _mock_procfs_mountinfo
):
    identity = _identity_for_test(123)
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity",
        lambda pid: None if pid == 1 else (1, 2),
    )
    monkeypatch.setattr(Path, "iterdir", lambda _path: [Path("/proc/123")])
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat",
        lambda pid: ((1, 123, 123), b"S", 1) if pid == 123 else _PROC_STAT_UNKNOWN,
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._process_has_group_token",
        lambda _pid, _token: True,
    )

    assert _snapshot_owned_process_group(identity) == ("owned", [(123, 1)], 123)

def test_snapshot_includes_live_session_descendant_after_process_group_change(
    monkeypatch, _mock_procfs_mountinfo
):
    identity = _identity_for_test(123)
    stat_by_pid = {1: (9, 0, 0), 123: (1, 123, 123), 124: (2, 456, 123)}
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", lambda _pid: (1, 2)
    )
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda _path: [Path("/proc/1"), Path("/proc/123"), Path("/proc/124")],
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat",
        lambda pid: (stat_by_pid[pid], b"S", 1),
    )
    has_token = lambda _pid, _token: True
    monkeypatch.setattr(
        "dispatcher.process_manager._process_has_group_token", has_token
    )

    assert _snapshot_owned_process_group(identity) == (
        "owned",
        [(123, 1), (124, 2)],
        123,
    )

    monkeypatch.setattr(
        "dispatcher.process_manager._process_has_group_token",
        lambda pid, _token: pid == 123,
    )
    assert _snapshot_owned_process_group(identity) == ("unknown", [], 123)


@pytest.mark.parametrize(
    ("thread_count", "state"),
    [
        (b"1", "gone"),
        (b"2", "unknown"),
        (b"0", "unknown"),
        (b"?", "unknown"),
        (b"", "unknown"),
    ],
)
def test_zombie_session_member_requires_proof_no_live_threads(
    monkeypatch, _mock_procfs_mountinfo, tmp_path, thread_count, state
):
    db_path = tmp_path / "state.sqlite"
    identity = _identity_for_test(123, db_path)
    member_stat = Path("/proc/456/stat")
    member_status = Path("/proc/456/status")
    read_bytes = Path.read_bytes
    read_text = Path.read_text
    iterdir = Path.iterdir

    def proc_bytes(path):
        if path == member_stat:
            return _linux_proc_stat_line(
                456, 7, 123, 123, state=b"Z", threads=thread_count
            )
        if path == Path("/proc/123/stat"):
            raise FileNotFoundError(path)
        return read_bytes(path)

    def proc_text(path, *args, **kwargs):
        if path == member_status:
            return "State:\tZ (zombie)\nThreads:\t" + thread_count.decode("ascii") + "\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", lambda _pid: (1, 2)
    )
    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: "test-boot")
    monkeypatch.setattr("dispatcher.process_manager._pid_is_ancestor", lambda _pid: False)
    monkeypatch.setattr(os, "getsid", lambda _pid: 999, raising=False)
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda path: iter([member_stat.parent]) if path == Path("/proc") else iterdir(path),
    )
    monkeypatch.setattr(Path, "read_bytes", proc_bytes)
    monkeypatch.setattr(Path, "read_text", proc_text)
    monkeypatch.setattr(
        "dispatcher.process_manager.get_zerofactory_stop_marker_root",
        lambda: tmp_path / "markers",
    )
    signal_members = MagicMock()
    monkeypatch.setattr("dispatcher.process_manager._signal_owned_group", signal_members)

    assert _snapshot_owned_process_group(identity) == (state, [], 123)
    assert scanner_process_tree_state(
        None, 123, job_token=identity["token"], db_path=db_path, identity=identity
    ) == state
    assert _worker_process_group_gone(None, 123, identity) is (state == "gone")
    assert terminate_worker_process(
        None, 123, "zombie-descendant", db_path=db_path, identity=identity, cleanup_only=True
    ) is (state == "gone")
    signal_members.assert_not_called()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (b"Gid:\t44\t41\t45\t0\nGroups:\t43\n", True),
        (b"Gid:\t44\t41\t45\t41\nGroups:\t0 43\n", True),
        (b"Gid:\t0\t0\t0\t41\nGroups:\t43\n", False),
    ],
)
def test_procfs_omitted_hidepid_exemption_gid_defaults_to_root(
    monkeypatch, _mock_procfs_mountinfo, status, expected
):
    _mock_procfs_mountinfo.return_value = b"1 0 0:1 / /proc rw - proc proc rw,hidepid=2\n"
    read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda path: status if path == Path("/proc/thread-self/status") else read_bytes(path),
    )

    assert _procfs_mount_allows_complete_census() is expected



def test_worker_identity_admission_does_not_require_pid1_namespace_access(
    monkeypatch, _mock_procfs_mountinfo
):
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr("dispatcher.process_manager.sys.platform", "linux")
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid",
        lambda pid: pid == 4321,
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat_identity",
        lambda _pid: (1, os.getpid(), os.getpid()),
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity",
        lambda pid: None if pid == 1 else (1, 2),
    )

    assert worker_identity_capture_supported() is True


@pytest.mark.parametrize(
    ("mountinfo", "complete"),
    [
        (_UNRESTRICTED_PROC_MOUNT, True),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=0\n", True),
        (b"1 0 0:1 / /proc rw - proc none rw,hidepid=off\n", True),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"2 1 0:2 / /proc/interrupts ro - tmpfs tmpfs ro\n",
            True,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT
            + (
                b"2 1 0:2 / /mnt/wsl/docker ro - drvfs none rw,"
                b"path=C:\\Program Files\\Docker\\Docker\n"
            ),
            True,
        ),
        (b"1 0 0:1 / /proc rw - proc proc rw,example=two words\n", True),
        (b"1 0 0:1 / /proc rw - proc proc rw,example=two words,hidepid=2\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1,gid=42\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1,gid=41\n", True),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=2,gid=43\n", True),
        (b"1 0 0:1 / /proc rw - proc proc rw,gid=43,hidepid=noaccess\n", True),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=invisible,gid=41\n", True),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1,gid=44\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1,gid=65534\n", False),
        (b"1 0 0:1 / /proc rw,gid=43 - proc proc rw,hidepid=2\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1,gid=42,gid=43\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=2,gid=43,subset=pid\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=4,gid=41\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=ptraceable,gid=43\n", False),
        (b"1 0 0:1 / /proc rw,hidepid=1 - proc proc rw\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=noaccess\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=2\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=invisible\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=4\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,hidepid=ptraceable\n", False),
        (b"1 0 0:1 / /proc rw - proc proc rw,subset=pid\n", False),
        (b"1 0 0:1 /123 /proc rw - proc proc rw\n", False),
        (b"1 0 0:1 / /proc rw - tmpfs proc rw\n", False),
        (b"1 0 0:1 / /other-proc rw - proc proc rw\n", False),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"2 1 0:2 / /proc/123/stat ro - drvfs none rw,path=C:\\Program Files\n",
            False,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT + b"2 0 0:2 / /proc rw - proc proc rw\n",
            False,
        ),
        (
            b"839 833 0:24 / /proc ro,nosuid,nodev,noexec,relatime master:5 - proc proc rw\n"
            b"872 839 0:92 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw\n",
            True,
        ),
        (
            b"2 1 0:2 / /proc rw - proc proc rw\n"
            b"1 0 0:1 / /proc ro - proc proc rw,hidepid=2\n",
            True,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"3 4 0:3 / /proc/123/stat ro - tmpfs tmpfs ro\n"
            + b"2 1 0:2 / /proc rw - proc proc rw\n"
            + b"4 1 0:4 / /proc/123 ro - tmpfs tmpfs ro\n",
            True,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"2 1 0:2 / /proc rw - proc proc rw\n"
            + b"3 2 0:3 / /proc/123/stat ro - tmpfs tmpfs ro\n",
            False,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"2 1 0:2 / /proc rw - proc proc rw\n"
            + b"3 99 0:3 / /proc/123/stat ro - tmpfs tmpfs ro\n",
            False,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT
            + b"2 1 0:2 / /proc rw - proc proc rw\n"
            + b"3 4 0:3 / /proc/123/stat ro - tmpfs tmpfs ro\n"
            + b"4 3 0:4 / /proc/123/stat ro - tmpfs tmpfs ro\n",
            False,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT + b"2 1 0:2 / /proc rw - proc proc rw,hidepid=2\n",
            False,
        ),
        (
            _UNRESTRICTED_PROC_MOUNT + b"2 1 0:2 / /proc rw - tmpfs tmpfs rw\n",
            False,
        ),
        (b"malformed mountinfo\n", False),
        (None, False),
    ],
)
def test_worker_admission_and_snapshot_require_complete_procfs_mount(
    monkeypatch, _mock_procfs_mountinfo, mountinfo, complete
):
    identity = _identity_for_test(123)
    if mountinfo is None:
        _mock_procfs_mountinfo.side_effect = PermissionError
    else:
        _mock_procfs_mountinfo.return_value = mountinfo
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.sys.platform", "linux")
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda pid: pid == 4321
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat_identity",
        lambda pid: (1, 4321, 4321) if pid == 4321 else None,
    )
    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: "test-boot")
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", lambda _pid: (1, 2)
    )
    iterate_procfs = MagicMock(return_value=[])
    monkeypatch.setattr(Path, "iterdir", iterate_procfs)

    assert worker_identity_capture_supported() is complete
    assert _snapshot_owned_process_group(identity) == (
        "gone" if complete else "unknown",
        [],
        123,
    )
    assert iterate_procfs.call_count == int(complete)


@pytest.mark.parametrize(
    ("scope_managed", "runner_namespace", "captured"),
    [
        (False, (1, 2), False),
        (True, (1, 2), True),
        (True, (9, 9), False),
    ],
)
def test_scanner_capture_preserves_containment_checks_with_hidepid(
    monkeypatch,
    _mock_procfs_mountinfo,
    tmp_path,
    scope_managed,
    runner_namespace,
    captured,
):
    _mock_procfs_mountinfo.return_value = (
        b"1 0 0:1 / /proc rw - proc proc rw,hidepid=1\n"
    )
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.sys.platform", "linux")
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat_identity", lambda pid: (1, pid, pid)
    )
    monkeypatch.setattr("dispatcher.process_manager._kernel_boot_id", lambda: "test-boot")
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity",
        lambda pid: runner_namespace if pid == 123 else (1, 2),
    )

    proc = MagicMock(pid=123)
    assert capture_scanner_process_identity(
        proc,
        job_token="a" * 32,
        db_path=tmp_path / "state.sqlite",
        scope_managed=scope_managed,
    ) is captured


def test_worker_identity_admission_requires_proc_self_to_match_getpid(monkeypatch):
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.sys.platform", "linux")
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: False
    )
    readable_proc_entry = MagicMock(return_value=(1, 4321, 4321))
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat_identity", readable_proc_entry
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", lambda _pid: (1, 2)
    )

    assert worker_identity_capture_supported() is False
    readable_proc_entry.assert_not_called()


@pytest.mark.parametrize("self_namespace", [None, (9, 9)])
def test_snapshot_defers_when_dispatcher_namespace_is_unverifiable_or_mismatched(
    monkeypatch, self_namespace
):
    identity = _identity_for_test(123)
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity",
        lambda _pid: self_namespace,
    )
    iter_procfs = MagicMock(return_value=[Path("/proc/123")])
    monkeypatch.setattr(Path, "iterdir", iter_procfs)

    assert _snapshot_owned_process_group(identity) == ("unknown", [], 123)
    iter_procfs.assert_not_called()


def test_snapshot_defers_when_group_member_namespace_mismatches(
    monkeypatch, _mock_procfs_mountinfo
):
    identity = _identity_for_test(123)
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_self_resolves_to_pid", lambda _pid: True
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity",
        lambda pid: (9, 9) if pid == 123 else (1, 2),
    )
    monkeypatch.setattr(Path, "iterdir", lambda _path: [Path("/proc/123")])
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat",
        lambda _pid: ((1, 123, 123), b"S", 1),
    )

    assert _snapshot_owned_process_group(identity) == ("unknown", [], 123)


def test_worker_identity_capture_refuses_non_linux_posix(monkeypatch):
    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.sys.platform", "darwin")

    assert worker_identity_capture_supported() is False
    assert _worker_identity_for_process(MagicMock(pid=123), None, "a" * 32) is None



def _windows_cmdline(stdout, returncode=0):
    return (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager.subprocess.run",
            return_value=MagicMock(returncode=returncode, stdout=stdout),
        ),
    )


def test_process_matches_identity_requires_task_specific_marker():
    """A generic Hermes command is not enough to validate a persisted PID."""
    posix, procfs = _procfs_host()
    with (
        posix,
        procfs,
        patch(
            "pathlib.Path.read_bytes",
            return_value=b"python\0-c\0task-123\0",
        ),
    ):
        assert process_matches_identity(1234, "scanner_no_such_board_marker") is False


def test_process_matches_identity_accepts_real_worker_prefix_and_scanner_exit_path():
    """Recognize production wrapper argv for workers and scanner artifacts."""
    for task_id, suffix in (("task-123", ""), ("scanner_board-a", ".exit")):
        posix, procfs = _procfs_host()
        with (
            posix,
            procfs,
            patch(
                "pathlib.Path.read_bytes",
                return_value=(
                    f"sh\0-c\0script\0zf-runner\0/logs/worker_{task_id}{suffix}\0"
                    "hermes\0"
                ).encode(),
            ),
        ):
            assert process_matches_identity(1234, task_id) is True, task_id


def test_process_matches_identity_accepts_scoped_launch_wrapper():
    prefix = f"/logs/worker_task-123.{'a' * 32}"
    posix, procfs = _procfs_host()
    with (
        posix,
        procfs,
        patch(
            "pathlib.Path.read_bytes",
            return_value=(
                f"python\0/zf/_worker_wrapper.py\0{prefix}\0--report-launch\0"
                f"hermes\0--prompt-file\0{prefix}.prompt\0"
            ).encode(),
        ),
    ):
        assert inspect_process_identity(1234, "task-123") is True
        assert inspect_process_identity(1234, "task-12") is False


def test_process_matches_identity_reads_windows_command_line():
    """Use the Windows process command line query and require the same marker."""
    result = MagicMock(
        returncode=0,
        stdout=(
            'python.exe "C:\\python\\_worker_wrapper.py" '
            '"C:\\logs\\worker_scanner_board-a.exit" hermes'
        ),
    )
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager.subprocess.run", return_value=result),
    ):
        assert process_matches_identity(1234, "scanner_board-a") is True


def test_process_matches_identity_accepts_windows_wrapper_prefix():
    """The Windows wrapper is launched with the bare exit-file prefix, not the file."""
    win, run = _windows_cmdline(
        '"C:\\py\\python.exe" C:\\zf\\_worker_wrapper.py '
        '"C:\\hermes\\logs\\worker_zf-jae-035201b6" C:\\bin\\hermes.exe -p zf-reviewer'
    )
    with win, run:
        assert process_matches_identity(42152, "zf-jae-035201b6") is True


def test_process_matches_identity_rejects_windows_neighbors():
    """A neighbouring task ID, a sibling artifact and an unrelated command are not the worker."""
    for cmdline in (
        "python C:\\hermes\\logs\\worker_zf-jae-035201b60 C:\\bin\\hermes.exe",
        "python tail -f C:\\hermes\\logs\\worker_zf-jae-035201b6.log",
        "C:\\bin\\hermes.exe -p zf-reviewer --cli chat -q Task",
    ):
        win, run = _windows_cmdline(cmdline)
        with win, run:
            assert process_matches_identity(42152, "zf-jae-035201b6") is False


def test_windows_unreadable_cmdline_is_unknown_not_mismatch():
    """On Windows an unreadable command line is missing evidence, not a mismatch.

    Treating it as a mismatch let a reap run by a dispatcher without a registry
    handle read a live worker as crashed and respawn/queue it as lost.
    """
    for result in (
        MagicMock(returncode=1, stdout=""),
        MagicMock(returncode=0, stdout="  \n"),
    ):
        with (
            patch("dispatcher.process_manager.IS_WINDOWS", True),
            patch("dispatcher.process_manager.subprocess.run", return_value=result),
        ):
            assert inspect_process_identity(42152, "zf-jae-035201b6") is None
            assert process_matches_identity(42152, "zf-jae-035201b6") is True




def test_windows_pinned_handle_confirms_exit_when_pid_still_resolves():
    proc = MagicMock(pid=42152)
    pinned_handle = object()
    proc._handle = pinned_handle

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_process_creation_time",
            return_value=123,
        ),
        patch(
            "dispatcher.process_manager._windows_pinned_process_has_exited",
            return_value=True,
        ) as pinned_exit,
        patch("dispatcher.process_manager._GROUP_ABSENCE_STABLE_SAMPLES", 1),
        patch("dispatcher.process_manager._windows_close_handle") as close_handle,
    ):
        assert _windows_process_exit_is_stable(42152, 123, proc)

    pinned_exit.assert_called_once_with(proc, 123)
    assert proc._handle is pinned_handle
    close_handle.assert_not_called()


@pytest.mark.parametrize(
    ("creation_high", "wait_result", "live", "exited"),
    [
        pytest.param(3, 0x102, False, False, id="recycled-pid"),
        pytest.param(2, 0x102, True, False, id="matching-live"),
        pytest.param(2, 0, False, True, id="matching-exited"),
        pytest.param(2, 0xFFFFFFFF, False, None, id="wait-failed"),
        pytest.param(None, 0x102, False, None, id="query-failed"),
    ],
)
def test_observe_windows_worker_requires_matching_live_pinned_handle(
    creation_high, wait_result, live, exited
):
    pid, handle = 42152, 150
    identity = {
        "version": 5,
        "platform": "windows",
        "pid": pid,
        "creation_time": (2 << 32) | 123,
        "token": "a" * 32,
        "boot_id": "b" * 16,
    }

    def get_process_times(_handle, created, _exit, _kernel, _user):
        if creation_high is None:
            return False
        created._obj.dwHighDateTime = creation_high
        created._obj.dwLowDateTime = 123
        return True

    kernel32 = MagicMock()
    kernel32.OpenProcess.return_value = handle
    kernel32.GetProcessTimes.side_effect = get_process_times
    kernel32.WaitForSingleObject.return_value = wait_result
    with (
        patch("ctypes.WinDLL", return_value=kernel32, create=True),
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value=identity["boot_id"],
        ),
    ):
        assert observe_windows_worker(pid, identity) is live
        # Observation must not open a second handle to check a PID that may
        # have been recycled. Query, wait and close must use the opened handle.
        kernel32.OpenProcess.assert_called_once_with(0x101000, False, pid)
        kernel32.GetProcessTimes.assert_called_once_with(handle, ANY, ANY, ANY, ANY)
        if creation_high == 2:
            kernel32.WaitForSingleObject.assert_called_once_with(handle, 0)
        else:
            kernel32.WaitForSingleObject.assert_not_called()
        kernel32.CloseHandle.assert_called_once_with(handle)

        proc = SimpleNamespace(pid=pid, _handle=handle)
        assert (
            _windows_pinned_process_has_exited(proc, identity["creation_time"])
            is exited
        )


def test_unregistered_windows_worker_is_not_signalled_by_command_line():
    """Command-line similarity does not prove ownership after dispatcher restart."""
    win, run = _windows_cmdline(
        "python C:\\zf\\_worker_wrapper.py C:\\logs\\worker_task-1 C:\\bin\\hermes.exe"
    )
    with (
        win,
        run,
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as mock_term,
    ):
        assert (
            terminate_worker_process(
                None,
                42152,
                task_id="task-1",
                execution_id="exec-current",
            )
            is False
        )
    mock_term.assert_called_once_with(
        None, 42152, identity=None, _signal_started=ANY
    )


def test_terminate_skips_recycled_windows_pid():
    """A live PID whose command line belongs to something else is never signalled."""
    win, run = _windows_cmdline("C:\\Windows\\System32\\notepad.exe")
    with (
        win,
        run,
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as mock_term,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as mock_cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        terminate_task_worker(
            "task-1", 42152, execution_id="exec-current"
        )
    mock_term.assert_called_once_with(
        None, 42152, identity=None, _signal_started=ANY
    )
    mock_cleanup.assert_not_called()


def test_stop_task_worker_defers_unowned_recycled_pid(tmp_path):
    """A recorded PID without identity is deferred, never called workerless."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute(
        "INSERT INTO tasks VALUES ('task-recycled', 4321, ?)",
        (json.dumps({"worker_execution_id": "exec-current"}),),
    )

    with (
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as mock_term,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as mock_cleanup,
        pytest.raises(WorkerTeardownUnconfirmed) as raised,
    ):
        stop_task_worker(
            "task-recycled", conn.cursor(), db_path=tmp_path / "board.db"
        )

    assert raised.value.is_worker_teardown_unconfirmed is True
    assert raised.value.task_id == "task-recycled"
    assert raised.value.pid == 4321
    assert raised.value.identity is None
    assert raised.value.db_path == str((tmp_path / "board.db").resolve())
    mock_term.assert_called_once_with(None, 4321, identity=None, _signal_started=ANY)
    mock_cleanup.assert_not_called()
    conn.close()

def test_stop_task_worker_passes_persisted_identity_argument(tmp_path):
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?)",
        (
            "task-identity-api",
            4321,
            json.dumps(
                {
                    "worker_process_identity": identity,
                    "worker_execution_id": "exec-current",
                }
            ),
        ),
    )

    with (
        patch(
            "dispatcher.process_manager.terminate_worker_process",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._cleanup_worker_process_state") as cleanup,
    ):
        assert stop_task_worker(
            "task-identity-api",
            conn.cursor(),
            db_path=database,
            identity=identity,
        )

    terminate.assert_called_once_with(
        None,
        4321,
        task_id="task-identity-api",
        db_path=database.resolve(),
        identity=identity,
        execution_id="exec-current",
    )
    cleanup.assert_called_once_with(
        "task-identity-api",
        4321,
        db_path=database.resolve(),
        identity=identity,
        allow_stale_handle=True,
    )
    conn.close()


@pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(signal, "pidfd_send_signal"),
    reason="Graceful worker teardown needs Linux procfs and pidfd signals",
)
def test_terminate_process_group_preserves_grace_after_wrapper_exits(tmp_path):
    """A cooperative child gets its cleanup window after the wrapper exits."""
    _require_live_identity_inspection()
    database = tmp_path / "board.sqlite"
    token = uuid.uuid4().hex
    env = os.environ.copy()
    env[_WORKER_GROUP_TOKEN_ENV] = token
    ready = tmp_path / "worker-ready"
    cleaned = tmp_path / "worker-cleaned"
    code = (
        "import os, pathlib, signal, sys, time\n"
        "ready, cleaned = map(pathlib.Path, sys.argv[1:])\n"
        "def finish(_signum, _frame):\n"
        "    time.sleep(0.25)\n"
        "    cleaned.write_text('done')\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, finish)\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()))\n"
        "temporary.replace(ready)\n"
        "time.sleep(5)\n"
    )
    proc = _spawn_test_process(
        build_shell_wrapper(
            [sys.executable, "-c", code, str(ready), str(cleaned)],
            tmp_path / "worker",
            report_launch=True,
        ),
        isolated_session=True,
        env=env,
    )
    identity = None
    try:
        identity = _worker_identity_for_process(proc, database, token)
        assert identity is not None
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        child_pid = int(ready.read_text(encoding="utf-8"))
        assert is_pid_alive(child_pid)

        assert terminate_process_group(proc, proc.pid, grace=2, identity=identity)

        assert cleaned.read_text(encoding="utf-8") == "done"
        assert not is_pid_alive(child_pid)
    finally:
        if identity is not None and _identity_group_state(identity)[0] == "owned":
            assert terminate_process_group(proc, proc.pid, grace=0.1, identity=identity)
        proc.wait(timeout=6)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
def test_term_grace_signals_new_group_members_without_repeating():
    identity = _identity_for_test(4321)
    root = (4321, 77)
    child = (4322, 88)
    with (
        patch("dispatcher.process_manager.os.getsid", return_value=9999),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            side_effect=[
                ("owned", [root], 4321),
                ("owned", [root, child], 4321),
                ("owned", [child], 4321),
                ("gone", [], 4321),
                ("gone", [], 4321),
            ],
        ),
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            return_value=True,
        ) as send_signal,
        patch("dispatcher.process_manager.time.sleep"),
    ):
        assert terminate_process_group(None, 4321, identity=identity)

    assert [entry.args for entry in send_signal.call_args_list] == [
        (identity, *root, signal.SIGTERM),
        (identity, *child, signal.SIGTERM),
    ]


def test_stop_task_worker_preserves_supplied_identity_without_cursor(tmp_path):
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)

    with (
        patch(
            "dispatcher.process_manager.terminate_worker_process",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._cleanup_worker_process_state"),
    ):
        assert stop_task_worker(
            "task-cursorless-retry",
            pid=4321,
            db_path=database,
            identity=identity,
            execution_id="exec-quarantined",
        )

    assert terminate.call_args.args == (None, 4321)
    assert terminate.call_args.kwargs["identity"] == identity
    assert terminate.call_args.kwargs["execution_id"] == "exec-quarantined"


def test_stop_task_worker_preserves_identity_for_workerless_row(tmp_path):
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute("INSERT INTO tasks VALUES ('task-workerless-identity', NULL, '{}')")
    conn.execute(
        "CREATE TABLE superseded_worker_stops ("
        "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
        "pid INTEGER NOT NULL, identity TEXT, state TEXT NOT NULL, "
        "created_at INTEGER NOT NULL, PRIMARY KEY (task_id, worker_execution_id))"
    )
    conn.execute(
        "INSERT INTO superseded_worker_stops "
        "(task_id, worker_execution_id, pid, identity, state, created_at) "
        "VALUES (?, 'exec-quarantined', ?, ?, 'quarantined', 1)",
        ("task-workerless-identity", 4321, json.dumps(identity)),
    )

    with (
        patch(
            "dispatcher.process_manager.terminate_worker_process",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._cleanup_worker_process_state"),
    ):
        assert stop_task_worker(
            "task-workerless-identity",
            conn.cursor(),
            pid=4321,
            db_path=database,
            identity=identity,
            execution_id="exec-quarantined",
        )

    assert terminate.call_args.args == (None, 4321)
    assert terminate.call_args.kwargs["identity"] == identity
    assert terminate.call_args.kwargs["execution_id"] == "exec-quarantined"
    conn.close()


def test_stop_task_worker_never_borrows_different_row_pid_for_identity(tmp_path):
    database = tmp_path / "board.sqlite"
    identity_b = _identity_for_test(2222, database, token="b" * 32)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute("INSERT INTO tasks VALUES ('task-current-A', 1111, '{}')")

    with (
        patch("dispatcher.process_manager.terminate_worker_process") as terminate,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        stop_task_worker(
            "task-current-A",
            conn.cursor(),
            pid=2222,
            db_path=database,
            identity=identity_b,
            execution_id="exec-B",
        )

    terminate.assert_not_called()
    conn.close()



def test_stop_task_worker_stops_exact_quarantined_execution_against_current_row(
    tmp_path,
):
    task_id = "task-quarantined-execution"
    database = tmp_path / "board.sqlite"
    pid_a, pid_b = 1111, 2222
    identity_a = _identity_for_test(pid_a, database, token="a" * 32)
    identity_b = _identity_for_test(pid_b, database, token="b" * 32)
    metadata = json.dumps(
        {
            "worker_process_identity": identity_a,
            "worker_execution_id": "exec-A",
        }
    )
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid INTEGER, metadata TEXT, "
        "status TEXT, assignee TEXT, started_at TEXT)"
    )
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, 'running', 'agent', 'started-A')",
        (task_id, pid_a, metadata),
    )
    conn.execute(
        "CREATE TABLE superseded_worker_stops ("
        "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
        "pid INTEGER NOT NULL, identity TEXT, state TEXT NOT NULL, "
        "created_at INTEGER NOT NULL, PRIMARY KEY (task_id, worker_execution_id))"
    )
    conn.execute(
        "INSERT INTO superseded_worker_stops "
        "(task_id, worker_execution_id, pid, identity, state, created_at) "
        "VALUES (?, 'exec-B', ?, ?, 'quarantined', 1)",
        (task_id, pid_b, json.dumps(identity_b)),
    )
    snapshot = {
        "worker_pid": pid_a,
        "metadata": metadata,
        "status": "running",
        "assignee": "agent",
        "started_at": "started-A",
    }

    with patch(
        "dispatcher.process_manager.terminate_worker_process",
        return_value=True,
    ) as terminate:
        assert stop_task_worker(
            task_id,
            conn.cursor(),
            pid=pid_b,
            db_path=database,
            identity=identity_b,
            execution_id="exec-B",
            worker_teardown_snapshot=snapshot,
            defer_cleanup=True,
        )

    assert terminate.call_args.args == (None, pid_b)
    assert terminate.call_args.kwargs == {
        "task_id": task_id,
        "db_path": database.resolve(),
        "identity": identity_b,
        "execution_id": "exec-B",
        "defer_cleanup": True,
    }
    current = conn.execute(
        "SELECT worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert current["worker_pid"] == pid_a
    assert current["metadata"] == metadata
    conn.close()




def test_stop_task_worker_confirms_workerless_task_without_probing(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute("INSERT INTO tasks VALUES ('task-workerless', NULL, '{}')")

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            side_effect=AssertionError("workerless no-op must not create a marker"),
        ),
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            side_effect=AssertionError("workerless no-op must not probe a PID"),
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=AssertionError("workerless no-op must not signal"),
        ),
    ):
        assert stop_task_worker(
            "task-workerless", conn.cursor(), db_path=tmp_path / "board.db"
        )

    conn.close()


def test_stop_task_worker_requires_exact_target_when_requested(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (id TEXT, worker_pid INTEGER, metadata TEXT)")
    conn.execute("INSERT INTO tasks VALUES ('task-workerless-required', NULL, '{}')")

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            side_effect=AssertionError("workerless no-op must not create a marker"),
        ),
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            side_effect=AssertionError("workerless no-op must not probe a PID"),
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=AssertionError("workerless no-op must not signal"),
        ),
    ):
        assert not stop_task_worker(
            "task-workerless-required",
            conn.cursor(),
            db_path=tmp_path / "board.db",
            require_target=True,
        )

    conn.close()

def test_terminate_process_group_without_identity_fails_closed():
    assert terminate_process_group(None, 9999999, grace=0.1) is False


@pytest.mark.skipif(
    os.name != "posix" or sys.platform != "linux",
    reason="Linux token-owned process group teardown",
)
def test_unidentified_spawn_cleanup_stops_descendant_after_wrapper_exit(tmp_path):
    token = uuid.uuid4().hex
    database = tmp_path / "board.sqlite"
    child_pid_file = tmp_path / "descendant.pid"
    env = os.environ.copy()
    env[_WORKER_GROUP_TOKEN_ENV] = token
    launcher = (
        "import subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)']); "
        "open(sys.argv[1], 'w', encoding='ascii').write(str(child.pid))"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", launcher, str(child_pid_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    child_pid = None
    try:
        assert proc.wait(timeout=5) == 0
        child_pid = int(child_pid_file.read_text())
        assert is_pid_alive(child_pid)

        assert terminate_unidentified_spawned_process(
            proc, token=token, db_path=database, grace=0.2
        )
        assert not is_pid_alive(child_pid)
    finally:
        if child_pid is not None and is_pid_alive(child_pid):
            terminate_unidentified_spawned_process(
                proc, token=token, db_path=database, grace=0.2
            )


@pytest.mark.skipif(
    not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"),
    reason="Linux pidfd signaling is unavailable",
)
def test_pidfd_signal_is_bound_to_verified_process_identity():
    identity = _identity_for_test(4321)
    identity.update(start_time=77, boot_id="test-boot")

    with (
        patch("dispatcher.process_manager._kernel_boot_id", return_value="test-boot"),
        patch(
            "dispatcher.process_manager._proc_self_resolves_to_pid",
            return_value=True,
        ),
        patch(
            "dispatcher.process_manager._pid_namespace_identity",
            return_value=(1, 2),
        ),
        patch("dispatcher.process_manager.os.pidfd_open", return_value=91) as open_pidfd,
        patch("dispatcher.process_manager.os.close") as close_pidfd,
        patch(
            "dispatcher.process_manager._proc_stat_identity",
            return_value=(77, 4321, 4321),
        ),
        patch("dispatcher.process_manager._process_has_group_token", return_value=True),
        patch("dispatcher.process_manager.signal.pidfd_send_signal") as send_signal,
        patch("dispatcher.process_manager.os.killpg") as killpg,
    ):
        assert _pidfd_signal_verified_member(
            identity, 4321, 77, signal.SIGTERM
        )

    open_pidfd.assert_called_once_with(4321, 0)
    send_signal.assert_called_once_with(91, signal.SIGTERM, None, 0)
    close_pidfd.assert_called_once_with(91)
    killpg.assert_not_called()


@pytest.mark.skipif(
    not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"),
    reason="Linux pidfd signaling is unavailable",
)
def test_pidfd_signal_refuses_procfs_namespace_mismatch():
    identity = _identity_for_test(4321)
    identity.update(start_time=77, boot_id="test-boot")

    with (
        patch("dispatcher.process_manager._kernel_boot_id", return_value="test-boot"),
        patch(
            "dispatcher.process_manager._proc_self_resolves_to_pid",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager._pid_namespace_identity",
            return_value=(1, 2),
        ),
        patch("dispatcher.process_manager.os.pidfd_open") as open_pidfd,
        patch("dispatcher.process_manager.signal.pidfd_send_signal") as send_signal,
    ):
        assert not _pidfd_signal_verified_member(
            identity, 4321, 77, signal.SIGTERM
        )

    open_pidfd.assert_not_called()
    send_signal.assert_not_called()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs PID namespaces")
def test_ancestor_procfs_pid_collision_is_unknown_before_numeric_trust(monkeypatch):
    identity = _identity_for_test(4321)
    identity.update(start_time=77, boot_id="test-boot")
    read_proc_self_status = MagicMock(
        return_value="Name:\tworker\nNStgid:\t4321 4321\n"
    )
    read_numeric_procfs = MagicMock(return_value=(77, 4321, 4321))
    read_pid_namespace = MagicMock(return_value=(1, 2))
    iterate_procfs = MagicMock(return_value=[Path("/proc/4321")])
    open_pidfd = MagicMock(return_value=91)
    send_signal = MagicMock()

    monkeypatch.setattr("dispatcher.process_manager.IS_WINDOWS", False)
    monkeypatch.setattr("dispatcher.process_manager.os.getpid", lambda: 4321)
    monkeypatch.setattr("dispatcher.process_manager.os.readlink", lambda _path: "4321")
    monkeypatch.setattr(Path, "read_text", read_proc_self_status)
    monkeypatch.setattr(Path, "iterdir", iterate_procfs)
    monkeypatch.setattr(
        "dispatcher.process_manager._kernel_boot_id", lambda: "test-boot"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._proc_stat_identity", read_numeric_procfs
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._pid_namespace_identity", read_pid_namespace
    )
    monkeypatch.setattr(os, "pidfd_open", open_pidfd, raising=False)
    monkeypatch.setattr(signal, "pidfd_send_signal", send_signal, raising=False)

    assert _snapshot_owned_process_group(identity) == ("unknown", [], 4321)
    assert not _pidfd_signal_verified_member(identity, 4321, 77, signal.SIGTERM)

    read_proc_self_status.assert_called()
    iterate_procfs.assert_not_called()
    read_numeric_procfs.assert_not_called()
    read_pid_namespace.assert_not_called()
    open_pidfd.assert_not_called()
    send_signal.assert_not_called()




@pytest.mark.skipif(
    not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"),
    reason="Linux pidfd signaling is unavailable",
)
def test_pidfd_signal_refuses_reused_pid_after_open():
    identity = _identity_for_test(4321)
    identity.update(start_time=77, boot_id="test-boot")
    send_signal = MagicMock()

    with (
        patch("dispatcher.process_manager._kernel_boot_id", return_value="test-boot"),
        patch(
            "dispatcher.process_manager._proc_self_resolves_to_pid",
            return_value=True,
        ),
        patch(
            "dispatcher.process_manager._pid_namespace_identity",
            return_value=(1, 2),
        ),
        patch("dispatcher.process_manager.os.pidfd_open", return_value=92),
        patch("dispatcher.process_manager.os.close"),
        patch(
            "dispatcher.process_manager._proc_stat_identity",
            side_effect=[(77, 4321, 4321), (78, 4321, 4321)],
        ),
        patch("dispatcher.process_manager._process_has_group_token", return_value=True),
        patch(
            "dispatcher.process_manager.signal.pidfd_send_signal",
            side_effect=send_signal,
        ),
    ):
        assert not _pidfd_signal_verified_member(
            identity, 4321, 77, signal.SIGTERM
        )

    send_signal.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
def test_process_group_termination_uses_only_verified_pidfd_members():
    identity = _identity_for_test(4321)
    member = (4321, 77)
    with (
        patch("dispatcher.process_manager.os.getsid", return_value=9999),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("owned", [member], 4321),
        ),
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            return_value=True,
        ) as signal_member,
        patch(
            "dispatcher.process_manager._wait_for_worker_group_gone",
            return_value=True,
        ),
        patch("dispatcher.process_manager.os.killpg") as killpg,
    ):
        assert terminate_process_group(None, 4321, identity=identity)

    signal_member.assert_called_once_with(identity, *member, signal.SIGTERM)
    killpg.assert_not_called()



@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
def test_group_gone_requires_stable_absence_after_fork_race():
    identity = _identity_for_test(4321)
    snapshots = [
        ("gone", [], 4321),
        ("owned", [(4322, 88)], 4321),
        ("gone", [], 4321),
        ("gone", [], 4321),
    ]
    with (
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            side_effect=snapshots,
        ) as snapshot,
        patch("dispatcher.process_manager.time.sleep") as sleep,
    ):
        assert _wait_for_worker_group_gone(identity, timeout=1.0)

    assert snapshot.call_count == 4
    assert sleep.call_count == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
def test_group_termination_waits_for_stable_absence_after_sigkill():
    identity = _identity_for_test(4321)
    member = (4322, 77)
    owned = ("owned", [member], 4321)
    gone = ("gone", [], 4321)
    unknown = ("unknown", [], 4321)
    # The worker ignores SIGTERM. After SIGKILL some snapshots can race
    # genuine exit, but only consecutive proven absence can complete stop.
    snapshots = [owned, owned, owned, unknown, gone, unknown, gone, gone]
    with (
        patch("dispatcher.process_manager.os.getsid", return_value=9999),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            side_effect=snapshots,
        ) as snapshot,
        patch(
            "dispatcher.process_manager._pidfd_signal_verified_member",
            return_value=True,
        ) as signal_member,
        patch("dispatcher.process_manager.time.sleep"),
    ):
        assert terminate_process_group(None, 4321, grace=0, identity=identity)

    assert snapshot.call_count == len(snapshots)
    assert [call.args for call in signal_member.call_args_list] == [
        (identity, *member, signal.SIGTERM),
        (identity, *member, signal.SIGKILL),
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pidfd and procfs identity")
@pytest.mark.parametrize("outcome", ["gone", "uncertain", "permission", "no_signal"])
def test_group_member_verification_race_after_partial_signal(outcome):
    identity = _identity_for_test(4321)
    root = (4321, identity["start_time"])
    child = (4322, 88)
    pgid = root[0]
    owned_root = ("owned", [root], pgid)
    owned_both = ("owned", [root, child], pgid)
    gone = ("gone", [], pgid)
    unknown = ("unknown", [], pgid)
    snapshots = {
        "gone": [owned_root, owned_root, owned_both, owned_both, gone, unknown, gone, gone],
        "uncertain": [owned_root, owned_root] + [owned_both] * 6,
        "permission": [owned_root, owned_root, owned_both],
        "no_signal": [("owned", [child, root], pgid)],
    }[outcome]
    denied = PermissionError("pidfd signal denied")
    signal_started = [False]
    elapsed = 0.0

    def advance_clock(seconds):
        nonlocal elapsed
        elapsed += seconds

    def check_token(member_pid, _token):
        # The census saw the child as owned. Its token can be lost before
        # the verifier reads environ, even while stat still reports it alive.
        return member_pid == root[0] or outcome == "permission"

    def mock_pidfd_send(pidfd, _sig, _info, _flags):
        if pidfd == child[0]:
            raise denied

    starts = dict((root, child))
    with (
        patch("dispatcher.process_manager.os.getsid", return_value=9999),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch("dispatcher.process_manager._kernel_boot_id", return_value="test-boot"),
        patch("dispatcher.process_manager._procfs_matches_pid_namespace", return_value=True),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            side_effect=snapshots,
        ) as snapshot,
        patch(
            "dispatcher.process_manager._proc_stat_identity",
            side_effect=lambda pid: (starts[pid], pgid, pgid),
        ),
        patch(
            "dispatcher.process_manager._process_has_group_token",
            side_effect=check_token,
        ) as has_token,
        patch(
            "dispatcher.process_manager.os.pidfd_open",
            create=True,
            side_effect=lambda pid, _flags: pid,
        ),
        patch("dispatcher.process_manager.os.close"),
        patch(
            "dispatcher.process_manager.signal.pidfd_send_signal",
            create=True,
            side_effect=mock_pidfd_send,
        ) as send_signal,
        patch("dispatcher.process_manager.time.monotonic", side_effect=lambda: elapsed),
        patch("dispatcher.process_manager.time.sleep", side_effect=advance_clock),
        patch("dispatcher.process_manager._GROUP_ABSENCE_POLL_SECONDS", 1.0),
    ):
        args = dict(grace=0, identity=identity, _signal_started=signal_started)
        if outcome in {"uncertain", "permission"}:
            with pytest.raises(ProcessGroupSignalSentUnconfirmed) as error:
                terminate_process_group(None, pgid, **args)
            assert error.value.__cause__ is (denied if outcome == "permission" else None)
        else:
            assert terminate_process_group(None, pgid, **args) is (outcome == "gone")

    assert snapshot.call_count == len(snapshots)
    assert elapsed == (5.0 if outcome in {"gone", "uncertain"} else 0.0)
    assert signal_started == [outcome != "no_signal"]
    expected_signals = []
    if outcome != "no_signal":
        expected_signals.extend([(root[0], signal.SIGTERM), (root[0], signal.SIGKILL)])
    if outcome == "permission":
        expected_signals.append((child[0], signal.SIGKILL))
    assert [call.args[:2] for call in send_signal.call_args_list] == expected_signals
    expected_child_checks = {"gone": 2, "uncertain": 6, "permission": 1, "no_signal": 1}
    assert sum(call.args[0] == child[0] for call in has_token.call_args_list) == (
        expected_child_checks[outcome]
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
def test_process_group_termination_defers_on_uncertain_identity():
    identity = _identity_for_test(4321)
    with (
        patch("dispatcher.process_manager.os.getsid", return_value=9999),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("unknown", [], 4321),
        ),
        patch("dispatcher.process_manager._signal_owned_group") as signal_members,
        patch("dispatcher.process_manager.os.killpg") as killpg,
    ):
        assert not terminate_process_group(None, 4321, identity=identity)

    signal_members.assert_not_called()
    killpg.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process identity")
@pytest.mark.parametrize("caller_pgid", [4321, 4322])
def test_process_group_termination_refuses_own_session_after_leader_exit(caller_pgid):
    leader_pid = 4321
    caller_pid = 4323
    identity = _identity_for_test(leader_pid)
    with (
        patch("dispatcher.process_manager.os.getpid", return_value=caller_pid),
        patch("dispatcher.process_manager.os.getpgrp", return_value=caller_pgid),
        patch("dispatcher.process_manager.os.getsid", return_value=leader_pid) as getsid,
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("owned", [(caller_pid, 77)], leader_pid),
        ) as snapshot,
        patch("dispatcher.process_manager._signal_owned_group") as signal_members,
        patch("dispatcher.process_manager.os.killpg") as killpg,
    ):
        assert not terminate_process_group(None, leader_pid, identity=identity)
    getsid.assert_called_once_with(0)
    snapshot.assert_not_called()
    signal_members.assert_not_called()
    killpg.assert_not_called()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process groups and procfs identity",
)
def test_wrapper_exit_with_live_descendant_terminates_proven_group(tmp_path):
    """A token-proven descendant can be terminated after its wrapper exits."""
    _require_live_identity_inspection()
    token = "c" * 32
    db_path = tmp_path / "board.sqlite"
    exit_prefix = tmp_path / "worker_task-tokenized"
    env = os.environ.copy()
    env[_WORKER_GROUP_TOKEN_ENV] = token
    # Set the descendant's PGID before Popen returns, so wrapper exit is a
    # reliable barrier for the census that checks the changed group.
    code = (
        "import os,subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'], "
        "preexec_fn=os.setpgrp)"
    )
    command = build_shell_wrapper([sys.executable, "-c", code], exit_prefix)
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    identity = _worker_identity_for_process(proc, db_path, token)
    try:
        assert identity is not None
        proc.wait(timeout=5)
        assert proc.poll() is not None
        state, members, session_id = _snapshot_owned_process_group(identity)
        assert state == "owned"
        assert any(
            _proc_stat_identity(member_pid)[1] != session_id
            for member_pid, _ in members
        )
        assert terminate_process_group(
            None, proc.pid, grace=0.1, identity=identity
        ) is True
        assert _worker_process_group_gone(None, proc.pid, identity) is True
    finally:
        if identity is not None and _identity_group_state(identity)[0] == "owned":
            assert terminate_process_group(
                None, proc.pid, grace=0.1, identity=identity
            )


def test_worker_stop_marker_is_written_before_process_probes():
    events = []

    class Process:
        pid = 4321

        def poll(self):
            events.append("poll")
            return None

    def mark(*_args, **_kwargs):
        events.append("marker")
        return "attempt-1"

    def probe(*_args, **_kwargs):
        events.append("group-probe")
        return True

    with (
        patch("dispatcher.process_manager.mark_deliberate_stop", side_effect=mark),
        patch("dispatcher.process_manager._worker_process_group_gone", side_effect=probe),
        patch("dispatcher.process_manager.forget_deliberate_stop"),
    ):
        assert terminate_worker_process(
            Process(),
            4321,
            task_id="marker-first",
            execution_id="exec-marker-first",
        ) is True

    assert events == ["marker", "group-probe"]


def test_stop_marker_failure_prevents_process_probes():
    class Process:
        pid = 4321

        def poll(self):
            pytest.fail("process poll occurred after marker storage failed")

    with (
        patch(
            "dispatcher.process_manager.mark_deliberate_stop",
            side_effect=StopMarkerError("unavailable"),
        ),
        patch("dispatcher.process_manager._worker_process_group_gone") as group_probe,
        patch("dispatcher.process_manager.terminate_process_group") as terminate_group,
        pytest.raises(WorkerTeardownUnconfirmed) as raised,
    ):
        terminate_worker_process(
            Process(),
            4321,
            task_id="marker-error",
            execution_id="exec-marker-error",
        )

    assert raised.value.is_worker_teardown_unconfirmed is True
    assert raised.value.is_stop_marker_error is True
    assert raised.value.pid == 4321
    group_probe.assert_not_called()
    terminate_group.assert_not_called()


def test_stop_task_worker_in_memory_and_db():
    """A successful identity-proven stop removes only its matching handle."""
    mock_proc = MagicMock()
    mock_proc.pid = 4321
    database = _effective_marker_db_path()
    identity = _identity_for_test(4321, database)
    _register_active_worker("task-test-1", mock_proc, database, identity)

    with patch(
        "dispatcher.process_manager.terminate_worker_process", return_value=True
    ) as mock_term:
        stop_task_worker("task-test-1", db_path=database)
        assert "task-test-1" not in _active_workers
        call = mock_term.call_args
        assert call.args == (mock_proc, 4321)
        assert call.kwargs["task_id"] == "task-test-1"
        assert call.kwargs["db_path"] == database
        assert call.kwargs["identity"] == identity



@pytest.mark.parametrize("stop_api", ["stop_task_worker", "terminate_task_worker"])
@pytest.mark.parametrize("provide_identity", [True, False])
def test_worker_cleanup_can_wait_for_transaction_owner(
    tmp_path, monkeypatch, stop_api, provide_identity
):
    task_id = f"deferred-cleanup-{stop_api}"
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database, token="e" * 32)
    proc = _live_handle(4321)
    proc._zerofactory_worker_execution_id = "exec-deferred"
    _register_active_worker(task_id, proc, database, identity)

    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    exit_file = get_exit_file_path(task_id, identity=identity, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.write_text("0\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")

    with patch(
        "dispatcher.process_manager.terminate_worker_process", return_value=True
    ):
        if stop_api == "stop_task_worker":
            stop_task_worker(
                task_id,
                pid=4321,
                db_path=database,
                identity=identity if provide_identity else None,
                execution_id="exec-deferred",
                defer_cleanup=True,
            )
        else:
            terminate_task_worker(
                task_id,
                4321,
                db_path=database,
                identity=identity if provide_identity else None,
                execution_id="exec-deferred",
                defer_cleanup=True,
            )

    assert _active_workers[task_id] is proc
    assert exit_file.read_text(encoding="utf-8") == "0\n"
    assert temp_file.read_text(encoding="utf-8") == "partial\n"

    from dispatcher.process_manager import cleanup_stopped_task_worker

    assert cleanup_stopped_task_worker(
        task_id,
        4321,
        db_path=database,
        identity=identity if provide_identity else None,
        execution_id="exec-deferred",
    )
    assert task_id not in _active_workers
    assert not exit_file.exists()
    assert not temp_file.exists()


def test_deferred_stop_marker_is_consumed_only_during_postcommit_cleanup(
    tmp_path, monkeypatch
):
    task_id = "deferred-stop-marker"
    pid = 4321
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(pid, database)
    proc = _live_handle(pid)
    monkeypatch.setitem(_active_workers, task_id, proc)
    _set_active_worker_db_identity(proc, database, identity)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )
    monkeypatch.setattr(
        "dispatcher.process_manager._worker_process_group_gone",
        lambda *args: False,
    )

    with patch(
        "dispatcher.process_manager.terminate_process_group",
        side_effect=_terminate_as_signalled,
    ):
        assert terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id="exec-deferred-stop",
            defer_cleanup=True,
        )
    marker = _stop_marker_path(task_id, database)
    assert marker.exists()

    assert cleanup_stopped_task_worker(
        task_id,
        pid,
        db_path=database,
        identity=identity,
        execution_id="exec-deferred-stop",
    )
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group snapshot race")
def test_deferred_stop_consumes_marker_if_group_disappears_before_signal(
    tmp_path, monkeypatch
):
    task_id = "deferred-no-signal-race"
    pid = 4321
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(pid, database)
    proc = _live_handle(pid)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )

    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager._snapshot_owned_process_group",
            return_value=("gone", [], pid),
        ),
        patch(
            "dispatcher.process_manager._wait_for_worker_group_gone",
            return_value=True,
        ),
        patch("dispatcher.process_manager._signal_owned_group") as signal_group,
    ):
        assert terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id="exec-no-signal-race",
            defer_cleanup=True,
        )

    signal_group.assert_not_called()
    assert not _stop_marker_path(task_id, database).exists()


def test_deferred_stop_removes_marker_when_signal_is_refused(tmp_path, monkeypatch):
    task_id = "deferred-stop-refused"
    pid = 4321
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(pid, database)
    proc = _live_handle(pid)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )

    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            return_value=False,
        ),
    ):
        assert not terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id="exec-refused",
            defer_cleanup=True,
        )

    assert not _stop_marker_path(task_id, database).exists()

@pytest.mark.parametrize("probe_raises", [False, True])
def test_deferred_stop_removes_marker_before_any_signal(tmp_path, monkeypatch, probe_raises):
    task_id = f"deferred-no-signal-{probe_raises}"
    pid = 4321
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(pid, database)
    proc = _live_handle(pid)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )
    probe = (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            side_effect=RuntimeError("probe unavailable"),
        )
        if probe_raises
        else patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=True,
        )
    )
    with probe, patch(
        "dispatcher.process_manager.terminate_process_group"
    ) as terminate:
        result = terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id="exec-no-signal",
            defer_cleanup=True,
        )

    assert result is (not probe_raises)
    terminate.assert_not_called()
    assert not _stop_marker_path(task_id, database).exists()




def test_stop_task_worker_falls_back_to_db_metadata():
    """When not in memory, reads worker_pid from tasks table metadata."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, metadata TEXT)")
    conn.execute(
        "INSERT INTO tasks VALUES ('t-meta', ?)", (json.dumps({"worker_pid": 8888}),)
    )
    conn.commit()

    with patch("dispatcher.process_manager.terminate_worker_process") as mock_term:
        stop_task_worker("t-meta", cursor=conn.cursor())
        call = mock_term.call_args
        assert call.args == (None, 8888)
        assert call.kwargs["task_id"] == "t-meta"
        assert Path(call.kwargs["db_path"]).is_absolute()



def test_stop_task_worker_uses_cursor_database_path_over_environment(
    tmp_path, monkeypatch
):
    actual_db = tmp_path / "actual.sqlite"
    env_db = tmp_path / "environment.sqlite"
    monkeypatch.setenv("ZEROFACTORY_DB", str(env_db))
    conn = sqlite3.connect(actual_db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid INTEGER, metadata TEXT)"
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-actual', 8888, '{}')"
    )
    conn.commit()

    with patch("dispatcher.process_manager.terminate_worker_process") as mock_term:
        stop_task_worker("t-actual", cursor=conn.cursor())

    call = mock_term.call_args
    assert call.args == (None, 8888)
    assert call.kwargs["task_id"] == "t-actual"
    assert Path(call.kwargs["db_path"]) == actual_db.resolve()
    conn.close()


def test_stop_task_worker_explicit_pid_overrides_persisted_pid():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid INTEGER, metadata TEXT)"
    )
    conn.execute("INSERT INTO tasks VALUES ('t-explicit', 1111, '{}')")
    conn.commit()

    with patch("dispatcher.process_manager.terminate_worker_process") as mock_term:
        stop_task_worker("t-explicit", cursor=conn.cursor(), pid=2222)

    assert mock_term.call_args.args == (None, 2222)
    conn.close()
def test_workerless_snapshot_does_not_adopt_registered_handle_before_db_attachment(
    tmp_path,
):
    task_id = "workerless-snapshot-before-db-attachment"
    database = _effective_marker_db_path(tmp_path / "board.sqlite")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, worker_pid INTEGER, metadata TEXT, "
        "status TEXT, assignee TEXT)"
    )
    conn.execute(
        "INSERT INTO tasks VALUES (?, NULL, '{}', 'running', 'zf-reviewer')",
        (task_id,),
    )
    conn.commit()

    proc = MagicMock(pid=4321)
    assert _register_active_worker(task_id, proc, database)
    snapshot = {
        "worker_pid": None,
        "metadata": "{}",
        "status": "running",
        "assignee": "zf-reviewer",
    }
    try:
        with patch(
            "dispatcher.process_manager.terminate_worker_process"
        ) as terminate:
            assert stop_task_worker(
                task_id,
                cursor=conn.cursor(),
                db_path=database,
                worker_teardown_snapshot=snapshot,
            )
        terminate.assert_not_called()
        assert _active_workers[task_id] is proc
    finally:
        _active_workers.pop(task_id, None)
        conn.close()


def test_stop_marker_cleanup_is_attempt_and_execution_scoped(tmp_path):
    database = tmp_path / "board.db"
    task_id = "marker-attempt-ownership"
    first_attempt = mark_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-first"
    )
    second_attempt = mark_deliberate_stop(
        task_id, 8765, db_path=database, execution_id="exec-second"
    )

    assert first_attempt and second_attempt and first_attempt != second_attempt
    forget_deliberate_stop(
        task_id,
        4321,
        db_path=database,
        attempt_id=first_attempt,
        execution_id="exec-first",
    )
    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-first"
        )
        is False
    )
    assert (
        consume_deliberate_stop(
            task_id, 8765, db_path=database, execution_id="exec-second"
        )
        is True
    )


def test_stop_marker_cleanup_preserves_another_same_pid_execution(tmp_path):
    database = tmp_path / "board.db"
    task_id = "same-pid-marker-attempts"
    first_attempt = mark_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-old"
    )
    second_attempt = mark_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-current"
    )

    assert first_attempt and second_attempt and first_attempt != second_attempt
    forget_deliberate_stop(
        task_id,
        4321,
        db_path=database,
        attempt_id=first_attempt,
        execution_id="exec-old",
    )
    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-current"
        )
        is True
    )


def test_stop_marker_never_transfers_to_reused_pid(tmp_path):
    database = tmp_path / "board.db"
    task_id = "reused-pid-marker"
    mark_deliberate_stop(task_id, 4321, db_path=database, execution_id="exec-old")

    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-new"
        )
        is False
    )
    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-old"
        )
        is True
    )


def test_legacy_marker_without_execution_id_is_not_intentional_evidence(tmp_path):
    database = tmp_path / "board.db"
    task_id = "legacy-marker"
    mark_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-old"
    )
    marker = _stop_marker_path(task_id, db_path=database)
    record = json.loads(marker.read_text(encoding="utf-8"))
    record["attempts"][0].pop("execution_id")
    marker.write_text(json.dumps(record), encoding="utf-8")

    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-current"
        )
        is False
    )
    assert marker.exists()
    # The pre-attempt legacy shape carries only task and PID, so it cannot
    # suppress a natural failure for any persisted execution.
    marker.write_text(
        json.dumps({"task_hash": record["task_hash"], "pid": 4321}),
        encoding="utf-8",
    )
    assert not consume_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-current"
    )
    assert marker.exists()


def test_stop_marker_cleanup_without_attempt_token_cannot_erase_marker(tmp_path):
    database = tmp_path / "board.db"
    task_id = "marker-attempt-token-required"
    mark_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-current"
    )

    forget_deliberate_stop(
        task_id, 4321, db_path=database, execution_id="exec-current"
    )

    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-current"
        )
        is True
    )
def test_cleanup_marker_is_distinct_from_deliberate_stop_marker(tmp_path):
    task_id = "residual-cleanup-only"
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)
    proc = _live_handle(4321)

    with (
        patch("dispatcher.process_manager._worker_process_group_gone", return_value=False),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=_terminate_as_signalled,
        ),
    ):
        assert terminate_worker_process(
            proc,
            4321,
            task_id=task_id,
            db_path=database,
            identity=identity,
            cleanup_only=True,
        )

    assert (
        consume_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-current"
        )
        is False
    )
    assert consume_residual_group_cleanup(task_id, 4321, db_path=database) is True
    assert consume_residual_group_cleanup(task_id, 4321, db_path=database) is False


def test_windows_worker_identity_produces_token_scoped_exit_path(tmp_path):
    pid = 4321
    token = "a" * 32
    database = tmp_path / "board.sqlite"
    proc = MagicMock(pid=pid)

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager.get_hermes_home", return_value=tmp_path),
        patch(
            "dispatcher.process_manager._windows_process_creation_time",
            return_value=987654321,
        ),
        patch(
            "dispatcher.process_manager._windows_command_line",
            return_value=f"worker {token}",
        ),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=object()),
        patch("dispatcher.process_manager._windows_job_active_processes", return_value=1),
        patch("dispatcher.process_manager._windows_close_handle"),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value="0000000000001234",
        ),
        patch(
            "dispatcher.process_manager._proc_stat_identity",
            side_effect=AssertionError("Windows identity must not inspect procfs"),
        ),
    ):
        identity = _worker_identity_for_process(proc, database, token)
        assert identity is not None
        exit_path = get_exit_file_path(
            "task-windows", identity=identity, db_path=database
        )
        assert _identity_group_state(identity) == ("owned", pid)
        exit_path.write_text("17", encoding="utf-8")
        assert get_process_exit_code(
            "task-windows", pid, identity=identity, db_path=database
        ) == (ProcessState.COMPLETED, 17)

    assert identity == {
        "version": 5,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "token": token,
        "creation_time": 987654321,
        "boot_id": "0000000000001234",
    }
    assert token in exit_path.name
    assert exit_path.name.endswith(".exit")
    assert "task-windows" in exit_path.name


def test_windows_v4_identity_stops_job_without_process_snapshot(tmp_path, monkeypatch):
    pid = 4321
    token = "b" * 32
    database = tmp_path / "board.sqlite"
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "token": token,
        "creation_time": 987654321,
    }
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=object()),
        patch("dispatcher.process_manager._windows_job_active_processes", return_value=2),
        patch("dispatcher.process_manager._windows_close_handle"),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process",
            side_effect=_terminate_as_signalled,
        ) as terminate,
        patch(
            "dispatcher.process_manager.mark_residual_group_cleanup",
            return_value="cleanup-attempt",
        ) as mark,
        patch("dispatcher.process_manager.forget_residual_group_cleanup") as forget,
    ):
        assert terminate_worker_process(
            None,
            pid,
            task_id="task-windows-restarted",
            db_path=database,
            identity=identity,
            cleanup_only=True,
        )

    terminate.assert_called_once_with(
        identity, None, timeout=5.0, _signal_started=ANY
    )
    mark.assert_called_once_with(
        "task-windows-restarted", pid, db_path=database
    )
    forget.assert_not_called()


def test_windows_v4_gone_identity_confirms_without_process_or_snapshot(
    tmp_path, monkeypatch
):
    pid = 4321
    database = tmp_path / "board.sqlite"
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "token": "c" * 32,
        "creation_time": 987654321,
    }
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=None),
        patch(
            "dispatcher.process_manager._windows_job_done_marker_confirmed",
            return_value=True,
        ),
        patch(
            "dispatcher.process_manager._windows_process_exit_is_stable",
            return_value=True,
        ),
        patch("dispatcher.process_manager.terminate_process_group") as terminate,
        patch(
            "dispatcher.process_manager.mark_residual_group_cleanup",
            return_value="cleanup-attempt",
        ) as mark,
        patch("dispatcher.process_manager.forget_residual_group_cleanup") as forget,
    ):
        assert terminate_worker_process(
            None,
            pid,
            task_id="task-windows-gone",
            db_path=database,
            identity=identity,
            cleanup_only=True,
        )

    terminate.assert_not_called()
    mark.assert_called_once_with("task-windows-gone", pid, db_path=database)
    forget.assert_called_once_with(
        "task-windows-gone",
        pid,
        db_path=database,
        attempt_id="cleanup-attempt",
    )




def test_malformed_stop_marker_raises_typed_store_error(tmp_path):
    database = tmp_path / "board.db"
    task_id = "marker-corrupt-record"
    marker = _stop_marker_path(task_id, db_path=database)
    marker.parent.mkdir(parents=True)
    marker.write_text("not json", encoding="utf-8")

    with pytest.raises(StopMarkerError):
        mark_deliberate_stop(
            task_id, 4321, db_path=database, execution_id="exec-current"
        )


def test_stop_marker_error_exposes_stable_semantic_tag():
    assert StopMarkerError.is_stop_marker_error is True
    assert StopMarkerError("marker failure").is_stop_marker_error is True


def test_stop_marker_sweep_isolates_huge_timestamp_integer(tmp_path):
    database = tmp_path / "board.db"
    corrupt_task_id = "marker-huge-timestamp"
    corrupt_marker = _stop_marker_path(corrupt_task_id, db_path=database)
    corrupt_marker.parent.mkdir(parents=True)
    task_hash = corrupt_marker.stem.removeprefix("task-")
    huge_timestamp = 10**400
    corrupt_marker.write_text(
        json.dumps(
            {
                "task_hash": task_hash,
                "pid": 4321,
                "attempts": [
                    {
                        "attempt_id": "corrupt-attempt",
                        "pid": 4321,
                        "created_at": huge_timestamp,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(StopMarkerError):
        consume_deliberate_stop(
            corrupt_task_id, 4321, db_path=database, execution_id="exec-current"
        )

    token = mark_deliberate_stop(
        "marker-healthy-after-sweep",
        8765,
        db_path=database,
        execution_id="exec-current",
    )

    assert token
    assert corrupt_marker.exists()
    assert consume_deliberate_stop(
        "marker-healthy-after-sweep",
        8765,
        db_path=database,
        execution_id="exec-current",
    ) is True



@pytest.mark.skipif(os.name == "nt", reason="POSIX self-referential symlink behavior")
def test_stop_marker_sweep_isolates_symlink_and_unreadable_records(
    tmp_path, monkeypatch
):
    database = tmp_path / "board.db"
    _root, namespace = _stop_marker_locations(database)
    namespace.mkdir(parents=True)

    loop_marker = namespace / f"task-{'a' * 64}.stop"
    loop_marker.symlink_to(loop_marker.name)

    unreadable_task = "marker-unreadable-leaf"
    unreadable_marker = _stop_marker_path(unreadable_task, db_path=database)
    unreadable_hash = unreadable_marker.stem.removeprefix("task-")
    unreadable_marker.write_text(
        json.dumps({"task_hash": unreadable_hash, "pid": 4321}),
        encoding="utf-8",
    )

    real_open = os.open

    def deny_one_leaf(path, flags, *args, **kwargs):
        if os.fspath(path) == os.fspath(loop_marker):
            pytest.fail("sweep attempted to open a symlink marker")
        if os.fspath(path) == os.fspath(unreadable_marker):
            raise PermissionError("test unreadable marker")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("dispatcher.process_manager.os.open", deny_one_leaf)
    token = mark_deliberate_stop(
        "marker-healthy-after-bad-leaves",
        8765,
        db_path=database,
        execution_id="exec-current",
    )

    assert token
    assert consume_deliberate_stop(
        "marker-healthy-after-bad-leaves",
        8765,
        db_path=database,
        execution_id="exec-current",
    ) is True
    assert loop_marker.is_symlink()
    assert unreadable_marker.exists()

def test_windows_stop_marker_lock_rejects_reparse_leaf_without_reusing_handle(
    tmp_path, monkeypatch
):
    import ctypes
    from types import SimpleNamespace

    handle = 1234
    closed_handles = []
    opened_fds = []

    def create_file(*_args):
        return handle

    def close_handle(value):
        closed_handles.append(value)
        return 1

    def get_file_information(_handle, _class, info_ptr, _size):
        info_ptr._obj.FileAttributes = 0x400
        return 1

    def open_osfhandle(value, _flags):
        opened_fds.append(value)
        return 55

    kernel32 = SimpleNamespace(
        CreateFileW=create_file,
        CloseHandle=close_handle,
        GetFileInformationByHandleEx=get_file_information,
    )
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda *_args, **_kwargs: kernel32, raising=False
    )
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=open_osfhandle)
    )

    with pytest.raises(OSError, match="reparse point"):
        _open_windows_stop_marker_lock(tmp_path / ".stop-marker.lock")

    assert closed_handles == [handle]
    assert opened_fds == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink lock-open behavior")
def test_stop_marker_lock_rejects_symlink_leaf(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    database = tmp_path / "board.db"
    root, _namespace = _stop_marker_locations(database)
    root.mkdir(parents=True)
    outside_lock = tmp_path / "outside-lock"
    outside_lock.write_text("untouched", encoding="utf-8")
    (root / ".stop-marker.lock").symlink_to(outside_lock)

    with pytest.raises(StopMarkerError):
        mark_deliberate_stop(
            "marker-symlink-lock",
            4321,
            db_path=database,
            execution_id="exec-current",
        )
    assert outside_lock.read_text(encoding="utf-8") == "untouched"

def test_build_shell_wrapper():
    """Verify build_shell_wrapper sets up POSIX script, shift, and exit code trapping."""
    cmd = ["hermes", "-p", "zf-builder", "chat"]
    exit_prefix = "/tmp/test_exit"
    with patch("dispatcher.process_manager.IS_WINDOWS", False):
        wrapped = build_shell_wrapper(cmd, exit_prefix)

    assert wrapped[0] == "sh"
    assert wrapped[1] == "-c"
    assert 'prefix="$1"; shift;' in wrapped[2]
    assert "printf" in wrapped[2]
    assert "${prefix}.exit" in wrapped[2]
    assert wrapped[3] == "zf-runner"
    assert wrapped[4] == exit_prefix
    assert wrapped[5:] == cmd


def test_build_shell_wrapper_windows():
    """Windows gets the Python helper next to this module, and the helper ships with it."""
    cmd = ["hermes", "-p", "zf-builder", "chat"]
    with patch("dispatcher.process_manager.IS_WINDOWS", True):
        wrapped = build_shell_wrapper(cmd, "logs/worker_a.exit")
    wrapper_py = Path(sys.modules["dispatcher.process_manager"].__file__).with_name(
        "_worker_wrapper.py"
    )
    assert wrapped == [sys.executable, str(wrapper_py), "logs/worker_a.exit", *cmd]
    assert wrapper_py.is_file()


@pytest.mark.parametrize("windows", [False, True])
def test_build_shell_wrapper_reports_launch(windows):
    cmd = ["hermes", "-p", "zf-builder", "chat"]
    with patch("dispatcher.process_manager.IS_WINDOWS", windows):
        wrapped = build_shell_wrapper(cmd, "logs/worker_a", report_launch=True)
    wrapper_py = Path(sys.modules["dispatcher.process_manager"].__file__).with_name(
        "_worker_wrapper.py"
    )
    assert wrapped == [
        sys.executable,
        str(wrapper_py),
        "logs/worker_a",
        "--report-launch",
        *cmd,
    ]


def test_process_matches_identity_rejects_generic_hermes_process():
    """A generic Hermes command is not evidence that a persisted PID is ours."""
    posix, procfs = _procfs_host()
    with (
        posix,
        procfs,
        patch(
            "pathlib.Path.read_bytes",
            return_value=b"/usr/bin/hermes\0-p\0zf-orchestrator\0",
        ),
    ):
        assert process_matches_identity(1234, "scanner_board-a") is False


def test_process_matches_identity_accepts_wrapped_scanner():
    """The shell wrapper's exit path carries the scanner-specific identity."""
    cmdline = (
        b"sh\0-c\0trap ...\0zf-runner\0/home/test/.hermes/logs/"
        b"worker_scanner_board-a.exit\0/usr/bin/hermes\0"
    )
    posix, procfs = _procfs_host()
    with posix, procfs, patch("pathlib.Path.read_bytes", return_value=cmdline):
        assert process_matches_identity(1234, "scanner_board-a") is True


def test_process_matches_identity_preserves_non_proc_fallback():
    """Platforms with confirmed-absent procfs retain best-effort acceptance."""
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch("dispatcher.process_manager.Path.stat", side_effect=FileNotFoundError),
    ):
        assert process_matches_identity(1234, "scanner_board-a") is True


def test_process_matches_identity_rejects_inaccessible_procfs():
    """An error checking procfs must not be mistaken for an absent procfs."""
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch("dispatcher.process_manager.Path.stat", side_effect=PermissionError),
    ):
        assert process_matches_identity(1234, "scanner_board-a") is False


def test_process_matches_identity_rejects_unavailable_proc_command_line():
    """Missing, empty, or unreadable per-PID cmdline data fails closed."""
    posix, procfs = _procfs_host()
    with (
        posix,
        procfs,
        patch(
            "pathlib.Path.read_bytes",
            side_effect=[FileNotFoundError, b"", PermissionError],
        ),
    ):
        for _ in range(3):
            assert process_matches_identity(1234, "scanner_board-a") is False


def test_get_process_exit_code_completed(tmp_path):
    """Verify COMPLETED status when .exit file exists."""
    task_id = "task-completed-123"
    exit_file = tmp_path / f"worker_{task_id}.exit"
    exit_file.write_text("0\n")

    with patch("dispatcher.process_manager.get_exit_file_path", return_value=exit_file):
        state, rc = get_process_exit_code(task_id, pid=99999)
        assert state == ProcessState.COMPLETED
        assert rc == 0

    exit_file.write_text("143\n")
    with patch("dispatcher.process_manager.get_exit_file_path", return_value=exit_file):
        state, rc = get_process_exit_code(task_id, pid=99999)
        assert state == ProcessState.COMPLETED
        assert rc == 143


def test_get_process_exit_code_running(tmp_path):
    """Verify RUNNING status when .exit file absent and PID is alive."""
    task_id = "task-running-123"
    exit_file = tmp_path / f"worker_{task_id}.exit"

    with (
        patch("dispatcher.process_manager.get_exit_file_path", return_value=exit_file),
        patch("dispatcher.process_manager.is_pid_alive", return_value=True),
        patch("dispatcher.process_manager.process_matches_identity", return_value=True),
        patch("pathlib.Path.exists", return_value=False),
    ):
        state, rc = get_process_exit_code(task_id, pid=12345)
        assert state == ProcessState.RUNNING
        assert rc is None


def test_get_process_exit_code_crashed(tmp_path):
    """Verify CRASHED status when .exit file absent and PID is dead."""
    task_id = "task-crashed-123"
    exit_file = tmp_path / f"worker_{task_id}.exit"

    with (
        patch("dispatcher.process_manager.get_exit_file_path", return_value=exit_file),
        patch("dispatcher.process_manager.is_pid_alive", return_value=False),
    ):
        state, rc = get_process_exit_code(task_id, pid=12345)
        assert state == ProcessState.CRASHED
        assert rc == -1


def test_cleanup_process_artifacts_requires_matching_worker_identity(tmp_path, monkeypatch):
    task_id = "task-cleanup-123"
    database = tmp_path / "board.db"
    identity = _identity_for_test(4321, database)
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    owned_prefix = logs_dir / f"worker_{task_id}.{identity['token']}"
    foreign_prefix = logs_dir / f"worker_{task_id}.{'e' * 32}"
    legacy_prefix = logs_dir / f"worker_{task_id}"
    suffixes = (".exit", ".exit.tmp", ".spawn", ".spawn.tmp", ".prompt", ".approval")
    owned = [Path(f"{owned_prefix}{suffix}") for suffix in suffixes]
    unowned = [
        Path(f"{prefix}{suffix}")
        for prefix in (foreign_prefix, legacy_prefix)
        for suffix in suffixes
    ]
    for path in (*owned, *unowned):
        path.write_text("worker artifact", encoding="utf-8")

    cleanup_process_artifacts(task_id)
    cleanup_process_artifacts(task_id, identity=identity, db_path=tmp_path / "other.db")
    assert all(path.exists() for path in (*owned, *unowned))

    cleanup_process_artifacts(task_id, identity=identity, db_path=database)
    assert not any(path.exists() for path in owned)
    assert all(path.read_text(encoding="utf-8") == "worker artifact" for path in unowned)




def test_cleanup_stopped_worker_removes_superseded_identity_artifacts_without_clearing_current(
    tmp_path, monkeypatch
):
    task_id = "cleanup-superseded-artifacts"
    database = tmp_path / "board.sqlite"
    identity_a = _identity_for_test(1111, database, token="a" * 32)
    identity_b = _identity_for_test(2222, database, token="b" * 32)
    proc_a = _live_handle(1111)
    monkeypatch.setitem(_active_workers, task_id, proc_a)
    _set_active_worker_db_identity(proc_a, database, identity_a)
    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=identity_b, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.parent.mkdir(parents=True, exist_ok=True)
    exit_file.write_text("0\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")

    assert not cleanup_stopped_task_worker(
        task_id, 2222, db_path=database, identity=identity_b
    )

    assert _active_workers[task_id] is proc_a
    assert not exit_file.exists()
    assert not temp_file.exists()


def test_cleanup_stopped_worker_preserves_replacement_installed_during_guardian_wait(
    tmp_path, monkeypatch
):
    task_id = "cleanup-replacement-race"
    database = tmp_path / "board.sqlite"
    identity_b = _identity_for_test(2222, database, token="b" * 32)
    identity_a = _identity_for_test(1111, database, token="a" * 32)
    proc_b = _live_handle(2222)
    replacement = _live_handle(1111)
    _set_active_worker_db_identity(proc_b, database, identity_b)
    _set_active_worker_db_identity(replacement, database, identity_a)
    monkeypatch.setitem(_active_workers, task_id, proc_b)
    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=identity_b, db_path=database)
    exit_file.parent.mkdir(parents=True, exist_ok=True)
    exit_file.write_text("0\n", encoding="utf-8")

    def install_replacement(*_args, **_kwargs):
        _active_workers[task_id] = replacement

    with patch(
        "dispatcher.process_manager._close_windows_job_for_process",
        side_effect=install_replacement,
    ):
        assert not cleanup_stopped_task_worker(
            task_id, 2222, db_path=database, identity=identity_b
        )

    assert _active_workers[task_id] is replacement
    assert not exit_file.exists()


def test_terminate_task_worker_stops_real_wrapped_worker_and_cleans_artifacts(
    tmp_path, monkeypatch
):
    """Only a token-proven wrapper/group can be stopped and cleaned."""
    _require_live_identity_inspection()
    task_id = "task-xyz"
    database = tmp_path / "board.sqlite"
    token = "a" * 32
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    exit_prefix = logs_dir / f"worker_{task_id}.{token}"
    exit_file = Path(f"{exit_prefix}.exit")
    tmp_file = Path(f"{exit_prefix}.exit.tmp")
    exit_file.write_text("0")
    tmp_file.write_text("0")
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    env = os.environ.copy()
    env[_WORKER_GROUP_TOKEN_ENV] = token
    command = build_shell_wrapper(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        exit_prefix,
    )
    process = _spawn_test_process(command, isolated_session=True, env=env)
    identity = _worker_identity_for_process(process, database, token)
    assert identity is not None
    assert _register_active_worker(task_id, process, database, identity)
    try:
        matches_identity = False
        for _ in range(100):
            if process_matches_identity(process.pid, task_id):
                matches_identity = True
                break
            time.sleep(0.01)
        assert matches_identity, task_id
        terminate_task_worker(
            task_id,
            process.pid,
            db_path=database,
            identity=identity,
            execution_id="exec-current",
        )
        process.wait(timeout=5)
        assert not exit_file.exists()
        assert not tmp_file.exists()
        marker = _stop_marker_path(task_id, database)
        marker_record = json.loads(marker.read_text())
        assert marker_record["pid"] == process.pid
        assert marker_record["attempts"][0]["execution_id"] == "exec-current"
    finally:
        if process.poll() is None:
            if not terminate_process_group(
                process, process.pid, grace=0.1, identity=identity
            ):
                process.kill()
            process.wait(timeout=5)

def test_terminate_task_worker_rejects_unwrapped_live_process(tmp_path, monkeypatch):
    """A PID alone is not authority to signal a possibly recycled process group."""
    _require_live_identity_inspection()
    task_id = "task-xyz"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)

    isolated_session_modes = (True, False) if os.name != "nt" else (False,)
    for isolated_session in isolated_session_modes:
        exit_file = logs_dir / f"worker_{task_id}.exit"
        tmp_file = logs_dir / f"worker_{task_id}.exit.tmp"
        exit_file.write_text("0")
        tmp_file.write_text("0")
        process = _spawn_test_process(
            [sys.executable, "-c", "import sys, time; time.sleep(60)", task_id],
            isolated_session=isolated_session,
        )
        try:
            assert process_matches_identity(process.pid, task_id) is False
            with pytest.raises(WorkerTeardownUnconfirmed):
                if os.name == "nt":
                    with (
                        patch(
                            "dispatcher.process_manager._windows_terminate_verified_process"
                        ) as terminate_windows,
                        patch(
                            "dispatcher.process_manager.cleanup_process_artifacts"
                        ) as cleanup,
                    ):
                        terminate_task_worker(
                            task_id, process.pid, execution_id="exec-current"
                        )
                    terminate_windows.assert_not_called()
                    cleanup.assert_not_called()
                else:
                    with (
                        patch("dispatcher.process_manager.os.killpg") as killpg,
                        patch("dispatcher.process_manager.os.kill") as kill,
                    ):
                        terminate_task_worker(
                            task_id, process.pid, execution_id="exec-current"
                        )
                    killpg.assert_not_called()
                    kill.assert_not_called()
            assert process.poll() is None
            assert exit_file.read_text() == "0"
            assert tmp_file.read_text() == "0"
            assert not _stop_marker_path(task_id).exists()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def test_terminate_task_worker_preserves_evidence_without_procfs(
    tmp_path, monkeypatch
):
    """Without durable identity, unavailable procfs must not authorize a stop."""
    task_id = "task-xyz"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    exit_file = logs_dir / f"worker_{task_id}.exit"
    tmp_file = logs_dir / f"worker_{task_id}.exit.tmp"
    exit_file.write_text("0")
    tmp_file.write_text("0")
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    real_stat = Path.stat

    def stat_without_procfs(path, *args, **kwargs):
        if str(path) == "/proc":
            raise FileNotFoundError
        return real_stat(path, *args, **kwargs)

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", False),
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch("pathlib.Path.stat", new=stat_without_procfs),
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as mock_term,
        patch(
            "dispatcher.process_manager.is_pid_alive",
            side_effect=AssertionError("PID-only liveness is not ownership proof"),
        ),
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        terminate_task_worker(
            task_id, 9876, execution_id="exec-current"
        )
    mock_term.assert_called_once_with(None, 9876, identity=None, _signal_started=ANY)
    assert exit_file.read_text() == "0"
    assert tmp_file.read_text() == "0"
    assert not _stop_marker_path(task_id).exists()


def test_terminate_task_worker_defers_without_identity_for_another_task():
    """A command line naming another task does not authorize cleanup or signaling."""
    with (
        patch("dispatcher.process_manager.terminate_process_group", return_value=False) as term,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        terminate_task_worker(
            "task-xyz", 9876, execution_id="exec-current"
        )
    term.assert_called_once_with(None, 9876, identity=None, _signal_started=ANY)
    cleanup.assert_not_called()

def _live_handle(pid):
    """A registry handle for ``pid`` whose process has not exited yet."""
    proc = MagicMock(pid=pid)
    proc.poll.return_value = None
    return proc


def test_retry_cleanup_preserves_same_id_worker_from_another_database(
    tmp_path, monkeypatch
):
    task_id = "same-task-id"
    pid_a = 4321
    database_a = tmp_path / "database-a.sqlite"
    proc_b = _live_handle(8765)
    monkeypatch.setitem(_active_workers, task_id, proc_b)
    _set_active_worker_db_identity(proc_b, tmp_path / "database-b.sqlite")
    home = tmp_path / "hermes"
    logs = home / "logs"
    logs.mkdir(parents=True)
    exit_file = logs / f"worker_{task_id}.exit"
    temp_file = logs / f"worker_{task_id}.exit.tmp"
    exit_file.write_text("0\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)

    with (
        patch(
            "dispatcher.process_manager.terminate_process_group", return_value=False
        ) as mock_term,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        terminate_task_worker(
            task_id, pid_a, db_path=database_a, execution_id="exec-current"
        )

    mock_term.assert_called_once_with(None, pid_a, identity=None, _signal_started=ANY)
    cleanup.assert_not_called()
    assert _active_workers[task_id] is proc_b
    assert exit_file.read_text(encoding="utf-8") == "0\n"
    assert temp_file.read_text(encoding="utf-8") == "partial\n"



@pytest.mark.parametrize(
    ("tree_gone", "same_execution", "new_database_matches", "expected"),
    [
        (True, False, True, True),
        (False, False, True, False),
        (True, True, True, False),
        (True, False, False, False),
    ],
)
def test_register_replaces_only_resolved_handle_from_exact_execution(
    tmp_path,
    monkeypatch,
    tree_gone,
    same_execution,
    new_database_matches,
    expected,
):
    task_id = "inter-dispatcher-replacement"
    database = tmp_path / "board.sqlite"
    old_proc = _live_handle(4321)
    new_proc = _live_handle(5151)
    old_proc._zerofactory_worker_execution_id = "exec-old"
    new_proc._zerofactory_worker_execution_id = (
        "exec-old" if same_execution else "exec-new"
    )
    old_identity = _identity_for_test(4321, database, token="a" * 32)
    new_identity = _identity_for_test(5151, database, token="b" * 32)
    monkeypatch.setitem(_active_workers, task_id, old_proc)
    old_proc._zerofactory_worker_db_path = os.fspath(database.resolve())
    old_proc._zerofactory_worker_execution_id = "exec-old"
    old_proc._zerofactory_worker_process_identity = old_identity
    new_proc._zerofactory_worker_execution_id = (
        "exec-old" if same_execution else "exec-new"
    )
    new_proc._zerofactory_worker_process_identity = new_identity
    new_proc._zerofactory_worker_db_path = os.fspath(
        (database if new_database_matches else tmp_path / "foreign.sqlite").resolve()
    )

    home = tmp_path / "hermes"
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: home)
    exit_file = get_exit_file_path(task_id, identity=old_identity, db_path=database)
    temp_file = Path(f"{exit_file}.tmp")
    exit_file.write_text("old exit\n", encoding="utf-8")
    temp_file.write_text("partial\n", encoding="utf-8")

    with patch(
        "dispatcher.process_manager._worker_process_group_gone",
        return_value=tree_gone,
    ) as group_gone:
        registered = _register_active_worker(
            task_id, new_proc, database, new_identity
        )

    assert registered is expected
    if same_execution or not new_database_matches:
        group_gone.assert_not_called()
    else:
        group_gone.assert_called_once_with(old_proc, 4321, old_identity)
    if expected:
        assert _active_workers[task_id] is new_proc
        assert not exit_file.exists()
        assert not temp_file.exists()
    else:
        assert _active_workers[task_id] is old_proc
        assert exit_file.read_text(encoding="utf-8") == "old exit\n"
        assert temp_file.read_text(encoding="utf-8") == "partial\n"

def test_register_active_worker_uses_real_spawner_db_ownership_metadata(
    tmp_path, monkeypatch
):
    task_id = "real-spawner-db-owner"
    database = tmp_path / "board.sqlite"
    old_proc = _live_handle(4321)
    new_proc = _live_handle(5151)
    old_identity = _identity_for_test(4321, database, token="a" * 32)
    new_identity = _identity_for_test(5151, database, token="b" * 32)
    old_proc._zerofactory_worker_db_path = os.fspath(database.resolve())
    old_proc._zerofactory_worker_execution_id = "exec-old"
    old_proc._zerofactory_worker_process_identity = old_identity
    new_proc._zerofactory_worker_db_path = os.fspath(database.resolve())
    new_proc._zerofactory_worker_execution_id = "exec-new"
    monkeypatch.setitem(_active_workers, task_id, old_proc)
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )

    with patch(
        "dispatcher.process_manager._worker_process_group_gone", return_value=True
    ) as group_gone:
        registered = _register_active_worker(
            task_id, new_proc, database, new_identity
        )

    assert registered is True
    group_gone.assert_called_once_with(old_proc, 4321, old_identity)
    assert _active_workers[task_id] is new_proc


def test_deferred_windows_worker_cleanup_keeps_job_handle_until_commit(
    tmp_path, monkeypatch
):
    task_id = "deferred-windows-job-cleanup"
    pid = 4321
    database = _effective_marker_db_path(tmp_path / "board.sqlite")
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": os.fspath(database),
        "pid": pid,
        "creation_time": 12345,
        "token": "c" * 32,
        "boot_id": "0123456789abcdef",
    }
    proc = MagicMock(spec=subprocess.Popen, pid=pid)
    proc.poll.return_value = None
    proc._zerofactory_worker_job_handle = 0x1234
    monkeypatch.setitem(_active_workers, task_id, proc)
    _set_active_worker_db_identity(proc, database, identity)
    monkeypatch.setattr(
        "dispatcher.process_manager.get_hermes_home", lambda: tmp_path / "hermes"
    )

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch(
            "dispatcher.process_manager._identity_group_state",
            return_value=("gone", pid),
        ),
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        assert terminate_process_group(
            proc, pid, identity=identity, defer_cleanup=True
        )
        close.assert_not_called()
        assert getattr(proc, _WORKER_JOB_HANDLE_ATTR) == 0x1234

        assert cleanup_stopped_task_worker(
            task_id, pid, db_path=database, identity=identity
        )

    close.assert_called_once_with(0x1234)
    assert not hasattr(proc, _WORKER_JOB_HANDLE_ATTR)
    assert task_id not in _active_workers

def test_terminate_task_worker_signals_a_live_registry_handle_without_inspecting(
    tmp_path, monkeypatch
):
    """A DB-owned handle plus identity authorizes group teardown."""
    proc = _live_handle(4321)
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)
    monkeypatch.setitem(_active_workers, "task-xyz", proc)
    _set_active_worker_db_identity(proc, database, identity)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    with (
        patch("dispatcher.process_manager.inspect_process_identity") as mock_inspect,
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=_terminate_as_signalled,
        ) as mock_term,
        patch("dispatcher.process_manager.cleanup_process_artifacts") as mock_cleanup,
    ):
        terminate_task_worker(
            "task-xyz",
            4321,
            db_path=database,
            identity=identity,
            execution_id="exec-current",
        )
    mock_inspect.assert_not_called()
    mock_term.assert_called_once_with(
        proc, 4321, identity=identity, _signal_started=ANY
    )
    mock_cleanup.assert_called_once_with(
        "task-xyz", identity=identity, db_path=database.resolve()
    )
    assert "task-xyz" not in _active_workers
    marker = _stop_marker_path("task-xyz", database)
    assert json.loads(marker.read_text())["pid"] == 4321


def test_terminate_worker_process_signals_a_live_registry_handle_without_inspecting(
    tmp_path, monkeypatch
):
    """A DB-owned process identity is passed through to the group terminator."""
    proc = _live_handle(4321)
    database = tmp_path / "board.sqlite"
    identity = _identity_for_test(4321, database)
    _set_active_worker_db_identity(proc, database, identity)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    with (
        patch("dispatcher.process_manager.inspect_process_identity") as mock_inspect,
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=_terminate_as_signalled,
        ) as mock_term,
    ):
        assert terminate_worker_process(
            proc,
            4321,
            task_id="task-xyz",
            db_path=database,
            identity=identity,
            execution_id="exec-current",
        )
    mock_inspect.assert_not_called()
    mock_term.assert_called_once_with(
        proc, 4321, identity=identity, _signal_started=ANY
    )


def test_terminate_worker_process_does_not_let_a_stale_handle_steer_the_signal(
    tmp_path, monkeypatch
):
    """A stale handle cannot authorize a different PID or supply its identity."""
    stale = _live_handle(1111)
    stale._zerofactory_worker_process_identity = None
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            return_value=False,
        ) as terminate,
    ):
        assert not terminate_worker_process(
            stale, 4321, task_id="task-xyz", execution_id="exec-current"
        )
    terminate.assert_called_once_with(None, 4321, identity=None, _signal_started=ANY)


def test_terminate_without_a_handle_skips_an_unidentifiable_pid(tmp_path, monkeypatch):
    """An unregistered PID cannot be probed into signal authority."""
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager.subprocess.run") as command_line,
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process"
        ) as terminate_windows,
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            return_value=False,
        ),
        patch("dispatcher.process_manager.cleanup_process_artifacts") as cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        assert not terminate_worker_process(
            None, 4321, task_id="task-unreadable", execution_id="exec-current"
        )
        terminate_task_worker(
            "task-unreadable", 4321, execution_id="exec-current"
        )
    command_line.assert_not_called()
    terminate_windows.assert_not_called()
    cleanup.assert_not_called()
    assert not _stop_marker_path("task-unreadable").exists()


def test_unowned_target_is_not_logged_probed_or_signalled(tmp_path, monkeypatch):
    """Unowned PIDs remain untracked evidence, not an inspection-and-kill target."""
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager.subprocess.run") as command_line,
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process"
        ) as terminate_windows,
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            return_value=False,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            return_value=False,
        ),
        patch("dispatcher.process_manager.cleanup_process_artifacts") as cleanup,
        pytest.raises(WorkerTeardownUnconfirmed),
    ):
        assert not terminate_worker_process(
            None, 4321, task_id="task-xyz", execution_id="exec-current"
        )
        terminate_task_worker(
            "task-xyz", 4321, execution_id="exec-current"
        )
    command_line.assert_not_called()
    terminate_windows.assert_not_called()
    cleanup.assert_not_called()



@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process groups: os.killpg and os.getpgid do not exist on Windows",
)
def test_terminate_process_group_refuses_self_pgid():
    """Never signal our own process group (prevents CLI move from self-killing)."""
    my_pgid = os.getpgrp()
    with patch("dispatcher.process_manager.os.killpg") as mock_killpg:
        terminate_process_group(None, my_pgid, grace=0.1)
        mock_killpg.assert_not_called()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process groups: os.killpg and os.getpgid do not exist on Windows",
)
def test_terminate_process_group_without_getpgrp_refuses_own_pid(monkeypatch):
    """The Windows fallback still guards against signaling the current process."""
    monkeypatch.delattr(os, "getpgrp")
    my_pid = os.getpid()
    proc = MagicMock(pid=1234)
    proc.poll.return_value = None
    with (
        patch("dispatcher.process_manager.os.getpgid", return_value=my_pid),
        patch("dispatcher.process_manager.os.killpg") as mock_killpg,
    ):
        terminate_process_group(proc, 1234, grace=0.1)
        mock_killpg.assert_not_called()


def test_terminate_process_group_windows_requires_job_object_identity():
    """Windows stop authority is a versioned, token-named Job Object."""
    pid = 2**22 + 7
    token = "a" * 32
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": str(_effective_marker_db_path()),
        "pid": pid,
        "token": token,
        "creation_time": 123456,
    }
    proc = MagicMock(pid=pid)
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=object()),
        patch("dispatcher.process_manager._windows_job_active_processes", return_value=2),
        patch("dispatcher.process_manager._windows_close_handle"),
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process",
            return_value=True,
        ) as terminate,
    ):
        assert terminate_process_group(proc, pid, identity=identity) is True
    terminate.assert_called_once_with(
        identity, proc, timeout=5.0, _signal_started=None
    )



def test_windows_job_assignment_verifies_process_then_job_handle():
    job = 0x1234
    process_handle = 0x5678
    proc = MagicMock(_handle=process_handle)
    kernel32 = MagicMock()
    kernel32.AssignProcessToJobObject.return_value = 1

    def verify_membership(actual_process, actual_job, is_member):
        assert actual_process == process_handle
        assert actual_job == job
        is_member._obj.value = 1
        return 1

    kernel32.IsProcessInJob.side_effect = verify_membership
    with patch("ctypes.WinDLL", return_value=kernel32, create=True):
        assert _windows_assign_process_to_job(job, proc) is True

    kernel32.AssignProcessToJobObject.assert_called_once_with(job, process_handle)
    kernel32.IsProcessInJob.assert_called_once()
    args = kernel32.IsProcessInJob.call_args.args
    assert args[0] == process_handle
    assert args[1] == job


def test_windows_job_spawn_assigns_before_resuming_suspended_wrapper(tmp_path):
    database = tmp_path / "board.sqlite"
    events = []
    job = 0x1234
    proc = MagicMock(pid=4321)
    guardian = MagicMock(pid=5432)
    startupinfo = MagicMock(lpAttributeList=None)

    def spawn(_cmd, **kwargs):
        events.append(("spawn", kwargs["creationflags"]))
        return proc

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager.get_hermes_home", return_value=tmp_path),
        patch("dispatcher.process_manager._WINDOWS_JOB_GUARDIANS", {}),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value="0000000000001234",
        ),
        patch(
            "dispatcher.process_manager._windows_create_job_object",
            side_effect=lambda _token: events.append("create-job") or job,
        ),
        patch("dispatcher.process_manager.subprocess.Popen", side_effect=spawn) as popen,
        patch(
            "dispatcher.process_manager.subprocess.STARTUPINFO",
            return_value=startupinfo,
            create=True,
        ),
        patch("dispatcher.process_manager.os.set_handle_inheritable", create=True) as set_inheritable,
        patch(
            "dispatcher.process_manager._windows_assign_process_to_job",
            side_effect=lambda _job, _proc: events.append("assign-job") or True,
        ),
        patch(
            "dispatcher.process_manager._spawn_windows_job_guardian",
            side_effect=lambda _job, _token, _db_path, _boot_id: events.append("spawn-guardian") or guardian,
        ) as spawn_guardian,
        patch("dispatcher.process_manager._windows_process_creation_time", return_value=987654321),
        patch(
            "dispatcher.process_manager._windows_resume_suspended_process",
            side_effect=lambda _pid: events.append("resume-wrapper") or True,
        ),
    ):
        result = _spawn_windows_job_process(
            ["wrapper"],
            token="a" * 32,
            db_path=database,
            creationflags=0x200,
            cwd="C:\\worker",
        )

    assert result is proc
    assert events == [
        "create-job",
        ("spawn", 0x204),
        "assign-job",
        "spawn-guardian",
        "resume-wrapper",
    ]
    assert getattr(proc, "_zerofactory_worker_job_handle") == job
    assert getattr(proc, "_zerofactory_worker_job_guardian") is guardian
    spawn_guardian.assert_called_once_with(
        job, "a" * 32, database.resolve(), "0000000000001234"
    )
    assert startupinfo.lpAttributeList["handle_list"] == [job]
    assert popen.call_args.kwargs["close_fds"] is True
    assert [call.args for call in set_inheritable.call_args_list] == [
        (job, True),
        (job, False),
    ]


def test_windows_job_spawn_fails_closed_when_assignment_is_unconfirmed(tmp_path):
    job = 0x1234
    proc = MagicMock(pid=4321)
    startupinfo = MagicMock(lpAttributeList=None)
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value="0000000000001234",
        ),
        patch("dispatcher.process_manager._windows_create_job_object", return_value=job),
        patch("dispatcher.process_manager.subprocess.Popen", return_value=proc) as spawn,
        patch(
            "dispatcher.process_manager.subprocess.STARTUPINFO",
            return_value=startupinfo,
            create=True,
        ),
        patch("dispatcher.process_manager.os.set_handle_inheritable", create=True) as set_inheritable,
        patch("dispatcher.process_manager._windows_assign_process_to_job", return_value=False),
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            return_value=0,
        ),
        patch("dispatcher.process_manager._windows_resume_suspended_process") as resume,
        patch("dispatcher.process_manager._windows_close_handle") as close_job,
        pytest.raises(OSError, match="Job Object assignment"),
    ):
        _spawn_windows_job_process(
            ["wrapper"],
            token="b" * 32,
            db_path=tmp_path / "board.sqlite",
            creationflags=0x200,
        )

    assert spawn.call_args.kwargs["creationflags"] == 0x204
    assert startupinfo.lpAttributeList["handle_list"] == [job]
    assert [call.args for call in set_inheritable.call_args_list] == [
        (job, True),
        (job, False),
    ]
    proc.kill.assert_called_once_with()
    proc.wait.assert_called_once_with(timeout=5)
    resume.assert_not_called()
    close_job.assert_called_once_with(job)

def test_windows_assignment_timeout_uses_pinned_root_handle_exit(tmp_path):
    job = 0x1234
    expected_creation_time = 987654321
    proc = MagicMock(pid=4321, _handle=0x5678)
    proc.wait.side_effect = subprocess.TimeoutExpired("wrapper", 5)
    startupinfo = MagicMock(lpAttributeList=None)
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str((tmp_path / "board.sqlite").resolve()),
        "pid": proc.pid,
        "token": "f" * 32,
        "creation_time": expected_creation_time,
        "boot_id": "0000000000001234",
    }
    kernel32 = MagicMock()

    def set_process_times(handle, created, *_):
        assert handle == proc._handle
        created._obj.dwLowDateTime = expected_creation_time & 0xFFFFFFFF
        created._obj.dwHighDateTime = expected_creation_time >> 32
        return 1

    kernel32.WaitForSingleObject.return_value = 0
    kernel32.GetProcessTimes.side_effect = set_process_times
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager.get_hermes_home", return_value=tmp_path
        ),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value="0000000000001234",
        ),
        patch("dispatcher.process_manager._windows_create_job_object", return_value=job),
        patch("dispatcher.process_manager.subprocess.Popen", return_value=proc),
        patch(
            "dispatcher.process_manager.subprocess.STARTUPINFO",
            return_value=startupinfo,
            create=True,
        ),
        patch("dispatcher.process_manager.os.set_handle_inheritable", create=True),
        patch("dispatcher.process_manager._windows_assign_process_to_job", return_value=False),
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            return_value=0,
        ),
        patch(
            "dispatcher.process_manager._worker_identity_for_process",
            return_value=identity,
        ),
        patch("dispatcher.process_manager._windows_close_handle") as close_job,
        patch("ctypes.WinDLL", return_value=kernel32, create=True),
        pytest.raises(OSError, match="Job Object assignment"),
    ):
        _spawn_windows_job_process(
            ["wrapper"],
            token="f" * 32,
            db_path=tmp_path / "board.sqlite",
        )

    proc.wait.assert_called_once_with(timeout=5)
    kernel32.OpenProcess.assert_not_called()
    assert kernel32.GetProcessTimes.call_args.args[0] == proc._handle
    kernel32.WaitForSingleObject.assert_called_once_with(proc._handle, 0)
    close_job.assert_called_once_with(job)


@pytest.mark.parametrize("job_active_processes", [0, 1])
@pytest.mark.parametrize("kill_fails", [False, True])
def test_windows_job_spawn_retains_child_evidence_when_teardown_is_unconfirmed(
    tmp_path, kill_fails, job_active_processes
):
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    job = 0x1234
    proc = MagicMock(pid=4321)
    proc.wait.side_effect = subprocess.TimeoutExpired("wrapper", 5)
    if kill_fails:
        proc.kill.side_effect = OSError("access denied")
    startupinfo = MagicMock(lpAttributeList=None)
    identity = {"pid": 4321, "token": "f" * 32}
    close_job = MagicMock()
    database = tmp_path / "board.sqlite"
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value="0000000000001234",
        ),
        patch("dispatcher.process_manager._windows_create_job_object", return_value=job),
        patch("dispatcher.process_manager.subprocess.Popen", return_value=proc),
        patch(
            "dispatcher.process_manager.subprocess.STARTUPINFO",
            return_value=startupinfo,
            create=True,
        ),
        patch("dispatcher.process_manager.os.set_handle_inheritable", create=True),
        patch("dispatcher.process_manager._windows_assign_process_to_job", return_value=False),
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            return_value=job_active_processes,
        ),
        patch(
            "dispatcher.process_manager._worker_identity_for_process",
            return_value=identity,
        ),
        patch("dispatcher.process_manager._windows_close_handle", close_job),
        pytest.raises(WorkerTeardownUnconfirmed) as raised,
    ):
        _spawn_windows_job_process(
            ["wrapper"],
            token="f" * 32,
            db_path=database,
            creationflags=0x200,
        )

    error = raised.value
    assert error.pid == proc.pid
    assert error.identity == {**identity, "job_membership_confirmed": False}
    assert error.process is proc
    assert getattr(proc, "_zerofactory_worker_job_handle") == job
    proc.kill.assert_called_once_with()
    proc.wait.assert_called_once_with(timeout=5)
    close_job.assert_not_called()


def test_unconfirmed_windows_job_assignment_requires_pinned_root_exit(tmp_path):
    pid = 4321
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str((tmp_path / "board.sqlite").resolve()),
        "pid": pid,
        "token": "f" * 32,
        "creation_time": 987654321,
        "boot_id": "0000000000001234",
        "job_membership_confirmed": False,
    }
    proc = MagicMock(pid=pid)
    job = object()

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=job),
        patch("dispatcher.process_manager._windows_close_handle"),
        patch("dispatcher.process_manager._windows_job_active_processes", return_value=0),
        patch(
            "dispatcher.process_manager._windows_process_exit_is_stable",
            return_value=False,
        ) as root_exit,
    ):
        assert not terminate_process_group(
            proc, pid, identity=identity, defer_cleanup=True
        )

    root_exit.assert_called_once_with(pid, identity["creation_time"], proc)

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=False),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=job),
        patch("dispatcher.process_manager._windows_close_handle"),
        patch("dispatcher.process_manager._windows_job_active_processes", return_value=0),
        patch(
            "dispatcher.process_manager._windows_process_exit_is_stable",
            return_value=True,
        ),
    ):
        assert terminate_process_group(
            proc, pid, identity=identity, defer_cleanup=True
        )

def test_windows_job_object_does_not_kill_members_when_cli_handle_closes():
    kernel32 = MagicMock()
    kernel32.CreateJobObjectW.return_value = 123

    def set_limits(job, info_class, info, _size):
        assert job == 123
        assert info_class == 9  # JobObjectExtendedLimitInformation
        flags = ctypes.cast(info, ctypes.POINTER(ctypes.c_uint32))
        assert not (flags[4] & 0x00002000)  # KILL_ON_JOB_CLOSE is deliberately absent.
        return 1

    kernel32.SetInformationJobObject.side_effect = set_limits
    with (
        patch("ctypes.WinDLL", return_value=kernel32, create=True),
        patch("ctypes.set_last_error", create=True),
        patch("ctypes.get_last_error", return_value=0, create=True),
    ):
        assert _windows_create_job_object("c" * 32) == 123



def test_windows_job_done_path_is_scoped_to_canonical_database(tmp_path):
    from dispatcher.process_manager import _windows_job_done_path

    token = "c" * 32
    first_db = tmp_path / "hermes-one" / "kanban.db"
    second_db = tmp_path / "hermes-two" / "kanban.db"

    assert _windows_job_done_path(token, first_db) == (
        first_db.resolve().parent / f".{first_db.name}.zerofactory" / f"worker_job_{token}.done"
    )
    assert _windows_job_done_path(token, first_db) != _windows_job_done_path(
        token, second_db
    )


def test_worker_job_guardian_releases_handle_only_after_job_is_empty(tmp_path):
    from dispatcher import _worker_wrapper

    token = "f" * 32
    done_path = tmp_path / "job.done"
    events = []
    with (
        patch.object(
            _worker_wrapper,
            "_query_job_active_processes",
            side_effect=[2, 1, 0],
        ) as query,
        patch.object(
            _worker_wrapper,
            "_write_done_marker",
            side_effect=lambda path, actual_token: (
                events.append(("done", path, actual_token)) or True
            ),
        ),
        patch.object(
            _worker_wrapper,
            "_close_job_handle",
            side_effect=lambda handle: events.append(("close", handle)),
        ),
        patch.object(_worker_wrapper.time, "sleep") as sleep,
    ):
        assert _worker_wrapper.run_job_guardian(0x1234, token, done_path) == 0

    assert query.call_count == 3
    assert sleep.call_count == 2
    assert events == [("done", done_path, token), ("close", 0x1234)]


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration")
def test_windows_job_object_reopens_after_wrapper_exits_with_live_descendant(
    tmp_path, monkeypatch
):
    from dispatcher.process_manager import (
        _windows_job_done_marker_confirmed,
        _windows_process_exit_is_stable,
        terminate_windows_job_object,
        windows_job_tree_gone,
    )

    token = uuid.uuid4().hex
    database = tmp_path / "shared" / "kanban.sqlite"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    prefix = tmp_path / "scanner-board-a"
    descendant_pid_file = tmp_path / "descendant.pid"
    launcher = """
import json, subprocess, sys
from dispatcher.process_manager import (
    _close_windows_job_for_process,
    _spawn_windows_job_process,
    build_shell_wrapper,
)
token, prefix, pid_file, database = sys.argv[1:]
runner = (
    "import subprocess, sys; "
    "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
    "open(sys.argv[1], 'w', encoding='ascii').write(str(child.pid))"
)
cmd = build_shell_wrapper([sys.executable, "-c", runner, pid_file], prefix)
proc = _spawn_windows_job_process(
    cmd,
    token=token,
    db_path=database,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
guardian = getattr(proc, "_zerofactory_worker_job_guardian")
proc.wait(timeout=20)
print(json.dumps({"worker_pid": proc.pid, "guardian_pid": guardian.pid}), flush=True)
_close_windows_job_for_process(proc)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            launcher,
            token,
            str(prefix),
            str(descendant_pid_file),
            str(database),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[3],
        timeout=30,
    )
    import json as json_module

    spawned = json_module.loads(result.stdout)
    worker_pid = spawned["worker_pid"]
    guardian_pid = spawned["guardian_pid"]
    try:
        assert worker_pid > 1
        assert guardian_pid > 1
        deadline = time.monotonic() + 10.0
        while not descendant_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert descendant_pid_file.exists()

        job = _windows_open_job_object(token, 0x0004 | 0x0008)
        assert job is not None
        try:
            assert (_windows_job_active_processes(job) or 0) >= 1
            assert windows_job_tree_gone(token, database) is False
        finally:
            _windows_close_handle(job)

        descendant_pid = int(descendant_pid_file.read_text())
        assert descendant_pid > 1
        assert (
            terminate_windows_job_object(
                token, worker_pid, timeout=5.0, db_path=database
            )
            is False
        )
        assert terminate_windows_job_object(
            token, descendant_pid, timeout=5.0, db_path=database
        )

        deadline = time.monotonic() + 10.0
        while (
            not _windows_job_done_marker_confirmed(token, database)
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert _windows_job_done_marker_confirmed(token, database)
        assert _windows_process_exit_is_stable(guardian_pid)
    finally:
        try:
            cleanup_job = _windows_open_job_object(token, 0x0004 | 0x0008)
        except (OSError, ValueError):
            cleanup_job = None
        if cleanup_job is not None:
            try:
                _windows_terminate_job_handle(cleanup_job)
            finally:
                _windows_close_handle(cleanup_job)


def test_windows_job_tree_gone_requires_guardian_evidence_after_name_loss():
    from dispatcher.process_manager import windows_job_tree_gone

    token = "e" * 32
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_open_job_object",
            return_value=None,
        ),
        patch(
            "dispatcher.process_manager._windows_job_done_marker_confirmed",
            return_value=False,
        ) as done,
    ):
        assert windows_job_tree_gone(token) is False
    done.assert_called_once_with(token, None, None)

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_open_job_object",
            side_effect=OSError(5, "access denied"),
        ),
        patch(
            "dispatcher.process_manager._windows_job_done_marker_confirmed",
            return_value=True,
        ) as done,
    ):
        assert windows_job_tree_gone(token) is False
    done.assert_not_called()


def test_windows_job_absence_uses_persisted_boot_identity(tmp_path):
    from dispatcher.process_manager import (
        _windows_job_done_path,
        windows_job_tree_active,
        windows_job_tree_gone,
    )

    token = "9" * 32
    database = tmp_path / "board.sqlite"
    old_boot = "0000000000001234"
    new_boot = "0000000000005678"
    marker = _windows_job_done_path(token, database)
    marker.parent.mkdir(parents=True)
    marker.write_text(f"{token}\n{old_boot}\nreserved", encoding="ascii")

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=None),
        patch("dispatcher.process_manager._windows_boot_identity", return_value=old_boot),
    ):
        assert windows_job_tree_active(token, database) is True
        assert windows_job_tree_gone(token, database, old_boot) is False

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=None),
        patch("dispatcher.process_manager._windows_boot_identity", return_value=new_boot),
    ):
        assert windows_job_tree_active(token, database) is False
        assert windows_job_tree_gone(token, database, old_boot) is True


def test_windows_missing_or_unreadable_job_stays_unknown_on_same_boot(tmp_path):
    from dispatcher.process_manager import windows_job_tree_active, windows_job_tree_gone

    token = "8" * 32
    boot_id = "0000000000001234"
    database = tmp_path / "board.sqlite"
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=None),
        patch("dispatcher.process_manager._windows_boot_identity", return_value=boot_id),
    ):
        assert windows_job_tree_active(token, database) is True
        assert windows_job_tree_gone(token, database, boot_id) is False

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_open_job_object",
            side_effect=OSError(5, "access denied"),
        ),
    ):
        assert windows_job_tree_active(token, database) is True
        assert windows_job_tree_gone(token, database, boot_id) is False


def test_windows_job_done_marker_is_bound_to_token_and_boot(tmp_path):
    from dispatcher.process_manager import (
        _windows_job_done_marker_confirmed,
        _windows_job_done_path,
    )

    token = "7" * 32
    database = tmp_path / "board.sqlite"
    marker = _windows_job_done_path(token, database)
    marker.parent.mkdir(parents=True)
    marker.write_text(f"{token}\n0000000000001234", encoding="ascii")
    with patch("dispatcher.process_manager._GROUP_ABSENCE_STABLE_SAMPLES", 1):
        assert _windows_job_done_marker_confirmed(
            token, database, "0000000000001234"
        )
        assert not _windows_job_done_marker_confirmed(
            token, database, "0000000000005678"
        )


def test_windows_job_handle_transfer_requires_live_guardian():
    from dispatcher.process_manager import transfer_windows_job_handle_to_guardian

    token = "6" * 32
    proc = MagicMock(spec=subprocess.Popen, pid=4321)
    guardian = MagicMock()
    guardian.poll.return_value = None
    setattr(proc, "_zerofactory_worker_job_token", token)
    setattr(proc, "_zerofactory_worker_job_guardian", guardian)
    setattr(proc, "_zerofactory_worker_job_handle", 1234)

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._WINDOWS_JOB_GUARDIANS", {token: guardian}),
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        assert transfer_windows_job_handle_to_guardian(proc) is True
        assert transfer_windows_job_handle_to_guardian(proc) is True
    close.assert_called_once_with(1234)
    assert not hasattr(proc, "_zerofactory_worker_job_handle")

    unowned = MagicMock(pid=4322)
    dead_guardian = MagicMock()
    dead_guardian.poll.return_value = 0
    setattr(unowned, "_zerofactory_worker_job_token", token)
    setattr(unowned, "_zerofactory_worker_job_guardian", dead_guardian)
    setattr(unowned, "_zerofactory_worker_job_handle", 5678)
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._WINDOWS_JOB_GUARDIANS",
            {token: dead_guardian},
        ),
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        assert transfer_windows_job_handle_to_guardian(unowned) is False
    close.assert_not_called()
    assert getattr(unowned, "_zerofactory_worker_job_handle") == 5678


def test_confirmed_windows_job_teardown_releases_local_and_guardian_owners():
    from dispatcher.process_manager import _close_windows_job_for_process

    token = "5" * 32
    proc = MagicMock(spec=subprocess.Popen, pid=4321)
    guardian = MagicMock()
    guardian.poll.return_value = 0
    setattr(proc, "_zerofactory_worker_job_token", token)
    setattr(proc, "_zerofactory_worker_job_guardian", guardian)
    setattr(proc, "_zerofactory_worker_job_handle", 9012)
    guardians = {token: guardian}
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._WINDOWS_JOB_GUARDIANS", guardians),
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        _close_windows_job_for_process(proc, wait_for_guardian=True)
        _close_windows_job_for_process(proc, wait_for_guardian=True)

    close.assert_called_once_with(9012)
    guardian.wait.assert_called_once_with(timeout=5)
    assert token not in guardians
    assert not hasattr(proc, "_zerofactory_worker_job_handle")
    assert not hasattr(proc, "_zerofactory_worker_job_guardian")


def test_windows_job_stop_refuses_active_named_tree_without_pid(tmp_path):
    from dispatcher.process_manager import terminate_windows_job_object

    token = "a" * 32
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=123),
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            return_value=2,
        ) as active,
        patch("dispatcher.process_manager._windows_job_contains_pid") as contains,
        patch("dispatcher.process_manager._windows_terminate_job_handle") as terminate,
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        assert (
            terminate_windows_job_object(
                token, None, timeout=0, db_path=tmp_path / "kanban.sqlite"
            )
            is False
        )

    active.assert_called_once_with(123)
    contains.assert_not_called()
    terminate.assert_not_called()
    close.assert_called_once_with(123)


@pytest.mark.parametrize("belongs_to_job", [True, False])
def test_windows_job_stop_requires_recorded_pid_membership(tmp_path, belongs_to_job):
    from dispatcher.process_manager import terminate_windows_job_object

    token = "a" * 32
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object", return_value=123),
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            side_effect=[2, 0] if belongs_to_job else [2],
        ) as active,
        patch(
            "dispatcher.process_manager._windows_job_contains_pid",
            return_value=belongs_to_job,
        ) as contains,
        patch(
            "dispatcher.process_manager._windows_terminate_job_handle",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        assert terminate_windows_job_object(
            token, 4321, timeout=0, db_path=tmp_path / "kanban.sqlite"
        ) is belongs_to_job

    contains.assert_called_once_with(123, 4321, None)
    if belongs_to_job:
        assert active.call_count == 2
        terminate.assert_called_once_with(123)
    else:
        active.assert_called_once_with(123)
        terminate.assert_not_called()
    close.assert_called_once_with(123)





@pytest.mark.parametrize(
    ("has_reservation", "job_token_matches", "boot_matches"),
    [
        (True, True, True),
        (False, True, True),
        (True, False, True),
        (True, True, False),
    ],
)
def test_windows_scanner_stop_can_resolve_job_after_wrapper_exit(
    tmp_path, has_reservation, job_token_matches, boot_matches
):
    from dispatcher.process_manager import (
        _windows_job_done_path,
        terminate_scanner_process,
    )

    pid = 4321
    token = "c" * 32
    boot_id = "0123456789abcdef"
    database = _effective_marker_db_path(tmp_path / "board.sqlite")
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": os.fspath(database),
        "pid": pid,
        "creation_time": 12345,
        "token": token,
        "boot_id": boot_id,
    }
    if has_reservation:
        reservation = _windows_job_done_path(token, database)
        reservation.parent.mkdir(parents=True)
        reservation.write_text(f"{token}\n{boot_id}\nreserved", encoding="ascii")

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_open_job_object", return_value=123
        ) as open_job,
        patch(
            "dispatcher.process_manager._windows_job_active_processes",
            side_effect=(
                [2, 0]
                if has_reservation and job_token_matches and boot_matches
                else [2]
            ),
        ) as active,
        patch(
            "dispatcher.process_manager._windows_job_contains_pid",
            return_value=False,
        ) as contains,
        patch(
            "dispatcher.process_manager._windows_boot_identity",
            return_value=boot_id if boot_matches else "fedcba9876543210",
        ),
        patch(
            "dispatcher.process_manager._windows_process_exit_is_stable",
            return_value=True,
        ) as exited,
        patch(
            "dispatcher.process_manager._windows_terminate_job_handle",
            return_value=True,
        ) as terminate,
        patch("dispatcher.process_manager._windows_close_handle") as close,
    ):
        result = terminate_scanner_process(
            None,
            pid,
            db_path=database,
            job_token=token if job_token_matches else "d" * 32,
            identity=identity,
            grace=0,
        )

    expected = has_reservation and job_token_matches and boot_matches
    assert result is expected
    if not job_token_matches:
        open_job.assert_not_called()
    else:
        open_job.assert_called_once_with(token, 0x0004 | 0x0008)
        contains.assert_called_once_with(123, pid, 12345)
        if expected:
            assert active.call_count == 2
            exited.assert_called_once_with(pid, 12345, None)
            terminate.assert_called_once_with(123)
        else:
            active.assert_called_once_with(123)
            terminate.assert_not_called()
            if has_reservation:
                exited.assert_not_called()
    if job_token_matches:
        close.assert_called_once_with(123)
    else:
        close.assert_not_called()


def test_windows_scanner_stop_rejects_prior_job_generation_token(tmp_path):
    from dispatcher.process_manager import terminate_scanner_process

    pid = 4321
    database = _effective_marker_db_path(tmp_path / "board.sqlite")
    old_generation_token = "e" * 32
    new_generation_token = "f" * 32
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": os.fspath(database),
        "pid": pid,
        "creation_time": 12345,
        "token": old_generation_token,
        "boot_id": "0123456789abcdef",
    }

    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object") as open_job,
    ):
        assert not terminate_scanner_process(
            None,
            pid,
            db_path=database,
            job_token=new_generation_token,
            identity=identity,
        )

    open_job.assert_not_called()


def test_windows_job_object_uses_cross_session_global_namespace():
    token = "d" * 32
    assert _windows_job_object_name(token) == f"Global\\ZeroFactoryWorker-{token}"


def test_legacy_local_windows_identity_is_unknown_not_gone():
    legacy_identity = {
        "version": 3,
        "platform": "windows",
        "db_path": str(_effective_marker_db_path()),
        "pid": 4321,
        "token": "e" * 32,
        "creation_time": 123456,
    }
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._windows_open_job_object") as open_job,
    ):
        assert _identity_group_state(legacy_identity) == ("unknown", None)
    open_job.assert_not_called()


def test_windows_access_denied_job_lookup_stays_unknown():
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": str(_effective_marker_db_path()),
        "pid": 4321,
        "token": "f" * 32,
        "creation_time": 123456,
    }
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch(
            "dispatcher.process_manager._windows_open_job_object",
            side_effect=OSError(5, "access denied"),
        ),
    ):
        assert _identity_group_state(identity) == ("unknown", 4321)



def test_terminate_process_group_windows_refuses_own_pid():
    """An ancestor worker is never sent a Windows termination request."""
    pid = os.getpid()
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": str(_effective_marker_db_path()),
        "pid": pid,
        "token": "b" * 32,
        "creation_time": 123456,
    }
    with (
        patch("dispatcher.process_manager.IS_WINDOWS", True),
        patch("dispatcher.process_manager._pid_is_ancestor", return_value=True),
        patch(
            "dispatcher.process_manager._windows_terminate_verified_process"
        ) as terminate,
    ):
        assert terminate_process_group(
            _live_handle(pid), pid, identity=identity
        ) is False
    terminate.assert_not_called()


def test_get_active_profile_from_hermes_home(monkeypatch):
    """Infer profile name from HERMES_HOME=.../profiles/<name> when HERMES_PROFILE is unset."""
    from paths import get_active_profile

    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.setenv("HERMES_HOME", "/home/test/.hermes/profiles/zf-builder")
    assert get_active_profile() == "zf-builder"

    monkeypatch.setenv("HERMES_HOME", "/home/test/.hermes")
    assert get_active_profile() is None

    monkeypatch.setenv("HERMES_PROFILE", "zf-reviewer")
    assert get_active_profile() == "zf-reviewer"
@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Persisted Linux process-group identity uses /proc.",
)
def test_terminated_wrapper_keeps_tokened_descendant_owned(tmp_path):
    """A wrapper exit does not erase proof for its surviving worker descendant."""
    _require_live_identity_inspection()
    task_id = "wrapper-exited"
    token = uuid.uuid4().hex
    db_path = tmp_path / "board.sqlite"
    env = os.environ.copy()
    env[_WORKER_GROUP_TOKEN_ENV] = token
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import subprocess,sys; "
                "child=subprocess.Popen([sys.executable,'-c',"
                "'import time; time.sleep(60)']); "
                "print(child.pid,flush=True); sys.stdin.readline()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    child_pid = None
    identity = None
    try:
        assert wrapper.stdout is not None and wrapper.stdin is not None
        child_pid = int(wrapper.stdout.readline())
        identity = _worker_identity_for_process(wrapper, db_path, token)
        assert identity is not None
        wrapper.stdin.write("\n")
        wrapper.stdin.flush()
        wrapper.stdin.close()
        assert wrapper.wait(timeout=5) == 0

        assert _identity_group_state(identity)[0] == "owned"
        assert terminate_process_group(
            None, wrapper.pid, grace=0.2, identity=identity
        )
        assert _identity_group_state(identity)[0] == "gone"
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait(timeout=5)
        if identity is not None and _identity_group_state(identity)[0] == "owned":
            assert terminate_process_group(
                None, wrapper.pid, grace=0.1, identity=identity
            )
        if child_pid is not None:
            # The group proof above is the only authority used to clean up.
            assert _identity_group_state(identity)[0] == "gone"


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Persisted Linux process-group identity uses /proc.",
)
def test_recycled_group_identity_is_never_signalled(tmp_path):
    """A live recycled PID/PGID with a different start time is not ours."""
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        stat_identity = _proc_stat_identity(foreign.pid)
        assert stat_identity is not None
        boot_id = _kernel_boot_id()
        assert boot_id is not None
        identity = _identity_for_test(foreign.pid, tmp_path / "board.sqlite")
        identity.update(
            pgid=foreign.pid,
            start_time=stat_identity[0] + 1,
            boot_id=boot_id,
            token=uuid.uuid4().hex,
        )
        with patch(
            "dispatcher.process_manager._signal_owned_group"
        ) as signal_members:
            assert not terminate_process_group(
                None, foreign.pid, identity=identity, grace=0.01
            )
        signal_members.assert_not_called()
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)


def test_stop_marker_exists_before_poll_and_group_probes(tmp_path, monkeypatch):
    task_id = "marker-before-probe"
    db_path = tmp_path / "board.sqlite"
    proc = _live_handle(4321)
    identity = _identity_for_test(proc.pid, db_path)
    _set_active_worker_db_identity(proc, db_path, identity)
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(tmp_path / "dispatcher.lock"))
    monkeypatch.setattr("dispatcher.process_manager.get_hermes_home", lambda: tmp_path)
    marker = _stop_marker_path(task_id, db_path)

    def poll():
        assert marker.exists()
        return None

    def group_probe(target, pid, identity):
        assert marker.exists()
        assert target is proc and pid == proc.pid
        return False

    def group_termination(target, pid, *, identity, _signal_started):
        assert marker.exists()
        assert target is proc and pid == proc.pid
        assert proc.poll() is None
        _signal_started[0] = True
        return True

    proc.poll.side_effect = poll
    with (
        patch(
            "dispatcher.process_manager._worker_process_group_gone",
            side_effect=group_probe,
        ),
        patch(
            "dispatcher.process_manager.terminate_process_group",
            side_effect=group_termination,
        ),
    ):
        assert terminate_worker_process(
            proc,
            proc.pid,
            task_id=task_id,
            db_path=db_path,
            identity=identity,
            execution_id="exec-current",
        )
    assert marker.exists()
