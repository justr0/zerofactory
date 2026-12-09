"""Unit tests for dispatcher.scanner.reap_active_scanners."""

import errno
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

import dispatcher
import dispatcher.config
import settings
from dispatcher import process_manager, scanner
from dispatcher.config import _active_scanners
from dispatcher.process_manager import ProcessState, build_shell_wrapper
from settings import DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES, DEFAULT_IDLE_SCAN_MAX_TODO


def _write_pid_record(
    pid_file,
    pid,
    *,
    slug=None,
    database=None,
    identity=None,
):
    slug = slug or pid_file.stem.removeprefix("scanner_")
    database = database or pid_file.parent.parent / "shared.sqlite"
    identity = identity or _pid_identity(pid, slug, database)
    scanner._write_scanner_pid_file(pid_file, pid, identity)
    return identity


def _pid_identity(pid, slug, database, *, token=None):
    return {
        "version": 2,
        "db_path": str(database.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": "test-boot",
        "token": token or uuid.uuid4().hex,
        "pid_namespace": [0, 0],
    }

def _capture_test_identity(
    proc, *, job_token, db_path, scope_managed=False, slug="board-a"
):
    proc._zerofactory_worker_process_identity = _pid_identity(
        proc.pid, slug, db_path, token=job_token
    )
    return True


def _record_pid(pid_file):
    record = scanner._read_scanner_pid_file(pid_file)
    return None if record is None else record.pid



def test_conflicting_scanner_identity_and_job_tokens_are_not_used_for_recovery(
    tmp_path, monkeypatch
):
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )
    identity_token = uuid.uuid4().hex
    job_token = uuid.uuid4().hex
    identity = _pid_identity(
        515155, "board-a", database, token=identity_token
    )
    pid_file.parent.mkdir(parents=True)
    pid_file.write_text(
        json.dumps(
            {
                "version": 2,
                "pid": 515155,
                "identity": identity,
                "job_token": job_token,
            }
        )
    )
    monkeypatch.setattr(scanner, "IS_WINDOWS", True)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)

    with (
        patch.object(scanner, "_scanner_windows_job_tree_active") as job_active,
        patch.object(scanner, "_identity_group_state") as group_state,
    ):
        active = scanner.get_active_scanner_pids(db_path=database)

    record = scanner._read_scanner_pid_file(pid_file)
    assert record is not None
    assert record.pid == 515155
    assert record.identity is None
    assert record.job_token is None
    assert active == {"board-a": 515155}
    assert pid_file.exists()
    job_active.assert_not_called()
    group_state.assert_not_called()



def test_get_scanner_cron_config_falls_back_for_invalid_numeric_settings():
    """Malformed stored scanner numbers use defaults instead of aborting."""

    class SettingsCursor:
        def execute(self, _query):
            return self

        def fetchall(self):
            return [
                ("scan_on_idle", " true "),
                ("idle_scan_cooldown_minutes_board-a", "not-a-number"),
                ("idle_scan_max_todo_board-a", "stale-value"),
            ]

    config = scanner.get_scanner_cron_config("board-a", cursor=SettingsCursor())

    assert config["scan_on_idle"] is True
    assert config["idle_scan_cooldown_minutes"] == DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
    assert config["idle_scan_max_todo"] == DEFAULT_IDLE_SCAN_MAX_TODO


def test_get_scanner_cron_config_accepts_trimmed_environment_boolean(monkeypatch):
    """Environment overrides retain whitespace-tolerant boolean parsing."""
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", " yes ")

    config = scanner.get_scanner_cron_config("board-a", cursor=MagicMock())

    assert config["scan_on_idle"] is True


def test_get_active_scanner_pids_preserves_embedded_scanner_in_slug(tmp_path):
    """PID-file parsing strips only the filename's scanner prefix."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_pid_record(logs_dir / "scanner_foo_scanner_bar.pid", 424242)

    database = tmp_path / "shared.sqlite"
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
    ):
        active = scanner.get_active_scanner_pids(db_path=database)
    assert active == {"foo_scanner_bar": 424242}


@pytest.mark.parametrize("unreadable", [False, True])
def test_bad_scanner_record_retains_only_unknown_board_occupancy(
    tmp_path, monkeypatch, unreadable
):
    database = tmp_path / "state.sqlite"
    logs_dir = tmp_path / "logs"
    bad_file = scanner._scanner_pid_file_path(logs_dir, "bad-board", database)
    good_file = scanner._scanner_pid_file_path(logs_dir, "good-board", database)
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text("malformed")
    _write_pid_record(good_file, 424243, slug="good-board", database=database)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    original_read = scanner._read_scanner_pid_file

    def read_record(path):
        if unreadable and path == bad_file:
            raise PermissionError("record is unreadable")
        return original_read(path)

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "_read_scanner_pid_file", side_effect=read_record),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
    ):
        active = scanner.get_active_scanner_pids(db_path=database)

    assert active == {"bad-board": 0, "good-board": 424243}


def test_scanner_pid_file_replace_failure_preserves_previous_record(tmp_path):
    database = tmp_path / "state.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )
    new_identity = _pid_identity(424245, "board-a", database)
    _write_pid_record(pid_file, 424244, slug="board-a", database=database)
    previous_contents = pid_file.read_text()

    with patch.object(scanner.os, "replace", side_effect=OSError("replace failed")):
        with pytest.raises(OSError, match="replace failed"):
            scanner._write_scanner_pid_file(pid_file, 424245, new_identity)

    assert pid_file.read_text() == previous_contents
    assert _record_pid(pid_file) == 424244
    assert not list(pid_file.parent.glob(f".{pid_file.name}.*.tmp"))


def test_identityless_scanner_record_is_removed_only_after_tree_is_gone(
    tmp_path, monkeypatch
):
    database = tmp_path / "state.sqlite"
    logs_dir = tmp_path / "logs"
    pid_file = scanner._scanner_pid_file_path(logs_dir, "board-a", database)
    scanner._write_scanner_pid_file(pid_file, 424246)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            scanner, "_identityless_scanner_tree_state", return_value="unknown"
        ),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "board-a": 424246
        }
    assert pid_file.exists()

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            scanner, "_identityless_scanner_tree_state", return_value="gone"
        ),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {}
    assert not pid_file.exists()

def test_identityless_windows_scanner_guard_requires_local_root_exit_evidence(
    tmp_path, monkeypatch
):
    database = tmp_path / "state.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "windows-board", database
    )
    scanner._write_scanner_pid_file(
        pid_file, 424247, job_token=uuid.uuid4().hex
    )
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", True)
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            scanner, "_scanner_windows_job_tree_active", return_value=False
        ),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "windows-board": 424247
        }
    assert pid_file.exists()


def test_unassigned_windows_scanner_root_stays_guarded_without_pinned_exit(
    tmp_path, monkeypatch
):
    pid = 424248
    token = uuid.uuid4().hex
    database = tmp_path / "state.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "windows-board", database
    )
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "creation_time": 123456,
        "boot_id": "0000000000001234",
        "token": token,
        "job_membership_confirmed": False,
    }
    scanner._write_scanner_pid_file(
        pid_file, pid, identity, job_token=token
    )
    monkeypatch.setattr(scanner, "_active_scanners", {})

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(process_manager, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            process_manager, "_windows_open_job_object", return_value=object()
        ),
        patch.object(process_manager, "_windows_job_active_processes", return_value=0),
        patch.object(
            process_manager, "_windows_process_exit_is_stable", return_value=False
        ) as pinned_exit,
        patch.object(process_manager, "_windows_close_handle"),
        patch.object(scanner, "terminate_scanner_process") as stop,
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "windows-board": pid
        }
        assert scanner.kill_board_scanner("windows-board", db_path=database) is False
        assert scanner.reap_active_scanners(db_path=database) == 0

    stop.assert_not_called()
    assert pinned_exit.call_count >= 3
    assert pid_file.exists()


def test_unassigned_windows_scanner_root_needs_stable_pinned_exit_before_removal(
    tmp_path, monkeypatch
):
    pid = 424249
    token = uuid.uuid4().hex
    database = tmp_path / "state.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "windows-board", database
    )
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "creation_time": 123457,
        "boot_id": "0000000000001234",
        "token": token,
        "job_membership_confirmed": False,
    }
    scanner._write_scanner_pid_file(
        pid_file, pid, identity, job_token=token
    )
    monkeypatch.setattr(scanner, "_active_scanners", {})

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(process_manager, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            process_manager, "_windows_open_job_object", return_value=object()
        ),
        patch.object(process_manager, "_windows_job_active_processes", return_value=0),
        patch.object(
            process_manager, "_windows_process_exit_is_stable", return_value=True
        ) as pinned_exit,
        patch.object(process_manager, "_windows_close_handle"),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {}

    pinned_exit.assert_called_once_with(pid, identity["creation_time"], None)
    assert not pid_file.exists()


@pytest.mark.parametrize(
    ("pinned_exit_result", "expected_active"),
    [(True, {}), (None, {"windows-board": 424250})],
)
def test_unassigned_windows_scanner_root_retries_with_retained_pinned_handle(
    tmp_path, monkeypatch, pinned_exit_result, expected_active
):
    pid = 424250
    token = uuid.uuid4().hex
    database = tmp_path / "state.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "windows-board", database
    )
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "creation_time": 123458,
        "boot_id": "0000000000001234",
        "token": token,
        "job_membership_confirmed": False,
    }
    pinned_handle = object()
    proc = MagicMock(pid=pid, _handle=pinned_handle)
    proc.poll.return_value = -15
    setattr(proc, scanner._WORKER_IDENTITY_ATTR, identity)
    registry_key = scanner._scanner_registry_key("windows-board", database)
    monkeypatch.setattr(scanner, "_active_scanners", {registry_key: proc})
    scanner._write_scanner_pid_file(
        pid_file, pid, identity, job_token=token
    )

    def pinned_exit(candidate, expected_creation_time):
        assert candidate is proc
        assert candidate._handle is pinned_handle
        assert candidate.poll() == -15
        assert expected_creation_time == identity["creation_time"]
        return pinned_exit_result

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(process_manager, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            process_manager, "_windows_open_job_object", return_value=object()
        ),
        patch.object(
            process_manager, "_windows_job_active_processes", return_value=0
        ) as job_active,
        patch.object(
            process_manager, "_windows_process_creation_time", return_value=None
        ) as creation_time,
        patch.object(
            process_manager, "_windows_process_has_exited", return_value=None
        ) as process_exited,
        patch.object(
            process_manager,
            "_windows_pinned_process_has_exited",
            side_effect=pinned_exit,
        ) as pinned_exit_probe,
        patch.object(process_manager, "_windows_close_handle"),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == expected_active

    # The persisted-only read cannot prove root exit; the registry retry uses
    # this exact retained handle after the PID-based checks return unknown.
    job_active.assert_called()
    creation_time.assert_called_with(pid)
    process_exited.assert_called_with(pid)
    assert pinned_exit_probe.call_count >= 1
    assert all(
        call.args[0] is proc and call.args[0]._handle is pinned_handle
        for call in pinned_exit_probe.call_args_list
    )
    assert pid_file.exists()


def test_unassigned_windows_scanner_root_rejects_pinned_handle_for_other_pid(
    tmp_path,
):
    pid = 424251
    token = uuid.uuid4().hex
    database = tmp_path / "state.sqlite"
    identity = {
        "version": 5,
        "platform": "windows",
        "db_path": str(database.resolve()),
        "pid": pid,
        "creation_time": 123459,
        "boot_id": "0000000000001234",
        "token": token,
        "job_membership_confirmed": False,
    }
    proc = MagicMock(pid=pid + 1, _handle=object())

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(process_manager, "IS_WINDOWS", True),
        patch.object(
            process_manager, "_windows_open_job_object", return_value=object()
        ) as open_job,
        patch.object(
            process_manager, "_windows_pinned_process_has_exited"
        ) as pinned_exit_probe,
    ):
        assert (
            scanner._scanner_tree_state(
                proc,
                pid,
                job_token=token,
                db_path=database,
                identity=identity,
            )
            == "unknown"
        )

    open_job.assert_not_called()
    pinned_exit_probe.assert_not_called()


def test_legacy_root_pid_records_remain_shared_without_tree_boundary(
    tmp_path, monkeypatch
):
    """A session scan cannot prove that an escaped descendant is absent."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    database_one = tmp_path / "database-one.sqlite"
    database_two = tmp_path / "database-two.sqlite"
    pid_file.write_text("424242")

    monkeypatch.setattr(scanner, "IS_WINDOWS", False)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    with patch.object(scanner, "_scanner_original_session_state", return_value="unknown"):
        active_one = scanner.get_active_scanner_pids(db_path=database_one)
        active_two = scanner.get_active_scanner_pids(db_path=database_two)

    assert active_one == {"board-a": 424242}
    assert active_two == {"board-a": 424242}
    assert pid_file.exists()



def test_failed_scanner_identity_capture_keeps_guard_until_tree_cleanup(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    board = "identity-capture-failure"
    database = tmp_path / "shared.sqlite"
    logs_dir = tmp_path / "logs"
    pid_file = scanner._scanner_pid_file_path(logs_dir, board, database)
    registry_key = scanner._scanner_registry_key(board, database)
    proc = MagicMock(pid=515151)

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
            ),
            patch.object(scanner, "capture_scanner_process_identity", return_value=False),
            patch.object(
                scanner, "_linux_scanner_scope_tree_state", return_value="unknown"
            ),
            patch.object(
                scanner, "_stop_linux_scanner_scope", return_value=False
            ) as stop,
            patch.object(
                scanner, "_identityless_scanner_tree_state", return_value="unknown"
            ),
            patch.object(scanner.subprocess, "Popen", return_value=proc) as popen,
        ):
            assert scanner.spawn_board_scanner(board, tmp_path, db_path=database) is None
            record = scanner._read_scanner_pid_file(pid_file)
            assert record is not None
            token = record.job_token
            assert token is not None
            stop.assert_called_once_with(
                proc, proc.pid, token, database.resolve(), None
            )
            assert record is not None
            assert record.pid is None
            assert record.identity is None
            assert _active_scanners[registry_key] is proc
            assert scanner.get_active_scanner_pids(db_path=database) == {
                board: proc.pid
            }

            with patch.object(
                scanner, "_identityless_scanner_tree_state", return_value="unknown"
            ):
                assert scanner.spawn_board_scanner(
                    board, tmp_path, db_path=database
                ) is None

            with (
                patch.object(
                    scanner, "_identityless_scanner_tree_state", return_value="gone"
                ),
                patch.object(
                    scanner, "release_scanner_process_resources", return_value=True
                ),
                patch.object(scanner, "cleanup_process_artifacts"),
                patch.object(scanner, "get_process_exit_code", return_value=(None, 0)),
            ):
                assert scanner.kill_board_scanner(board, db_path=database) is False
                assert _active_scanners[registry_key] is proc
                assert scanner.reap_active_scanners(db_path=database) == 1
            assert not pid_file.exists()
            assert scanner.get_active_scanner_pids(db_path=database) == {}

        popen.assert_called_once()
    finally:
        _active_scanners.pop(registry_key, None)



def test_same_slug_scanner_settings_and_cooldowns_are_database_scoped(
    tmp_path, monkeypatch
):
    database_one = tmp_path / "database-one.sqlite"
    database_two = tmp_path / "database-two.sqlite"
    monkeypatch.delenv("ZEROFACTORY_SCAN_ON_IDLE", raising=False)
    for database, cooldown, max_todo in (
        (database_one, "3", "2"),
        (database_two, "11", "7"),
    ):
        with sqlite3.connect(database) as conn:
            conn.execute("CREATE TABLE settings (key TEXT, value TEXT)")
            conn.executemany(
                "INSERT INTO settings VALUES (?, ?)",
                [
                    ("scan_on_idle_same-board", "true"),
                    ("idle_scan_cooldown_minutes_same-board", cooldown),
                    ("idle_scan_max_todo_same-board", max_todo),
                ],
            )

    key_one = scanner._scanner_cooldown_key("same-board", database_one)
    key_two = scanner._scanner_cooldown_key("same-board", database_two)
    with patch.dict(scanner._last_idle_scan_times, {key_one: 101, key_two: 202}):
        config_one = scanner.get_scanner_cron_config(
            "same-board", db_path=database_one
        )
        config_two = scanner.get_scanner_cron_config(
            "same-board", db_path=database_two
        )

    assert config_one["scan_on_idle"] is True
    assert config_two["scan_on_idle"] is True
    assert config_one["idle_scan_cooldown_minutes"] == 3
    assert config_two["idle_scan_cooldown_minutes"] == 11
    assert config_one["idle_scan_max_todo"] == 2
    assert config_two["idle_scan_max_todo"] == 7
    assert config_one["last_run_timestamp"] == 101
    assert config_two["last_run_timestamp"] == 202

    logs_dir = tmp_path / "logs"
    _write_pid_record(
        scanner._scanner_pid_file_path(logs_dir, "same-board", database_one),
        424242,
        slug="same-board",
        database=database_one,
    )
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
    ):
        assert scanner._global_llm_occupancy(1, db_path=database_one) == 2
        assert scanner._global_llm_occupancy(1, db_path=database_two) == 1

@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
def test_get_active_scanner_pids_retains_reused_live_pid(tmp_path):
    """A different live process with the same PID is unknown, never stale."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    database = tmp_path / "shared.sqlite"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        token = uuid.uuid4().hex
        assert scanner.capture_scanner_process_identity(
            proc, job_token=token, db_path=database
        )
        identity = dict(vars(proc)[scanner._WORKER_IDENTITY_ATTR])
        identity["start_time"] -= 1
        _write_pid_record(
            pid_file,
            proc.pid,
            slug="board-a",
            database=database,
            identity=identity,
        )

        with patch.object(scanner, "get_hermes_home", return_value=tmp_path):
            active = scanner.get_active_scanner_pids(db_path=database)

        assert active == {"board-a": proc.pid}
        assert pid_file.exists()
        assert _record_pid(pid_file) == proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_kill_board_scanner_preserves_legacy_pid_record(tmp_path):
    """Legacy records have no identity and remain fail-closed guards."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    pid_file.write_text("424242")

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "terminate_scanner_process") as stop,
        patch.object(scanner, "scanner_process_tree_state") as state,
    ):
        assert scanner.kill_board_scanner(
            "board-a", db_path=tmp_path / "shared.sqlite"
        ) is False

    stop.assert_not_called()
    state.assert_not_called()
    assert pid_file.read_text() == "424242"


def test_kill_board_scanner_retains_guard_when_tree_stop_is_unconfirmed(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=False) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False

    stop.assert_called_once_with(
        None,
        424242,
        db_path=database.resolve(),
        job_token=identity["token"],
        identity=identity,
    )
    cleanup.assert_not_called()
    assert pid_file.exists()


def test_kill_board_scanner_removes_guard_after_tree_stop_is_confirmed(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "_scanner_full_tree_absence_unprovable", return_value=False),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=True) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is True

    stop.assert_called_once()
    assert not pid_file.exists()
    cleanup.assert_called_once_with("scanner_board-a")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux scanner session identity")
def test_linux_group_stop_retains_guard_without_full_tree_proof(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=True) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False

    stop.assert_called_once()
    cleanup.assert_not_called()
    assert pid_file.exists()



def test_local_scanner_update_failure_keeps_recoverable_launch_reservation(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", raising=False)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_platform", lambda: True)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_tools_available", lambda: True)
    monkeypatch.setattr(
        scanner, "_kernel_boot_id", lambda: "01234567-89ab-cdef-0123-456789abcdef"
    )
    board_slug = "local-publication-failure"
    database = tmp_path / "state.sqlite"
    registry_key = scanner._scanner_registry_key(board_slug, database)
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board_slug, database)
    proc = MagicMock(pid=424242)
    proc.poll.return_value = None
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
        ),
        patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
        patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
        patch.object(scanner, "sync_repo_main"),
        patch.object(scanner, "_linux_scanner_scope_manager_available", return_value=True),
        patch.object(
            scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
        ),
        patch.object(scanner, "build_minimal_child_env", return_value={}),
        patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
        patch.object(
            scanner,
            "capture_scanner_process_identity",
            side_effect=lambda proc, **kwargs: _capture_test_identity(
                proc, slug=board_slug, **kwargs
            ),
        ),
        patch.object(
            scanner,
            "_update_scanner_pid_file",
            side_effect=PermissionError("simulated record update failure"),
        ) as update,
        patch.object(scanner.subprocess, "Popen", return_value=proc) as popen,
    ):
        assert scanner.spawn_board_scanner(board_slug, tmp_path, db_path=database) is None
        update.assert_called_once()
        assert scanner._active_scanners[registry_key] is proc
        reservation = scanner._read_scanner_pid_file(pid_file)
        assert reservation is not None
        assert reservation.pid is None
        assert scanner._valid_scanner_job_token(reservation.job_token)
        assert reservation.identity is None
        assert reservation.scope_managed

        # A new dispatcher has only the durable guard, not the local handle.
        scanner._active_scanners.pop(registry_key)
        assert scanner.spawn_board_scanner(board_slug, tmp_path, db_path=database) is None
        popen.assert_called_once()
        assert scanner._read_scanner_pid_file(pid_file) == reservation


def test_kill_board_scanner_retains_guard_and_suppresses_spawn_when_stop_is_uncertain(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=False) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False
        assert pid_file.exists()
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "board-a": 424242
        }

        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                    "ZEROFACTORY_SCAN_ON_IDLE": "true",
                },
            ),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                wraps=scanner.get_scanner_cron_config,
            ) as config,
            patch.object(scanner.subprocess, "Popen") as popen,
        ):
            assert scanner.spawn_board_scanner("board-a", tmp_path, db_path=database) is None

        config.assert_not_called()
    stop.assert_called_once()
    popen.assert_not_called()
    cleanup.assert_not_called()


def test_kill_board_scanner_retains_pid_until_live_tree_is_gone(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=False) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False

    stop.assert_called_once()
    cleanup.assert_not_called()
    assert pid_file.exists()


def test_kill_board_scanner_retains_pid_when_windows_job_stop_is_unconfirmed(
    tmp_path,
):
    _active_scanners.pop("board-a", None)
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=False) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False

    stop.assert_called_once_with(
        None,
        424242,
        db_path=database.resolve(),
        job_token=identity["token"],
        identity=identity,
    )
    cleanup.assert_not_called()
    assert pid_file.exists()


def test_kill_board_scanner_stops_windows_job_before_removing_guard(tmp_path):
    _active_scanners.pop("board-a", None)
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=True) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is True

    stop.assert_called_once_with(
        None,
        424242,
        db_path=database.resolve(),
        job_token=identity["token"],
        identity=identity,
    )
    assert not pid_file.exists()
    cleanup.assert_called_once_with("scanner_board-a")

def test_failed_local_windows_stop_retains_duplicate_guard(tmp_path):
    proc = MagicMock(pid=424242)
    proc.poll.return_value = None
    _active_scanners["board-a"] = proc
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 424242)
    setattr(proc, scanner._WORKER_IDENTITY_ATTR, identity)
    database = tmp_path / "shared.sqlite"

    try:
        with (
            patch.object(scanner, "IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
            patch.object(
                scanner, "terminate_scanner_process", return_value=False
            ) as stop,
            patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ):
            assert scanner.kill_board_scanner("board-a", db_path=database) is False

        stop.assert_called_once_with(
            proc,
            424242,
            db_path=database.resolve(),
            job_token=identity["token"],
            identity=identity,
        )
        assert _active_scanners["board-a"] is proc
        assert pid_file.exists()
        cleanup.assert_not_called()
    finally:
        _active_scanners.pop("board-a", None)


def test_windows_scanner_without_pid_refuses_unidentifiable_job(tmp_path):
    _active_scanners.pop("board-a", None)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "terminate_scanner_process") as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is False

    stop.assert_not_called()
    cleanup.assert_not_called()


def test_windows_active_scanner_guard_survives_wrapper_exit(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_pid_record(logs_dir / "scanner_board-a.pid", 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "board-a": 424242
        }

def test_unreadable_pid_record_blocks_stop_and_spawn(tmp_path, monkeypatch):
    """Lock failures preserve the PID record and fail closed for spawning."""
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    pid_file.write_text("424242")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner, "_scanner_pid_file_lock", side_effect=PermissionError
            ),
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                    "ZEROFACTORY_SCAN_ON_IDLE": "true",
                },
            ),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ) as mock_config,
            patch.object(scanner.subprocess, "Popen") as mock_popen,
        ):
            assert scanner.kill_board_scanner("board-a") is False
            assert pid_file.read_text() == "424242"
            assert scanner.spawn_board_scanner("board-a", tmp_path) is None

        mock_config.assert_not_called()
        mock_popen.assert_not_called()
        assert pid_file.read_text() == "424242"
    finally:
        _active_scanners.clear()


def test_kill_board_scanner_cleans_pid_after_tree_is_confirmed_gone(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "_scanner_full_tree_absence_unprovable", return_value=False),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process", return_value=True) as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is True

    stop.assert_called_once()
    assert not pid_file.exists()
    cleanup.assert_called_once_with("scanner_board-a")


def test_kill_board_scanner_does_not_remove_replacement_pid_record(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    database = tmp_path / "shared.sqlite"
    identity = _write_pid_record(pid_file, 424242, database=database)

    def stop_and_publish_replacement(*_args, **_kwargs):
        scanner._write_scanner_pid_file(
            pid_file, 515151, _pid_identity(515151, "board-a", database)
        )
        return True

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "_scanner_full_tree_absence_unprovable", return_value=False),
        patch.object(
            scanner,
            "terminate_scanner_process",
            side_effect=stop_and_publish_replacement,
        ),
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.kill_board_scanner("board-a", db_path=database) is True
        assert _record_pid(pid_file) == 515151
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "board-a": 515151
        }
        cleanup.assert_not_called()


def test_kill_board_scanner_retains_live_owned_process_without_pid_file(tmp_path):
    _active_scanners.clear()
    database = tmp_path / "shared.sqlite"
    proc = MagicMock(pid=424242)
    proc._zerofactory_worker_process_identity = _pid_identity(
        proc.pid, "board-a", database
    )
    registry_key = scanner._scanner_registry_key("board-a", database)
    _active_scanners[registry_key] = proc

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "scanner_process_tree_state", return_value="unknown"),
            patch.object(scanner, "terminate_scanner_process", return_value=False),
            patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ):
            assert scanner.kill_board_scanner("board-a", db_path=database) is False
            assert scanner.get_active_scanner_pids(db_path=database) == {
                "board-a": 424242
            }

        cleanup.assert_not_called()
        assert _active_scanners[registry_key] is proc
    finally:
        _active_scanners.clear()


def test_get_active_scanner_pids_keeps_owned_live_scanner(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
    ):
        active = scanner.get_active_scanner_pids(db_path=database)

    assert active == {"board-a": 424242}
    assert pid_file.exists()




def test_spawn_board_scanner_uses_explicit_database_for_windows_job_guard(
    tmp_path,
):
    _active_scanners.clear()
    database = tmp_path / "custom" / "board.sqlite"
    database.parent.mkdir()
    proc = MagicMock(pid=515151)
    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch.object(scanner, "IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_spawn_windows_job_process", return_value=proc
            ) as spawn,
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ) as capture,
        ):
            pid = scanner.spawn_board_scanner("board-a", tmp_path, db_path=database)

        record = scanner._read_scanner_pid_file(
            scanner._scanner_pid_file_path(
                tmp_path / "logs", "board-a", database.resolve()
            )
        )
        assert pid == proc.pid
        assert record is not None and record.pid == proc.pid
        token = record.job_token
        assert token is not None and scanner._valid_scanner_job_token(token)
        assert spawn.call_args.kwargs["token"] == token
        capture.assert_called_once_with(
            proc, job_token=token, db_path=database.resolve(), scope_managed=False
        )
    finally:
        _active_scanners.clear()


def test_first_windows_scanner_launch_succeeds_without_job_or_marker(tmp_path):
    _active_scanners.clear()
    database = tmp_path / "shared.sqlite"
    proc = MagicMock(pid=515151)
    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch.object(scanner, "IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_spawn_windows_job_process", return_value=proc
            ) as spawn,
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ),
        ):
            pid = scanner.spawn_board_scanner("board-a", tmp_path, db_path=database)

        record = scanner._read_scanner_pid_file(
            scanner._scanner_pid_file_path(
                tmp_path / "logs", "board-a", database.resolve()
            )
        )
        assert pid == proc.pid
        assert record is not None and record.pid == proc.pid
        assert spawn.call_args.kwargs["token"] == record.job_token
    finally:
        _active_scanners.clear()


@pytest.fixture
def scanner_scope_runner_version(monkeypatch):
    paths = {
        "systemd-run": "/usr/bin/systemd-run",
        "systemctl": "/usr/bin/systemctl",
    }

    def version_probe(command, **_kwargs):
        assert command == [paths["systemd-run"], "--version"]
        return subprocess.CompletedProcess(command, 0, stdout="systemd 254\n")

    monkeypatch.setattr(scanner.shutil, "which", paths.get)
    monkeypatch.setattr(scanner.subprocess, "run", version_probe)


def test_existing_windows_job_marker_keeps_fail_closed_state(tmp_path):
    marker = tmp_path / "ambiguous.done"
    marker.write_text("reservation")
    database = tmp_path / "shared.sqlite"
    token = uuid.uuid4().hex

    with (
        patch.object(scanner, "_windows_job_done_path", return_value=marker),
        patch.object(scanner, "windows_job_tree_active", return_value=True) as active,
    ):
        assert scanner._scanner_windows_job_tree_active(token, database) is True

    active.assert_called_once_with(token, database)


def test_spawn_board_scanner_ignores_reused_pid_file(
    tmp_path, monkeypatch, scanner_scope_runner_version
):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_pid_record(logs_dir / "scanner_board-a.pid", 424242)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    proc = MagicMock(pid=515151)
    database = tmp_path / "shared.sqlite"

    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "_scanner_tree_state", return_value="gone"),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ) as capture,
            patch.object(scanner.subprocess, "Popen", return_value=proc) as popen,
            patch.object(scanner, "_wait_for_linux_scanner_scope", return_value="active"),
        ):
            pid = scanner.spawn_board_scanner("board-a", tmp_path, db_path=database)

        token = capture.call_args.kwargs["job_token"]
        assert scanner._valid_scanner_job_token(token)
        capture.assert_called_once_with(
            proc,
            job_token=token,
            db_path=database.resolve(),
            scope_managed=scanner._linux_scanner_scope_platform(),
        )
        assert pid == 515151
        popen.assert_called_once()
        record = scanner._read_scanner_pid_file(
            scanner._scanner_pid_file_path(logs_dir, "board-a", database.resolve())
        )
        assert record is not None
        assert record.pid == 515151
        assert record.job_token == token
    finally:
        _active_scanners.clear()


def test_spawn_board_scanner_reads_approvals_from_explicit_database(
    tmp_path, monkeypatch, scanner_scope_runner_version
):
    _active_scanners.clear()
    default_database = tmp_path / "default.sqlite"
    database = tmp_path / "explicit.sqlite"
    for path, value in ((default_database, "false"), (database, "true")):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE settings (key TEXT, value TEXT)")
            connection.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                ("allow_unattended_approvals", value),
            )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    proc = MagicMock(pid=515151)

    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch("dispatcher.worker_spawner.get_db_path", return_value=default_database),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(scanner, "build_shell_wrapper", side_effect=lambda cmd, *_: cmd),
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ),
            patch.object(scanner.subprocess, "Popen", return_value=proc) as popen,
            patch.object(scanner, "_wait_for_linux_scanner_scope", return_value="active"),
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) == proc.pid

        command = popen.call_args.args[0]
        assert "--yolo" in command
        assert "--accept-hooks" in command
    finally:
        _active_scanners.clear()


def test_scanner_job_tokens_are_scoped_to_canonical_database(tmp_path):
    from_db_one = tmp_path / "home-one" / "shared.sqlite"
    from_db_two = tmp_path / "home-two" / "shared.sqlite"
    alias_of_one = from_db_one.parent / ".." / "home-one" / "shared.sqlite"
    logs_dir = tmp_path / "logs"
    first_token = uuid.uuid4().hex
    second_token = uuid.uuid4().hex

    first_path = scanner._scanner_pid_file_path(logs_dir, "board-a", from_db_one)
    alias_path = scanner._scanner_pid_file_path(logs_dir, "board-a", alias_of_one)
    second_path = scanner._scanner_pid_file_path(logs_dir, "board-a", from_db_two)
    assert first_path == alias_path
    assert first_path != second_path
    first = scanner._reserve_scanner_launch(first_path, first_token)
    second = scanner._reserve_scanner_launch(second_path, second_token)
    assert first is not None and first.job_token == first_token
    assert second is not None and second.job_token == second_token
    assert scanner._reserve_scanner_launch(first_path, uuid.uuid4().hex) is None


@pytest.mark.parametrize(
    ("windows", "prior_boot", "current_boot"),
    [
        (
            False,
            "a1a2a3a4-b1b2-c1c2-d1d2-e1e2e3e4e5e6",
            "01234567-89ab-cdef-0123-456789abcdef",
        ),
        (True, "0123456789abcdef", "fedcba9876543210"),
    ],
)
@pytest.mark.parametrize("read_occupancy_first", [False, True])
def test_prior_boot_scanner_reservation_releases_capacity_once(
    tmp_path, monkeypatch, windows, prior_boot, current_boot, read_occupancy_first
):
    database = tmp_path / "state.sqlite"
    slug = "board-a"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", slug, database)
    boot_identity = MagicMock(return_value=prior_boot)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", windows)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_platform", lambda: not windows)
    monkeypatch.setattr(
        scanner,
        "_windows_boot_identity" if windows else "_kernel_boot_id",
        boot_identity,
    )
    token = uuid.uuid4().hex
    reservation = scanner._reserve_scanner_launch(
        pid_file, token, scope_managed=not windows
    )
    assert reservation is not None and reservation.pid is None
    assert json.loads(pid_file.read_text())["boot_id"] == prior_boot
    assert scanner._global_llm_occupancy(1, db_path=database) == 2

    boot_identity.return_value = current_boot
    with (
        patch.object(scanner, "terminate_scanner_process") as terminate,
        patch.object(scanner, "_stop_linux_scanner_scope") as stop_scope,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        if read_occupancy_first:
            assert scanner._global_llm_occupancy(1, db_path=database) == 1
        assert scanner.reap_active_scanners(db_path=database) == (
            0 if read_occupancy_first else 1
        )
        assert scanner._global_llm_occupancy(1, db_path=database) == 1
        assert scanner.reap_active_scanners(db_path=database) == 0
        terminate.assert_not_called()
        stop_scope.assert_not_called()
        cleanup.assert_not_called()
    assert not pid_file.exists()
    assert scanner._reserve_scanner_launch(pid_file, uuid.uuid4().hex) is not None


@pytest.mark.parametrize(
    ("recorded_boot", "current_boot"),
    [
        ("01234567-89ab-cdef-0123-456789abcdef",
         "01234567-89ab-cdef-0123-456789abcdef"),
        ("01234567-89ab-cdef-0123-456789abcdef", None),
        ("01234567-89ab-cdef-0123-456789abcdef", "malformed"),
        (None, "01234567-89ab-cdef-0123-456789abcdef"),
    ],
)
def test_same_or_unknown_boot_scanner_reservation_stays_publishable(
    tmp_path, monkeypatch, recorded_boot, current_boot
):
    database = tmp_path / "state.sqlite"
    slug = "board-a"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", slug, database)
    boot_identity = MagicMock(return_value=recorded_boot)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_platform", lambda: True)
    monkeypatch.setattr(scanner, "_kernel_boot_id", boot_identity)
    token = uuid.uuid4().hex
    reservation = scanner._reserve_scanner_launch(pid_file, token, scope_managed=True)
    assert reservation is not None

    boot_identity.return_value = current_boot
    assert scanner.reap_active_scanners(db_path=database) == 0
    assert scanner.get_active_scanner_pids(db_path=database) == {slug: 0}
    assert scanner._reserve_scanner_launch(pid_file, uuid.uuid4().hex) is None
    pid = 424242
    identity = _pid_identity(pid, slug, database, token=token)
    assert scanner._update_scanner_pid_file(
        pid_file, reservation, pid, identity, token, scope_managed=True
    )
    assert _record_pid(pid_file) == pid


@pytest.mark.parametrize("replacement_has_pid", [False, True])
def test_prior_boot_scanner_reaper_does_not_unlink_changed_reservation(
    tmp_path, monkeypatch, replacement_has_pid
):
    database = tmp_path / "state.sqlite"
    slug = "board-a"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", slug, database)
    boot_identity = MagicMock(return_value="a1a2a3a4-b1b2-c1c2-d1d2-e1e2e3e4e5e6")
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_platform", lambda: True)
    monkeypatch.setattr(scanner, "_kernel_boot_id", boot_identity)
    token = uuid.uuid4().hex
    reservation = scanner._reserve_scanner_launch(pid_file, token, scope_managed=True)
    assert reservation is not None
    boot_identity.return_value = "01234567-89ab-cdef-0123-456789abcdef"
    replacement_token = uuid.uuid4().hex
    original_read = scanner._read_scanner_pid_file

    def replace_after_read(path):
        observed = original_read(path)
        assert observed == reservation
        if replacement_has_pid:
            pid = 424242
            identity = _pid_identity(pid, slug, database, token=token)
            assert scanner._update_scanner_pid_file(
                path, reservation, pid, identity, token, scope_managed=True
            )
        else:
            assert scanner._unlink_scanner_pid_file(path, reservation)
            assert scanner._reserve_scanner_launch(
                path, replacement_token, scope_managed=True
            ) is not None
        return observed

    with patch.object(scanner, "_read_scanner_pid_file", side_effect=replace_after_read):
        assert scanner.reap_active_scanners(db_path=database) == 0
    remaining = original_read(pid_file)
    assert remaining is not None
    assert remaining.job_token == (token if replacement_has_pid else replacement_token)
    assert remaining.pid == (424242 if replacement_has_pid else None)


@pytest.mark.parametrize(
    ("marker_contents", "reaped"),
    [
        ("{token}\n0123456789abcdef\nreserved", 1),
        ("{token}\n0123456789abcdef", 1),
        ("{token}\nfedcba9876543210\nreserved", 0),
        ("{token}\nnot-a-boot-id\nreserved", 0),
        ("{token}", 0),
        ("{wrong_token}\n0123456789abcdef\nreserved", 0),
        (None, 0),
    ],
)
def test_historical_windows_scanner_reservation_requires_exact_prior_boot_evidence(
    tmp_path, monkeypatch, marker_contents, reaped
):
    database = tmp_path / "state.sqlite"
    slug = "board-a"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", slug, database)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "IS_WINDOWS", True)
    monkeypatch.setattr(scanner, "_windows_boot_identity", lambda: "fedcba9876543210")
    token = uuid.uuid4().hex
    scanner._write_scanner_pid_file(pid_file, None, job_token=token)
    if marker_contents is not None:
        marker = scanner._windows_job_done_path(token, database)
        marker.parent.mkdir(parents=True)
        marker.write_text(
            marker_contents.format(token=token, wrong_token=uuid.uuid4().hex),
            encoding="ascii",
        )
    assert scanner.reap_active_scanners(db_path=database) == reaped
    assert scanner.get_active_scanner_pids(db_path=database) == (
        {} if reaped else {slug: 0}
    )
    assert scanner.reap_active_scanners(db_path=database) == 0


def test_scanner_pid_and_registry_occupancy_are_database_scoped(tmp_path):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    database_one = tmp_path / "database-one.sqlite"
    database_two = tmp_path / "database-two.sqlite"
    pid_file = scanner._scanner_pid_file_path(logs_dir, "board-a", database_one)
    identity = _write_pid_record(
        pid_file, 424242, slug="board-a", database=database_one
    )
    proc = MagicMock(pid=424242)
    proc._zerofactory_worker_process_identity = identity
    registry_key = scanner._scanner_registry_key("board-a", database_one)
    _active_scanners[registry_key] = proc

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        ):
            assert scanner.get_active_scanner_pids(db_path=database_one) == {
                "board-a": proc.pid
            }
            assert scanner.get_active_scanner_pids(db_path=database_two) == {}
            assert scanner._global_llm_occupancy(2, db_path=database_one) == 3
            assert scanner._global_llm_occupancy(2, db_path=database_two) == 2
    finally:
        _active_scanners.clear()

    alias_database = tmp_path / "nested" / ".." / "database-one.sqlite"
    assert scanner._scanner_pid_file_path(logs_dir, "board-a", alias_database) == pid_file
    assert scanner._scanner_registry_key("board-a", alias_database) == registry_key


def test_spawn_board_scanner_rechecks_pid_replaced_during_stale_cleanup(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    database = scanner._scanner_database()
    pid_file = scanner._scanner_pid_file_path(logs_dir, "board-a", database)
    _write_pid_record(pid_file, 424242, slug="board-a", database=database)
    cleanup_raced = False

    def replace_stale_record(path, expected_record):
        nonlocal cleanup_raced
        if (
            path == pid_file
            and expected_record.pid == 424242
            and not cleanup_raced
        ):
            cleanup_raced = True
            scanner._write_scanner_pid_file(
                path, 515151, _pid_identity(515151, "board-a", database)
            )
            return False
        return original_unlink(path, expected_record)
    original_unlink = scanner._unlink_scanner_pid_file
    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                    "ZEROFACTORY_SCAN_ON_IDLE": "true",
                },
            ),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner,
                "_scanner_tree_state",
                side_effect=lambda _proc, pid, **_kwargs: (
                    "gone" if pid == 424242 else "owned"
                ),
            ),
            patch.object(
                scanner, "_unlink_scanner_pid_file", side_effect=replace_stale_record
            ),
            patch.object(scanner, "get_scanner_cron_config") as config,
            patch.object(scanner.subprocess, "Popen") as popen,
        ):
            assert scanner.spawn_board_scanner("board-a", tmp_path) is None

        assert cleanup_raced
        assert _record_pid(pid_file) == 515151
        config.assert_not_called()
        popen.assert_not_called()
    finally:
        _active_scanners.clear()


def test_spawn_board_scanner_closes_log_when_popen_raises(tmp_path, monkeypatch):
    """A confirmed no-child spawn failure releases its reservation."""
    _active_scanners.clear()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )

    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "sync_repo_main"),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
            ),
            patch.object(
                scanner.subprocess,
                "Popen",
                side_effect=FileNotFoundError("systemd-run missing"),
            ) as mock_popen,
        ):
            pid = scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            )

        assert pid is None
        mock_popen.assert_called_once()
        assert mock_popen.call_args.kwargs["stdout"].closed
        assert "board-a" not in _active_scanners
        assert not pid_file.exists()
    finally:
        _active_scanners.clear()


@pytest.mark.parametrize("board_slug", ["team board", "-team"])
def test_spawn_board_scanner_prompt_targets_scanned_board(
    tmp_path, monkeypatch, board_slug
):
    """Scanner instructions explicitly route findings to the scanned board."""
    _active_scanners.clear()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    proc = MagicMock(pid=515151)
    try:
        with (
            patch.dict(
                scanner.os.environ,
                {
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_SCANNER_SPAWN": "",
                },
            ),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "sync_repo_main"),
            patch.object(scanner, "IS_WINDOWS", False),
            patch.object(scanner, "_linux_scanner_scope_platform", return_value=True),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner, "_linux_scanner_scope_command", side_effect=lambda _, cmd: cmd
            ),
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ),
            patch.object(
                scanner, "_wait_for_linux_scanner_scope", return_value="active"
            ),
            patch.object(
                scanner, "build_shell_wrapper", side_effect=lambda cmd, _: cmd
            ),
            patch.object(scanner.subprocess, "Popen", return_value=proc) as mock_popen,
        ):
            assert scanner.spawn_board_scanner(board_slug, tmp_path) == proc.pid

        command = mock_popen.call_args.args[0]
        prompt = command[command.index("-q") + 1]
        option_fragment = prompt.split("(`", 1)[1].split("`)", 1)[0]
        assert shlex.split(option_fragment) == [
            f"--board={board_slug}",
            "--status",
            "todo",
            "--assignee",
            "zf-builder",
        ]
    finally:
        _active_scanners.clear()


def test_orchestrator_template_explains_scanned_board_argument():
    template = (
        Path(__file__).resolve().parents[3] / "templates/zf-orchestrator/SOUL.md"
    ).read_text(encoding="utf-8")
    filing_rule = next(
        line for line in template.splitlines() if "**Task Filing" in line
    )
    example = next(
        part
        for part in filing_rule.split("`")
        if part.startswith("hermes zerofactory create ")
    )
    placeholder = '"<scanned-board-slug>"'
    assert f"--board={placeholder}" in example
    assert (
        "Replace `<scanned-board-slug>` with the actual scanned board slug"
        in filing_rule
    )
    assert "shell-quote the value so `--board=...` stays one argument" in filing_rule
    board_slug = "-team's board"
    assert shlex.split(example.replace(placeholder, shlex.quote(board_slug))) == [
        "hermes",
        "zerofactory",
        "create",
        "...",
        f"--board={board_slug}",
        "--status",
        "todo",
        "--assignee",
        "zf-builder",
    ]


def test_reap_active_scanners_preserves_embedded_scanner_in_slug(tmp_path):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_foo_scanner_bar.pid"
    _write_pid_record(pid_file, 424242)

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "_scanner_tree_state", return_value="gone"),
            patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ):
            reaped = scanner.reap_active_scanners(db_path=tmp_path / "shared.sqlite")

        assert reaped == 1
        assert not pid_file.exists()
        cleanup.assert_called_once_with("scanner_foo_scanner_bar")
    finally:
        _active_scanners.clear()


def test_get_scanner_config_uses_supported_defaults_and_exports():
    """Idle scanning is opt-in and only supported scanner knobs are exported."""
    config = scanner.get_scanner_cron_config("board-a", cursor=MagicMock())

    assert config["scan_on_idle"] is False
    assert config["idle_scan_cooldown_minutes"] == DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
    assert config["idle_scan_max_todo"] == DEFAULT_IDLE_SCAN_MAX_TODO
    for name in ("DEFAULT_SCAN_ON_IDLE", "DEFAULT_IDLE_SCAN_ACTIVE_THRESHOLD"):
        assert not hasattr(settings, name)
        assert not hasattr(dispatcher, name)
        assert not hasattr(dispatcher.config, name)


def test_reap_active_scanners_keeps_running_scanner(tmp_path):
    _active_scanners.clear()
    database = tmp_path / "shared.sqlite"
    proc = MagicMock()
    proc.pid = 424242
    proc.poll.return_value = None
    proc._zerofactory_worker_process_identity = _pid_identity(
        proc.pid, "board-a", database
    )
    registry_key = scanner._scanner_registry_key("board-a", database)
    _active_scanners[registry_key] = proc

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
            patch.object(scanner, "get_process_exit_code") as exit_code,
        ):
            reaped = scanner.reap_active_scanners(db_path=tmp_path / "shared.sqlite")

        assert reaped == 0
        assert registry_key in _active_scanners
        exit_code.assert_not_called()
    finally:
        _active_scanners.clear()


def test_reap_active_scanners_reaps_completed_scanner(tmp_path):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    live_pid_file = logs_dir / "scanner_board-a.pid"
    live_identity = _write_pid_record(live_pid_file, 414141)
    completed_pid_file = logs_dir / "scanner_board-b.pid"
    completed_identity = _write_pid_record(completed_pid_file, 515151)

    live_proc = MagicMock()
    live_proc.pid = 414141
    live_proc._zerofactory_worker_process_identity = live_identity
    completed_proc = MagicMock()
    completed_proc.pid = 515151
    completed_proc._zerofactory_worker_process_identity = completed_identity
    _active_scanners["board-a"] = live_proc
    _active_scanners["board-b"] = completed_proc

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner,
                "_scanner_tree_state",
                side_effect=lambda _proc, pid, **_kwargs: (
                    "gone" if pid == 515151 else "owned"
                ),
            ),
            patch.object(
                scanner,
                "get_process_exit_code",
                return_value=(ProcessState.COMPLETED, 0),
            ) as exit_code,
            patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ):
            reaped = scanner.reap_active_scanners(db_path=tmp_path / "shared.sqlite")

        assert reaped == 1
        assert _active_scanners["board-a"] is live_proc
        assert "board-b" not in _active_scanners
        assert live_pid_file.exists()
        assert _record_pid(live_pid_file) == 414141
        assert not completed_pid_file.exists()
        exit_code.assert_called_once_with("scanner_board-b", 515151)
        cleanup.assert_called_once_with("scanner_board-b")
    finally:
        _active_scanners.clear()


def test_passive_windows_reaper_preserves_live_external_scanner(tmp_path):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    pid_file = logs_dir / "scanner_board-a.pid"
    _write_pid_record(pid_file, 424242)
    database = tmp_path / "shared.sqlite"

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state", return_value="owned"),
        patch.object(scanner, "terminate_scanner_process") as stop,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.reap_active_scanners(db_path=database) == 0

    assert _record_pid(pid_file) == 424242
    stop.assert_not_called()
    cleanup.assert_not_called()


def test_passive_windows_reaper_closes_local_job_after_guardian_completion(
    tmp_path,
):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    database = tmp_path / "shared.sqlite"
    pid_file = logs_dir / "scanner_board-a.pid"
    identity = _write_pid_record(pid_file, 515151, database=database)
    proc = MagicMock(spec=subprocess.Popen, pid=515151)
    proc._zerofactory_worker_process_identity = identity
    proc._zerofactory_worker_job_handle = 0x1234
    guardian = MagicMock()
    guardian.wait.return_value = None
    guardian.poll.return_value = 0
    proc._zerofactory_worker_job_guardian = guardian
    _active_scanners["board-a"] = proc

    try:
        with (
            patch("dispatcher.process_manager.IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "_scanner_tree_state", return_value="gone"),
            patch(
                "dispatcher.process_manager.windows_job_tree_gone",
                side_effect=[False, True],
            ),
            patch(
                "dispatcher.process_manager._windows_job_done_marker_confirmed",
                return_value=True,
            ),
            patch(
                "dispatcher.process_manager._windows_close_handle"
            ) as close_handle,
            patch.object(
                scanner,
                "get_process_exit_code",
                return_value=(ProcessState.COMPLETED, 0),
            ),
            patch.object(scanner, "cleanup_process_artifacts"),
        ):
            assert scanner.reap_active_scanners(db_path=database) == 0
            assert _active_scanners["board-a"] is proc
            assert proc._zerofactory_worker_job_handle == 0x1234
            close_handle.assert_not_called()

            assert scanner.reap_active_scanners(db_path=database) == 1
            assert scanner.reap_active_scanners(db_path=database) == 0

        assert "board-a" not in _active_scanners
        assert not hasattr(proc, "_zerofactory_worker_job_handle")
        assert not hasattr(proc, "_zerofactory_worker_job_guardian")
        assert not pid_file.exists()
        close_handle.assert_called_once_with(0x1234)
        guardian.wait.assert_called_once_with(timeout=5)
    finally:
        _active_scanners.clear()


def test_concurrent_windows_occupancy_retires_a_replaced_handle_once(
    tmp_path, monkeypatch
):
    board = "board-a"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board, database)
    old, replacement = MagicMock(pid=414141), MagicMock(pid=515151)
    old_identity = _pid_identity(old.pid, board, database)
    new_identity = _pid_identity(replacement.pid, board, database)
    setattr(old, scanner._WORKER_IDENTITY_ATTR, old_identity)
    setattr(replacement, scanner._WORKER_IDENTITY_ATTR, new_identity)
    setattr(old, process_manager._WORKER_JOB_HANDLE_ATTR, 0x1234)
    setattr(replacement, process_manager._WORKER_JOB_HANDLE_ATTR, 0x5678)
    guardian = MagicMock()
    guardian.poll.return_value = 0
    setattr(old, process_manager._WORKER_JOB_GUARDIAN_ATTR, guardian)
    guardian_entered, finish_guardian = Event(), Event()

    def wait_for_guardian(**_kwargs):
        if not guardian_entered.is_set():
            guardian_entered.set()
            finish_guardian.wait()

    guardian.wait.side_effect = wait_for_guardian
    registry = {}
    monkeypatch.setattr(scanner, "_active_scanners", registry)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "IS_WINDOWS", True)
    monkeypatch.setattr(process_manager, "IS_WINDOWS", True)
    scanner._register_local_scanner(old, board, database)
    scanner._write_scanner_pid_file(pid_file, replacement.pid, new_identity)
    replacement_record = scanner._read_scanner_pid_file(pid_file)

    def tree_state(proc, pid, **_kwargs):
        if pid == old.pid:
            assert proc is old
            return "gone"
        assert pid == replacement.pid
        assert proc is None
        return "owned"

    with (
        patch.object(scanner, "_scanner_tree_state", side_effect=tree_state),
        patch.object(process_manager, "windows_job_tree_gone", return_value=True)
        as job_gone,
        patch.object(process_manager, "_windows_job_done_marker_confirmed", return_value=True),
        patch.object(process_manager, "_windows_close_handle") as close,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ThreadPoolExecutor(max_workers=2) as callers,
    ):
        first = callers.submit(scanner.get_active_scanner_pids, db_path=database)
        try:
            assert guardian_entered.wait(5)
            second = callers.submit(scanner.get_active_scanner_pids, db_path=database)
            assert second.result(timeout=5) == {board: replacement.pid}
            close.assert_not_called()
            scanner._register_local_scanner(replacement, board, database)
        finally:
            finish_guardian.set()
        assert first.result(timeout=5) == {board: replacement.pid}

    guardian.wait.assert_called_once_with(timeout=5)
    job_gone.assert_called_once_with(old_identity["token"], database, None)
    close.assert_called_once_with(0x1234)
    cleanup.assert_not_called()
    assert scanner._scanner_local_process(board, database) is replacement
    assert getattr(replacement, process_manager._WORKER_JOB_HANDLE_ATTR) == 0x5678
    assert scanner._read_scanner_pid_file(pid_file) == replacement_record


def test_windows_stop_and_status_close_the_same_local_job_only_once(
    tmp_path, monkeypatch
):
    board = "board-a"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board, database)
    old, replacement = MagicMock(pid=414141), MagicMock(pid=515151)
    boot_id = "0000000000001234"
    for proc, handle in ((old, 0x1234), (replacement, 0x5678)):
        identity = {
            "version": 5,
            "platform": "windows",
            "db_path": str(database),
            "pid": proc.pid,
            "creation_time": 123456,
            "boot_id": boot_id,
            "token": uuid.uuid4().hex,
        }
        setattr(proc, scanner._WORKER_IDENTITY_ATTR, identity)
        setattr(proc, process_manager._WORKER_JOB_HANDLE_ATTR, handle)
    old_identity = getattr(old, scanner._WORKER_IDENTITY_ATTR)
    new_identity = getattr(replacement, scanner._WORKER_IDENTITY_ATTR)
    old.poll.return_value = 0
    guardian = MagicMock()
    guardian.poll.return_value = 0
    setattr(old, process_manager._WORKER_JOB_GUARDIAN_ATTR, guardian)
    stop_waiting, let_stop_finish = Event(), Event()
    status_waiting, let_status_finish = Event(), Event()

    def wait_for_root(**_kwargs):
        stop_waiting.set()
        let_stop_finish.wait()

    def wait_for_guardian(**_kwargs):
        if not status_waiting.is_set():
            status_waiting.set()
            let_status_finish.wait()

    old.wait.side_effect = wait_for_root
    guardian.wait.side_effect = wait_for_guardian
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "IS_WINDOWS", True)
    monkeypatch.setattr(process_manager, "IS_WINDOWS", True)
    scanner._register_local_scanner(old, board, database)
    scanner._write_scanner_pid_file(pid_file, old.pid, old_identity)

    def tree_state(proc, pid, **_kwargs):
        if pid == old.pid:
            assert proc is old
            return "gone" if stop_waiting.is_set() else "owned"
        assert pid == replacement.pid
        assert proc is None
        return "owned"

    named_job = 0x90AB  # Stop opens a distinct handle to the old named Job.
    with (
        patch.object(scanner, "_scanner_tree_state", side_effect=tree_state),
        patch.object(
            process_manager, "_windows_open_job_object", return_value=named_job
        ) as open_job,
        patch.object(process_manager, "_windows_job_active_processes", return_value=0),
        patch.object(process_manager, "windows_job_tree_gone", return_value=True),
        patch.object(process_manager, "_windows_job_done_marker_confirmed", return_value=True),
        patch.object(process_manager, "_windows_close_handle") as close,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        ThreadPoolExecutor(max_workers=2) as callers,
    ):
        stop = callers.submit(scanner.kill_board_scanner, board, db_path=database)
        try:
            assert stop_waiting.wait(5)
            scanner._write_scanner_pid_file(pid_file, replacement.pid, new_identity)
            replacement_record = scanner._read_scanner_pid_file(pid_file)
            status = callers.submit(scanner.get_active_scanner_pids, db_path=database)
            assert status_waiting.wait(5)
            close.assert_not_called()
            scanner._register_local_scanner(replacement, board, database)
            let_stop_finish.set()
            # Status owns local retirement, so stop cannot claim record cleanup.
            assert stop.result(timeout=5) is False
            assert [call.args[0] for call in close.call_args_list] == [0x1234, named_job]
        finally:
            let_stop_finish.set()
            let_status_finish.set()
        assert status.result(timeout=5) == {board: replacement.pid}

    open_job.assert_called_once_with(old_identity["token"], 0x0004 | 0x0008)
    assert [call.args[0] for call in close.call_args_list] == [0x1234, named_job]
    cleanup.assert_not_called()
    assert scanner._scanner_local_process(board, database) is replacement
    assert getattr(replacement, process_manager._WORKER_JOB_HANDLE_ATTR) == 0x5678
    assert scanner._read_scanner_pid_file(pid_file) == replacement_record


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups required")
def test_persisted_pid_stop_retains_scanner_with_sigterm_resistant_child(
    tmp_path, monkeypatch
):
    """A decimal PID cannot authorize stopping an unverified scanner tree."""
    logs_dir = tmp_path / "logs"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(logs_dir, "board-a", database)
    pid_file.parent.mkdir(parents=True)
    child_pid_file = tmp_path / "child.pid"
    release_child = tmp_path / "release-child"
    code = (
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "staged = ready.with_suffix('.tmp')\n"
        "staged.write_text(str(os.getpid()))\n"
        "staged.replace(ready)\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
    )
    proc = subprocess.Popen(
        build_shell_wrapper(
            [sys.executable, "-c", code, str(child_pid_file), str(release_child)],
            logs_dir / "worker_scanner_board-a",
        ),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 3
        while not child_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        assert process_manager.is_pid_alive(child_pid)
        pid_file.write_text(str(proc.pid), encoding="utf-8")
        assert _record_pid(pid_file) == proc.pid
        monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
        _active_scanners.clear()

        with (
            patch.object(scanner, "_scanner_tree_state") as tree_state,
            patch.object(scanner, "_stop_linux_scanner_scope") as stop_scope,
            patch.object(scanner, "terminate_scanner_process") as terminate,
        ):
            assert scanner.kill_board_scanner("board-a", db_path=database) is False
            assert scanner.kill_board_scanner("board-a", db_path=database) is False
        tree_state.assert_not_called()
        stop_scope.assert_not_called()
        terminate.assert_not_called()
        assert pid_file.read_text(encoding="utf-8") == str(proc.pid)
        assert process_manager.is_pid_alive(child_pid)
    finally:
        release_child.touch()
        proc.wait(timeout=5)
        _active_scanners.clear()


def test_scanner_launch_fails_closed_when_reservation_cannot_be_persisted(
    tmp_path, monkeypatch, scanner_scope_runner_version
):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
        ),
        patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
        patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
        patch.object(scanner, "build_minimal_child_env", return_value={}),
        patch.object(scanner, "sync_repo_main"),
        patch.object(
            scanner, "_linux_scanner_scope_manager_available", return_value=True
        ),
        patch.object(
            scanner,
            "_reserve_scanner_launch",
            side_effect=OSError("reservation not durable"),
        ) as reserve,
        patch.object(scanner.subprocess, "Popen") as popen,
    ):
        assert scanner.spawn_board_scanner(
            "board-a", tmp_path, db_path=database
        ) is None

    reserve.assert_called_once()
    popen.assert_not_called()
    assert not scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    ).exists()
    _active_scanners.clear()


def test_scanner_launch_uses_a_fresh_job_token_for_each_launch(tmp_path, monkeypatch):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database_one = tmp_path / "one.sqlite"
    database_two = tmp_path / "two.sqlite"
    proc_one = MagicMock(pid=515151)
    proc_two = MagicMock(pid=515152)
    try:
        with (
            patch.object(scanner, "IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner, "_spawn_windows_job_process", side_effect=[proc_one, proc_two]
            ) as spawn,
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ) as capture,
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database_one
            ) == proc_one.pid
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database_two
            ) == proc_two.pid

        token_one = capture.call_args_list[0].kwargs["job_token"]
        token_two = capture.call_args_list[1].kwargs["job_token"]
        assert scanner._valid_scanner_job_token(token_one)
        assert scanner._valid_scanner_job_token(token_two)
        assert token_one != token_two
        assert spawn.call_args_list[0].kwargs["token"] == token_one
        assert spawn.call_args_list[1].kwargs["token"] == token_two
        for database, token, proc in (
            (database_one, token_one, proc_one),
            (database_two, token_two, proc_two),
        ):
            record = scanner._read_scanner_pid_file(
                scanner._scanner_pid_file_path(
                    tmp_path / "logs", "board-a", database
                )
            )
            assert record is not None
            assert record.pid == proc.pid
            assert record.job_token == token
    finally:
        _active_scanners.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
@pytest.mark.parametrize(
    "mountinfo",
    [
        "1 0 0:1 / /proc rw - proc proc rw,hidepid=2\n",
        "1 0 0:1 / /proc rw - proc proc rw,subset=pid\n",
        "1 0 0:1 / /proc rw - proc proc rw,subset=unknown\n",
        "1 0 0:1 /subset /proc rw - proc proc rw\n",
        "malformed mountinfo\n",
    ],
    ids=["hidepid", "subset-pid", "unknown-subset", "proc-subtree", "malformed"],
)
def test_scanner_procfs_validation_rejects_incomplete_views(
    tmp_path, monkeypatch, mountinfo
):
    proc = tmp_path / "proc"
    self_dir = proc / "self"
    self_dir.mkdir(parents=True)
    (self_dir / "stat").write_text(
        f"{os.getpid()} (scanner-test) S " + " ".join(["1"] * 19) + "\n"
    )
    (self_dir / "status").write_text(f"NSpid:\t{os.getpid()}\n")
    (self_dir / "mountinfo").write_text(mountinfo)
    monkeypatch.setattr(scanner, "_PROC_ROOT", proc)
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)

    assert not scanner._scanner_procfs_view_is_complete(proc)
    assert scanner._scanner_original_session_state(424242) == "unknown"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
def test_scanner_procfs_validation_rejects_malformed_self_stat(
    tmp_path, monkeypatch
):
    proc = tmp_path / "proc"
    self_dir = proc / "self"
    self_dir.mkdir(parents=True)
    (self_dir / "stat").write_text(
        f"{os.getpid()} (scanner-test) S 1 1 1\n"
    )
    (self_dir / "status").write_text(f"NSpid:\t{os.getpid()}\n")
    (self_dir / "mountinfo").write_text(
        "1 0 0:1 / /proc rw - proc proc rw\n"
    )
    monkeypatch.setattr(scanner, "_PROC_ROOT", proc)
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)

    assert not scanner._scanner_procfs_view_is_complete(proc)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
def test_visible_procfs_alone_does_not_prove_scanner_tree_absence(
    tmp_path, monkeypatch
):
    proc = tmp_path / "proc"
    self_dir = proc / "self"
    self_dir.mkdir(parents=True)
    (self_dir / "stat").write_text(
        f"{os.getpid()} (scanner-test) S " + " ".join(["1"] * 19) + "\n"
    )
    (self_dir / "status").write_text(f"NSpid:\t{os.getpid()}\n")
    (self_dir / "mountinfo").write_text(
        "1 0 0:1 / /proc rw,nosuid,nodev,noexec - proc proc rw\n"
    )
    monkeypatch.setattr(scanner, "_PROC_ROOT", proc)
    monkeypatch.setattr(scanner, "IS_WINDOWS", False)

    assert scanner._scanner_procfs_view_is_complete(proc)
    assert scanner._scanner_original_session_state(424242) == "unknown"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process-group identity")
def test_linux_session_absence_does_not_clear_identity_scanner_record(
    tmp_path, monkeypatch
):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    database = tmp_path / "shared.sqlite"
    pid = 424242
    pid_file = scanner._scanner_pid_file_path(logs_dir, "board-a", database)
    _write_pid_record(
        pid_file, pid, slug="board-a", database=database
    )
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)

    with patch.object(scanner, "scanner_process_tree_state", return_value="gone"):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "board-a": pid
        }
    assert pid_file.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
def test_identityless_scanner_with_reparented_setsid_descendant_is_unknown(
    tmp_path,
):
    import time

    release_child = tmp_path / "release-child"
    child_code = (
        "import pathlib,sys,time\n"
        "release=pathlib.Path(sys.argv[1])\n"
        "while not release.exists():\n"
        "    time.sleep(0.01)\n"
    )
    leader_code = (
        "import subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]],"
        "start_new_session=True,stdout=subprocess.DEVNULL); "
        "print(child.pid,flush=True)"
    )
    supervisor_code = (
        "import ctypes,os,pathlib,subprocess,sys,time\n"
        "if ctypes.CDLL(None,use_errno=True).prctl(36,1,0,0,0) != 0:\n"
        "    raise OSError(ctypes.get_errno(),'PR_SET_CHILD_SUBREAPER')\n"
        "release=sys.argv[1]\n"
        f"child_code={child_code!r}\n"
        f"leader_code={leader_code!r}\n"
        "leader=subprocess.Popen([sys.executable,'-c',leader_code,"
        "child_code,release],start_new_session=True,stdout=subprocess.PIPE,"
        "text=True)\n"
        "child_pid=int(leader.stdout.readline())\n"
        "leader.wait(timeout=5)\n"
        "leader.stdout.close()\n"
        "print(leader.pid,child_pid,flush=True)\n"
        "while not pathlib.Path(release).exists(): time.sleep(0.01)\n"
        "os.waitpid(child_pid,0)\n"
    )
    supervisor = subprocess.Popen(
        [sys.executable, "-c", supervisor_code, str(release_child)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        line = supervisor.stdout.readline()
        assert line
        leader_pid, child_pid = (int(value) for value in line.split())
        assert Path(f"/proc/{child_pid}/stat").exists()
        assert scanner._scanner_original_session_state(leader_pid) == "unknown"
    finally:
        release_child.touch()
        supervisor.wait(timeout=5)
        supervisor.stdout.close()
    assert child_pid > 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs scanner identity")
def test_reaper_polls_local_scanner_before_tree_evaluation(tmp_path):
    import time

    _active_scanners.clear()
    database = tmp_path / "shared.sqlite"
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"], start_new_session=True
    )
    registry_key = scanner._scanner_registry_key("board-a", database)
    proc._zerofactory_worker_process_identity = _pid_identity(
        proc.pid, "board-a", database
    )
    _active_scanners[registry_key] = proc

    def is_zombie():
        try:
            stat = Path(f"/proc/{proc.pid}/stat").read_bytes()
        except FileNotFoundError:
            return False
        return stat.rsplit(b")", 1)[1].split()[0] == b"Z"

    try:
        deadline = time.monotonic() + 5
        while not is_zombie() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert is_zombie(), "scanner wrapper did not reach an unreaped exit"

        def check_polled_wrapper(_proc, _pid, **_kwargs):
            assert proc.returncode is not None
            return "owned"

        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner,
                "scanner_process_tree_state",
                side_effect=check_polled_wrapper,
            ) as tree_state,
        ):
            assert scanner.reap_active_scanners(db_path=database) == 0

        tree_state.assert_called_once()
        assert registry_key in _active_scanners
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        _active_scanners.pop(registry_key, None)

def test_reaper_preserves_malformed_utf8_record_and_reaps_unrelated_scanner(
    tmp_path,
):
    _active_scanners.clear()
    logs_dir = tmp_path / "logs"
    database = tmp_path / "shared.sqlite"
    malformed = scanner._scanner_pid_file_path(logs_dir, "malformed-board", database)
    unrelated = scanner._scanner_pid_file_path(logs_dir, "unrelated-board", database)
    malformed.parent.mkdir(parents=True, exist_ok=True)
    malformed.write_bytes(b"\xff\xfe")
    _write_pid_record(
        unrelated, 515151, slug="unrelated-board", database=database
    )

    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(
            scanner,
            "_scanner_tree_state",
            side_effect=["owned", "gone"],
        ),
        patch.object(scanner, "cleanup_process_artifacts"),
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {
            "malformed-board": 0,
            "unrelated-board": 515151,
        }
        assert scanner.reap_active_scanners(db_path=database) == 1

    assert malformed.exists()
    assert not unrelated.exists()

def _require_linux_scanner_scope_support():
    if not scanner._linux_scanner_scope_platform():
        pytest.skip("Linux systemd user scopes are unavailable on this platform")
    if not scanner._linux_scanner_scope_tools_available():
        pytest.skip("systemd-run/systemctl are unavailable")
    token = uuid.uuid4().hex
    command = scanner._linux_scanner_scope_command(
        token,
        [sys.executable, "-c", "import time; time.sleep(0.05)"],
    )
    if command is None:
        pytest.skip("Unable to detect systemd-run support for literal scanner arguments")
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"systemd user scopes are unavailable: {exc}")
    if result.returncode != 0:
        pytest.skip(
            "systemd user scopes are unavailable: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scanner_scope_reaps_two_successive_real_runs(tmp_path, monkeypatch):
    _require_linux_scanner_scope_support()
    _active_scanners.clear()
    database = tmp_path / "shared.sqlite"
    output = tmp_path / "runs.txt"
    payload = tmp_path / "scanner_payload.py"
    payload.write_text(
        "import pathlib,sys,time\n"
        "time.sleep(0.2)\n"
        "with pathlib.Path(sys.argv[1]).open('a') as output:\n"
        "    output.write(sys.argv[2] + '\\n')\n",
        encoding="utf-8",
    )
    launches = 0
    procs = []
    tokens = []

    def wrapped_command(_cmd, _exit_file):
        nonlocal launches
        launches += 1
        return [sys.executable, str(payload), str(output), str(launches)]

    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value=sys.executable),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_shell_wrapper", side_effect=wrapped_command),
            patch.object(scanner, "sync_repo_main"),
        ):
            for run_number in (1, 2):
                pid = scanner.spawn_board_scanner(
                    "board-a", tmp_path, db_path=database
                )
                assert pid is not None
                proc = _active_scanners[
                    scanner._scanner_registry_key("board-a", database)
                ]
                procs.append(proc)
                record_path = scanner._scanner_pid_file_path(
                    tmp_path / "logs", "board-a", database
                )
                record = scanner._read_scanner_pid_file(record_path)
                assert record is not None
                assert record.scope_managed is True
                assert record.pid == pid
                assert record.job_token is not None
                assert scanner._linux_scanner_scope_unit(record.job_token).startswith(
                    scanner._SCANNER_SCOPE_PREFIX
                )
                tokens.append(record.job_token)
                assert proc.wait(timeout=10) == 0
                assert scanner.reap_active_scanners(db_path=database) == 1
                assert not record_path.exists()
                assert scanner.get_active_scanner_pids(db_path=database) == {}
                assert output.read_text(encoding="utf-8").splitlines() == [
                    str(value) for value in range(1, run_number + 1)
                ]

        assert tokens[0] != tokens[1]
        assert scanner._linux_scanner_scope_unit(tokens[0]) != (
            scanner._linux_scanner_scope_unit(tokens[1])
        )
    finally:
        for proc in reversed(procs):
            if proc.poll() is None:
                token = vars(proc).get(scanner._SCANNER_SCOPE_TOKEN_ATTR)
                identity = vars(proc).get(scanner._WORKER_IDENTITY_ATTR)
                scanner._stop_linux_scanner_scope(
                    proc, proc.pid, token, database.resolve(), identity
                )
                proc.wait(timeout=10)
        _active_scanners.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scanner_scope_contains_escaped_setsid_descendant(tmp_path):
    import time

    _require_linux_scanner_scope_support()
    database = (tmp_path / "shared.sqlite").resolve()
    token = uuid.uuid4().hex
    leader_ready = tmp_path / "leader-ready"
    child_ready = tmp_path / "child-ready"
    release_leader = tmp_path / "release-leader"
    release_child = tmp_path / "release-child"
    payload = tmp_path / "scope_leader.py"
    child_code = (
        "import os,pathlib,sys,time\n"
        "ready=pathlib.Path(sys.argv[1]); release=pathlib.Path(sys.argv[2])\n"
        "ready.write_text(str(os.getpid()))\n"
        "while not release.exists(): time.sleep(0.01)\n"
    )
    payload.write_text(
        "import os,pathlib,subprocess,sys,time\n"
        "ready,child_ready,release_child,release_leader=sys.argv[1:]\n"
        f"child_code={child_code!r}\n"
        "child=subprocess.Popen([sys.executable,'-c',child_code,child_ready,"
        "release_child],start_new_session=True,stdin=subprocess.DEVNULL,"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "deadline=time.monotonic()+5\n"
        "while not pathlib.Path(child_ready).exists() and time.monotonic()<deadline:\n"
        "    time.sleep(0.01)\n"
        "pathlib.Path(ready).write_text(f'{os.getpid()} {child.pid}')\n"
        "while not pathlib.Path(release_leader).exists(): time.sleep(0.01)\n",
        encoding="utf-8",
    )
    command = scanner._linux_scanner_scope_command(
        token,
        [
            sys.executable,
            str(payload),
            str(leader_ready),
            str(child_ready),
            str(release_child),
            str(release_leader),
        ],
    )
    proc = subprocess.Popen(
        command,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    scanner._tag_linux_scanner_scope_process(proc, token)
    try:
        deadline = time.monotonic() + 10
        while not leader_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert leader_ready.exists(), "scoped scanner leader did not start"
        leader_pid, child_pid = (
            int(value) for value in leader_ready.read_text().split()
        )
        assert os.getsid(child_pid) == child_pid
        assert scanner.capture_scanner_process_identity(
            proc, job_token=token, db_path=database, scope_managed=True
        )
        identity = vars(proc)[scanner._WORKER_IDENTITY_ATTR]
        release_leader.touch()

        def exited(pid):
            try:
                stat = Path(f"/proc/{pid}/stat").read_bytes()
            except FileNotFoundError:
                return True
            return stat.rsplit(b")", 1)[1].split()[0] == b"Z"

        deadline = time.monotonic() + 10
        while not exited(leader_pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert exited(leader_pid), "scanner leader did not exit"
        assert scanner._query_linux_scanner_scope(token) == ("loaded", "active")
        assert scanner._scanner_tree_state(
            proc,
            proc.pid,
            job_token=token,
            db_path=database,
            identity=identity,
            scope_managed=True,
        ) == "unknown"

        assert scanner._stop_linux_scanner_scope(
            proc, proc.pid, token, database, identity
        )
        assert scanner._query_linux_scanner_scope(token) in {
            ("loaded", "inactive"),
            ("not-found", "inactive"),
        }
        assert proc.wait(timeout=10) == 0
        deadline = time.monotonic() + 10
        while not exited(child_pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert exited(child_pid), "setsid descendant survived scope stop"
        assert scanner._scanner_tree_state(
            proc,
            proc.pid,
            job_token=token,
            db_path=database,
            identity=identity,
            scope_managed=True,
        ) == "gone"
    finally:
        release_leader.touch()
        release_child.touch()
        if proc.poll() is None:
            identity = vars(proc).get(scanner._WORKER_IDENTITY_ATTR)
            scanner._stop_linux_scanner_scope(
                proc, proc.pid, token, database, identity
            )
            proc.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize(
    ("version", "expansion_option"),
    [
        ("systemd 253 (253.28-1)\n", []),
        ("systemd 254 (254.1-1)\n", ["--expand-environment=no"]),
        ("systemd 259.1 (v259.1)\n", ["--expand-environment=no"]),
        ("unknown version\n", None),
    ],
)
def test_linux_scope_passes_wrapper_arguments_literally(
    tmp_path, version, expansion_option
):
    runner = "/usr/bin/systemd-run"
    token = uuid.uuid4().hex
    literal = ["hermes", "${HOME}/$var", "$$"]
    wrapper = build_shell_wrapper(literal, tmp_path / "logs" / "prefix")
    assert "${prefix}.exit.tmp" in wrapper[2]
    with (
        patch.object(scanner.shutil, "which", return_value=runner),
        patch.object(
            scanner.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout=version),
        ) as probe,
    ):
        command = scanner._linux_scanner_scope_command(token, wrapper)

    probe.assert_called_once_with(
        [runner, "--version"], capture_output=True, text=True, timeout=1, check=False
    )
    if expansion_option is None:
        assert command is None
    else:
        assert command == [
            runner,
            "--user",
            "--scope",
            f"--unit=zf-scanner-{token}.scope",
            "--property=KillMode=control-group",
            "--collect",
            "--quiet",
            *expansion_option,
            "--",
            *wrapper,
        ]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize("startup_wait", [True, False])
def test_linux_scope_checks_inactivity_after_poll(tmp_path, startup_wait):
    proc = MagicMock(pid=424242)
    token = uuid.uuid4().hex
    scanner._tag_linux_scanner_scope_process(proc, token)
    registered = False
    descendants_active = True

    def poll():
        nonlocal registered
        # The runner registers, spawns a descendant, and exits between an
        # early manager observation and the first local wait.
        registered = True
        return 0

    def query_scope(queried_token):
        assert queried_token == token
        if registered and descendants_active:
            return "loaded", "active"
        return "not-found", "inactive"

    def state():
        if startup_wait:
            return scanner._wait_for_linux_scanner_scope(proc, token, timeout=0)
        return scanner._linux_scanner_scope_tree_state(
            proc,
            proc.pid,
            job_token=token,
            db_path=tmp_path / "shared.sqlite",
            identity=None,
            scope_managed=True,
        )

    proc.poll.side_effect = poll
    with patch.object(scanner, "_query_linux_scanner_scope", side_effect=query_scope):
        assert state() == ("active" if startup_wait else "unknown")
        descendants_active = False
        assert state() == ("complete" if startup_wait else "gone")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize(
    ("runner", "scope_status", "query_count"),
    [
        ("gone", None, 2),
        ("gone", ("loaded", "active"), 2),
        ("inaccessible", ("not-found", "inactive"), 0),
        ("running", ("not-found", "inactive"), 0),
        ("wrong-namespace", ("not-found", "inactive"), 0),
        ("invalid-identity", ("not-found", "inactive"), 0),
        ("missing-identity", ("not-found", "inactive"), 0),
    ],
)
def test_linux_scope_cleanup_requires_runner_and_manager_evidence(
    tmp_path, monkeypatch, runner, scope_status, query_count
):
    monkeypatch.setattr(scanner, "_active_scanners", {})
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", "board-a", database)
    pid = 424242
    token = uuid.uuid4().hex
    boot_id = "01234567-89ab-cdef-0123-456789abcdef"
    identity = _pid_identity(pid, "board-a", database, token=token)
    identity["boot_id"] = boot_id
    if runner == "invalid-identity":
        identity.pop("start_time")
    elif runner == "missing-identity":
        identity = None
        pid_file = scanner._scanner_legacy_pid_file_path(tmp_path / "logs", "board-a")
    scanner._write_scanner_pid_file(
        pid_file, pid, identity, job_token=token, scope_managed=True
    )
    poller = MagicMock()
    poller.poll.return_value = []
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "_kernel_boot_id", return_value=boot_id),
        patch.object(
            scanner,
            "_procfs_matches_pid_namespace",
            return_value=runner != "wrong-namespace",
        ),
        patch.object(
            scanner.os,
            "pidfd_open",
            create=True,
            return_value=123,
            side_effect={
                "gone": ProcessLookupError(errno.ESRCH, "PID absent"),
                "inaccessible": PermissionError(errno.EACCES, "PID inaccessible"),
            }.get(runner),
        ) as open_pidfd,
        patch.object(scanner.select, "poll", return_value=poller),
        patch.object(scanner, "_procfs_mount_allows_complete_census", return_value=False),
        patch.object(scanner.os, "close") as close_pidfd,
        patch.object(
            scanner, "_query_linux_scanner_scope", return_value=scope_status
        ) as query,
        patch.object(scanner, "_legacy_pid_is_confirmed_absent") as legacy,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {"board-a": pid}
        assert scanner.reap_active_scanners(db_path=database) == 0

    assert pid_file.exists()
    legacy.assert_not_called()
    cleanup.assert_not_called()
    if runner in {"gone", "inaccessible", "running"}:
        assert open_pidfd.call_count == 2
        open_pidfd.assert_called_with(pid)
    else:
        open_pidfd.assert_not_called()
    if runner == "running":
        poller.register.assert_called_with(123, scanner.select.POLLIN)
        poller.poll.assert_called_with(0)
        close_pidfd.assert_called_with(123)
    else:
        close_pidfd.assert_not_called()
    assert query.call_count == query_count
    if query_count:
        query.assert_called_with(token)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize(
    ("stat_view", "scope_status", "cleared"),
    [
        ("reused", ("not-found", "inactive"), True),
        ("reused", ("loaded", "active"), False),
        ("same-start", ("not-found", "inactive"), False),
        ("missing", ("not-found", "inactive"), False),
        ("restricted", ("not-found", "inactive"), False),
        ("prior-boot", ("not-found", "inactive"), True),
    ],
)
@pytest.mark.parametrize("reap_first", [False, True])
def test_linux_scope_resolves_reused_runner_pid(
    tmp_path, monkeypatch, stat_view, scope_status, cleared, reap_first
):
    board = "board-a"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board, database)
    pid = 424242
    identity = _pid_identity(pid, board, database)
    boot = "01234567-89ab-cdef-0123-456789abcdef"
    identity["boot_id"] = (
        "01234567-89ab-cdef-0123-456789abcdee" if stat_view == "prior-boot" else boot
    )
    scanner._write_scanner_pid_file(pid_file, pid, identity, scope_managed=True)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_scanner_current_boot_id", lambda: boot)
    monkeypatch.setattr(scanner, "_procfs_matches_pid_namespace", lambda _: True)
    # A still-live replacement is not readable through pidfd polling.
    poller = MagicMock()
    poller.poll.return_value = []
    with (
        patch.object(scanner.os, "pidfd_open", create=True, return_value=123) as pidfd,
        patch.object(scanner.select, "poll", return_value=poller),
        patch.object(scanner.os, "close") as close,
        patch.object(
            scanner, "_procfs_mount_allows_complete_census",
            return_value=stat_view != "restricted",
        ),
        patch.object(
            scanner, "_proc_stat_identity",
            return_value={
                "same-start": (identity["start_time"], pid, pid),
                "missing": None,
            }.get(stat_view, (identity["start_time"] + 1, pid - 1, pid - 1)),
        ) as stat,
        patch.object(scanner, "_query_linux_scanner_scope") as query,
        patch.object(scanner, "cleanup_process_artifacts"),
    ):
        def scope_status_after_exit(token):
            assert token == identity["token"]
            if stat_view == "reused":
                pidfd.assert_called_once_with(pid)
                poller.poll.assert_called_once_with(0)
                stat.assert_called_once_with(pid)
                close.assert_called_once_with(123)
            return scope_status

        query.side_effect = scope_status_after_exit
        if reap_first:
            assert scanner.reap_active_scanners(db_path=database) == int(cleared)
        else:
            assert scanner._global_llm_occupancy(2, db_path=database) == (
                2 if cleared else 3
            )

    if stat_view in {"reused", "prior-boot"}:
        query.assert_called_once_with(identity["token"])
    else:
        query.assert_not_called()
    if stat_view in {"restricted", "prior-boot"}:
        stat.assert_not_called()
    if stat_view == "prior-boot":
        pidfd.assert_not_called()
    assert pid_file.exists() == (not cleared)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize(
    ("old_state", "new_state", "first_action"),
    [
        ("gone", "gone", "occupancy"),
        ("gone", "gone", "reap"),
        ("gone", "scope-active", "occupancy"),
        ("gone", "scope-active", "reap"),
        ("runner-live", "gone", "reap"),
        ("scope-active", "gone", "reap"),
        ("gone", "scope-active", "stop"),
        ("scope-active", "scope-active", "stop"),
    ],
)
def test_linux_scope_resolves_dashboard_replacement_independently(
    tmp_path, monkeypatch, old_state, new_state, first_action
):
    board = "board-a"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board, database)
    key = scanner._scanner_registry_key(board, database)
    # Exercise PID equality without launch equality for the occupancy path.
    old_pid = 424242
    new_pid = old_pid if first_action == "occupancy" else old_pid + 1
    old = _pid_identity(old_pid, board, database)
    new = _pid_identity(new_pid, board, database)
    new["start_time"] = old["start_time"] + 1
    new["boot_id"] = "01234567-89ab-cdef-0123-456789abcdef"
    proc = MagicMock(pid=old_pid)
    proc.poll.return_value = None if old_state == "runner-live" else 0
    setattr(proc, scanner._WORKER_IDENTITY_ATTR, old)
    assert scanner._tag_linux_scanner_scope_process(proc, old["token"])
    registry = {key: proc}
    monkeypatch.setattr(scanner, "_active_scanners", registry)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_scanner_current_boot_id", lambda: new["boot_id"])
    monkeypatch.setattr(scanner, "_procfs_matches_pid_namespace", lambda _: True)
    monkeypatch.setattr(scanner, "_linux_scanner_scope_tools_available", lambda: True)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", raising=False)
    scanner._write_scanner_pid_file(pid_file, new_pid, new, scope_managed=True)
    original = scanner._read_scanner_pid_file(pid_file)

    def query_scope(token):
        if token == old["token"]:
            assert old_state != "runner-live"
            proc.poll.assert_called()
            state = old_state
        else:
            assert token == new["token"]
            pidfd.assert_called_with(new_pid)
            state = new_state
        return ("not-found", "inactive") if state == "gone" else ("loaded", "active")

    with (
        patch.object(scanner.os, "pidfd_open", create=True, side_effect=ProcessLookupError)
        as pidfd,
        patch.object(scanner, "_query_linux_scanner_scope", side_effect=query_scope),
        patch.object(scanner, "_stop_linux_scanner_scope", return_value=True) as stop,
        patch.object(scanner, "terminate_scanner_process") as signal,
        patch.object(scanner, "cleanup_process_artifacts") as cleanup,
        patch.object(scanner, "get_process_exit_code") as exit_code,
        patch.object(scanner, "get_scanner_cron_config") as config,
    ):
        if first_action == "stop":
            assert scanner.kill_board_scanner(board, db_path=database) is (
                old_state == "gone"
            )
            if old_state == "gone":
                stop.assert_called_once_with(None, new_pid, new["token"], database, new)
                cleanup.assert_called_once_with(f"scanner_{board}")
            else:
                stop.assert_not_called()
        elif first_action == "reap":
            assert scanner.reap_active_scanners(db_path=database) == (
                int(old_state == "gone") + int(new_state == "gone")
            )
        else:
            assert scanner.get_active_scanner_pids(db_path=database) == (
                {} if new_state == "gone" else {board: new_pid}
            )
        assert (key not in registry) == (old_state == "gone")
        if old_state != "gone":
            assert registry[key] is proc
        replacement_gone = new_state == "gone" or (
            first_action == "stop" and old_state == "gone"
        )
        if replacement_gone:
            assert not pid_file.exists()
        else:
            assert scanner._read_scanner_pid_file(pid_file) == original
        expected_pid = (
            new_pid if not replacement_gone else old_pid if old_state != "gone" else None
        )
        assert scanner.get_active_scanner_pids(db_path=database) == (
            {} if expected_pid is None else {board: expected_pid}
        )
        assert scanner._global_llm_occupancy(2, db_path=database) == (
            2 + int(expected_pid is not None)
        )
        config.return_value = {"scan_on_idle": False}
        assert scanner.spawn_board_scanner(board, tmp_path, db_path=database) is None
        if expected_pid is None:
            config.assert_called_once_with(board, db_path=database)
        else:
            config.assert_not_called()
        if first_action != "stop":
            stop.assert_not_called()
        if not replacement_gone or old_state != "gone":
            cleanup.assert_not_called()
        signal.assert_not_called()
        exit_code.assert_not_called()

    pidfd.assert_called()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scope_does_not_use_local_handle_with_different_record_identity(
    tmp_path, monkeypatch
):
    board = "board-a"
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", board, database)
    old = _pid_identity(424242, board, database)
    boot = "01234567-89ab-cdef-0123-456789abcdef"
    new = {**old, "start_time": old["start_time"] + 1, "boot_id": boot}
    proc = MagicMock(pid=old["pid"])
    proc.poll.return_value = None
    setattr(proc, scanner._WORKER_IDENTITY_ATTR, old)
    assert scanner._tag_linux_scanner_scope_process(proc, old["token"])
    registry = {scanner._scanner_registry_key(board, database): proc}
    monkeypatch.setattr(scanner, "_active_scanners", registry)
    monkeypatch.setattr(scanner, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(scanner, "_scanner_current_boot_id", lambda: boot)
    monkeypatch.setattr(scanner, "_procfs_matches_pid_namespace", lambda _: True)
    scanner._write_scanner_pid_file(pid_file, new["pid"], new, scope_managed=True)
    with (
        patch.object(
            scanner.os, "pidfd_open", create=True, side_effect=PermissionError
        ) as pidfd,
        patch.object(scanner, "_query_linux_scanner_scope") as scope_query,
    ):
        assert scanner.get_active_scanner_pids(db_path=database) == {board: new["pid"]}
        assert scanner.reap_active_scanners(db_path=database) == 0

    assert pidfd.call_count == 2
    pidfd.assert_called_with(new["pid"])
    scope_query.assert_not_called()
    assert pid_file.exists()
    assert list(registry.values()) == [proc]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize("first_returncode", [0, 1])
def test_linux_scope_stop_retries_until_runner_is_confirmed_gone(
    tmp_path, first_returncode
):
    proc = MagicMock(pid=424242)
    token = uuid.uuid4().hex
    database = tmp_path / "shared.sqlite"
    stop_command = [
        "/usr/bin/systemctl",
        "--user",
        "stop",
        scanner._linux_scanner_scope_unit(token),
    ]
    commands = []
    states = iter(("unknown", "gone"))

    def stop(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(
            command, first_returncode if len(commands) == 1 else 0
        )

    with (
        patch.object(scanner.shutil, "which", return_value="/usr/bin/systemctl"),
        patch.object(scanner.subprocess, "run", side_effect=stop),
        patch.object(
            scanner,
            "_linux_scanner_scope_tree_state",
            side_effect=lambda *_args, **_kwargs: next(states),
        ),
        patch.object(scanner.time, "sleep"),
    ):
        assert scanner._stop_linux_scanner_scope(
            proc, proc.pid, token, database, None
        )

    assert commands == [stop_command, stop_command]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scope_setup_failure_never_starts_scanner_payload(tmp_path, monkeypatch):
    _require_linux_scanner_scope_support()
    _active_scanners.clear()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_runner = fake_bin / "systemd-run"
    fake_runner.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "--version" ]; then echo "systemd 254"; exit 0; fi\n'
        'exit 1\n',
        encoding="utf-8",
    )
    fake_runner.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    marker = tmp_path / "payload-started"
    payload = tmp_path / "must_not_start.py"
    payload.write_text(
        "import pathlib,sys\n"
        "pathlib.Path(sys.argv[1]).write_text('started')\n",
        encoding="utf-8",
    )
    database = tmp_path / "shared.sqlite"

    try:
        with (
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(
                scanner,
                "get_scanner_cron_config",
                return_value={"scan_on_idle": True},
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value=sys.executable),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(
                scanner,
                "build_shell_wrapper",
                return_value=[sys.executable, str(payload), str(marker)],
            ),
            patch.object(
                scanner,
                "build_minimal_child_env",
                side_effect=lambda extra=None, db_path=None: {
                    **os.environ,
                    **(extra or {}),
                },
            ),
            patch.object(scanner, "sync_repo_main"),
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) is None

        pid_file = scanner._scanner_pid_file_path(
            tmp_path / "logs", "board-a", database
        )
        assert not marker.exists()
        assert not pid_file.exists()
        assert scanner._scanner_registry_key("board-a", database) not in _active_scanners
    finally:
        _active_scanners.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
@pytest.mark.parametrize("remove_by", ["occupancy", "reap", "kill"])
def test_linux_scanner_scope_launch_and_restart_recovery_with_hidepid(
    tmp_path, monkeypatch, remove_by
):
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", raising=False)
    monkeypatch.setattr(scanner, "_active_scanners", {})
    monkeypatch.setattr(scanner, "_last_idle_scan_times", {})
    database = tmp_path / "shared.sqlite"
    proc = MagicMock(pid=616161)
    proc.poll.return_value = None
    read_bytes = Path.read_bytes

    def read_proc(path):
        if path == Path("/proc/self/mountinfo"):
            return b"1 0 0:1 / /proc rw - proc proc rw,hidepid=ptraceable\n"
        return read_bytes(path)

    runner_visible = True

    def runner_stat(pid):
        if pid == os.getpid() or (runner_visible and pid == proc.pid):
            return (1, pid, pid)
        return process_manager._PROC_STAT_UNKNOWN

    monkeypatch.setattr(Path, "read_bytes", read_proc)
    monkeypatch.setattr(process_manager, "_proc_self_resolves_to_pid", lambda _pid: True)
    monkeypatch.setattr(process_manager, "_proc_stat_identity", runner_stat)
    monkeypatch.setattr(process_manager, "_pid_namespace_identity", lambda _pid: (1, 2))
    boot_id = "01234567-89ab-cdef-0123-456789abcdef"
    monkeypatch.setattr(process_manager, "_kernel_boot_id", lambda: boot_id)
    monkeypatch.setattr(scanner, "_kernel_boot_id", lambda: boot_id)
    assert not process_manager.worker_identity_capture_supported()

    with (
        patch.object(scanner, "_linux_scanner_scope_tools_available", return_value=True),
        patch.object(scanner, "_linux_scanner_scope_manager_available", return_value=True),
        patch.object(
            scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
        ),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
        ),
        patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
        patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
        patch.object(scanner, "build_minimal_child_env", return_value={}),
        patch.object(scanner, "get_exit_file_path", return_value=tmp_path / "scanner.exit"),
        patch.object(scanner, "sync_repo_main"),
        patch.object(
            scanner, "_query_linux_scanner_scope", return_value=("loaded", "active")
        ) as query,
        patch.object(scanner, "_stop_linux_scanner_scope") as stop,
        patch.object(scanner.subprocess, "Popen", return_value=proc) as popen,
    ):
        assert scanner.spawn_board_scanner(
            "board-a", tmp_path, db_path=database
        ) == proc.pid

    pid_file = scanner._scanner_pid_file_path(tmp_path / "logs", "board-a", database)
    record = scanner._read_scanner_pid_file(pid_file)
    assert record is not None and record.scope_managed and record.pid == proc.pid
    assert record.identity == vars(proc)[scanner._WORKER_IDENTITY_ATTR]
    assert record.identity["pid_namespace"] == [1, 2]
    query.assert_called_once_with(record.job_token)
    stop.assert_not_called()
    assert popen.call_args.args[0] == ["systemd-run"]

    # Restart drops the Popen handle. Procfs may hide PID entries, so only
    # the kernel's PID lookup (or a readable pidfd) is accepted as runner exit.
    scanner._active_scanners.clear()
    runner_visible = False
    poller = MagicMock()
    poller.poll.return_value = [(123, scanner.select.POLLIN | scanner.select.POLLHUP)]
    with (
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "scanner_process_tree_state") as census,
        patch.object(
            scanner.os,
            "pidfd_open",
            create=True,
            return_value=123,
            side_effect=None if remove_by == "reap" else ProcessLookupError,
        ) as open_pidfd,
        patch.object(scanner.select, "poll", return_value=poller),
        patch.object(scanner.os, "close") as close_pidfd,
        patch.object(scanner, "_stop_linux_scanner_scope") as scope_stop,
        patch.object(scanner, "terminate_scanner_process") as process_stop,
        patch.object(scanner, "cleanup_process_artifacts"),
        patch.object(scanner, "_query_linux_scanner_scope") as scope_query,
    ):
        def inactive_scope(token):
            assert token == record.job_token
            open_pidfd.assert_called_once_with(proc.pid)
            if remove_by == "reap":
                poller.register.assert_called_once_with(123, scanner.select.POLLIN)
                poller.poll.assert_called_once_with(0)
                close_pidfd.assert_called_once_with(123)
            return "not-found", "inactive"

        scope_query.side_effect = inactive_scope
        if remove_by == "occupancy":
            assert scanner.get_active_scanner_pids(db_path=database) == {}
        elif remove_by == "reap":
            assert scanner.reap_active_scanners(db_path=database) == 1
        else:
            assert scanner.kill_board_scanner("board-a", db_path=database)

    scope_query.assert_called_once_with(record.job_token)
    census.assert_not_called()
    scope_stop.assert_not_called()
    process_stop.assert_not_called()
    assert not pid_file.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scope_completion_does_not_unlink_replacement_reservation(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )
    proc = MagicMock(pid=616161)
    replacement_token = uuid.uuid4().hex

    def finish_after_replacement(_proc, _token):
        first = scanner._read_scanner_pid_file(pid_file)
        assert first is not None and first.pid == proc.pid
        assert scanner._unlink_scanner_pid_file(pid_file, first)
        replacement = scanner._reserve_scanner_launch(
            pid_file, replacement_token, scope_managed=True
        )
        assert replacement is not None
        return "complete"

    try:
        with (
            patch.object(scanner, "_linux_scanner_scope_platform", return_value=True),
            patch.object(scanner, "_linux_scanner_scope_tools_available", return_value=True),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
            ),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
            patch.object(scanner, "sync_repo_main"),
            patch.object(scanner, "_tag_linux_scanner_scope_process", return_value=True),
            patch.object(
                scanner,
                "capture_scanner_process_identity",
                side_effect=_capture_test_identity,
            ),
            patch.object(
                scanner,
                "_wait_for_linux_scanner_scope",
                side_effect=finish_after_replacement,
            ),
            patch.object(scanner, "release_scanner_process_resources"),
            patch.object(scanner.subprocess, "Popen", return_value=proc),
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) is None

        remaining = scanner._read_scanner_pid_file(pid_file)
        assert remaining is not None
        assert remaining.pid is None
        assert remaining.job_token == replacement_token
        assert remaining.scope_managed
    finally:
        _active_scanners.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_unavailable_user_manager_does_not_reserve_scanner_capacity(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )

    try:
        with (
            patch.object(scanner, "_linux_scanner_scope_platform", return_value=True),
            patch.object(scanner, "_linux_scanner_scope_tools_available", return_value=True),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=False
            ) as manager_available,
            patch.object(
                scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
            ),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
            patch.object(scanner, "sync_repo_main"),
            patch.object(scanner, "_reserve_scanner_launch") as reserve,
            patch.object(scanner.subprocess, "Popen") as popen,
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) is None

        manager_available.assert_called_once()
        reserve.assert_not_called()
        popen.assert_not_called()
        assert not pid_file.exists()
        assert scanner._scanner_registry_key("board-a", database) not in _active_scanners
    finally:
        _active_scanners.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd scanner scopes")
def test_linux_scope_start_error_keeps_reservation_fail_closed(tmp_path, monkeypatch):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )

    try:
        with (
            patch.object(scanner, "_linux_scanner_scope_platform", return_value=True),
            patch.object(scanner, "_linux_scanner_scope_tools_available", return_value=True),
            patch.object(
                scanner, "_linux_scanner_scope_manager_available", return_value=True
            ),
            patch.object(
                scanner, "_linux_scanner_scope_command", return_value=["systemd-run"]
            ),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
            patch.object(scanner, "sync_repo_main"),
            patch.object(
                scanner.subprocess, "Popen", side_effect=OSError("launch uncertain")
            ),
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) is None

        retained = scanner._read_scanner_pid_file(pid_file)
        assert retained is not None
        assert retained.pid is None
        assert retained.job_token is not None
        assert retained.scope_managed
    finally:
        _active_scanners.clear()


def test_windows_scanner_persists_unconfirmed_spawn_child_evidence(
    tmp_path, monkeypatch
):
    _active_scanners.clear()
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    child = MagicMock(pid=818181)
    job_handle = object()
    setattr(child, process_manager._WORKER_JOB_HANDLE_ATTR, job_handle)

    def raise_unconfirmed(*_args, token, db_path, **_kwargs):
        identity = _pid_identity(child.pid, "board-a", db_path, token=token)
        setattr(child, scanner._WORKER_IDENTITY_ATTR, identity)
        setattr(child, process_manager._WORKER_JOB_TOKEN_ATTR, token)
        raise process_manager.WorkerTeardownUnconfirmed(
            "child teardown is unconfirmed",
            pid=child.pid,
            identity=identity,
            db_path=db_path,
            process=child,
        )

    try:
        with (
            patch.object(scanner, "IS_WINDOWS", True),
            patch.object(scanner, "get_hermes_home", return_value=tmp_path),
            patch.object(scanner, "get_active_scanner_pids", return_value={}),
            patch.object(
                scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
            ),
            patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
            patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
            patch.object(scanner, "build_minimal_child_env", return_value={}),
            patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
            patch.object(scanner, "sync_repo_main"),
            patch.object(scanner, "_spawn_windows_job_process", side_effect=raise_unconfirmed),
        ):
            assert scanner.spawn_board_scanner(
                "board-a", tmp_path, db_path=database
            ) is None

        pid_file = scanner._scanner_pid_file_path(
            tmp_path / "logs", "board-a", database
        )
        record = scanner._read_scanner_pid_file(pid_file)
        assert record is not None
        assert record.pid == child.pid
        assert record.job_token == getattr(
            child, process_manager._WORKER_JOB_TOKEN_ATTR
        )
        assert record.identity == vars(child)[scanner._WORKER_IDENTITY_ATTR]
        assert _active_scanners[
            scanner._scanner_registry_key("board-a", database)
        ] is child
        assert getattr(child, process_manager._WORKER_JOB_HANDLE_ATTR) is job_handle
    finally:
        _active_scanners.clear()
def test_unidentified_windows_scanner_reaper_uses_local_job_token_after_file_removal(
    tmp_path, monkeypatch
):
    pid = 828282
    token = uuid.uuid4().hex
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "windows-board", database
    )
    proc = MagicMock(pid=pid)
    proc.poll.return_value = 0
    setattr(proc, process_manager._WORKER_JOB_TOKEN_ATTR, token)
    setattr(proc, process_manager._WORKER_JOB_HANDLE_ATTR, object())
    registry_key = scanner._scanner_registry_key("windows-board", database)
    registry = {registry_key: proc}
    monkeypatch.setattr(scanner, "_active_scanners", registry)
    scanner._write_scanner_pid_file(pid_file, pid, job_token=token)

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "_scanner_windows_job_tree_active", return_value=False),
        patch.object(scanner, "release_scanner_process_resources", return_value=True) as release,
        patch.object(scanner, "cleanup_process_artifacts"),
        patch.object(scanner, "get_process_exit_code", return_value=(True, 0)),
    ):
        # The disk-only read cannot infer root exit, but the retained local Popen
        # wait handle proves it after the Job has become empty.
        assert scanner.get_active_scanner_pids(db_path=database) == {}
        assert pid_file.exists()
        pid_file.unlink()
        assert scanner.get_active_scanner_pids(db_path=database) == {}
        assert scanner.reap_active_scanners(db_path=database) == 1

    release.assert_called_once_with(
        proc, job_token=token, db_path=database.resolve()
    )
    assert registry == {}


def test_windows_boot_identity_failure_releases_no_child_reservation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )
    monkeypatch.setattr(scanner, "_active_scanners", {})

    with (
        patch.object(scanner, "IS_WINDOWS", True),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            scanner, "get_scanner_cron_config", return_value={"scan_on_idle": True}
        ),
        patch.object(scanner, "resolve_hermes_bin", return_value="hermes"),
        patch.object(scanner, "is_unattended_approvals_enabled", return_value=False),
        patch.object(scanner, "build_minimal_child_env", return_value={}),
        patch.object(scanner, "build_shell_wrapper", return_value=["scanner"]),
        patch.object(scanner, "sync_repo_main"),
        patch.object(
            scanner,
            "_spawn_windows_job_process",
            side_effect=OSError("Could not capture Windows boot identity"),
        ) as spawn,
    ):
        assert scanner.spawn_board_scanner(
            "board-a", tmp_path, db_path=database
        ) is None

    spawn.assert_called_once()
    assert not pid_file.exists()


def test_spawn_board_scanner_rejects_uncontained_platform_before_reservation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", "")
    database = tmp_path / "shared.sqlite"
    pid_file = scanner._scanner_pid_file_path(
        tmp_path / "logs", "board-a", database
    )

    with (
        patch.object(scanner, "IS_WINDOWS", False),
        patch.object(scanner, "_linux_scanner_scope_platform", return_value=False),
        patch.object(scanner, "get_hermes_home", return_value=tmp_path),
        patch.object(scanner.subprocess, "Popen") as spawn,
    ):
        assert not scanner._scanner_containment_platform_supported()
        assert scanner.spawn_board_scanner(
            "board-a", tmp_path, db_path=database
        ) is None

    spawn.assert_not_called()
    assert not pid_file.exists()
