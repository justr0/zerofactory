"""Unit tests for dispatcher/scheduler.py: dispatch cycle, concurrency flock, dependency unblocking, and WIP limits."""

import errno
import hashlib
import json
import os
import signal
import sqlite3
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import count
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import fcntl
from dispatcher.scheduler import _review_poll_snapshot, run_dispatch_cycle


_TASK_COLS = "(id, title, description, status, assignee, priority, metadata, skills, workspace_kind, workspace_path, branch_name, board_slug, tenant, pr_url, updated_at, created_at)"
_SPAWN_FAILURE_KEYS = {
    "spawn_failure_retries",
    "last_spawn_failure",
    "spawn_failure_origin",
}
_SPAWN_RETRY_KEYS = _SPAWN_FAILURE_KEYS - {"last_spawn_failure"}


def _init_test_db(db_path: Path):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT,
                description TEXT,
                status TEXT DEFAULT 'todo',
                assignee TEXT,
                priority TEXT DEFAULT 'P1',
                metadata TEXT,
                skills TEXT,
                workspace_kind TEXT,
                workspace_path TEXT,
                branch_name TEXT,
                board_slug TEXT,
                tenant TEXT,
                pr_url TEXT,
                updated_at INTEGER,
                created_at INTEGER,
                repo_alias TEXT DEFAULT NULL,
                tags TEXT DEFAULT NULL,
                worker_pid INTEGER DEFAULT NULL,
                started_at INTEGER DEFAULT NULL,
                blocked_reason TEXT DEFAULT NULL
            );

            CREATE TABLE task_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_id TEXT,
                child_id TEXT,
                link_type TEXT,
                created_at INTEGER
            );

            CREATE TABLE task_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                actor TEXT,
                action TEXT,
                details TEXT,
                created_at INTEGER
            );

            CREATE TABLE task_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                author TEXT,
                body TEXT,
                created_at INTEGER
            );

            CREATE TABLE boards (
                slug TEXT PRIMARY KEY,
                name TEXT,
                description TEXT,
                max_concurrent_running INTEGER DEFAULT 1,
                created_at INTEGER,
                updated_at INTEGER
            );

            CREATE TABLE board_repositories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                board_slug TEXT NOT NULL,
                repo_alias TEXT NOT NULL,
                git_url TEXT NOT NULL,
                target_branch TEXT NOT NULL DEFAULT 'main',
                additional_reviewer_usernames TEXT NOT NULL DEFAULT '[]',
                created_at INTEGER,
                updated_at INTEGER
            );

            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at INTEGER
            );
            """
        )


_TEST_WORKER_PIDS = count(700_000)


def _spawn_registered_test_worker(
    task_id: str, *args, metadata=None, db_path=None, **kwargs
):
    """Simulate a successful spawn with a DB-owned registered process handle."""
    from dispatcher.process_manager import _register_active_worker

    database = Path(db_path).expanduser().resolve()
    pid = next(_TEST_WORKER_PIDS)
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    proc._zerofactory_worker_execution_id = json.loads(metadata or "{}").get(
        "worker_execution_id"
    )
    identity = {
        "version": 2,
        "db_path": str(database),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": "test-boot",
        "token": f"{pid:032x}",
        "pid_namespace": [1, 2],
    }
    assert _register_active_worker(task_id, proc, database, identity=identity)
    return pid, None


def _task_quarantine_keys(scheduler, db_path: Path, task_id: str):
    db_identity = scheduler._database_identity(db_path)
    return [
        key
        for key in scheduler._superseded_worker_quarantine
        if len(key) == 3 and key[:2] == (db_identity, task_id)
    ]


def _clear_task_quarantine(scheduler, db_path: Path, task_id: str) -> None:
    for key in _task_quarantine_keys(scheduler, db_path, task_id):
        scheduler._superseded_worker_quarantine.pop(key, None)


def _only_task_quarantine_key(scheduler, db_path: Path, task_id: str):
    keys = _task_quarantine_keys(scheduler, db_path, task_id)
    assert len(keys) == 1
    return keys[0]


def _task_workspace(root: Path, task_id: str) -> Path:
    workspace = root / "b1" / "worktrees" / task_id / "repo"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _publish_test_checkout(
    workspace: Path, cursor, task_id: str, *_args, **_kwargs
) -> str:
    cursor.execute(
        "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, branch_name = ? WHERE id = ?",
        (str(workspace), f"task/{task_id}", task_id),
    )
    cursor.connection.commit()
    return str(workspace)


def _dispatch_context(db_path: Path, root: Path, spawn: MagicMock, **env: str):
    import dispatcher

    stack = ExitStack()
    for target, name in (
        (dispatcher, "reap_active_workers"),
        (dispatcher, "reap_active_scanners"),
        (dispatcher, "clean_stale_git_locks"),
    ):
        stack.enter_context(patch.object(target, name, return_value=0))
    stack.enter_context(
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=root / "dispatcher.lock",
        )
    )
    stack.enter_context(patch.object(dispatcher, "spawn_agent_worker", spawn))
    child_env = {
        "ZEROFACTORY_SKIP_GIT": "1",
        "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
        "ZEROFACTORY_MAX_WORKER_RETRIES": "3",
        "ZEROFACTORY_DB": str(db_path),
        "ZEROFACTORY_SKIP_DISPATCHER": "1",
        **env,
    }
    stack.enter_context(patch.dict(os.environ, child_env))
    return stack


def _run_dispatch_cycles(db_path: Path, count: int) -> None:
    for _ in range(count):
        result = run_dispatch_cycle(db_path)
        assert result["ok"] and not result.get("skipped"), result


def _read_task(db_path: Path, task_id: str) -> dict:
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        )


def _read_worker_prompt(db_path: Path, task_id: str, hermes_home: Path) -> str:
    meta = json.loads(_read_task(db_path, task_id)["metadata"])
    token = meta["worker_process_identity"]["token"]
    return (hermes_home / "logs" / f"worker_{task_id}.{token}.prompt").read_text(
        encoding="utf-8"
    )


def _insert_task(db_path: Path, **fields):
    row = {
        "description": "",
        "priority": "P0",
        "metadata": "{}",
        "skills": "[]",
        "workspace_kind": "",
        "workspace_path": "",
        "branch_name": "",
        "board_slug": "b1",
        "tenant": "",
        "pr_url": "",
        **fields,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"INSERT INTO tasks ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups required")
@pytest.mark.parametrize(
    "with_pr, column_only", [(False, False), (True, False), (False, True)]
)
def test_dispatch_skips_recovered_task_while_worker_group_is_alive(
    tmp_path: Path, with_pr, column_only
):
    """A recovered todo row waits for its previous live worker to exit."""
    db_path = tmp_path / "live-worker.db"
    _init_test_db(db_path)
    worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    now = int(time.time())
    _insert_task(
        db_path,
        id="t-recovered-live-worker",
        title="Recovered task",
        status="todo",
        assignee="zf-builder",
        pr_url="https://github.com/example/local/pull/7" if with_pr else "",
        worker_pid=worker.pid,
        started_at=now,
        metadata=json.dumps(
            {
                **({} if column_only else {"worker_pid": worker.pid}),
                "worker_execution_id": "old-execution",
                "last_recovered_at": now,
                "sessions": [{"session_id": "old-session", "status": "ongoing"}],
            }
        ),
        updated_at=now,
        created_at=now,
    )
    spawn = MagicMock(return_value=(8182, "new-session"))

    try:
        with (
            patch("dispatcher.scheduler._resolve_task_repo") as resolve_repo,
            patch("dispatcher.process_manager.os.killpg", wraps=os.killpg) as killpg,
            _dispatch_context(
                db_path, tmp_path, spawn, ZEROFACTORY_SKIP_GIT="" if with_pr else "1"
            ),
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
        spawn.assert_not_called()
        resolve_repo.assert_not_called()
        killpg.assert_called_once_with(worker.pid, 0)
        assert worker.poll() is None
        row = _read_task(db_path, "t-recovered-live-worker")
        assert row["status"] == "todo"
        assert row["worker_pid"] == worker.pid
        assert json.loads(row["metadata"]).get("worker_pid") == (
            None if column_only else worker.pid
        )
    finally:
        if worker.poll() is None:
            worker.terminate()
            worker.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups required")
def test_dispatch_retains_handle_until_remaining_group_member_exits(tmp_path: Path):
    """Recover wins during the reaper probe and preserves the surviving group."""
    from dashboard.models import TaskRecoverRequest
    from dashboard.routes.tasks import recover_task
    from dispatcher import reaper
    from dispatcher.config import _active_workers

    db_path = tmp_path / "descendant-worker.db"
    _init_test_db(db_path)
    task_id = "t-descendant-worker"
    now = int(time.time())
    _insert_task(
        db_path,
        id=task_id,
        title="Recovered task",
        status="running",
        assignee="zf-builder",
        metadata='{"sessions":[{"session_id":"old-session","status":"ongoing"}]}',
        updated_at=now,
        created_at=now,
    )
    spawn = MagicMock(return_value=(8187, "new-session"))

    # Keep both group members as direct children so the test can reap the last
    # member itself, even on hosts whose PID 1 does not reap orphaned zombies.
    command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, process_group=0) as worker:
        assert worker.stdin is not None
        with (
            subprocess.Popen(
                command, stdin=subprocess.PIPE, process_group=worker.pid
            ) as member,
            patch.dict(_active_workers, {task_id: worker}),
            patch("dispatcher.process_manager.os.killpg", wraps=os.killpg) as killpg,
            _dispatch_context(db_path, tmp_path, spawn),
        ):
            assert member.stdin is not None
            worker.stdin.close()
            # This case exercises retention of the handle, not reaping the leader.
            assert worker.wait(timeout=5) == 0

            def recover_during_probe(*_args):
                assert (
                    recover_task(task_id, TaskRecoverRequest(actor="user"))["status"]
                    == "todo"
                )
                return worker.returncode, None

            with (
                closing(sqlite3.connect(db_path)) as conn,
                patch.object(
                    reaper, "_probe_worker", side_effect=recover_during_probe
                ) as probe,
                patch.object(
                    reaper, "_worker_process_identity", return_value={"pid": worker.pid}
                ),
                patch("dispatcher.terminate_worker_process") as terminate,
            ):
                conn.row_factory = sqlite3.Row
                assert (
                    reaper.reap_active_workers(conn.cursor(), now, db_path=db_path) == 0
                )
                probe.assert_called_once()
                terminate.assert_not_called()
            assert member.poll() is None
            for cycle in (1, 2):
                assert run_dispatch_cycle(db_path)["ok"] is True
                spawn.assert_not_called()
                assert _active_workers[task_id] is worker
                assert killpg.call_args_list == [((worker.pid, 0),)] * cycle

            member.stdin.close()
            assert member.wait(timeout=5) == 0
            assert run_dispatch_cycle(db_path)["ok"] is True
            spawn.assert_called_once()
            assert task_id not in _active_workers
            assert killpg.call_args_list == [((worker.pid, 0),)] * 3


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups required")
def test_dispatch_preserves_conflicting_worker_evidence(tmp_path: Path):
    """Both the stale handle and the recorded group must be gone before takeover."""
    from dispatcher.config import _active_workers

    db_path = tmp_path / "mismatched-worker.db"
    _init_test_db(db_path)
    stale_handle = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    current_worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    task_id = "t-mismatched-worker"
    stale_handle._zerofactory_worker_db_path = str(db_path)
    now = int(time.time())
    _insert_task(
        db_path,
        id=task_id,
        title="Recovered task",
        status="todo",
        assignee="zf-builder",
        worker_pid=current_worker.pid,
        metadata=json.dumps(
            {
                "worker_pid": current_worker.pid,
                "sessions": [{"session_id": "old-session", "status": "ongoing"}],
            }
        ),
        updated_at=now,
        created_at=now,
    )
    spawn = MagicMock(return_value=(8185, "new-session"))

    try:
        with (
            patch.dict(_active_workers, {task_id: stale_handle}),
            patch("dispatcher.process_manager.os.killpg", wraps=os.killpg) as killpg,
            _dispatch_context(db_path, tmp_path, spawn),
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert _active_workers[task_id] is stale_handle
            spawn.assert_not_called()
            stale_handle.terminate()
            assert run_dispatch_cycle(db_path)["ok"] is True
            stale_handle.wait(timeout=5)
            assert run_dispatch_cycle(db_path)["ok"] is True
            spawn.assert_not_called()
            assert current_worker.poll() is None
            current_worker.terminate()
            current_worker.wait(timeout=5)
            assert run_dispatch_cycle(db_path)["ok"] is True
            spawn.assert_called_once()
            assert task_id not in _active_workers
            assert all(call.args[1] == 0 for call in killpg.call_args_list)
    finally:
        for worker in (stale_handle, current_worker):
            if worker.poll() is None:
                worker.terminate()
            worker.wait(timeout=5)


def test_dispatch_refuses_unsafe_persisted_worker_pid(tmp_path: Path):
    """An unsafe persisted PID fails closed and is never passed to killpg."""
    db_path = tmp_path / "unsafe-worker.db"
    _init_test_db(db_path)
    task_id = "t-unsafe-worker"
    now = int(time.time())
    _insert_task(
        db_path,
        id=task_id,
        title="Recovered task",
        status="todo",
        assignee="zf-builder",
        worker_pid=1,
        metadata=json.dumps(
            {"sessions": [{"session_id": "old-session", "status": "ongoing"}]}
        ),
        updated_at=now,
        created_at=now,
    )
    spawn = MagicMock(return_value=(8186, "new-session"))

    with (
        patch("dispatcher.process_manager.os.killpg", create=True) as mock_killpg,
        _dispatch_context(db_path, tmp_path, spawn),
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    spawn.assert_not_called()
    mock_killpg.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups required")
def test_dispatch_reaps_dead_previous_worker_before_redispatch(tmp_path: Path):
    """A dead recovered worker's session is ended before the new spawn."""
    db_path = tmp_path / "dead-worker.db"
    _init_test_db(db_path)
    previous_worker = subprocess.Popen(
        [sys.executable, "-c", "pass"], start_new_session=True
    )
    old_pid = previous_worker.pid
    assert previous_worker.wait(timeout=5) == 0
    now = int(time.time())
    _insert_task(
        db_path,
        id="t-recovered-dead-worker",
        title="Recovered task",
        status="todo",
        assignee="zf-builder",
        worker_pid=old_pid,
        started_at=now - 10,
        metadata=json.dumps(
            {
                "worker_pid": old_pid,
                "worker_execution_id": "old-execution",
                "session_id": "old-session",
                "started_at": now - 10,
                "sessions": [
                    {
                        "session_id": "old-session",
                        "status": "ongoing",
                        "started_at": now - 10,
                    }
                ],
            }
        ),
        updated_at=now - 10,
        created_at=now - 10,
    )
    spawn = MagicMock(return_value=(8181, "new-session"))

    with _dispatch_context(db_path, tmp_path, spawn):
        assert run_dispatch_cycle(db_path)["ok"] is True

    row = _read_task(db_path, "t-recovered-dead-worker")
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["worker_pid"] == 8181
    assert metadata["sessions"][0]["status"] == "lost"
    assert metadata["sessions"][1]["session_id"] == "new-session"
    assert metadata["sessions"][1]["status"] == "ongoing"
    assert metadata["worker_execution_id"] != "old-execution"
    spawn.assert_called_once()


def _insert_packaging_task(db_path, task_id, title, meta, **fields):
    _insert_task(
        db_path,
        id=task_id,
        title=title,
        status="running",
        assignee="zf-builder",
        metadata=json.dumps(meta),
        **fields,
    )


def _task_activity(conn, task_id):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT actor, action, details, created_at FROM task_activity "
            "WHERE task_id = ? ORDER BY id",
            (task_id,),
        )
    ]


def _mock_packaging_git(*, conflicts=None, precommit=(True, "", 0), **patches):
    import dispatcher

    return patch.multiple(
        dispatcher,
        clean_stale_git_locks=MagicMock(),
        get_git_dir=MagicMock(return_value=None),
        get_status_files=MagicMock(return_value=([], [])),
        check_unresolved_conflicts_safe=(
            conflicts
            if conflicts is not None
            else MagicMock(return_value=(True, [], ""))
        ),
        run_deterministic_precommit=MagicMock(return_value=precommit),
        run_deterministic_slop_gate=MagicMock(return_value=(True, "", 0)),
        **patches,
    )


def _package_test_task(cursor, row, meta, repo_path, db_path, now, *, board_slug=None):
    from dispatcher.scheduler import _package_and_open_pr

    return _package_and_open_pr(
        cursor.connection,
        cursor,
        row,
        meta,
        row["workspace_path"],
        repo_path,
        board_slug,
        None,
        db_path,
        now,
    )


@pytest.mark.parametrize("scenario", ["facade", "evict", "repoint", "start"])
def test_qualified_dispatch_lifecycle(
    tmp_path: Path,
    git_repo: Path,
    dir_link,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
):
    bound, alternate = tmp_path / "bound", tmp_path / "alternate"
    bound.mkdir()
    alternate.mkdir()
    db_path, alternate_db = bound / "zerofactory.db", alternate / "zerofactory.db"
    _init_test_db(alternate_db)
    if scenario != "start":
        _init_test_db(db_path)
    if scenario == "facade":
        for database, branch in ((db_path, "release"), (alternate_db, "other")):
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute(
                    "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) "
                    "VALUES ('b1', 'primary', 'primary', 'main'), "
                    "('b1', 'release-repo', 'release-repo', ?)",
                    (branch,),
                )
    pr = "https://github.com/example/local/pull/7"
    task_times = dict(updated_at=1, created_at=1)
    if scenario in ("evict", "repoint"):
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("INSERT INTO boards (slug) VALUES ('local')")
            conn.execute(
                "INSERT INTO board_repositories (board_slug, repo_alias, git_url) VALUES ('local', 'local', ?)",
                (str(git_repo.resolve()),),
            )
        held = dict(title="Held review", status="blocked", assignee="human")
        metadata = '{"operator_pr_hold": true, "terminal_pr_cleanup": false}'
        held.update(board_slug="local", repo_alias="local", pr_url=pr)
        _insert_task(db_path, id="review", metadata=metadata, **held, **task_times)
    if scenario != "evict":
        orphan_db = db_path if scenario == "facade" else alternate_db
        review = dict(title="Orphaned review", status="running", assignee="zf-reviewer")
        _insert_task(orphan_db, id="review", **review, **task_times)
    for key in (
        "ZEROFACTORY_DB",
        "ZEROFACTORY_LOCK_PATH",
        "ZEROFACTORY_SKIP_GIT",
        "ZEROFACTORY_SKIP_DISPATCHER",
        "ZEROFACTORY_DISABLE_DISPATCHER",
        "ZEROFACTORY_IDLE_SCAN",
        "_HERMES_CRON_EXTERNAL_WORKER",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(alternate))
    launch = bound
    if scenario in ("repoint", "start"):
        launch = tmp_path / "profiles" / "ops"
        launch.parent.mkdir()
        dir_link(bound, launch)
        dir_link(alternate, launch.with_name("next"))
        # The DB override reaches the profile without a lexical home prefix.
        db_alias = tmp_path / "db-link"
        dir_link(launch, db_alias)
        monkeypatch.setenv("ZEROFACTORY_DB", str(db_alias / db_path.name))
        alternate_before = alternate_db.read_bytes()
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(launch / "workspaces"))
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent("""\
                import json
                import os
                import sqlite3
                import subprocess
                import sys
                from contextlib import suppress
                from contextvars import ContextVar
                from functools import cache, partial
                from importlib import import_module, reload
                from importlib.util import module_from_spec, spec_from_file_location
                from pathlib import Path
                from queue import Queue
                from runpy import run_path
                from threading import Event
                from types import ModuleType, SimpleNamespace
                from unittest.mock import patch

                from fastapi import FastAPI
                from fastapi.testclient import TestClient

                root, bound, launch, repo = map(Path, sys.argv[1:5])
                scenario, pr = sys.argv[5:]
                prefix = "installed_zerofactory"
                db = bound / "zerofactory.db"
                home = ContextVar("hermes_home", default=None)
                home.set(str(launch))
                constants = ModuleType("hermes_constants")
                constants.get_hermes_home_override = home.get
                constants.get_hermes_home = lambda: Path(home.get() or os.environ["HERMES_HOME"])
                cached_key = cache(lambda path: os.path.normcase(str(path.resolve())))
                constants.hermes_home_key = lambda: cached_key(constants.get_hermes_home())
                sys.modules[constants.__name__] = constants

                def mount():
                    api = run_path(str(root / "dashboard/plugin_api.py"))
                    package = api["trigger_dispatch"].__module__.split(".", 1)[0]
                    return api["router"], import_module(f"{package}.dashboard.pipeline_status").pm

                def evict_cli():
                    for name in tuple(sys.modules):
                        if name == prefix or name.startswith(prefix + "."):
                            del sys.modules[name]

                scheduler_name = f"{prefix}.dispatcher.scheduler"
                if scenario == "facade":
                    pkg = sys.modules[prefix] = ModuleType(prefix)
                    pkg.__path__ = [str(root)]
                    sys.modules["dispatcher"] = ModuleType("dispatcher")
                    sys.modules["paths"] = ModuleType("paths")
                    sys.modules["settings"] = ModuleType("settings")
                    sys.path.insert(0, str(root))
                    flat_wincompat = import_module("zf_wincompat")
                    sys.path.pop(0)
                    cycle = import_module(scheduler_name).run_dispatch_cycle
                    dispatcher = reload(import_module(f"{prefix}.dispatcher"))
                    worker = import_module(f"{prefix}.dispatcher.worker_spawner")
                    # These helpers can be imported as flat modules by standalone
                    # entry points before Hermes loads the qualified plugin.
                    owned_wincompat = import_module(f"{prefix}.zf_wincompat")
                    manager = import_module(f"{prefix}.dispatcher.process_manager")
                    scanner = import_module(f"{prefix}.dispatcher.scanner")
                    assert owned_wincompat is not flat_wincompat
                    assert manager._win_pid_alive is owned_wincompat.is_pid_alive
                    assert manager._win_flock is owned_wincompat.flock
                    for module in (scanner, worker):
                        assert module.detached_popen_kwargs is owned_wincompat.detached_popen_kwargs
                        assert module.resolve_hermes_bin is owned_wincompat.resolve_hermes_bin
                    if os.name == "nt":
                        scheduler = import_module(scheduler_name)
                        assert dispatcher.fcntl is scheduler.fcntl is scanner.fcntl is owned_wincompat
                        assert manager._marker_flock is owned_wincompat.flock
                    worker.worker_identity_capture_supported = lambda: True
                    dispatcher.digest_board_memories_context = lambda *args, **kwargs: ""
                    os.environ["ZEROFACTORY_SKIP_GIT"] = "1"

                    ambient_db = str(Path(os.environ["HERMES_HOME"]) / db.name)
                    with (
                        patch.dict(os.environ, ZEROFACTORY_DB=ambient_db, ZEROFACTORY_SKIP_WORKER_SPAWN=""),
                        patch.object(dispatcher, "digest_reviewer_git_context",
                                     side_effect=SystemExit) as digest,
                        patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")),
                        suppress(SystemExit),
                    ):
                        dispatcher.spawn_agent_worker(
                            "review", "Orphaned review", "", "P0", "zf-reviewer",
                            None, None, board_slug="b1", repo_alias="release-repo", db_path=db,
                        )
                    assert digest.call_args.kwargs["target_branch"] == "release"

                    evict_cli()
                    sys.modules[dispatcher.__name__] = ModuleType(dispatcher.__name__)
                    os.environ["ZEROFACTORY_SPAWN_GRACE_SECONDS"] = "9999999999"
                    dispatcher.get_spawn_grace_seconds = lambda: 5
                    assert cycle()["reaped"] == 1
                    sys.exit()

                polls = Queue()
                tick_finished, release = Event(), Event()
                generations = []

                def load_scheduler():
                    spec = spec_from_file_location(prefix, root / "__init__.py")
                    plugin = sys.modules[prefix] = module_from_spec(spec)
                    spec.loader.exec_module(plugin)
                    scheduler = import_module(scheduler_name)
                    select_cycle = scheduler._background_cycle

                    def select():
                        cycle = select_cycle()
                        generations.append(sys.modules[cycle.__module__])

                        def tick():
                            result = cycle()
                            tick_finished.set()
                            assert release.wait(5)
                            return result

                        return tick

                    scheduler._background_cycle = select
                    scheduler.DISPATCH_INTERVAL_SECONDS = 0.01
                    return scheduler

                def repoint(home_path, *, matches):
                    assert matches(home_path)
                    launch.rename(launch.with_name("previous"))
                    launch.with_name("next").rename(launch)
                    assert Path(os.environ["ZEROFACTORY_DB"]).resolve() == Path(os.environ["HERMES_HOME"]).resolve() / db.name
                    return True

                scheduler = load_scheduler()
                if scenario == "start":
                    with patch.object(scheduler, "_runtime_home_matches",
                                      partial(repoint, matches=scheduler._runtime_home_matches)):
                        assert scheduler.start_background_dispatcher(before_start=sys.modules[prefix]._prepare_dispatcher)
                    release.set()
                    scheduler.stop_background_dispatcher()
                    assert db.is_file()
                    sys.exit()

                def run(args, real_run=subprocess.run, **kwargs):
                    if args[0] != "gh":
                        return real_run(args, **kwargs)
                    assert args[1:4] == ["pr", "view", pr], args
                    if scenario == "repoint":
                        generation = generations[0]
                        workspaces = bound.resolve() / "workspaces"
                        base, _ = generation._task_worktree_boundary("local", "review", repo)
                        assert base == workspaces / "local" / "worktrees"
                        spawner = import_module(f"{generation.__package__}.worker_spawner")
                        child = spawner.build_minimal_child_env()
                        assert (child["ZEROFACTORY_DB"], child["ZEROFACTORY_WORKSPACES_DIR"]) == (str(db.resolve()), str(workspaces))
                    polls.put((prefix in sys.modules, home.get(), Path(kwargs["cwd"])))
                    return subprocess.CompletedProcess(args, 0, json.dumps({"state": "OPEN", "url": pr}), "")

                with patch.object(subprocess, "run", run):
                    try:
                        assert scheduler.start_background_dispatcher()
                        assert polls.get(timeout=5) == (True, str(launch), repo)
                        assert tick_finished.wait(5)
                        if scenario == "repoint":
                            (thread,) = scheduler.live_dispatcher_threads()
                            mount()
                            assert scheduler.dispatcher_owned_elsewhere()
                            generation = generations[0]
                            (bound / "zerofactory_dispatcher.lock").unlink()
                            with patch.object(generation, "_runtime_home_matches",
                                              partial(repoint, matches=generation._runtime_home_matches)):
                                assert generation.run_dispatch_cycle()["ok"]
                            assert polls.get_nowait() == (True, str(launch), repo)
                            assert constants.hermes_home_key() == os.path.normcase(str(bound.resolve()))
                            proc = SimpleNamespace(pid=12345)
                            worker = import_module(f"{generation.__package__}.process_manager")
                            assert worker._register_active_worker("review", proc, db)
                            release.set()
                            thread.join(5)
                            assert not thread.is_alive(), "loop survived the profile move"
                            router, mounted_pm = mount()
                            evict_cli()
                            assert not load_scheduler().start_background_dispatcher()
                            assert not import_module(f"{mounted_pm.__package__}.scheduler").start_background_dispatcher()
                            with TestClient(FastAPI(routes=router.routes)) as client:
                                for path in ("/dispatch/start", "/cron/zero-factory-task-queue-check/run", "/dispatch/run"):
                                    response = client.post(path)
                                    assert response.status_code == 409
                                    assert response.json() == {
                                        "detail": "Hermes home changed; restart the process before dispatching."
                                    }
                            assert mounted_pm._runtime_state is worker._runtime_state
                            assert mounted_pm._active_workers.get("review") is proc
                            home.set(str(bound))
                            assert not scheduler.dispatcher_owned_elsewhere()
                            home.set(None)  # Control: the ambient profile has a different lexical key.
                            with patch.dict(os.environ, ZEROFACTORY_DB=str(db)):
                                assert mount()[1]._active_workers.get("review") is None
                        else:
                            evict_cli()
                            release.set()
                            assert polls.get(timeout=5) == (False, str(launch), repo)
                            assert scheduler.stop_background_dispatcher()
                            polls = Queue()
                            # Restart must poll with new code, not the retired generation.
                            generations[0].run_dispatch_cycle = lambda: polls.put("stale cycle")
                            assert load_scheduler().start_background_dispatcher()
                            assert polls.get(timeout=5) == (True, str(launch), repo)
                    finally:
                        release.set()
                        scheduler.stop_background_dispatcher()
                """),
            *map(str, (Path(__file__).resolve().parents[3], bound, launch, git_repo)),
            scenario,
            pr,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lock_suffix = ".owner" if scenario == "start" else ""
    assert (bound / f"zerofactory_dispatcher.lock{lock_suffix}").is_file()
    if scenario == "facade":
        review = _read_task(db_path, "review")
        assert (review["status"], review["assignee"], review["worker_pid"]) == (
            "todo",
            "zf-reviewer",
            None,
        )
        with closing(sqlite3.connect(db_path)) as conn:
            actions = [action for _, action, _, _ in _task_activity(conn, "review")]
        assert "worker_recovered" in actions
    elif scenario in ("repoint", "start"):
        assert set(alternate.glob("zerofactory*")) == {alternate_db}
        assert alternate_db.read_bytes() == alternate_before


def test_run_dispatch_cycle_concurrent_flock_skipped(tmp_path: Path):
    """When cross-process lock is already held, cycle skips with concurrent_cycle_active."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    lock_file = tmp_path / "dispatcher.lock"

    # Hold exclusive flock in this process
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        import dispatcher

        with patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=lock_file
        ):
            res = run_dispatch_cycle(db_path)
            assert res["ok"] is True
            assert res.get("skipped") is True
            assert res.get("reason") == "concurrent_cycle_active"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.parametrize("reject_unblock_activity", [False, True])
@pytest.mark.parametrize("abandoned_fence", [False, True])
def test_run_dispatch_cycle_unblocks_prerequisite_dependencies(
    tmp_path: Path,
    reject_unblock_activity: bool,
    abandoned_fence: bool,
):
    """Task blocked on parent task is automatically unblocked when parent is done."""
    from dispatcher.scheduler import _review_checkout_fence, _review_poll_snapshot

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    common = {"assignee": "zf-builder", "updated_at": 1000, "created_at": 1000}
    _insert_task(db_path, id="parent-1", title="Parent", status="blocked", **common)
    _insert_task(
        db_path,
        id="child-1",
        title="Child",
        status="blocked",
        blocked_reason="Waiting for parent",
        metadata=json.dumps({"blocked_reason": "Waiting for parent"}),
        pr_url="https://github.com/foo/bar/pull/17",
        **common,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES ('parent-1', 'child-1', 'blocks', ?)",
            (1000,),
        )
        if reject_unblock_activity:
            conn.execute(
                "CREATE TRIGGER reject_unblock BEFORE INSERT ON task_activity "
                "WHEN NEW.action = 'unblock' BEGIN SELECT RAISE(ABORT, 'unblock rejected'); END"
            )
        conn.commit()
        if abandoned_fence:
            with _review_checkout_fence(
                conn,
                "child-1",
                db_path,
                _review_poll_snapshot(_read_task(db_path, "child-1")),
            ) as fd:
                assert fd is not None
            conn.execute("INSERT INTO zf_checkout_fences VALUES ('child-1')")
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'parent-1'")

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is not reject_unblock_activity
        if not reject_unblock_activity:
            assert res["unblocked"] == 1

    child = _read_task(db_path, "child-1")
    with sqlite3.connect(db_path) as conn:
        if abandoned_fence:
            assert not conn.execute("SELECT 1 FROM zf_checkout_fences").fetchone()
        actions = [action for _, action, _, _ in _task_activity(conn, "child-1")]
    if reject_unblock_activity:
        assert child["status"] == "blocked"
        assert child["blocked_reason"] == "Waiting for parent"
        assert json.loads(child["metadata"])["blocked_reason"] == "Waiting for parent"
        assert not actions
        return
    assert actions[:2] == ["status_change", "unblock"]
    # Either unblocked to 'todo' or promoted to 'running'
    assert child["status"] in ("todo", "running")
    assert child["blocked_reason"] is None
    assert "blocked_reason" not in json.loads(child["metadata"])


def test_run_dispatch_cycle_defers_todo_with_unfinished_blocking_parent(
    tmp_path: Path,
):
    """Todo tasks wait for every blocking parent, but not relates_to parents."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES ('b1', 'Board 1', 10)"
        )
        for task_id, status in (
            ("parent-done", "done"),
            ("parent-unfinished", "todo"),
        ):
            conn.execute(
                "INSERT INTO tasks "
                + _TASK_COLS
                + " VALUES (?, ?, '', ?, 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
                (task_id, task_id, status, now, now),
            )
        for task_id in ("child-blocked", "child-relates"):
            conn.execute(
                "INSERT INTO tasks "
                + _TASK_COLS
                + " VALUES (?, ?, '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
                (task_id, task_id, now, now),
            )
        conn.executemany(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES (?, ?, ?, ?)",
            (
                ("parent-done", "child-blocked", "blocks", now),
                ("parent-unfinished", "child-blocked", "blocks", now),
                ("parent-unfinished", "child-relates", "relates_to", now),
            ),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.dict(dispatcher.config._active_workers),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=_spawn_registered_test_worker
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    with sqlite3.connect(str(db_path)) as conn:
        statuses = dict(conn.execute("SELECT id, status FROM tasks"))
    assert statuses["child-blocked"] == "todo"
    assert statuses["child-relates"] == "running"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'parent-unfinished'")
        conn.commit()
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.dict(dispatcher.config._active_workers),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=_spawn_registered_test_worker
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    with sqlite3.connect(str(db_path)) as conn:
        child_status = conn.execute(
            "SELECT status FROM tasks WHERE id = 'child-blocked'"
        ).fetchone()[0]
    assert child_status == "running"


def test_run_dispatch_cycle_does_not_claim_task_if_blocker_is_added_during_setup(
    tmp_path: Path,
):
    """A hard dependency added during setup prevents the atomic task claim."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        for task_id, status in (("parent", "blocked"), ("child", "todo")):
            conn.execute(
                "INSERT INTO tasks "
                + _TASK_COLS
                + " VALUES (?, ?, '', ?, 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
                (task_id, task_id, status, now, now),
            )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def add_blocking_dependency_during_setup(cursor, task_id, *_args, **_kwargs):
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
                "VALUES ('parent', 'child', 'blocks', ?)",
                (now,),
            )
        return _publish_test_checkout(tmp_path, cursor, task_id)

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
        patch.object(
            dispatcher,
            "setup_worktree",
            side_effect=add_blocking_dependency_during_setup,
        ) as setup_worktree,
        patch.object(dispatcher, "spawn_agent_worker") as spawn_agent_worker,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        setup_worktree.assert_called_once()
        spawn_agent_worker.assert_not_called()

    with sqlite3.connect(str(db_path)) as conn:
        child_status = conn.execute(
            "SELECT status FROM tasks WHERE id = 'child'"
        ).fetchone()[0]
    assert child_status == "todo"


def test_run_dispatch_cycle_promotes_todo_to_running(tmp_path: Path):
    """Bad repo metadata does not prevent a later valid task from dispatching."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    workspace_root = tmp_path / "workspaces"
    valid_workspace = _task_workspace(workspace_root, "t-todo")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-todo', 'Work Item', '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (str(valid_workspace), now, now),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, description, status, assignee, priority, metadata, skills, workspace_path, board_slug, repo_alias, updated_at, created_at) "
            "VALUES ('a-invalid', 'Invalid repo', '', 'todo', 'zf-builder', 'P0', '{}', '[]', ?, 'b1', 'removed', ?, ?)",
            (str(tmp_path), now, now),
        )
        conn.execute("UPDATE tasks SET repo_alias = 'linked' WHERE id = 't-todo'")
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def resolve_repo(_cursor, _board, _tenant, repo_alias=None):
        if repo_alias == "removed":
            raise ValueError("repository alias is not linked")
        return tmp_path

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "1",
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", side_effect=resolve_repo),
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(dispatcher, "spawn_agent_worker", return_value=(1234, "session")),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res.get("dispatched", 0) == 1

    with sqlite3.connect(str(db_path)) as conn:
        assert dict(conn.execute("SELECT id, status FROM tasks")) == {
            "a-invalid": "todo",
            "t-todo": "running",
        }


def test_run_dispatch_cycle_passes_effective_db_path_to_worker_spawn(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_a = tmp_path / "db-a.sqlite"
    db_b = tmp_path / "db-b.sqlite"
    _init_test_db(db_a)
    _init_test_db(db_b)
    workspace = _task_workspace(tmp_path / "workspaces", "t-db-a")
    with sqlite3.connect(str(db_a)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
            "VALUES ('t-db-a', 'DB A task', 'todo', 'zf-builder', 'P0', '{}', ?, 'b1')",
            (str(workspace),),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '2')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '2')"
        )
    with sqlite3.connect(str(db_b)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee) "
            "VALUES ('t-db-b', 'DB B task', 'todo', 'zf-builder')"
        )

    identity = {
        "version": 2,
        "db_path": str(db_a.resolve()),
        "pid": 43210,
        "pgid": 43210,
        "start_time": 100,
        "boot_id": "boot-a",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(43210, "sess-db-a")
        ) as spawn,
        patch.object(
            scheduler, "get_worker_process_identity", return_value=identity
        ) as get_identity,
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_DB": str(db_b),
                "ZEROFACTORY_SKIP_GIT": "1",
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
            },
        ),
    ):
        result = run_dispatch_cycle(db_a)

    assert result["ok"] is True
    assert result["dispatched"] == 1
    assert spawn.call_args.kwargs["db_path"] == db_a
    get_identity.assert_called_once_with("t-db-a", db_path=db_a)
    with sqlite3.connect(str(db_a)) as conn:
        state = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-db-a'"
        ).fetchone()
    assert state[0] == "running"
    assert json.loads(state[1])["worker_process_identity"] == identity
    with sqlite3.connect(str(db_b)) as conn:
        assert (
            conn.execute("SELECT status FROM tasks WHERE id = 't-db-b'").fetchone()[0]
            == "todo"
        )


@pytest.mark.parametrize("handoff_status", ["blocked", "todo"])
def test_live_pending_handoff_outside_running_counts_toward_dispatch_cap(
    tmp_path: Path, handoff_status: str
):
    import dispatcher

    db_path = tmp_path / f"handoff-{handoff_status}.sqlite"
    _init_test_db(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES ('t-pending', 'Pending PR', ?, 'zf-builder', 'P0', ?, 'b1')",
            (
                handoff_status,
                json.dumps(
                    {
                        "reviewer_handoff_pending": True,
                        "reviewer_handoff_worker_stop_unconfirmed": True,
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', 'P1', '{}', 'b1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '5')"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "setup_worktree", return_value=None),
        patch.object(dispatcher, "spawn_agent_worker") as spawn,
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        statuses = dict(
            conn.execute(
                "SELECT id, status FROM tasks WHERE id IN ('t-pending', 't-next')"
            )
        )
    assert statuses == {"t-pending": handoff_status, "t-next": "todo"}


def test_pending_timeout_before_handoff_reserves_one_llm_slot(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "packaging-timeout.sqlite"
    _init_test_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, worker_pid) "
            "VALUES ('t-packaging', 'Packaging', 'running', 'zf-builder', ?, 54291)",
            (
                json.dumps(
                    {
                        "awaiting_pr": True,
                        "worker_execution_id": "live-execution",
                        "pending_worker_timeout": {
                            "pid": 54291,
                            "worker_execution_id": "live-execution",
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) "
            "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', '{}')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_active_tasks', '5'), ('max_concurrent_llm_workers', '1')"
        )
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-packaging'").fetchone()
        assert scheduler._count_running_agent_tasks(cursor, db_path=db_path) == 1
        assert scheduler._quarantined_worker_is_counted_for_llm(
            row, db_path, "live-execution"
        )
        assert not scheduler._quarantined_worker_is_counted_for_llm(
            row, db_path, "older-execution"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "setup_worktree", return_value=None),
        patch.object(dispatcher, "spawn_agent_worker") as spawn,
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    spawn.assert_not_called()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT status FROM tasks WHERE id = 't-next'"
        ).fetchone() == ("todo",)

        # A marker for a different execution is handled by its quarantine,
        # not by a second slot for this now-workerless packaging row.
        conn.row_factory = sqlite3.Row
        conn.execute(
            "UPDATE tasks SET worker_pid = NULL, metadata = ? WHERE id = 't-packaging'",
            (
                json.dumps(
                    {
                        "awaiting_pr": True,
                        "superseded_worker_stop_pending": {
                            "worker_execution_id": "older-execution"
                        },
                    }
                ),
            ),
        )
        assert scheduler._count_running_agent_tasks(conn.cursor(), db_path=db_path) == 0


def test_packaging_recovery_rejects_same_board_cross_task_symlink(
    tmp_path: Path, dir_link: Callable[[Path, Path], None]
):
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = 1000
    workspace_root = tmp_path / "workspaces"
    task_root = workspace_root / "b1" / "worktrees" / "recover-task"
    other_task = workspace_root / "b1" / "worktrees" / "other-task"
    (other_task / "repo" / ".git").mkdir(parents=True)
    dir_link(other_task, task_root)
    persisted_task_root = workspace_root / "b1" / "worktrees" / "persisted-task"
    dir_link(other_task, persisted_task_root)
    with sqlite3.connect(str(db_path)) as conn:
        for task_id, workspace in (
            ("recover-task", ""),
            ("persisted-task", str(persisted_task_root / "repo")),
        ):
            conn.execute(
                "INSERT INTO tasks "
                + _TASK_COLS
                + " VALUES (?, 'Recover checkout', '', 'blocked', 'zf-builder', 'P1', '{}', '[]', '', ?, '', 'b1', '', '', ?, ?)",
                (task_id, workspace, now, now),
            )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    import dispatcher

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(os.environ, {"ZEROFACTORY_WORKSPACES_DIR": str(workspace_root)}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
        patch.object(dispatcher, "_find_checked_out_worktree", return_value=None),
        patch("dispatcher.subprocess.run") as git_run,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        git_run.assert_not_called()

    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute(
            "SELECT workspace_path FROM tasks WHERE id = 'recover-task'"
        ).fetchone()[0] in (None, "")
        assert conn.execute(
            "SELECT workspace_path FROM tasks WHERE id = 'persisted-task'"
        ).fetchone()[0] == str(persisted_task_root / "repo")


@pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
def test_terminal_poll_recovers_checkout_fence_before_workspace_repair(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    pr_state: str,
):
    import dispatcher
    from dispatcher.scheduler import _review_checkout_fence, _review_poll_snapshot
    from dispatcher.worktree import _checkout_file_lock, _task_checkout_lock_path

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id, pr_url = "fenced-checkout", "https://github.com/foo/bar/pull/51"
    branch = f"task/{task_id}"
    workspace_root = tmp_path / "workspaces"
    task_root = workspace_root / "b1" / "worktrees" / task_id
    task_root.mkdir(parents=True)
    legacy = task_root / "legacy"
    replacement = task_root / git_repo.name
    git_run = subprocess.run
    git_run(
        ["git", "worktree", "add", "-b", branch, str(replacement)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    _insert_task(
        db_path,
        id=task_id,
        status="blocked",
        assignee="human",
        board_slug="b1",
        workspace_path=str(legacy),
        branch_name=branch,
        pr_url=pr_url,
    )
    original = _read_task(db_path, task_id)
    pr_view = MagicMock(
        return_value=MagicMock(
            returncode=0,
            stdout=json.dumps({"state": pr_state, "url": pr_url}),
        )
    )

    def run_command(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            return pr_view(cmd, *args, **kwargs)
        return git_run(cmd, *args, **kwargs)

    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "")
    with (
        closing(sqlite3.connect(db_path)) as owner,
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=lambda: tmp_path / "dispatcher.lock",
            resolve_task_repo_path=lambda *_, **__: git_repo,
            _delete_remote_branch=MagicMock(),
        ),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
    ):
        with _review_checkout_fence(
            owner, task_id, db_path, _review_poll_snapshot(original)
        ) as fd:
            assert fd is not None
            # Normal provisioning and review share the lock for the connected DB,
            # even when the caller supplies a different fallback spelling.
            with _checkout_file_lock(
                _task_checkout_lock_path(owner, tmp_path / "fallback.db", task_id)
            ) as ordinary_fd:
                assert ordinary_fd is None
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert _read_task(db_path, task_id) == original
            assert replacement.is_dir()
            pr_view.assert_not_called()

        # The replacement was installed, but the process died before clearing
        # the committed fence or publishing the replacement path.
        with owner:
            owner.execute("INSERT INTO zf_checkout_fences VALUES (?)", (task_id,))
        assert run_dispatch_cycle(db_path)["ok"] is True
        assert not owner.execute("SELECT 1 FROM zf_checkout_fences").fetchone()
        assert not replacement.exists()
        final = _read_task(db_path, task_id)
        assert final["status"] == "done"
        assert final["workspace_path"] is None
        assert owner.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = ?",
            (task_id, pr_state.lower()),
        ).fetchone() == (1,)


@pytest.mark.parametrize("accepted_feedback", [False, True])
def test_conflict_refresh_recovers_after_cycle_repairs_legacy_workspace(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    accepted_feedback: bool,
):
    import dispatcher
    from dispatcher.worktree import _terminal_worktree_identity
    from dispatcher.worktree_provision import CheckoutAddIntent, load_checkout_add

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id, pr_url = "conflict-recovery", "https://github.com/foo/bar/pull/52"
    branch = f"task/{task_id}"
    workspace_root = tmp_path / "workspaces"
    root = workspace_root / "b1" / "worktrees" / task_id
    root.mkdir(parents=True)
    legacy, canonical = root / "legacy", root / git_repo.name
    git_run = subprocess.run

    def git(cwd, *args):
        return git_run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    origin = "https://github.com/foo/bar.git"
    git(git_repo, "remote", "add", "origin", origin)
    git(git_repo, "worktree", "add", "-b", branch, str(legacy))
    (legacy / "README.md").write_text("task edit\n")
    git(legacy, "commit", "-am", "Task edit")
    head = git(legacy, "rev-parse", "HEAD")
    original = _terminal_worktree_identity(str(legacy))
    assert original is not None

    def advance_base():
        (git_repo / "README.md").write_text("base edit\n")
        git(git_repo, "commit", "-am", "Base edit")

    if not accepted_feedback:
        advance_base()

    _insert_task(
        db_path,
        id=task_id,
        status="blocked",
        assignee="zf-reviewer",
        board_slug="b1",
        workspace_path=str(legacy),
        branch_name=branch,
        pr_url=pr_url,
    )

    def run_command(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            initial_feedback = accepted_feedback and not seen_paths
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "url": pr_url,
                        "mergeable": "MERGEABLE" if initial_feedback else "CONFLICTING",
                        "reviewDecision": "CHANGES_REQUESTED"
                        if initial_feedback
                        else None,
                        "headRefOid": head,
                    }
                ),
            )
        assert cmd[0] == "git", cmd
        if cmd[:3] == ["git", "fetch", "origin"]:
            # Keep the saved PR's repository identity while fetching the test base locally.
            cmd = ["git", "-c", f"url.{git_repo}.insteadOf={origin}", *cmd[1:]]
        return git_run(cmd, *args, **kwargs)

    real_setup = dispatcher.setup_worktree
    seen_paths = []

    def setup(*args, **kwargs):
        seen_paths.append(_read_task(db_path, task_id)["workspace_path"])
        if accepted_feedback and len(seen_paths) == 1:
            # Main advances after the poll accepted feedback on a mergeable PR.
            advance_base()
        checkout = real_setup(*args, **kwargs)
        assert checkout == str(canonical)
        if len(seen_paths) == 1:
            assert (
                git(canonical, "diff", "--name-only", "--diff-filter=U") == "README.md"
            )
            raise KeyboardInterrupt
        return checkout

    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    monkeypatch.setenv("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2")
    with (
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=lambda: tmp_path / "dispatcher.lock",
            resolve_task_repo_path=lambda *_, **__: git_repo,
            setup_worktree=setup,
            stop_task_worker=MagicMock(return_value=True),
            fetch_pr_review_comments=lambda **_: [],
            spawn_agent_worker=MagicMock(),
        ),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
    ):
        with pytest.raises(KeyboardInterrupt):
            run_dispatch_cycle(db_path)
        interrupted = _read_task(db_path, task_id)
        assert interrupted["workspace_path"] == str(legacy)
        if accepted_feedback:
            pending = json.loads(interrupted["metadata"])[
                "pending_review_builder_route"
            ]
            assert pending["head"] == head
            assert pending["verdict"]["pr_url"] == pr_url
        else:
            ref = json.loads(interrupted["metadata"])["pr_conflict_checkout_journal"]
            with closing(sqlite3.connect(db_path)) as observer:
                details = observer.execute(
                    "SELECT details FROM task_activity WHERE id = ? AND task_id = ?",
                    (ref["id"], task_id),
                ).fetchone()[0]
            proof = json.loads(details)
            assert proof["inventory"] == {str(legacy): original}
            assert proof["workspace"] == str(legacy) and proof["owner"] == ref["owner"]
            intent = CheckoutAddIntent(**proof["checkout_add"])
            assert (intent.repo, intent.checkout, intent.branch_ref) == (
                str(git_repo.resolve()),
                str(canonical.resolve()),
                f"refs/heads/{branch}",
            )
            receipt = load_checkout_add(intent)
            assert receipt is not None and not receipt.locked
        assert not legacy.exists()
        replacement = _terminal_worktree_identity(str(canonical))
        assert replacement is not None
        merge_head = git(canonical, "rev-parse", "MERGE_HEAD")
        (canonical / "README.md").write_text("partial resolution from before restart\n")
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO zf_checkout_fences VALUES (?)", (task_id,))
        assert run_dispatch_cycle(db_path)["ok"] is True
        dispatcher.spawn_agent_worker.assert_not_called()

    assert seen_paths == [str(legacy), str(legacy if accepted_feedback else canonical)]
    task = _read_task(db_path, task_id)
    assert (task["status"], task["assignee"], task["workspace_path"]) == (
        "todo",
        "zf-builder",
        str(canonical),
    )
    metadata = json.loads(task["metadata"])
    assert metadata["conflict_retries"] == 1
    assert "pending_review_builder_route" not in metadata
    assert "pr_conflict_checkout_journal" not in metadata
    assert _terminal_worktree_identity(str(canonical)) == replacement
    if accepted_feedback:
        assert metadata["review_round"] == metadata["commit_review_count"] == 1
        assert metadata["last_reviewed_commit"] == head
        assert metadata["conflict_review_feedback"]["pr_url"] == pr_url
    assert git(canonical, "rev-parse", "MERGE_HEAD") == merge_head
    assert (
        canonical / "README.md"
    ).read_text() == "partial resolution from before restart\n"
    with sqlite3.connect(db_path) as conn:
        assert not conn.execute("SELECT 1 FROM zf_checkout_fences").fetchone()
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'review_refresh_checkout_captured'",
            (task_id,),
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ? AND action = 'pr_conflict'",
            (task_id,),
        ).fetchall() == [("pr_conflict",)]
        assert conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'changes_requested'",
            (task_id,),
        ).fetchone() == (int(accepted_feedback),)


@pytest.mark.parametrize(
    (
        "running_metadata",
        "max_active_tasks",
        "active_scanners",
        "expected_todo_status",
    ),
    [
        ('{"awaiting_pr": true}', 5, {}, "running"),
        ("{}", 5, {}, "todo"),
        ('{"awaiting_pr": true}', 1, {}, "todo"),
        ('{"awaiting_pr": true}', 5, {"other-board": 2345}, "todo"),
    ],
)
def test_dispatch_capacity_excludes_packaging_but_preserves_wip_limit(
    tmp_path: Path,
    running_metadata: str,
    max_active_tasks: int,
    active_scanners: dict[str, int],
    expected_todo_status: str,
):
    """Packaging frees LLM capacity but still counts toward the task WIP limit."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, board_slug, updated_at, created_at) VALUES ('t-running', 'Existing', 'running', 'zf-builder', 'P0', ?, 'b1', ?, ?)",
            (running_metadata, now, now),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, board_slug, updated_at, created_at) VALUES ('t-todo', 'Queued', 'todo', 'zf-builder', 'P0', '{}', 'b1', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', ?)",
            (str(max_active_tasks),),
        )
        conn.commit()

    import dispatcher

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher.scanner,
            "get_active_scanner_pids",
            return_value=active_scanners,
        ),
        patch.object(
            dispatcher,
            "get_active_scanner_pids",
            return_value=active_scanners,
        ),
        patch.dict(dispatcher.config._active_workers),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=_spawn_registered_test_worker
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        todo = conn.execute("SELECT status FROM tasks WHERE id = 't-todo'").fetchone()
    assert todo[0] == expected_todo_status


@pytest.mark.parametrize(
    ("worker_pid", "stop_unconfirmed", "pid_alive", "expected_status"),
    [
        (None, False, False, "running"),
        (12345, False, True, "todo"),
        (None, True, False, "todo"),
    ],
)
def test_workerless_pending_handoff_releases_only_its_worker_slot(
    tmp_path: Path,
    worker_pid: int | None,
    stop_unconfirmed: bool,
    pid_alive: bool,
    expected_status: str,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    next_workspace = workspaces / "b1" / "worktrees" / "t-next" / "repo"
    next_workspace.mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
    }
    if stop_unconfirmed:
        metadata["reviewer_handoff_worker_stop_unconfirmed"] = True
    pending_ids = {"t-pending"}
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, worker_pid) "
            "VALUES ('t-pending', 'Accepted PR', 'running', 'zf-builder', ?, ?, 'b1', ?)",
            (json.dumps(metadata), "https://github.com/o/r/pull/12", worker_pid),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug) "
            "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', '{}', 'b1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    reaper_exclusions = []
    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(
            dispatcher,
            "reap_active_workers",
            side_effect=lambda _cursor, *args, **kwargs: (
                reaper_exclusions.append(set(kwargs.get("excluded_task_ids", ()))) or 0
            ),
        ),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher,
            "setup_worktree",
            side_effect=partial(_publish_test_checkout, next_workspace),
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(dispatcher, "spawn_board_scanner"),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={"enabled": False, "scan_on_idle": False},
        ),
        patch.object(
            scheduler,
            "_recover_pending_reviewer_handoffs",
            return_value=(pending_ids, pending_ids, 0),
        ),
        patch.object(scheduler, "is_pid_alive", return_value=pid_alive),
        patch.dict(dispatcher.config._active_workers),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=_spawn_registered_test_worker
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert reaper_exclusions == [pending_ids]
    with sqlite3.connect(str(db_path)) as conn:
        todo = conn.execute("SELECT status FROM tasks WHERE id = 't-next'").fetchone()
    assert todo[0] == expected_status


@pytest.mark.parametrize(
    ("running_metadata", "active_scanners", "expect_scan"),
    [
        ('{"awaiting_pr": true}', {}, True),
        ("{}", {}, False),
        ('{"awaiting_pr": true}', {"other-board": 2345}, False),
    ],
)
def test_packaging_does_not_consume_idle_scanner_llm_capacity(
    tmp_path: Path,
    running_metadata: str,
    active_scanners: dict[str, int],
    expect_scan: bool,
):
    """Idle scanning remains eligible during packaging, but not during agent work."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, board_slug, updated_at, created_at) VALUES ('t-running', 'Existing', 'running', 'zf-builder', 'P0', ?, 'b1', ?, ?)",
            (running_metadata, now, now),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    import dispatcher

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher.scanner,
            "get_active_scanner_pids",
            return_value=active_scanners,
        ),
        patch.object(
            dispatcher,
            "get_active_scanner_pids",
            return_value=active_scanners,
        ),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 2,
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "spawn_board_scanner", return_value=12345) as spawn,
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.dict(dispatcher._last_idle_scan_times, {}, clear=True),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == int(expect_scan)
    assert spawn.called is expect_scan


@pytest.mark.parametrize(
    (
        "initial_status",
        "initial_assignee",
        "initial_metadata",
        "initial_pr_url",
        "recovered_status",
        "recovered_assignee",
        "recovered_stage",
    ),
    [
        (
            "todo",
            "zf-goldfish",
            '{"egm": true, "triage_phase": "goldfish_auditing", "specification": "Draft"}',
            "",
            "todo",
            "zf-goldfish",
            "spec_audit",
        ),
        (
            "triage",
            "zf-orchestrator",
            '{"egm": true}',
            "",
            "triage",
            "zf-orchestrator",
            "spec_draft",
        ),
        (
            "todo",
            "zf-reviewer",
            '{"review_round": 1, "commit_review_count": 1}',
            "https://github.com/org/repo/pull/1",
            "todo",
            "zf-reviewer",
            "review",
        ),
        (
            "todo",
            "zf-orchestrator",
            '{"triage_phase": "recovery", "orchestrator_recovery_count": 0, "last_worker_failure": {"error": "traceback"}, "last_precommit_error": "precommit"}',
            "",
            "todo",
            "zf-orchestrator",
            "recovery",
        ),
        (
            "todo",
            "zf-orchestrator",
            '{"triage_phase": "recovery", "orchestrator_recovery_count": 0, "blocked_reason": "Merge conflict resolution exceeded 3 attempts in: src/conflict.py", "conflict_retries": 4}',
            "",
            "todo",
            "zf-orchestrator",
            "recovery",
        ),
    ],
)
def test_deterministic_worker_spawn_failures_block_until_recovered(
    tmp_path: Path,
    initial_status: str,
    initial_assignee: str,
    initial_metadata: str,
    initial_pr_url: str,
    recovered_status: str,
    recovered_assignee: str,
    recovered_stage: str,
):
    db_path = tmp_path / "spawn-e2big.db"
    _init_test_db(db_path)
    now = 1000
    _insert_task(
        db_path,
        id="t-spawn-e2big",
        title="Large prompt",
        status=initial_status,
        assignee=initial_assignee,
        metadata=initial_metadata,
        pr_url=initial_pr_url,
        updated_at=now,
        created_at=now,
    )

    from dashboard.models import TaskRecoverRequest
    from dashboard.routes.tasks import recover_task

    spawn = MagicMock(side_effect=OSError(7, "deterministic spawn failure"))
    with _dispatch_context(db_path, tmp_path, spawn):
        _run_dispatch_cycles(db_path, 3)

        row = _read_task(db_path, "t-spawn-e2big")
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        assert "3 attempts" in row["blocked_reason"]
        expected_failure_summary = json.loads(initial_metadata).get("blocked_reason")
        if expected_failure_summary:
            parked_meta = json.loads(row["metadata"])
            assert parked_meta["failure_summary"] == expected_failure_summary
            assert parked_meta["blocked_reason"] == row["blocked_reason"]
            assert parked_meta["failure_summary"] != parked_meta["blocked_reason"]

        assert run_dispatch_cycle(db_path)["ok"] is True
        assert spawn.call_count == 3

        recovered = recover_task("t-spawn-e2big", TaskRecoverRequest(actor="human"))
        assert (recovered["status"], recovered["assignee"]) == (
            recovered_status,
            recovered_assignee,
        )
        recovered_row = _read_task(db_path, "t-spawn-e2big")
        assert recovered_row["blocked_reason"] is None
        recovered_meta = json.loads(recovered_row["metadata"])
        assert not _SPAWN_RETRY_KEYS & recovered_meta.keys()
        if initial_assignee == "zf-reviewer":
            assert recovered_meta["review_round"] == 1
            assert recovered_meta["commit_review_count"] == 1
        from paths import derive_task_stage

        assert (
            derive_task_stage(
                recovered_status, recovered_assignee, metadata=recovered_meta
            )
            == recovered_stage
        )
        if recovered_stage == "recovery":
            assert recovered_meta["orchestrator_recovery_count"] == 0
            if expected_failure_summary:
                assert recovered_meta["failure_summary"] == expected_failure_summary

            assert run_dispatch_cycle(db_path)["ok"] is True
            launched = str(spawn.call_args)
            if "last_worker_failure" in json.loads(initial_metadata):
                assert "traceback" in launched and "precommit" in launched
            diagnosis = recover_task(
                "t-spawn-e2big",
                TaskRecoverRequest(
                    guidance="The worker is available", actor="zf-orchestrator"
                ),
            )
            assert (diagnosis["status"], diagnosis["assignee"]) == (
                "todo",
                "zf-builder",
            )
            assert diagnosis["orchestrator_recovery_count"] == 1

        _run_dispatch_cycles(db_path, 3)

    row = _read_task(db_path, "t-spawn-e2big")
    assert row["status"] == "blocked"
    assert json.loads(row["metadata"])["spawn_failure_retries"] == 3


def test_recovery_diagnostics_are_scoped_to_incident_in_real_worker_prompts(
    tmp_path: Path,
):
    db_path = tmp_path / "recovery-diagnostics.db"
    _init_test_db(db_path)
    task_id = "t-conflict-recovery"
    conflict_summary = (
        "Merge conflict resolution exceeded 3 attempts in: src/conflict.py"
    )
    workspace = _task_workspace(tmp_path, task_id)
    now = 1000
    _insert_task(
        db_path,
        id=task_id,
        title="Recover conflict diagnosis",
        status="todo",
        assignee="zf-builder",
        metadata=json.dumps({"conflict_retries": 3}),
        workspace_path=str(workspace),
        updated_at=now,
        created_at=now,
    )

    import dispatcher
    import dispatcher.worker_spawner as worker_spawner
    from dashboard.models import TaskMove, TaskRecoverRequest
    from dashboard.routes.tasks import move_task, recover_task
    from dispatcher.worktree import (
        _handle_local_merge_conflict,
        _handle_precommit_failure,
    )

    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        is_task_automerge_enabled=lambda *args, **kwargs: False,
    )
    missing_adapter = tmp_path / "missing-worker"
    spawn = MagicMock(wraps=dispatcher.spawn_agent_worker)
    hermes_home = tmp_path / "hermes"
    (hermes_home / "logs").mkdir(parents=True)

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_WORKER_COMMAND=str(missing_adapter),
            ZEROFACTORY_WORKER_ARGS='["--prompt-file", "{prompt_file}"]',
        ),
        patch.dict(worker_spawner._active_workers, clear=True),
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("dispatcher.process_manager.get_hermes_home", return_value=hermes_home),
    ):
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            _handle_local_merge_conflict(
                conn.cursor(), task_id, ["src/conflict.py"], now
            )
            conn.commit()
        conflict_row = _read_task(db_path, task_id)
        conflict_meta = json.loads(conflict_row["metadata"])
        assert (conflict_row["status"], conflict_row["assignee"]) == (
            "todo",
            "zf-orchestrator",
        )
        assert conflict_row["blocked_reason"] is None
        assert "blocked_reason" not in conflict_meta
        assert conflict_meta["failure_summary"] == conflict_summary

        _run_dispatch_cycles(db_path, 3)
        parked = _read_task(db_path, task_id)
        parked_meta = json.loads(parked["metadata"])
        assert (parked["status"], parked["assignee"]) == ("blocked", "human")
        assert parked_meta["failure_summary"] == conflict_summary
        assert parked_meta["blocked_reason"] == parked["blocked_reason"]
        assert parked_meta["blocked_reason"] != conflict_summary

        resumed = recover_task(task_id, TaskRecoverRequest(actor="human"))
        assert (resumed["status"], resumed["assignee"]) == (
            "todo",
            "zf-orchestrator",
        )
        os.environ["ZEROFACTORY_WORKER_COMMAND"] = sys.executable
        os.environ["ZEROFACTORY_WORKER_ARGS"] = '["-c", "pass"]'
        assert run_dispatch_cycle(db_path)["ok"] is True

        conflict_prompt = _read_worker_prompt(db_path, task_id, hermes_home)
        assert f"- Failure Summary: {conflict_summary}" in conflict_prompt
        assert "src/conflict.py" in conflict_prompt
        assert "Failure Summary: Unknown failure" not in conflict_prompt

        running = _read_task(db_path, task_id)
        assert (running["status"], running["assignee"]) == (
            "running",
            "zf-orchestrator",
        )
        # This test exercises incident prompts, not a race against worker exit.
        assert worker_spawner._active_workers[task_id].wait(timeout=10) == 0
        moved = move_task(
            task_id,
            TaskMove(status="todo", assignee="zf-builder", actor="user"),
        )
        assert moved["status"] == "todo"
        builder_row = _read_task(db_path, task_id)
        assert builder_row["assignee"] == "zf-builder"
        builder_meta = json.loads(builder_row["metadata"])
        assert "failure_summary" not in builder_meta
        assert "triage_phase" not in builder_meta
        builder_meta["precommit_retries"] = 3
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(builder_meta), task_id),
            )
            conn.commit()
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            _handle_precommit_failure(
                conn.cursor(),
                task_id,
                str(workspace),
                "New precommit assertion failure",
                now + 1,
            )
            conn.commit()

        new_incident = _read_task(db_path, task_id)
        assert (new_incident["status"], new_incident["assignee"]) == (
            "todo",
            "zf-orchestrator",
        )
        precommit_summary = "Deterministic precommit failed after 3 attempts"
        new_meta = json.loads(new_incident["metadata"])
        assert new_incident["blocked_reason"] is None
        assert "blocked_reason" not in new_meta
        assert new_meta["failure_summary"] == precommit_summary

        # Model an older recovery row with the current diagnosis in the legacy
        # key and a saved summary from a previous incident.
        new_meta["failure_summary"] = conflict_summary
        new_meta["blocked_reason"] = precommit_summary
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(new_meta), task_id),
            )
            conn.commit()
        os.environ["ZEROFACTORY_WORKER_COMMAND"] = str(missing_adapter)
        os.environ["ZEROFACTORY_WORKER_ARGS"] = '["--prompt-file", "{prompt_file}"]'
        _run_dispatch_cycles(db_path, 3)
        parked_new = _read_task(db_path, task_id)
        parked_new_meta = json.loads(parked_new["metadata"])
        assert parked_new_meta["failure_summary"] == precommit_summary
        assert parked_new_meta["blocked_reason"] == parked_new["blocked_reason"]

        resumed_new = recover_task(task_id, TaskRecoverRequest(actor="user"))
        assert (resumed_new["status"], resumed_new["assignee"]) == (
            "todo",
            "zf-orchestrator",
        )
        os.environ["ZEROFACTORY_WORKER_COMMAND"] = sys.executable
        os.environ["ZEROFACTORY_WORKER_ARGS"] = '["-c", "pass"]'
        assert run_dispatch_cycle(db_path)["ok"] is True
        next_prompt = _read_worker_prompt(db_path, task_id, hermes_home)
        assert f"- Failure Summary: {precommit_summary}" in next_prompt
        assert f"- Failure Summary: {conflict_summary}" not in next_prompt
        assert worker_spawner._active_workers[task_id].wait(timeout=10) == 0


@pytest.mark.parametrize(
    "worker_kind",
    [
        "missing",
        "missing-shebang-interpreter",
        "missing-shebang-interpreter-crlf",
        "missing-shebang",
        "prompt-file-failure",
        "log-file-failure",
        "prompt-stdin-open-failure",
        "launch-ack-failure",
        "not-executable",
        "nul-argument",
        "unencodable-argument",
        "integer-limit-argument",
        "nested-json-argument",
        "expanded-argv",
    ],
)
def test_external_worker_exec_failures_are_bounded_at_real_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_kind: str,
    caplog: pytest.LogCaptureFixture,
):
    if os.name != "posix" and (
        worker_kind.startswith("missing-shebang")
        or worker_kind in ("not-executable", "expanded-argv")
    ):
        pytest.skip("POSIX executable behavior")
    if worker_kind == "unencodable-argument":
        try:
            os.fsencode("\ud800")
        except UnicodeEncodeError:
            pass
        else:
            pytest.skip("Platform filesystem encoding accepts lone surrogates")
    db_path = tmp_path / "missing-worker.db"
    _init_test_db(db_path)
    workspace = _task_workspace(tmp_path, "t-missing-worker")
    now = 1000
    _insert_task(
        db_path,
        id="t-missing-worker",
        title="Missing adapter",
        status="todo",
        assignee="zf-builder",
        updated_at=now,
        created_at=now,
        workspace_path=str(workspace),
    )

    import dispatcher
    import dispatcher.worker_spawner as worker_spawner

    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        is_task_automerge_enabled=lambda *args, **kwargs: False,
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )
    spawn = MagicMock(wraps=dispatcher.spawn_agent_worker)
    preparation_failures = (
        "prompt-file-failure",
        "log-file-failure",
        "prompt-stdin-open-failure",
        "launch-ack-failure",
    )
    worker_command = (
        Path(sys.executable)
        if worker_kind in preparation_failures
        or worker_kind
        in (
            "nul-argument",
            "unencodable-argument",
            "integer-limit-argument",
            "nested-json-argument",
            "expanded-argv",
        )
        else tmp_path / "does-not-exist"
    )
    expected_errno = {
        "missing-shebang": 8,
        "not-executable": 13,
        "nul-argument": errno.EINVAL,
        "unencodable-argument": errno.EINVAL,
        "integer-limit-argument": errno.EINVAL,
        "nested-json-argument": errno.EINVAL,
        **dict.fromkeys(preparation_failures, 5),
    }.get(worker_kind, 2)
    if worker_kind == "expanded-argv":
        workspace_arg_count = (160 * 1024 + len(str(workspace)) - 1) // len(
            str(workspace)
        )
        worker_args = json.dumps(["-c", "pass", *["{workspace}"] * workspace_arg_count])
        assert workspace_arg_count * len(str(workspace).encode()) > 128 * 1024
        try:
            arg_max = os.sysconf("SC_ARG_MAX")
        except (AttributeError, OSError, ValueError):
            pytest.skip("Host does not expose its aggregate argv limit")
        launch_argv = [
            str(worker_command),
            "-c",
            "pass",
            *[str(workspace)] * workspace_arg_count,
        ]
        argv_bytes = sum(len(os.fsencode(arg)) + 1 for arg in launch_argv)
        env_bytes = sum(
            len(os.fsencode(f"{key}={value}")) + 1 for key, value in os.environ.items()
        )
        pointer_bytes = (len(launch_argv) + len(os.environ) + 2) * struct.calcsize("P")
        if argv_bytes + env_bytes + pointer_bytes + 4096 >= arg_max:
            pytest.skip("Host aggregate argv limit cannot fit expanded arguments")
    elif worker_kind == "integer-limit-argument":
        max_digits = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if not max_digits:
            pytest.skip("Python JSON integer digit limit is disabled")
        worker_args = f"[{'9' * (max_digits + 1)}]"
    elif worker_kind == "nested-json-argument":
        worker_args = "[" * 2000 + "]" * 2000
    else:
        worker_args = (
            '["\\u0000"]'
            if worker_kind == "nul-argument"
            else '["\\ud800"]'
            if worker_kind == "unencodable-argument"
            else '["-c", "pass"]'
            if worker_kind in preparation_failures
            else '["--prompt-file", "{prompt_file}"]'
        )
    hermes_home = tmp_path / "hermes"
    logs = hermes_home / "logs"
    logs.mkdir(parents=True)
    artifact_tokens = [f"{index:032x}" for index in range(1, 5)]
    tokens = iter(artifact_tokens)
    monkeypatch.setattr(
        worker_spawner,
        "uuid",
        SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(tokens))),
    )
    if worker_kind == "log-file-failure":
        (logs / "worker_t-missing-worker.log").mkdir()
    elif worker_kind in ("prompt-file-failure", "launch-ack-failure"):
        suffix = "prompt" if worker_kind == "prompt-file-failure" else "spawn.tmp"
        for token in artifact_tokens[:3]:
            (logs / f"worker_t-missing-worker.{token}.{suffix}").mkdir()
    adapters = {
        "missing-shebang-interpreter": (
            "broken-shebang-adapter",
            f"#!{tmp_path / 'missing-interpreter'}\nexit 0\n",
        ),
        "missing-shebang-interpreter-crlf": (
            "crlf-shebang-adapter",
            f"#!{tmp_path / 'missing-interpreter'}\r\nexit 0\n",
        ),
        "missing-shebang": ("no-shebang-adapter", "exit 0\n"),
        "not-executable": ("non-executable-adapter", "#!/bin/sh\nexit 0\n"),
    }
    if worker_kind in adapters:
        name, script = adapters[worker_kind]
        worker_command = tmp_path / name
        worker_command.write_text(script, encoding="utf-8")
        worker_command.chmod(0o600 if worker_kind == "not-executable" else 0o700)
    if worker_kind == "prompt-stdin-open-failure":
        original_path_open = Path.open
        open_failures = 0

        def fail_prompt_stdin_open(path, mode="r", *args, **kwargs):
            nonlocal open_failures
            if (
                path.parent == logs
                and path.name.startswith("worker_t-missing-worker.")
                and path.suffix == ".prompt"
                and mode == "rb"
                and open_failures < 3
            ):
                open_failures += 1
                raise OSError(21, "simulated prompt stream open failure")
            return original_path_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_prompt_stdin_open)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_WORKER_COMMAND=str(worker_command),
            ZEROFACTORY_WORKER_ARGS=worker_args,
        ),
        patch.dict(worker_spawner._active_workers, clear=True),
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("dispatcher.process_manager.get_hermes_home", return_value=hermes_home),
    ):
        if worker_kind == "expanded-argv":
            assert run_dispatch_cycle(db_path)["ok"] is True
            worker = worker_spawner._active_workers["t-missing-worker"]
            assert worker.wait(timeout=10) == 0
            assert _read_task(db_path, "t-missing-worker")["status"] == "running"
        else:
            _run_dispatch_cycles(db_path, 3)

            row = _read_task(db_path, "t-missing-worker")
            assert row["status"] == "blocked"
            assert row["assignee"] == "human"
            assert "3 attempts" in row["blocked_reason"]
            metadata = json.loads(row["metadata"])
            assert metadata["spawn_failure_retries"] == 3
            assert metadata["last_spawn_failure"]["errno"] == expected_errno
            assert "orchestrator_recovery_count" not in metadata

            assert run_dispatch_cycle(db_path)["ok"] is True

            if worker_kind in (
                "prompt-file-failure",
                "log-file-failure",
                "prompt-stdin-open-failure",
            ):
                from dashboard.models import TaskRecoverRequest
                from dashboard.routes.tasks import recover_task

                recovered = recover_task(
                    "t-missing-worker", TaskRecoverRequest(actor="human")
                )
                assert recovered["status"] == "todo"
                if worker_kind == "log-file-failure":
                    (logs / "worker_t-missing-worker.log").rmdir()
                assert run_dispatch_cycle(db_path)["ok"] is True

    assert spawn.call_count == (
        4
        if worker_kind
        in ("prompt-file-failure", "log-file-failure", "prompt-stdin-open-failure")
        else 1
        if worker_kind == "expanded-argv"
        else 3
    )
    failure_logs = [
        record
        for record in caplog.records
        if "Deterministic spawn failure" in record.getMessage()
    ]
    assert len(failure_logs) == (0 if worker_kind == "expanded-argv" else 3)
    assert all(
        record.levelname == "ERROR" and "prompt_bytes=" in record.getMessage()
        for record in failure_logs
    )
    if worker_kind == "nul-argument":
        assert all("NUL bytes" in record.getMessage() for record in failure_logs)
    if worker_kind == "unencodable-argument":
        assert all(
            "encoded by the platform" in record.getMessage() for record in failure_logs
        )

    if worker_kind == "integer-limit-argument":
        assert all(
            "must be valid JSON" in record.getMessage() for record in failure_logs
        )
    if worker_kind == "nested-json-argument":
        assert all(
            "ZEROFACTORY_WORKER_ARGS" in record.getMessage() for record in failure_logs
        )
    if worker_kind == "launch-ack-failure":
        assert "Failed to publish worker launch status" in (
            logs / "worker_t-missing-worker.log"
        ).read_text(encoding="utf-8")


def test_successful_spawn_clears_failure_origin_before_reviewer_recovery(
    tmp_path: Path,
):
    db_path = tmp_path / "successful-spawn-clears-failure.db"
    _init_test_db(db_path)
    now = int(time.time())
    task_id = "t-reviewer-spawn-recovered"
    _insert_task(
        db_path,
        id=task_id,
        title="Review task",
        status="todo",
        assignee="zf-reviewer",
        metadata='{"review_round": 1, "commit_review_count": 1}',
        pr_url="https://github.com/org/repo/pull/1",
        priority="P1",
        updated_at=now,
        created_at=now,
    )

    from dashboard.models import TaskRecoverRequest
    from dashboard.routes.tasks import recover_task
    from dispatcher.config import _active_workers
    from dispatcher.reaper import reap_active_workers

    def spawn_after_failure(task_id, *args, **kwargs):
        if spawn.call_count == 1:
            raise OSError(errno.E2BIG, "transient deterministic launch failure")
        return _spawn_registered_test_worker(task_id, *args, **kwargs)

    spawn = MagicMock(side_effect=spawn_after_failure)
    with (
        _dispatch_context(db_path, tmp_path, spawn),
        patch.dict(_active_workers, clear=True),
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        first_failure = json.loads(_read_task(db_path, task_id)["metadata"])
        assert first_failure["spawn_failure_retries"] == 1
        assert "spawn_failure_origin" in first_failure

        assert run_dispatch_cycle(db_path)["ok"] is True
        row = _read_task(db_path, task_id)
        assert row["status"] == "running"
        assert (
            not {
                "spawn_failure_retries",
                "last_spawn_failure",
                "spawn_failure_origin",
            }
            & json.loads(row["metadata"]).keys()
        )

        _active_workers[task_id].poll.return_value = 0
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            with (
                patch("dispatcher.reaper.cleanup_process_artifacts"),
                patch(
                    "dispatcher.reaper._terminate_exited_worker_group",
                    return_value=True,
                ),
            ):
                assert reap_active_workers(conn.cursor(), now=now + 10) == 1
                conn.commit()

        parked = _read_task(db_path, task_id)
        assert (parked["status"], parked["assignee"]) == ("blocked", "human")

        recovered = recover_task(task_id, TaskRecoverRequest(actor="human"))
        assert (recovered["status"], recovered["assignee"]) == (
            "todo",
            "zf-builder",
        )

    assert spawn.call_count == 2


@pytest.mark.parametrize("spawn_errno", [7, 11])
@pytest.mark.parametrize("operator_park", [True, False])
def test_late_spawn_failure_does_not_overwrite_operator_park(
    tmp_path: Path, spawn_errno: int, operator_park: bool
):
    db_path = tmp_path / "spawn-operator-park.db"
    _init_test_db(db_path)
    now = 1000
    _insert_task(
        db_path,
        id="t-operator-park",
        title="Operator choice",
        status="todo",
        assignee="zf-builder",
        updated_at=now,
        created_at=now,
    )

    from dispatcher.state_machine import transition_task

    def park_while_spawning(*_args, **_kwargs):
        if operator_park:
            with sqlite3.connect(str(db_path)) as conn:
                transition_task(
                    conn,
                    "t-operator-park",
                    "blocked",
                    target_assignee="human",
                    blocked_reason="Operator pause",
                    actor="human",
                )
        raise OSError(spawn_errno, "spawn failed")

    spawn = MagicMock(side_effect=park_while_spawning)
    with _dispatch_context(db_path, tmp_path, spawn):
        assert run_dispatch_cycle(db_path)["ok"] is True

    spawn.assert_called_once()
    row = _read_task(db_path, "t-operator-park")
    if operator_park:
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        assert row["blocked_reason"] == "Operator pause"
    else:
        assert row["status"] == "todo"
        assert row["worker_pid"] is None
    with sqlite3.connect(str(db_path)) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM superseded_worker_stops WHERE task_id = 't-operator-park'"
            ).fetchone()
            is None
        )


def test_run_dispatch_cycle_releases_reservation_after_child_free_spawn_failure(
    tmp_path: Path,
):
    """A child-free spawn failure restores the task and permits a later retry."""
    import dispatcher
    from dispatcher import worker_spawner

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    _insert_task(
        db_path,
        id="t-spawn-fail",
        title="Work Item",
        status="todo",
        assignee="zf-builder",
        updated_at=1000,
        created_at=1000,
        workspace_path=str(_task_workspace(tmp_path, "t-spawn-fail")),
    )

    lock_file = tmp_path / "dispatcher.lock"
    spawn_backend, spawn_name = (
        (worker_spawner, "_spawn_windows_job_process")
        if worker_spawner.IS_WINDOWS
        else (worker_spawner.subprocess, "Popen")
    )
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(wraps=dispatcher.spawn_agent_worker),
            ZEROFACTORY_WORKER_COMMAND=sys.executable,
            ZEROFACTORY_WORKER_ARGS='["-c", "pass"]',
        ),
        patch.object(
            worker_spawner._d(),
            "check_unresolved_conflicts_safe",
            return_value=(True, [], ""),
        ),
        patch.object(
            spawn_backend, spawn_name, side_effect=OSError("spawn failed")
        ) as launch,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    launch.assert_called_once()

    row = _read_task(db_path, "t-spawn-fail")
    assert row["status"] == "todo"
    assert row["worker_pid"] is None
    assert not any(
        session.get("status") == "ongoing"
        for session in json.loads(row["metadata"]).get("sessions", [])
    )
    with sqlite3.connect(str(db_path)) as conn:
        assert (
            conn.execute(
                "SELECT state FROM superseded_worker_stops WHERE task_id = 't-spawn-fail'"
            ).fetchone()
            is None
        )

    spawned_pid = 54329
    identity = {
        "version": 2,
        "db_path": str(db_path.resolve()),
        "pid": spawned_pid,
        "pgid": spawned_pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(spawned_pid, "session-2")
        ),
        patch(
            "dispatcher.scheduler.get_worker_process_identity",
            return_value=identity,
        ),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, worker_pid FROM tasks WHERE id = 't-spawn-fail'"
        ).fetchone()
        ledger = conn.execute(
            "SELECT state FROM superseded_worker_stops WHERE task_id = 't-spawn-fail'"
        ).fetchone()
    assert row["status"] == "running"
    assert row["worker_pid"] == spawned_pid
    assert ledger is None


@pytest.mark.parametrize(
    "pending_key", ["pending_worker_transition", "pending_worker_timeout"]
)
def test_deterministic_spawn_failure_preserves_pending_worker_outcome(
    tmp_path: Path, pending_key: str
):
    db_path = tmp_path / "pending-spawn-failure.db"
    _init_test_db(db_path)
    task_id = "t-pending-spawn-failure"
    _insert_task(
        db_path,
        id=task_id,
        title="Keep pending worker outcome",
        status="todo",
        assignee="zf-builder",
        updated_at=1000,
        created_at=1000,
    )

    def persist_outcome_then_fail(*args, metadata, **kwargs):
        execution_id = json.loads(metadata)["worker_execution_id"]
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
            current_meta = json.loads(row.fetchone()[0])
            current_meta[pending_key] = {"worker_execution_id": execution_id}
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(current_meta), task_id),
            )
        raise OSError(errno.E2BIG, "spawn failed after outcome was persisted")

    spawn = MagicMock(side_effect=persist_outcome_then_fail)
    with _dispatch_context(db_path, tmp_path, spawn):
        assert run_dispatch_cycle(db_path)["ok"] is True

    spawn.assert_called_once()
    row = _read_task(db_path, task_id)
    meta = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert meta[pending_key] == {"worker_execution_id": meta["worker_execution_id"]}
    assert not _SPAWN_FAILURE_KEYS & meta.keys()
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute(
            "SELECT state FROM superseded_worker_stops WHERE task_id = ? "
            "AND worker_execution_id = ?",
            (task_id, meta["worker_execution_id"]),
        ).fetchone() == ("reserved",)


def test_dispatch_never_attaches_workerless_spawn_result(tmp_path: Path):
    db_path = tmp_path / "workerless-spawn.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-workerless-spawn', 'Work Item', '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.commit()

    import dispatcher

    with (
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=tmp_path / "lock",
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_agent_worker", return_value=(None, None)),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks "
            "WHERE id = 't-workerless-spawn'"
        ).fetchone()
    assert row["status"] == "todo"
    assert row["worker_pid"] is None
    assert not any(
        session.get("status") == "ongoing"
        for session in json.loads(row["metadata"]).get("sessions", [])
    )


def test_uncertain_scanner_spawn_still_consumes_cycle_capacity(tmp_path: Path):
    db_path = tmp_path / "uncertain-scanner-spawn.db"
    _init_test_db(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES "
            "('idle-a', 'Idle A', 5), ('idle-b', 'Idle B', 5)"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES "
            "('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    import dispatcher

    lock_file = tmp_path / "dispatcher.lock"
    occupied = {}
    attempted = []

    def active_scanners(*, db_path=None):
        return dict(occupied)

    def uncertain_spawn(board_slug, repo_path, *, db_path=None):
        attempted.append(board_slug)
        occupied[board_slug] = 0
        return None

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher, "get_active_scanner_pids", side_effect=active_scanners
        ),
        patch.object(
            dispatcher.scanner,
            "get_active_scanner_pids",
            side_effect=active_scanners,
        ),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "enabled": True,
                "idle_scan_cooldown_minutes": 0,
                "idle_scan_max_todo": 2,
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "spawn_board_scanner", side_effect=uncertain_spawn),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.dict(dispatcher._last_idle_scan_times, {}, clear=True),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert attempted == ["idle-a"]
    assert result["scans_triggered"] == 0


@pytest.mark.parametrize("identity_version", [2, 4])
def test_registry_collision_with_unconfirmed_teardown_keeps_worker_evidence(
    tmp_path: Path, identity_version: int
):
    """Keep worker evidence for the current POSIX and Windows schemas."""
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    spawned_pid = 54328

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-registry-collision"
    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES (?, 'Work Item', '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (task_id, now, now),
        )
        conn.commit()

    identity = (
        {
            "version": 2,
            "db_path": str(db_path.resolve()),
            "pid": spawned_pid,
            "pgid": spawned_pid,
            "start_time": 123,
            "boot_id": "test-boot",
            "token": "0123456789abcdef0123456789abcdef",
            "pid_namespace": [1, 2],
        }
        if identity_version == 2
        else {
            "version": 4,
            "platform": "windows",
            "db_path": str(db_path.resolve()),
            "pid": spawned_pid,
            "token": "0123456789abcdef0123456789abcdef",
            "creation_time": 123,
        }
    )
    teardown_error = WorkerTeardownUnconfirmed(
        "worker registry collision; teardown unconfirmed",
        task_id=task_id,
        pid=spawned_pid,
        identity=identity,
        db_path=db_path,
        session_id=None,
    )

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "spawn_agent_worker", side_effect=teardown_error),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, metadata, worker_pid FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["worker_pid"] == spawned_pid
    assert metadata["worker_pid"] == spawned_pid
    assert metadata["worker_process_identity"] == identity
    assert metadata["sessions"][-1]["status"] == "ongoing"
    assert metadata["sessions"][-1]["pid"] == spawned_pid


def test_worker_spawn_rejection_releases_claim_without_session(tmp_path: Path):
    from dispatcher.worker_spawner import WorkerSpawnRejected

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-rejected', 'Work Item', '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.commit()

    import dispatcher

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(
            dispatcher,
            "spawn_agent_worker",
            side_effect=WorkerSpawnRejected("unsupported worker identity"),
        ) as spawn,
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_called_once()
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT status, metadata, worker_pid FROM tasks WHERE id = 't-rejected'"
        ).fetchone()
        assert row[0] == "todo"
        assert row[2] is None
        metadata = json.loads(row[1])
        assert "spawning_at" not in metadata
        assert "worker_execution_id" not in metadata
        assert not any(
            session.get("status") == "ongoing"
            for session in metadata.get("sessions", [])
        )


@pytest.mark.parametrize("capacity_kind", ["board", "idle_scanner"])
def test_quarantined_execution_counts_alongside_running_replacement(
    tmp_path: Path, capacity_kind: str
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-replacement"
    now = int(time.time())
    old_pid = 54329
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": old_pid,
        "pgid": old_pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    metadata = {
        "worker_execution_id": "replacement-execution",
        "worker_pid": 54330,
        "sessions": [{"status": "ongoing", "pid": 54330}],
        "superseded_worker_stop_pending": {
            "pid": old_pid,
            "identity": identity,
            "worker_execution_id": "old-execution",
        },
    }
    board_limit = 2 if capacity_kind == "board" else 3
    llm_limit = 10 if capacity_kind == "board" else 2
    next_workspace = _task_workspace(tmp_path / "workspaces", "t-next")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', ?)",
            (board_limit,),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug, worker_pid) "
            "VALUES (?, 'Replacement', 'running', 'zf-builder', ?, 'b1', 54330)",
            (task_id, json.dumps(metadata)),
        )
        if capacity_kind == "board":
            conn.execute(
                "INSERT INTO tasks "
                "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
                "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', 'P0', '{}', ?, 'b1')",
                (str(next_workspace),),
            )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '10')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', ?)",
            (str(llm_limit),),
        )
        conn.commit()

    cron_config = (
        {
            "scan_on_idle": True,
            "idle_scan_cooldown_minutes": 15,
            "idle_scan_max_todo": 2,
        }
        if capacity_kind == "idle_scanner"
        else {"scan_on_idle": False}
    )
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(scheduler, "_stop_worker_for_cleanup", return_value=False),
            patch.object(dispatcher, "spawn_agent_worker") as spawn_worker,
            patch.object(dispatcher, "spawn_board_scanner") as spawn_scanner,
            patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
            patch.object(
                dispatcher.scanner, "get_active_scanner_pids", return_value={}
            ),
            patch.object(
                dispatcher, "get_scanner_cron_config", return_value=cron_config
            ),
            patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
            patch.dict(dispatcher._last_idle_scan_times, {}, clear=True),
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_SKIP_GIT": "1",
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                },
            ),
        ):
            result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        if capacity_kind == "board":
            spawn_worker.assert_not_called()
            spawn_scanner.assert_not_called()
            with sqlite3.connect(str(db_path)) as conn:
                assert (
                    conn.execute(
                        "SELECT status FROM tasks WHERE id = 't-next'"
                    ).fetchone()[0]
                    == "todo"
                )
        else:
            spawn_scanner.assert_not_called()
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_quarantined_worker_rows_keeps_execution_per_task(tmp_path: Path):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    db_identity = scheduler._database_identity(db_path)
    first_key = (db_identity, "t-one", "same-execution")
    second_key = (db_identity, "t-two", "same-execution")
    scheduler._superseded_worker_quarantine[first_key] = (
        54331,
        None,
        "same-execution",
        None,
        None,
    )
    scheduler._superseded_worker_quarantine[second_key] = (
        54332,
        None,
        "same-execution",
        None,
        None,
    )
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = scheduler._quarantined_worker_rows(conn.cursor(), db_path)
        assert set(rows) == {("t-one", "same-execution"), ("t-two", "same-execution")}
    finally:
        scheduler._superseded_worker_quarantine.pop(first_key, None)
        scheduler._superseded_worker_quarantine.pop(second_key, None)


def test_run_dispatch_cycle_skips_pr_conflict_for_queued_or_builder_task(
    tmp_path: Path,
):
    """PR conflict check must not burn retries for tasks already in todo or assigned to builder."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-conf-todo', 'Feature', '', 'todo', 'zf-builder', 'P0', '{\"conflict_retries\": 1}', '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/10', ?, ?)",
            (str(tmp_path), now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def fake_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        return MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "state": "OPEN",
                    "mergeable": "CONFLICTING",
                    "url": "https://github.com/foo/bar/pull/10",
                }
            ),
        )

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": ""},
        ),
        patch("dispatcher.resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run),
        patch.object(
            dispatcher, "_handle_pr_conflict_from_github"
        ) as mock_handle_conflict,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        mock_handle_conflict.assert_not_called()

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = 't-conf-todo'"
        ).fetchone()
        meta = json.loads(row["metadata"])
        # Conflict retries must not have been incremented
        assert meta.get("conflict_retries", 1) == 1


@pytest.mark.parametrize("kind", ["inventory", "candidates"])
def test_run_dispatch_cycle_routes_blocked_human_pr_conflict_to_builder(
    tmp_path: Path, kind: str
):
    """A conflicting PR awaiting human review is routed to zf-builder for resolution."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-conf-blocked")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-conf-blocked', 'Feature', '', 'blocked', 'human', 'P0', '{}', '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/20', ?, ?)",
            (str(workspace), now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    head = "a" * 40
    checkout_stat = workspace.lstat()
    sibling = workspace.with_name("sibling")
    primary = {
        "workspace_inode": f"{checkout_stat.st_dev}:{checkout_stat.st_ino}",
        "branch": "refs/heads/task/t-conf-blocked",
    }
    original_sibling = {"workspace_inode": "original-sibling"}
    inventory = {str(workspace): primary, str(sibling): original_sibling}

    def capture_terminal(*_args):
        return {f"worktree_{kind}": dict(inventory)}

    def fake_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        if cmd[:3] == ["gh", "pr", "view"]:
            inventory[str(sibling)] = {"workspace_inode": "replacement-sibling"}
        return MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "state": "OPEN",
                    "mergeable": "CONFLICTING",
                    "url": "https://github.com/foo/bar/pull/20",
                    "headRefOid": head,
                }
            ),
        )

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "1",
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch("dispatcher.resolve_task_repo_path", return_value=tmp_path),
        patch(
            "dispatcher.scheduler._capture_terminal_worktrees",
            side_effect=capture_terminal,
        ) as capture,
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run),
        patch.object(
            dispatcher, "_handle_pr_conflict_from_github"
        ) as mock_handle_conflict,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        capture.assert_called_once()
        mock_handle_conflict.assert_called_once()
        assert mock_handle_conflict.call_args.args[1] == "t-conf-blocked"
        assert mock_handle_conflict.call_args.kwargs == {
            "expected_source": {
                "workspace": str(workspace),
                kind: {str(sibling): original_sibling, str(workspace): primary},
            },
            "expected_snapshot": _review_poll_snapshot(
                _read_task(db_path, "t-conf-blocked")
            ),
            "expected_repository": ("b1", None, None),
            "expected_checkout": (
                checkout_stat.st_dev,
                checkout_stat.st_ino,
                checkout_stat.st_ctime_ns,
            ),
            "pr_id": None,
            "pr_url": "https://github.com/foo/bar/pull/20",
            "pr_head": head,
        }


def test_run_dispatch_cycle_routes_blocked_builder_pr_conflict_to_builder(
    tmp_path: Path,
):
    """A conflicting PR in blocked status assigned to zf-builder is routed to zf-builder for resolution."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-conf-builder-blocked")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-conf-builder-blocked', 'Feature', '', 'blocked', 'zf-builder', 'P0', '{}', '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/30', ?, ?)",
            (str(workspace), now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def fake_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        return MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "state": "OPEN",
                    "mergeable": "CONFLICTING",
                    "url": "https://github.com/foo/bar/pull/30",
                }
            ),
        )

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "1",
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch("dispatcher.resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run),
        patch.object(
            dispatcher, "_handle_pr_conflict_from_github"
        ) as mock_handle_conflict,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        mock_handle_conflict.assert_called_once()
        assert mock_handle_conflict.call_args.args[1] == "t-conf-builder-blocked"
        checkout_stat = workspace.lstat()
        assert mock_handle_conflict.call_args.kwargs == {
            "expected_snapshot": _review_poll_snapshot(
                _read_task(db_path, "t-conf-builder-blocked")
            ),
            "expected_repository": ("b1", None, None),
            "expected_source": {"workspace": str(workspace), "capture_lost": True},
            "expected_checkout": (
                checkout_stat.st_dev,
                checkout_stat.st_ino,
                checkout_stat.st_ctime_ns,
            ),
            "pr_id": None,
            "pr_url": "https://github.com/foo/bar/pull/30",
            "pr_head": None,
        }


def test_run_dispatch_cycle_logs_conflict_fixing_activity(tmp_path: Path):
    """When a worker is dispatched on a task with conflict, conflict_fixing activity is logged."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-fix-conf', 'Fix feature', 'desc', 'todo', 'zf-builder', 'P1', '{\"conflict_retries\": 1}', '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (str(tmp_path), now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
        patch.object(dispatcher, "setup_worktree", return_value=str(tmp_path)),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(9999, "sess-conf")
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["dispatched"] == 1

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        acts = conn.execute(
            "SELECT action, details FROM task_activity WHERE task_id = 't-fix-conf' ORDER BY id ASC"
        ).fetchall()
        actions = [a["action"] for a in acts]
        assert "start" in actions
        assert "conflict_fixing" in actions
        fixing_act = next(a for a in acts if a["action"] == "conflict_fixing")
        assert "attempt 1" in fixing_act["details"]


def test_run_dispatch_cycle_logs_conflict_resolved_activity(tmp_path: Path):
    """When a conflict task has resolved cleanly and updates PR, conflict_resolved activity is logged."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = int(time.time())
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-conf-res")
    # 'running' + awaiting_pr marks builder-finished work in the packaging
    # phase (PR sync); 'done' is strictly terminal.
    old_metadata = {
        "conflict_retries": 1,
        "blocked_reason": "old conflict reason",
        "blocked_reason_type": "changes-requested",
        "awaiting_pr": True,
        "packaging_retries": 1,
        "last_packaging_error": "old push error",
        "precommit_retries": 1,
        "last_precommit_error": "old precommit error",
    }
    _insert_task(
        db_path,
        id="t-conf-res",
        title="Fix feature",
        description="desc",
        status="running",
        assignee="zf-builder",
        priority="P1",
        metadata=json.dumps(old_metadata),
        blocked_reason=old_metadata["blocked_reason"],
        workspace_path=str(workspace),
        pr_url="https://github.com/foo/bar/pull/50",
        updated_at=now,
        created_at=now,
    )

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def fake_subprocess_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        if "status" in cmd:
            return MagicMock(returncode=0, stdout="")
        if "view" in cmd:
            return MagicMock(
                returncode=0,
                stdout=json.dumps({"url": "https://github.com/foo/bar/pull/50"}),
            )
        return MagicMock(returncode=0, stdout="")

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "get_git_dir", return_value=None),
        patch.object(
            dispatcher, "get_status_files", return_value=([], [])
        ) as mock_status_files,
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "setup_worktree"),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["prs_opened"] == 1
        mock_status_files.assert_called_once_with(workspace)

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        acts = conn.execute(
            "SELECT action, details FROM task_activity WHERE task_id = 't-conf-res' ORDER BY id ASC"
        ).fetchall()
        actions = [a["action"] for a in acts]
        assert "conflict_resolved" in actions
        assert "pr_opened" in actions
        row = conn.execute(
            "SELECT status, assignee, blocked_reason, metadata FROM tasks WHERE id = 't-conf-res'"
        ).fetchone()
        assert tuple(row)[:3] == ("todo", "zf-reviewer", None)
        assert old_metadata.keys().isdisjoint(json.loads(row["metadata"]))


@pytest.mark.parametrize(
    "url_tail",
    [
        "/files?diff=split#diff-abcd",
        f"/files/{'b' * 40}#diff-abcd",
        f"/commits/{'b' * 40}",
    ],
)
@pytest.mark.parametrize("host", ["GitHub.com", "gıthub.com"])
@pytest.mark.parametrize(
    ("proof", "clone_available"),
    [
        ("matching", True),
        ("inconclusive", True),
        ("matching", False),
        ("replacement", False),
    ],
)
def test_run_dispatch_cycle_manual_done_archives_pr_and_stays_done(
    tmp_path: Path,
    proof: str,
    clone_available: bool,
    host: str,
    url_tail: str,
):
    """Close the pinned PR once; replay its original lease when a clone returns."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    canonical_url = "https://github.com/foo/bar/pull/77"
    stored_url = f"https://{host}/Foo/Bar/pull/77{url_tail}"
    lease = {
        "remote": "https://github.com/foo/bar.git",
        "head": "a" * 40,
        "repo_id": "R_original",
    }
    authorization = {
        "pr_url": stored_url,
        "manual_pr_id": "PR_original",
        "branch_lease": lease,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-manual-done', 'Ship feature', 'desc', 'done', 'zf-reviewer', 'P1', ?, '[]', '', NULL, '', 'b1', '', ?, ?, ?)",
            (json.dumps({"close_pr": authorization}), stored_url, now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    captured = []
    close_mutations = []

    def resolve_repo(*_args, **_kwargs):
        return tmp_path if clone_available else None

    def fake_subprocess_run(cmd, *args, **kwargs):
        captured.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "view"]:
            assert cmd[3] == canonical_url
            assert "headRepository" in cmd[-1].split(",")
            assert kwargs["cwd"] == (tmp_path if clone_available else None)
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "id": "PR_original",
                        "state": "OPEN",
                        "url": canonical_url,
                        "headRefOid": "a" * 40,
                        "headRefName": "task/t-manual-done",
                        "isCrossRepository": False,
                        "headRepository": {"id": lease["repo_id"]},
                    }
                ),
            )
        if cmd[:3] == ["gh", "api", "graphql"]:
            if "closePullRequest(" in cmd[6]:
                close_mutations.append(cmd)
                assert cmd[:6] == [
                    "gh",
                    "api",
                    "graphql",
                    "--hostname",
                    "github.com",
                    "-f",
                ]
                assert " ".join(cmd[6].split()) == (
                    "query= mutation($id: ID!, $comment: String!) { "
                    "closePullRequest(input: {pullRequestId: $id}) { pullRequest { id state } } "
                    "addComment(input: {subjectId: $id, body: $comment}) { __typename } }"
                )
                assert cmd[7:] == [
                    "-f",
                    "id=PR_original",
                    "-f",
                    "comment=Task manually closed in Zero Factory; archiving this PR.",
                ]
                pending = json.loads(_read_task(db_path, "t-manual-done")["metadata"])[
                    "terminal_pr_cleanup"
                ]
                assert pending["manual_pr_id"] == "PR_original"
                assert pending["branch_lease"] == lease
                assert pending["repo_path"] == (
                    str(tmp_path.resolve()) if clone_available else None
                )
                return MagicMock(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "data": {
                                "closePullRequest": {
                                    "pullRequest": {
                                        "id": "PR_original",
                                        "state": "CLOSED",
                                    }
                                },
                            }
                        }
                    ),
                )
            assert clone_available and kwargs["cwd"] == tmp_path.resolve()
            if proof == "inconclusive":
                return MagicMock(returncode=1, stderr="GitHub unavailable")
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "data": {
                            "repository": {
                                "nameWithOwner": "foo/bar",
                                "id": "R_replacement"
                                if proof == "replacement"
                                else lease["repo_id"],
                                "ref": {
                                    "name": "task/t-manual-done",
                                    "prefix": "refs/heads/",
                                    "target": {"oid": "a" * 40},
                                    "associatedPullRequests": {
                                        "totalCount": 0,
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                            }
                        }
                    }
                ),
            )
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "resolve_task_repo_path", side_effect=resolve_repo),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "stop_task_worker", return_value=False) as stop_worker,
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "_delete_remote_branch") as unconditional_delete,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        assert not close_mutations
        assert not any(cmd[0] == "git" and "push" in cmd for cmd in captured)
        unconditional_delete.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            metadata = conn.execute(
                "SELECT metadata FROM tasks WHERE id = 't-manual-done'"
            ).fetchone()[0]
            pending = json.loads(metadata)
            if host == "GitHub.com":
                assert pending["close_pr"] == authorization
                assert (
                    pending["terminal_pr_cleanup"]["manual_pr_id"]
                    == authorization["manual_pr_id"]
                )
                assert any(
                    call.args[0] == "t-manual-done"
                    for call in stop_worker.call_args_list
                )
            else:
                assert pending == {"terminal_pr_cleanup": False}
                assert not any(cmd[0] == "gh" for cmd in captured)
        captured.clear()

        stop_worker.return_value = True
        assert run_dispatch_cycle(db_path)["ok"] is True

    if host != "GitHub.com":
        assert not any(cmd[0] == "gh" or "push" in cmd for cmd in captured)
        unconditional_delete.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            status, metadata = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = 't-manual-done'"
            ).fetchone()
        assert status == "done"
        assert json.loads(metadata) == {"terminal_pr_cleanup": False}
        return
    assert [cmd[3] for cmd in captured if cmd[:3] == ["gh", "pr", "view"]] == [
        canonical_url
    ]
    assert len(close_mutations) == 1
    unconditional_delete.assert_not_called()
    ref = "refs/heads/task/t-manual-done"
    pushes = [cmd for cmd in captured if cmd[0] == "git" and "push" in cmd]
    assert len(pushes) == int(proof == "matching" and clone_available)
    if pushes:
        cmd = pushes[0]
        target = cmd[-2]
        assert f"url.https://github.com/foo/bar.git.pushInsteadOf={target}" in cmd
        assert cmd[-3:] == [f"--force-with-lease={ref}:{'a' * 40}", target, f":{ref}"]

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, assignee, workspace_path, metadata FROM tasks WHERE id = 't-manual-done'"
        ).fetchone()
        # Terminal: still done, never re-routed to reviewer/todo
        assert row["status"] == "done"
        assert row["assignee"] == "zf-reviewer"
        assert row["workspace_path"] is None
        assert "close_pr" not in (row["metadata"] or "")
        if not clone_available:
            pending = json.loads(row["metadata"])["terminal_pr_cleanup"]
            assert pending["manual_pr_id"] == "PR_original"
            assert pending["branch_lease"] == lease and pending["repo_path"] is None
        acts = [
            a["action"]
            for a in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = 't-manual-done'"
            ).fetchall()
        ]
        assert acts.count("manual_done") == 1

    # The quiet cycle can recover an archived lease, not re-open PR discovery.
    clone_available = True
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "resolve_task_repo_path", side_effect=resolve_repo),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "_delete_remote_branch"),
    ):
        res2 = run_dispatch_cycle(db_path)
        assert res2["ok"] is True

    assert len(close_mutations) == 1
    assert [cmd[3] for cmd in captured if cmd[:3] == ["gh", "pr", "view"]] == [
        canonical_url
    ]
    preflights = [
        cmd
        for cmd in captured
        if cmd[:3] == ["gh", "api", "graphql"] and "ref=" in " ".join(cmd)
    ]
    assert len(preflights) == (2 if proof == "inconclusive" else 1)
    pushes = [cmd for cmd in captured if cmd[0] == "git" and "push" in cmd]
    assert len(pushes) == int(proof == "matching")
    if pushes:
        cmd = pushes[0]
        assert cmd[-3:] == [
            f"--force-with-lease={ref}:{lease['head']}",
            cmd[-2],
            f":{ref}",
        ]
    if proof != "inconclusive":
        assert "terminal_pr_cleanup" not in json.loads(
            _read_task(db_path, "t-manual-done")["metadata"]
        )
    with sqlite3.connect(db_path) as conn:
        assert (
            sum(
                action == "manual_done"
                for _, action, _, _ in _task_activity(conn, "t-manual-done")
            )
            == 1
        )


@pytest.mark.parametrize(
    "state, observed_number, resolved_id, resolved_url_matches, settled",
    [
        ("MERGED", 77, "PR_observed", True, True),
        ("CLOSED", 77, "PR_observed", True, True),
        ("MERGED", 77, "PR_other", True, False),
        ("MERGED", 77, "PR_observed", False, False),
        ("CLOSED", 78, "PR_observed", True, False),
        ("OPEN", 77, "PR_observed", True, False),
    ],
)
def test_run_dispatch_cycle_manual_done_recognizes_verified_terminal_rename(
    tmp_path: Path,
    state: str,
    observed_number: int,
    resolved_id: str,
    resolved_url_matches: bool,
    settled: bool,
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    canonical_url = "https://github.com/foo/bar/pull/77"
    stored_url = f"https://GitHub.com/Foo/Bar/pull/77/files/{'b' * 40}#diff-abcd"
    renamed_url = f"https://github.com/foo/renamed/pull/{observed_number}"
    task_id = "t-manual-renamed"
    authorization = {
        "pr_url": stored_url,
        "manual_pr_id": "PR_observed",
        "branch_lease": None,
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, pr_url, board_slug) "
            "VALUES (?, 'Archive renamed PR', 'done', 'human', ?, ?, 'b1')",
            (task_id, json.dumps({"close_pr": authorization}), stored_url),
        )

    github_calls = []

    def run(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            github_calls.append(cmd[:3])
        assert not (cmd[0] == "git" and "push" in cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            assert cmd[3] == canonical_url
            assert "id" in cmd[5].split(",")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "id": "PR_observed",
                        "state": state,
                        "url": renamed_url,
                        "headRefOid": "a" * 40,
                        "headRefName": f"task/{task_id}",
                        "isCrossRepository": False,
                    }
                ),
                "",
            )
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert cmd[3:5] == ["--hostname", "github.com"]
            assert "followRenames: true" in cmd[6]
            assert cmd[7:] == ["-f", "owner=foo", "-f", "repo=bar", "-F", "number=77"]
            resolved_url = renamed_url if resolved_url_matches else canonical_url
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {"id": resolved_id, "url": resolved_url},
                            }
                        }
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=tmp_path / "dispatcher.lock",
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run),
        patch.object(dispatcher, "_delete_remote_branch") as unconditional_delete,
    ):
        for _ in range(2):
            assert run_dispatch_cycle(db_path)["ok"] is True

    expected_calls = [["gh", "pr", "view"]]
    if state != "OPEN" and observed_number == 77:
        expected_calls.append(["gh", "api", "graphql"])
    assert github_calls == expected_calls * (1 if settled else 2)
    unconditional_delete.assert_not_called()
    with sqlite3.connect(db_path) as conn:
        status, pr_url, metadata = conn.execute(
            "SELECT status, pr_url, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        actions = conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ? AND action = 'manual_done'",
            (task_id,),
        ).fetchall()
    assert (status, pr_url) == ("done", stored_url)
    meta = json.loads(metadata)
    if settled:
        assert meta == {}
    else:
        assert meta["close_pr"] == authorization
        assert meta["terminal_pr_cleanup"]["owner"]["pr_url"] == stored_url
    assert actions == ([("manual_done",)] if settled else [])


@pytest.mark.parametrize("legacy", ["bare", "url", "null-node"])
def test_done_poll_retires_unverified_close_without_looking_up_a_replacement(
    tmp_path, legacy
):
    import dispatcher
    from dispatcher.scheduler import _terminal_checkout_owner

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-legacy-unverified-close"
    pr_url = "https://github.com/example/repo/pull/7"
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, pr_url, board_slug) "
            "VALUES (?, 'Archive old PR', 'done', 'human', ?, 'b1')",
            (task_id, pr_url),
        )
        metadata = {"close_pr": True if legacy == "bare" else {"pr_url": pr_url}}
        if legacy == "null-node":
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            metadata["terminal_pr_cleanup"] = {
                "manual": True,
                "manual_pr_id": None,
                "owner": _terminal_checkout_owner(row),
            }
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )

    with (
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=tmp_path / "dispatcher.lock",
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch(
            "dispatcher.scheduler._read_pr_for_branch_cleanup",
            return_value={
                "id": "PR_replacement",
                "url": pr_url,
                "state": "OPEN",
            },
        ) as read_pr,
        patch("dispatcher.scheduler._close_terminal_pr") as close_pr,
        patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete_branch,
    ):
        for _ in range(2):
            assert run_dispatch_cycle(db_path)["ok"] is True

    read_pr.assert_not_called()
    close_pr.assert_not_called()
    delete_branch.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["status"] == "done"
    assert json.loads(row["metadata"]) == {
        "terminal_pr_cleanup": False,
        "manual_close_renewal_pr": pr_url,
    }
    with sqlite3.connect(db_path) as conn:
        [(details,)] = conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = 'manual_close_unverified'",
            (task_id,),
        ).fetchall()
    assert "move to Done again" in details


@pytest.mark.parametrize(
    ("returned_node", "state", "confirmed"),
    [
        ("PR_original", "CLOSED", True),
        ("PR_replacement", "CLOSED", False),
        ("PR_original", "OPEN", False),
    ],
)
def test_manual_close_confirmation_requires_the_exact_node(
    tmp_path, returned_node, state, confirmed
):
    from dispatcher.scheduler import _close_terminal_pr

    result = subprocess.CompletedProcess(
        [],
        0,
        json.dumps(
            {
                "data": {
                    "closePullRequest": {
                        "pullRequest": {"id": returned_node, "state": state}
                    },
                }
            }
        ),
        "",
    )
    with (
        (tmp_path / "checkout.lock").open("w") as lock,
        patch("dispatcher.scheduler.subprocess.run", return_value=result) as run,
    ):
        assert (
            _close_terminal_pr("t-manual", "PR_original", tmp_path, lock.fileno())
            is confirmed
        )
    assert "id=PR_original" in run.call_args.args[0]


@pytest.mark.parametrize(
    "journal_key", ["pr_conflict_checkout_journal", "review_fix_checkout_journal"]
)
@pytest.mark.parametrize("cleanup", ["new", "retired", "captured"])
def test_manual_done_does_not_adopt_checkout_with_unresolved_journal(
    tmp_path, journal_key, cleanup
):
    import dispatcher
    from dispatcher.scheduler import _terminal_checkout_owner

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-manual-done-journal"
    pr_url = "https://github.com/example/repo/pull/7"
    workspace = tmp_path / "replacement"
    workspace.mkdir()
    replacement = workspace / "dirty.txt"
    replacement.write_text("remaining work")
    journal = {"id": 7}
    authorization = {
        "pr_url": pr_url,
        "manual_pr_id": "PR_original",
        "branch_lease": None,
    }
    _insert_task(
        db_path,
        id=task_id,
        title="Archive PR but keep checkout",
        status="done",
        assignee="human",
        pr_url=pr_url,
        workspace_path=str(workspace),
        created_at=1,
        updated_at=1,
    )
    metadata = {journal_key: journal, "close_pr": authorization}
    if cleanup == "retired":
        metadata["terminal_pr_cleanup"] = False
    elif cleanup == "captured":
        metadata["terminal_pr_cleanup"] = {
            "manual": True,
            "owner": _terminal_checkout_owner(_read_task(db_path, task_id)),
            "manual_pr_id": "PR_original",
            "repo_path": str(tmp_path),
            "worktree_candidates": [str(workspace)],
        }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )

    with (
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=tmp_path / "dispatcher.lock",
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch("dispatcher.scheduler._checkout_common_repo", return_value=tmp_path),
        patch(
            "dispatcher.scheduler._read_pr_for_branch_cleanup",
            return_value={
                "url": pr_url,
                "id": "PR_original",
                "state": "OPEN",
            },
        ),
        patch("dispatcher.scheduler._close_terminal_pr", return_value=True) as close,
        patch("dispatcher.scheduler._capture_terminal_worktrees") as capture,
        patch("dispatcher.scheduler._resume_terminal_worktree_capture") as resume,
        patch("dispatcher.worktree._provisioned_terminal_inventory") as provisioned,
        patch("dispatcher.worktree._remove_terminal_task_checkout") as remove,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        assert run_dispatch_cycle(db_path)["ok"] is True
    assert [call.args[:2] for call in close.call_args_list] == [
        (task_id, "PR_original")
    ]
    for cleanup_mock in (capture, resume, provisioned, remove):
        cleanup_mock.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["workspace_path"] == str(workspace)
    assert json.loads(row["metadata"]) == {
        journal_key: journal,
        "terminal_pr_cleanup": False,
    }
    assert replacement.read_text() == "remaining work"


def test_replacement_terminal_pr_cannot_adopt_a_parked_checkout(
    tmp_path: Path, git_repo: Path
):
    import dispatcher

    db_path, workspace_root = tmp_path / "test.db", tmp_path / "workspaces"
    _init_test_db(db_path)
    task_id = "t-replaced-park-pr"
    branch = f"task/{task_id}"
    workspace = workspace_root / "b1" / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    original_url = "https://github.com/foo/bar/pull/50"
    replacement_url = "https://github.com/foo/bar/pull/51"
    real_run = subprocess.run

    def git(*args):
        return real_run(
            ["git", *args],
            cwd=git_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("worktree", "add", "-b", branch, str(workspace))
    git("worktree", "lock", str(workspace))
    head = git("rev-parse", branch)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO boards (slug, name) VALUES ('b1', 'Board')")
    _insert_task(
        db_path,
        id=task_id,
        title="Review PR",
        status="blocked",
        assignee="zf-reviewer",
        workspace_path=str(workspace),
        branch_name=branch,
        pr_url=original_url,
    )

    polled = []

    def run(cmd, *args, **kwargs):
        if cmd[0] != "gh":
            return real_run(cmd, *args, **kwargs)
        assert cmd[:3] == ["gh", "pr", "view"]
        ref = cmd[3]
        polled.append(ref)
        assert ref in (branch, original_url, replacement_url)
        replaced = ref == replacement_url
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "id": "PR_replacement" if replaced else "PR_original",
                    "url": replacement_url if replaced else original_url,
                    "state": "MERGED" if replaced else "OPEN",
                    "reviewDecision": "APPROVED",
                    "mergeable": "MERGEABLE",
                    "headRefOid": head,
                    "headRefName": branch,
                    "isCrossRepository": False,
                }
            ),
            "",
        )

    with (
        patch.dict(
            os.environ,
            ZEROFACTORY_WORKSPACES_DIR=str(workspace_root),
            ZEROFACTORY_SKIP_GIT="",
        ),
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=lambda: tmp_path / "dispatcher.lock",
            resolve_task_repo_path=lambda *_, **__: git_repo,
            fetch_pr_review_comments=lambda **_: [],
        ),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run),
        patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete_branch,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        parked = _read_task(db_path, task_id)
        assert (parked["status"], parked["assignee"], parked["workspace_path"]) == (
            "blocked",
            "human",
            str(workspace),
        )
        intent = json.loads(parked["metadata"])["review_park_cleanup"]
        assert (intent["pr_url"], intent["pr_id"]) == (original_url, "PR_original")

        # The checkout is now clean and removable; only authority, not the Git
        # lock, should keep it safe on both terminal and generic Done cleanup.
        git("worktree", "unlock", str(workspace))
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET pr_url = ? WHERE id = ?", (replacement_url, task_id)
            )
        polled.clear()
        for _ in range(2):
            assert run_dispatch_cycle(db_path)["ok"] is True
            task = _read_task(db_path, task_id)
            assert (task["status"], task["pr_url"], task["workspace_path"]) == (
                "done",
                replacement_url,
                str(workspace),
            )
            metadata = json.loads(task["metadata"])
            assert "review_park_cleanup" not in metadata
            assert metadata["terminal_pr_cleanup"] is False
            assert (
                f"worktree {workspace}"
                in git("worktree", "list", "--porcelain").splitlines()
            )
            assert (workspace / "README.md").read_text(
                encoding="utf-8"
            ) == "# Test Repo\n"

    assert polled == [replacement_url]
    delete_branch.assert_not_called()
    with sqlite3.connect(db_path) as conn:
        actions = [action for _, action, _, _ in _task_activity(conn, task_id)]
    assert actions.count("approved") == actions.count("merged") == 1


@pytest.mark.parametrize(
    ("checkout", "binding"),
    [
        ("original", "same-pr"),
        ("same-path-replacement", "same-pr"),
        ("rediscoverable", "same-pr"),
        ("original", "stale-saved-pr"),
        ("same-path-replacement", "stale-saved-pr"),
        ("rediscoverable", "stale-saved-pr"),
        ("same-path-replacement", "stale-owner-task-pr"),
        ("same-path-replacement", "invalid-legacy-pr"),
    ],
)
def test_legacy_park_intent_retires_before_checkout_discovery(
    tmp_path: Path,
    git_repo: Path,
    checkout: str,
    binding: str,
):
    import dispatcher

    db_path, root = tmp_path / "test.db", tmp_path / "workspaces"
    _init_test_db(db_path)
    task_id = "t-legacy-park"
    branch = f"task/{task_id}"
    workspace = root / "b1" / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    original_url = "https://github.com/foo/bar/pull/52"
    saved_url = (
        original_url if binding == "same-pr" else "https://github.com/foo/bar/pull/51"
    )
    legacy_url = "not-a-pr" if binding == "invalid-legacy-pr" else original_url
    legacy_selector = legacy_url if binding in ("same-pr", "stale-saved-pr") else None
    poll_url = legacy_selector or saved_url
    retirement = {"pr_url": legacy_selector, "row_pr_url": saved_url}
    real_run = subprocess.run

    def git(*args):
        return real_run(
            ["git", *args],
            cwd=git_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("worktree", "add", "-b", branch, str(workspace))
    head = git("rev-parse", branch)
    revision = workspace.lstat()
    saved_path = str(workspace)
    if checkout == "same-path-replacement":
        git("worktree", "remove", saved_path)
        git("worktree", "add", saved_path, branch)
        replacement = workspace.lstat()
        assert (replacement.st_dev, replacement.st_ino, replacement.st_ctime_ns) != (
            revision.st_dev,
            revision.st_ino,
            revision.st_ctime_ns,
        )
    elif checkout == "rediscoverable":
        workspace = workspace.with_name("replacement")
        git("worktree", "move", saved_path, str(workspace))

    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO boards (slug, name) VALUES ('b1', 'Board')")
    _insert_task(
        db_path,
        id=task_id,
        title="Legacy park",
        status="blocked",
        assignee="human",
        workspace_path=saved_path,
        branch_name=branch,
        pr_url=saved_url,
    )
    owner = _read_task(db_path, task_id)
    owner_task = {
        key: owner[key]
        for key in ("pr_url", "workspace_path", "worker_pid", "started_at")
    }
    if binding == "stale-owner-task-pr":
        # A valid legacy selector cannot override a row its owner snapshot no longer matches.
        owner_task["pr_url"] = legacy_url
    legacy = {
        "owner": {
            "pr_url": legacy_url,
            "task": owner_task,
            "workspace_path": saved_path,
            "repo_path": str(git_repo),
            "worker": dict.fromkeys(
                ("worker_pid", "worker_execution_id", "worker_process_identity")
            ),
        },
        "checkout": [revision.st_dev, revision.st_ino, revision.st_ctime_ns],
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "pending_review_park_cleanup": legacy,
                        "blocked_reason_type": "approved",
                    }
                ),
                task_id,
            ),
        )

    state = "OPEN"
    polled = []

    def run(cmd, *args, **kwargs):
        if cmd[0] != "gh":
            return real_run(cmd, *args, **kwargs)
        assert cmd[:3] == ["gh", "pr", "view"]
        polled.append((cmd[3], state))
        assert cmd[3] == poll_url
        snapshot = _read_task(db_path, task_id)
        metadata = json.loads(snapshot["metadata"])
        assert "pending_review_park_cleanup" not in metadata
        assert metadata["terminal_pr_cleanup"] is False
        assert metadata["legacy_review_park_pr"] == retirement
        with sqlite3.connect(db_path) as conn:
            actions = [action for _, action, _, _ in _task_activity(conn, task_id)]
        assert actions.count("review_park_cleanup_retired") == 1
        assert snapshot["workspace_path"] == saved_path
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "id": "PR_polled",
                    "url": poll_url,
                    "state": state,
                    "headRefOid": head,
                    "headRefName": branch,
                    "isCrossRepository": False,
                    "mergeable": "CONFLICTING",
                }
            ),
            "",
        )

    with (
        patch.dict(
            os.environ, ZEROFACTORY_WORKSPACES_DIR=str(root), ZEROFACTORY_SKIP_GIT=""
        ),
        patch.object(
            dispatcher,
            "get_dispatcher_lock_path",
            return_value=tmp_path / "dispatcher.lock",
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=git_repo),
        patch.object(dispatcher, "fetch_pr_review_comments", return_value=[]),
        patch.object(
            dispatcher, "_find_checked_out_worktree", return_value=workspace
        ) as discover,
        patch.object(dispatcher, "_handle_pr_conflict_from_github") as route_conflict,
        patch("dispatcher.scheduler.subprocess.run", side_effect=run),
        patch("dispatcher.worktree._terminal_worktree_inventory") as inventory,
        patch("dispatcher.worktree._remove_terminal_task_checkout") as remove_worktree,
        patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete_branch,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
        parked = _read_task(db_path, task_id)
        assert (parked["status"], parked["pr_url"]) == ("blocked", saved_url)
        assert json.loads(parked["metadata"])["legacy_review_park_pr"] == retirement
        assert polled == [(poll_url, "OPEN")]
        for unexpected in (discover, route_conflict, inventory):
            unexpected.assert_not_called()
        state = "MERGED"
        for _ in range(2):
            assert run_dispatch_cycle(db_path)["ok"] is True
            terminal = _read_task(db_path, task_id)
            assert (terminal["status"], terminal["workspace_path"]) == (
                "done",
                saved_path,
            )
            assert workspace.is_dir()
            terminal_meta = json.loads(terminal["metadata"])
            assert terminal_meta["terminal_pr_cleanup"] is False
            assert "legacy_review_park_pr" not in terminal_meta

    assert polled == [(poll_url, "OPEN"), (poll_url, "MERGED")]
    for unexpected in (
        discover,
        route_conflict,
        inventory,
        remove_worktree,
        delete_branch,
    ):
        unexpected.assert_not_called()
    assert (
        f"worktree {workspace}" in git("worktree", "list", "--porcelain").splitlines()
    )
    with sqlite3.connect(db_path) as conn:
        actions = [action for _, action, _, _ in _task_activity(conn, task_id)]
    assert actions.count("review_park_cleanup_retired") == actions.count("merged") == 1


def test_run_dispatch_cycle_awaiting_pr_handles_conflicting_pr(tmp_path: Path):
    """Builder-finished work (running + awaiting_pr) whose GitHub PR still reports
    CONFLICTING falls through to commit/push instead of wiping the worktree and
    re-entering the conflict loop."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = int(time.time())
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-rev-conf")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-rev-conf', 'Fix conflict', 'desc', 'running', 'zf-builder', 'P1', '{\"awaiting_pr\": true}', '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/50', ?, ?)",
            (str(workspace), now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    def fake_subprocess_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        if "status" in cmd:
            return MagicMock(returncode=0, stdout="")
        if "view" in cmd:
            # PR view returns CONFLICTING to simulate GitHub not yet updated
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "url": "https://github.com/foo/bar/pull/50",
                        "mergeable": "CONFLICTING",
                        "reviewDecision": "",
                    }
                ),
            )
        return MagicMock(returncode=0, stdout="")

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "get_git_dir", return_value=None),
        patch.object(dispatcher, "get_status_files", return_value=([], [])),
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(
            dispatcher, "_handle_pr_conflict_from_github"
        ) as mock_handle_github,
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "setup_worktree"),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["prs_opened"] == 1
        mock_handle_github.assert_not_called()

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        task = conn.execute(
            "SELECT status, assignee, title FROM tasks WHERE id = 't-rev-conf'"
        ).fetchone()
        assert task["status"] == "todo"
        assert task["assignee"] == "zf-reviewer"
        assert "[PR Conflict]" not in task["title"]


@pytest.mark.parametrize(
    "outcome",
    [
        "changes",
        "human-hold",
        "human-hold-row-only",
        "human-hold-approved",
        "human-hold-conflict",
        "human-hold-recover",
        "human-hold-cap",
        "saved-pr-fallback",
        "approved",
        "delayed-changes",
        "delayed-approved",
        "interrupt",
        "superseded",
        "audit",
        "checkout",
        "feedback",
        "unsupported-checkout",
        "same-head-approval",
        "new-head-approval",
        "in-flight-approval",
        "stale-old-head-approval",
        "stale-old-head-approval-automerge",
        "stale-approval-on-pending-head",
        "replacement-pr",
        "standing-approval",
        "standing-approval-no-evidence",
        "newer-approval",
        "same-review-id",
        "approval-after-incomplete",
        "older-after-incomplete",
        "equal-after-incomplete",
        "undated-after-incomplete",
        "missing-clock",
        "standing-approval-conflict",
        "standing-approval-incomplete",
        "persistent-conflict",
        "resolution-note",
        "review-required",
        "standing-changes",
    ],
)
def test_run_dispatch_cycle_routes_feedback_from_workerless_reviewer(
    tmp_path: Path,
    git_repo: Path,
    outcome: str,
):
    """Accept feedback before Git, and publish the route only after a fresh checkout."""
    import dispatcher
    from dispatcher.worktree_provision import supports_durable_checkout_add

    db_path, workspace_root = tmp_path / "test.db", tmp_path / "workspaces"
    _init_test_db(db_path)
    task_id, pr_url = "t-reviewer-orphan", "https://github.com/foo/bar/pull/50"
    workspace = workspace_root / "b1" / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    git_run = subprocess.run

    def git(cwd, *args):
        return git_run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout

    git(git_repo, "remote", "add", "origin", str(git_repo))
    git(git_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
    persistent_conflict = outcome == "persistent-conflict"
    human_hold = outcome.startswith("human-hold")
    conflict = persistent_conflict or outcome == "standing-approval-conflict"
    stale_pending = outcome == "stale-approval-on-pending-head"
    replacement_pr = outcome == "replacement-pr"
    unknown_checkout = stale_pending or replacement_pr
    polled_pr_url = pr_url
    if stale_pending:
        old_head = git(workspace, "rev-parse", "HEAD").strip()
    if persistent_conflict:
        (workspace / "README.md").write_text("Task version\n")
        git(workspace, "commit", "-am", "Change README in task")
    tracked_file = workspace / "reviewed.txt"
    tracked_text = "committed review work"
    tracked_file.write_text(tracked_text, encoding="utf-8")
    git(workspace, "add", tracked_file.name)
    git(workspace, "commit", "-m", "Record reviewed work")
    head = git(workspace, "rev-parse", "HEAD").strip()
    dirty_file, dirty_text = workspace / "uncommitted.txt", "uncommitted review work"
    assert git(workspace, "status", "--porcelain") == ""

    approved, delayed = outcome.endswith("approved"), outcome.startswith("delayed")
    stale_old_head = outcome.startswith("stale-old-head-approval")
    automerge_on_fresh = outcome == "stale-old-head-approval-automerge"
    approval_reason = (
        "Reviewer approved; auto-merge failed (merge failed); awaiting human merge"
        if automerge_on_fresh
        else "Reviewer approved; awaiting human merge"
    )
    offsets = {
        "approval-after-incomplete": 1,
        "older-after-incomplete": -1,
        "equal-after-incomplete": 0.5,
        "undated-after-incomplete": None,
        "missing-clock": 1,
        "same-review-id": 1,
    }
    superseding = stale_old_head or outcome in {
        "same-head-approval",
        "new-head-approval",
        "newer-approval",
        "in-flight-approval",
        "approval-after-incomplete",
    }
    standing = (
        stale_old_head
        or outcome in offsets
        or outcome.startswith("standing-approval")
        or outcome in {"newer-approval", "new-head-approval", "in-flight-approval"}
    )
    defer_checkout = (
        unknown_checkout
        or standing
        or superseding
        or conflict
        or outcome
        in {"checkout", "resolution-note", "review-required", "standing-changes"}
    )
    if defer_checkout or outcome == "feedback":
        dirty_file.write_text(dirty_text, encoding="utf-8")
    retry = defer_checkout or outcome in {"interrupt", "audit"}
    reason = (
        "Original review wait"
        if unknown_checkout
        or conflict
        or outcome
        in {
            "checkout",
            "feedback",
            "audit",
            "human-hold",
            "human-hold-row-only",
            "human-hold-approved",
            "human-hold-conflict",
            "human-hold-recover",
            "human-hold-cap",
            "same-head-approval",
            "newer-approval",
            "in-flight-approval",
            "approval-after-incomplete",
        }
        else None
    )
    if outcome == "unsupported-checkout":
        reason = "Original review wait"
    verdict = "APPROVED" if approved else "CHANGES_REQUESTED"
    activity = verdict.lower()
    now = int(time.time()) - 1200
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running, created_at, updated_at) "
            "VALUES ('b1', 'Board', 4, ?, ?)",
            (now - 400, now - 400),
        )
        if outcome == "checkout":
            conn.execute(
                "INSERT INTO tasks (id, status, assignee) VALUES ('parent', 'blocked', 'human')"
            )
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id, link_type) VALUES ('parent', ?, 'blocks')",
                (task_id,),
            )
        if conflict:
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'dispatcher', 'blocked', ?, ?)",
                (task_id, reason, now),
            )
        if outcome in {"feedback", "audit"}:
            rejected = activity if outcome == "audit" else "review_comment"
            conn.execute(
                f"CREATE TRIGGER reject_route BEFORE INSERT ON task_activity WHEN NEW.action = '{rejected}' "
                "BEGIN SELECT RAISE(ABORT, 'route history rejected'); END"
            )
    meta: dict[str, object] = {
        "sessions": [],
        **({"blocked_reason": reason} if reason else {}),
    }
    if outcome == "same-head-approval":
        meta["blocked_reason_type"] = "changes-requested"
    elif human_hold:
        meta["blocked_reason_type"] = "changes-requested"
        if outcome == "human-hold-cap":
            # One review round is already consumed: the next verdict crosses
            # the two-round cap while the operator hold is in force.
            meta["review_round"] = meta["commit_review_count"] = 1
    _insert_task(
        db_path,
        id=task_id,
        title="Review feedback task",
        assignee="human" if outcome == "human-hold-row-only" else "zf-reviewer",
        priority="P1",
        status="blocked" if reason else "running",
        metadata=json.dumps(meta),
        blocked_reason=reason,
        workspace_path=str(workspace),
        pr_url=pr_url,
        created_at=now,
        updated_at=now,
        tags='["automerge"]'
        if stale_pending
        or automerge_on_fresh
        or outcome == "human-hold-approved"
        or (standing and not superseding)
        else "[]",
    )
    seeded = _read_task(db_path, task_id)
    comment_id = "cmt_feedback"
    body = "[AI:zf-reviewer] [Reviewer Feedback] Please add coverage."
    review = dict(
        comment_id=comment_id,
        type="pr_comment",
        author="zf-reviewer",
        state="COMMENTED",
        body=body,
    )
    note = dict(
        review,
        comment_id="cmt_resolution",
        author="zf-builder",
        body="Resolution summary: already verified.",
    )
    cap_comment = dict(
        review,
        comment_id="cmt_cap",
        body="[AI:zf-reviewer] Still incomplete after the released round.",
    )
    cap_recheck = False

    def approval(timestamp, review_id="standing"):
        return dict(
            id=review_id,
            state="APPROVED",
            commit={"oid": head},
            submittedAt=(
                datetime.fromtimestamp(
                    timestamp, timezone(timedelta(hours=-5))
                ).isoformat()
                if timestamp is not None
                else None
            ),
        )

    decision = (
        "APPROVED"
        if standing
        else "REVIEW_REQUIRED"
        if replacement_pr or outcome == "review-required"
        else None
        if delayed
        else verdict
    )
    reviews = (
        [approval(now)]
        if standing
        and (outcome not in offsets or outcome == "same-review-id")
        and outcome != "standing-approval-no-evidence"
        else []
    )
    pr_views, poll, conflict_route = (
        [],
        {"updatedAt": None}
        if outcome in {"in-flight-approval", "missing-clock"}
        else {},
        None,
    )
    if unknown_checkout:
        poll["mergeable"] = "UNKNOWN"
    if outcome == "human-hold-conflict":
        poll["mergeable"] = "CONFLICTING"

    def run_command(cmd, *args, **kwargs):
        if cmd[:3] == ["git", "worktree", "remove"]:
            return remove(cmd, *args, **kwargs)
        if not cmd or cmd[0] != "gh":
            return git_run(cmd, *args, **kwargs)
        with closing(sqlite3.connect(db_path, timeout=0)) as observer:
            has_fence_table = observer.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'zf_checkout_fences'"
            ).fetchone()
            verifying_refresh = (
                has_fence_table
                and observer.execute(
                    "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
                ).fetchone()
            )
        if verifying_refresh:
            assert cmd[3] == polled_pr_url
        else:
            pr_views.append(cmd)
        if outcome == "saved-pr-fallback" and cmd[3] == f"task/{task_id}":
            return subprocess.CompletedProcess(cmd, 1, stdout="")
        if poll.get("unreadable"):
            return MagicMock(returncode=1)
        return MagicMock(
            returncode=0,
            stdout=json.dumps(
                dict(
                    state="OPEN",
                    reviewDecision=decision,
                    url=pr_url.replace("/50", "/51")
                    if replacement_pr and cmd[3] == f"task/{task_id}"
                    else polled_pr_url,
                    mergeable="MERGEABLE",
                    headRefOid=head,
                    reviews=reviews,
                    updatedAt=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                )
                | poll
            ),
        )

    attempt, preserved = 1, None
    real_setup = dispatcher.setup_worktree

    def observe_checkout(phase):
        # Approval and accepted builder feedback are published before Git.
        # Both checkouts are removed without a SQLite writer lock.
        with closing(sqlite3.connect(db_path, timeout=0)) as observer, observer:
            observer.execute("BEGIN IMMEDIATE")
            observer.row_factory = sqlite3.Row
            snapshot = dict(
                observer.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            )
            if human_hold and cap_recheck:
                # The released round crossed the cap: the parked cleanup runs
                # against the operator's cap park, not a review handoff.
                assert (snapshot["status"], snapshot["assignee"]) == (
                    "blocked",
                    "human",
                )
                observer.execute(
                    "INSERT INTO settings (key) VALUES (?)", (f"{phase}-{attempt}",)
                )
                return snapshot
            assert (
                snapshot["status"],
                snapshot["assignee"],
                snapshot["blocked_reason"],
            ) == (
                ("blocked", "human", approval_reason)
                if approved
                else ("todo", "zf-builder", None)
                if human_hold
                else ("blocked" if reason else "todo", "zf-reviewer", reason)
            )
            assert snapshot["workspace_path"] == str(workspace)
            history = _task_activity(observer, task_id)
            assert sum(action == activity for _, action, _, _ in history) == int(
                approved
            )
            meta = json.loads(snapshot["metadata"])
            if approved:
                assert phase == "remove"
                assert [
                    detail for _, action, detail, _ in history if action == "blocked"
                ] == [approval_reason]
                assert meta["review_park_cleanup"]["pr_url"] == polled_pr_url
                assert "pending_review_builder_route" not in meta
                assert meta["processed_review_comment_ids"] == (
                    [comment_id] if superseding else []
                )
                assert sum(
                    action == "review_comment" for _, action, _, _ in history
                ) == int(superseding)
                comments = observer.execute("SELECT body FROM task_comments").fetchall()
                assert len(comments) == int(superseding)
                if superseding:
                    assert body in comments[0][0]
            else:
                expected_ids = (
                    [comment_id, note["comment_id"]]
                    if outcome == "resolution-note" and attempt > 1
                    else [comment_id]
                )
                assert sorted(meta["processed_review_comment_ids"]) == expected_ids
                if human_hold:
                    # The deferred verdict is still pending: its publication
                    # (and the round it carries) happens after this refresh.
                    assert "pending_review_builder_route" in meta
                    if outcome == "human-hold-cap":
                        assert meta["review_round"] == 1
                else:
                    assert not {"review_round", "commit_review_count"} & meta.keys()
                assert (
                    sum(action == "review_comment" for _, action, _, _ in history) == 1
                )
                comments = [
                    row[0] for row in observer.execute("SELECT body FROM task_comments")
                ]
                if human_hold:
                    # The operator's own park comment sits next to the
                    # mirrored review feedback.
                    assert sum(body in comment for comment in comments) == 1
                else:
                    assert body in comments[0]
            if approved or (outcome == "superseded" and phase == "remove"):
                with pytest.raises(
                    sqlite3.IntegrityError, match="task checkout refresh in progress"
                ):
                    observer.execute(
                        "UPDATE tasks SET blocked_reason = ? WHERE id = ?",
                        ("Operator took over", task_id),
                    )
                assert (
                    dict(
                        observer.execute(
                            "SELECT * FROM tasks WHERE id = ?", (task_id,)
                        ).fetchone()
                    )
                    == snapshot
                )
            observer.execute(
                "INSERT INTO settings (key) VALUES (?)", (f"{phase}-{attempt}",)
            )
        return snapshot

    def remove_worktree(cmd, *args, **kwargs):
        nonlocal preserved
        assert (
            Path(next(arg for arg in cmd[3:] if not arg.startswith("--"))) == workspace
        )
        assert ("--force" in cmd) == approved
        if os.name == "nt":
            assert kwargs["startupinfo"].lpAttributeList["handle_list"]
        else:
            assert len(kwargs["pass_fds"]) == 1
        preserved = observe_checkout("remove")
        removed = git_run(cmd, *args, **kwargs)
        if outcome == "interrupt" and attempt == 1:
            raise KeyboardInterrupt
        return removed

    audit_checkout = None

    def setup_worktree(*args, **kwargs):
        nonlocal audit_checkout
        if audit_checkout is None:
            assert not workspace.exists()
        else:
            # After a failed audit, setup must adopt the already refreshed checkout.
            entry = workspace.stat()
            assert (entry.st_dev, entry.st_ino) == audit_checkout
        checkout = real_setup(*args, **kwargs)
        if outcome == "audit" and audit_checkout is None:
            entry = workspace.stat()
            audit_checkout = (entry.st_dev, entry.st_ino)
        observe_checkout("setup")
        return checkout

    def fetch_feedback(**_):
        if outcome == "in-flight-approval" and attempt == 1:
            reviews.append(
                approval(now + 1, "fresh")
            )  # After pr view, before SQLite acceptance.
        if outcome == "resolution-note" and attempt > 1:
            return [note]
        if cap_recheck:
            return [cap_comment]
        return (
            [review]
            if conflict
            or decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}
            or (standing and attempt == 1)
            else []
        )

    spawn = MagicMock(return_value=(None, None))
    automerge = MagicMock(return_value=(False, "merge failed"))
    remove, setup = (
        MagicMock(side_effect=remove_worktree),
        MagicMock(side_effect=setup_worktree),
    )
    feedback_fetch = MagicMock(side_effect=fetch_feedback)
    with (
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_DB": str(db_path),
                "ZEROFACTORY_SKIP_DISPATCHER": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_MAX_REVIEW_ROUNDS": "2",
                "ZEROFACTORY_MAX_CONFLICT_RETRIES": "3",
            },
        ),
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=lambda: tmp_path / "dispatcher.lock",
            resolve_task_repo_path=lambda *_, **__: (
                None if poll.get("no_repo") else git_repo
            ),
            spawn_agent_worker=spawn,
            setup_worktree=setup,
            stop_task_worker=MagicMock(),
            attempt_pr_automerge=automerge,
            fetch_pr_review_comments=feedback_fetch,
        ),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
        patch(
            "dispatcher.scheduler.supports_durable_checkout_add",
            side_effect=lambda repo: (
                outcome != "unsupported-checkout"
                and supports_durable_checkout_add(repo)
            ),
        ) as checkout_supported,
    ):
        if human_hold:
            from dashboard.models import TaskMove, TaskRecoverRequest
            from dashboard.routes.tasks import move_task, recover_task
        if outcome == "human-hold-row-only":
            human_hold_row = _read_task(db_path, task_id)
            human_hold_metadata = json.loads(human_hold_row["metadata"])
            assert human_hold_row["assignee"] == "human"
            assert not (
                {"operator_pr_hold", "operator_pr_hold_feedback"}
                & human_hold_metadata.keys()
            )
        elif outcome.startswith("human-hold"):
            moved = move_task(
                task_id,
                TaskMove(status="human", reason="Operator review hold", actor="user"),
            )
            assert moved["status"] == "blocked"
            human_hold_row = _read_task(db_path, task_id)
            assert human_hold_row["assignee"] == "human"
            human_hold_metadata = json.loads(human_hold_row["metadata"])
            assert human_hold_metadata.get("operator_pr_hold") is True
            assert human_hold_metadata.get("operator_pr_hold_feedback") is True
        if outcome == "interrupt":
            with pytest.raises(KeyboardInterrupt):
                run_dispatch_cycle(db_path)
        else:
            assert run_dispatch_cycle(db_path)["ok"] is True
        if human_hold:
            held = _read_task(db_path, task_id)
            assert (held["status"], held["assignee"], held["blocked_reason"]) == (
                human_hold_row["status"],
                human_hold_row["assignee"],
                human_hold_row["blocked_reason"],
            )
            held_meta = json.loads(held["metadata"])
            if outcome == "human-hold-row-only":
                assert not (
                    {"operator_pr_hold", "operator_pr_hold_feedback"} & held_meta.keys()
                )
            else:
                assert held_meta.get("operator_pr_hold") is True
                assert held_meta.get("operator_pr_hold_feedback") is True
            if outcome == "human-hold-approved":
                assert "pending_review_builder_route" not in held_meta
                automerge.assert_not_called()
                remove.assert_not_called()
                setup.assert_not_called()
                spawn.assert_not_called()
                return
            assert held_meta["processed_review_comment_ids"] == [comment_id]
            pending = held_meta["pending_review_builder_route"]
            assert pending["detail"].startswith("Review feedback received")
            assert pending["builder"] == "zf-builder"
            remove.assert_not_called()
            setup.assert_not_called()
            with sqlite3.connect(db_path) as conn:
                history = _task_activity(conn, task_id)
                assert not any(
                    action == "changes_requested" for _, action, _, _ in history
                )
                comments = [
                    comment
                    for (comment,) in conn.execute(
                        "SELECT body FROM task_comments WHERE task_id = ?", (task_id,)
                    )
                ]
                assert len(comments) == (1 if outcome == "human-hold-row-only" else 2)
                assert any(body in comment for comment in comments)
            if outcome == "human-hold-conflict":
                assert run_dispatch_cycle(db_path)["ok"] is True
                held_again = _read_task(db_path, task_id)
                assert (held_again["status"], held_again["assignee"]) == (
                    "blocked",
                    "human",
                )
                assert "pending_review_builder_route" in json.loads(
                    held_again["metadata"]
                )
                with closing(sqlite3.connect(db_path)) as conn:
                    history = _task_activity(conn, task_id)
                assert not any(
                    action == "changes_requested" for _, action, _, _ in history
                )
                remove.assert_not_called()
                setup.assert_not_called()
                spawn.assert_not_called()
            if outcome == "human-hold-recover":
                moved = recover_task(task_id, TaskRecoverRequest(actor="user"))
                assert (moved["status"], moved["assignee"]) == (
                    "todo",
                    "zf-builder",
                )
            else:
                moved = move_task(
                    task_id,
                    TaskMove(status="todo", assignee="zf-builder", actor="user"),
                )
                assert moved["status"] == "todo"
            released = _read_task(db_path, task_id)
            released_meta = json.loads(released["metadata"])
            assert not (
                {"operator_pr_hold", "operator_pr_hold_feedback"} & released_meta.keys()
            )
            assert released_meta["processed_review_comment_ids"] == [comment_id]
            if outcome == "human-hold-conflict":
                poll.clear()
            # No builder slot is available for the release poll: the deferred
            # verdict must publish on its own, and a generic enqueue must not
            # be able to mask a lost checkpoint.
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) "
                    "VALUES ('max_active_tasks', '0')"
                )
            assert run_dispatch_cycle(db_path)["ok"] is True
            routed = _read_task(db_path, task_id)
            assert (routed["status"], routed["assignee"]) == ("todo", "zf-builder")
            assert routed["blocked_reason"] is None
            routed_meta = json.loads(routed["metadata"])
            assert routed_meta["processed_review_comment_ids"] == [comment_id]
            assert not (
                {"operator_pr_hold", "operator_pr_hold_feedback"} & routed_meta.keys()
            )
            expected_round = 2 if outcome == "human-hold-cap" else 1
            assert (
                routed_meta["review_round"]
                == routed_meta["commit_review_count"]
                == expected_round
            )
            assert routed_meta["last_reviewed_commit"] == head
            assert "pending_review_builder_route" not in routed_meta
            assert feedback_fetch.call_count == (
                3 if outcome == "human-hold-conflict" else 2
            )
            remove.assert_called_once()
            setup.assert_called_once()
            spawn.assert_not_called()
            with closing(sqlite3.connect(db_path)) as conn:
                history = _task_activity(conn, task_id)
                assert [
                    detail
                    for _, action, detail, _ in history
                    if action == "changes_requested"
                ] == [pending["detail"]]
                comments = [
                    comment
                    for (comment,) in conn.execute(
                        "SELECT body FROM task_comments WHERE task_id = ?", (task_id,)
                    )
                ]
            assert sum(body in comment for comment in comments) == 1
            # With a slot, the next cycle dispatches the builder with the
            # routed review context.
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) "
                    "VALUES ('max_active_tasks', '4')"
                )
            assert run_dispatch_cycle(db_path)["ok"] is True
            spawn.assert_called_once()
            spawned_meta = json.loads(spawn.call_args.kwargs["metadata"])
            assert spawned_meta["processed_review_comment_ids"] == [comment_id]
            assert spawned_meta["review_round"] == expected_round
            assert spawned_meta["last_reviewed_commit"] == head
            if outcome == "human-hold-cap":
                # The cap policy stayed in force across the hold: the next
                # review round's fresh verdict crosses the cap and parks for a
                # human instead of routing back again.
                cap_recheck = True
                with sqlite3.connect(db_path) as conn:
                    conn.execute(
                        "UPDATE tasks SET status = 'blocked', assignee = 'zf-reviewer',"
                        " blocked_reason = 'Original review wait' WHERE id = ?",
                        (task_id,),
                    )
                assert run_dispatch_cycle(db_path)["ok"] is True
                parked = _read_task(db_path, task_id)
                parked_meta = json.loads(parked["metadata"])
                assert (parked["status"], parked["assignee"]) == ("blocked", "human")
                assert parked_meta["blocked_reason"].startswith(
                    "Review cap reached (2 rounds"
                )
                assert parked_meta["blocked_reason_type"] == "human-gate"
                assert parked_meta["review_cap_reached"] is True
                assert parked_meta["review_round"] == 3
                assert "pending_review_builder_route" not in parked_meta
                with closing(sqlite3.connect(db_path)) as conn:
                    history = _task_activity(conn, task_id)
                assert (
                    sum(action == "changes_requested" for _, action, _, _ in history)
                    == 1
                )
            return
        if outcome == "saved-pr-fallback":
            assert [cmd[3] for cmd in pr_views[:2]] == [f"task/{task_id}", pr_url]
        if outcome == "unsupported-checkout":
            checkout_supported.assert_called_once_with(git_repo)
            remove.assert_not_called()
            setup.assert_not_called()
            assert workspace.is_dir()
            assert _read_task(db_path, task_id) == seeded
            with closing(sqlite3.connect(db_path)) as reader:
                assert not reader.execute("SELECT 1 FROM task_comments").fetchone()
                assert not reader.execute(
                    "SELECT 1 FROM task_activity "
                    "WHERE task_id = ? AND action IN ('review_comment', 'review_refresh_checkout_captured')",
                    (task_id,),
                ).fetchone()
            return
        if replacement_pr:
            # A branch lookup for another PR cannot replace the saved one,
            # even after mergeability is known.
            poll["mergeable"] = "MERGEABLE"
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert [cmd[3] for cmd in pr_views] == [f"task/{task_id}", pr_url] * 2
            assert _read_task(db_path, task_id) == seeded
            assert dirty_file.read_text(encoding="utf-8") == dirty_text
            with sqlite3.connect(db_path) as conn:
                assert not _task_activity(conn, task_id)
                assert not conn.execute("SELECT 1 FROM task_comments").fetchone()
            feedback_fetch.assert_not_called()
            remove.assert_not_called()
            setup.assert_not_called()
            spawn.assert_not_called()
            automerge.assert_not_called()
            return
        if delayed:
            first = _read_task(db_path, task_id)
            assert (first["status"], first["assignee"]) == ("todo", "zf-reviewer")
            assert json.loads(first["metadata"])["reviewer_orphan_recovered"] is True
            decision = verdict
            assert run_dispatch_cycle(db_path)["ok"] is True
        if defer_checkout or outcome == "feedback":
            assert dirty_file.read_text(encoding="utf-8") == dirty_text
            assert git(workspace, "status", "--porcelain") == "?? uncommitted.txt\n"
            if defer_checkout:
                setup.assert_not_called()
                if not unknown_checkout:
                    preserved = observe_checkout("deferred")
        extra_polls = (
            [
                {"state": None},
                {"headRefOid": None},
                {"url": None},
                {"mergeable": "UNKNOWN"},
                {"unreadable": True},
                {"no_repo": True},
            ]
            if outcome == "standing-approval-incomplete"
            else [{"mergeable": "UNKNOWN"}]
            if outcome == "checkout"
            else []
        )
        if unknown_checkout:
            remove.assert_not_called()
            setup.assert_not_called()
            preserved = _read_task(db_path, task_id)
            pending = json.loads(preserved["metadata"])["pending_review_builder_route"]
            assert preserved["pr_url"] == pending["source"][2] == pr_url
            assert pending["verdict"]["pr_url"] == polled_pr_url
            assert pending["head"] == head
            assert pending["verdict"]["approval_at"] is None
        if retry:
            assert _read_task(db_path, task_id) == preserved
            if outcome == "standing-approval-incomplete":
                pending = json.loads(preserved["metadata"])[
                    "pending_review_builder_route"
                ]
                assert (pending["head"], pending["verdict"]["pr_url"]) == (head, pr_url)
            if outcome in {"audit", "checkout"}:
                with sqlite3.connect(db_path) as conn:
                    if outcome == "audit":
                        assert (preserved["status"], preserved["assignee"]) == (
                            "blocked",
                            "zf-reviewer",
                        )
                        assert "pending_review_builder_route" in json.loads(
                            preserved["metadata"]
                        )
                        assert not any(
                            action == "changes_requested"
                            for _, action, _, _ in _task_activity(conn, task_id)
                        )
                        spawn.assert_not_called()
                        conn.execute("DROP TRIGGER reject_route")
                    else:
                        conn.execute(
                            "UPDATE tasks SET status = 'done' WHERE id = 'parent'"
                        )
            # Quiet recovery reuses only the same head; a later approval wins.
            attempt = 2
            checkout_calls = (remove.call_count, setup.call_count)
            for poll in extra_polls:
                views_before = len(pr_views)
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert _read_task(db_path, task_id) == preserved
                assert dirty_file.read_text(encoding="utf-8") == dirty_text
                assert (remove.call_count, setup.call_count) == checkout_calls
                if not poll.get("no_repo"):
                    assert len(pr_views) > views_before
            poll = (
                {"mergeable": "CONFLICTING"}
                if conflict or outcome == "newer-approval"
                else {}
            )
            if outcome in offsets or outcome == "newer-approval":
                offset = offsets.get(outcome, 1)
                reviews[:] = [
                    approval(
                        now + offset if offset is not None else None,
                        "standing" if outcome == "same-review-id" else "fresh",
                    )
                ]
            if persistent_conflict:
                (git_repo / "README.md").write_text("Main version\n")
                git(git_repo, "commit", "-am", "Change README in main")
            if not (standing or conflict or replacement_pr) and outcome not in {
                "review-required",
                "standing-changes",
            }:
                decision = None
            if stale_pending:
                decision = "APPROVED"
                reviews[:] = [
                    dict(approval(now + 1, "fresh"), commit={"oid": old_head})
                ]
                poll = {"mergeable": "UNKNOWN"}
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert _read_task(db_path, task_id) == preserved
                assert dirty_file.read_text(encoding="utf-8") == dirty_text
                remove.assert_not_called()
                setup.assert_not_called()
                automerge.assert_not_called()
                poll = {"mergeable": "MERGEABLE"}
            if defer_checkout and not stale_old_head:
                dirty_file.unlink()
            if superseding:
                if outcome == "new-head-approval" or stale_old_head:
                    git(
                        workspace,
                        "commit",
                        "--allow-empty",
                        "-m",
                        "Superseding review head",
                    )
                    head = git(workspace, "rev-parse", "HEAD").strip()
                    if stale_old_head:
                        assert run_dispatch_cycle(db_path)["ok"] is True
                        retired = _read_task(db_path, task_id)
                        assert (
                            retired["status"],
                            retired["assignee"],
                            retired["workspace_path"],
                        ) == (
                            preserved["status"],
                            preserved["assignee"],
                            str(workspace),
                        )
                        retired_meta = json.loads(retired["metadata"])
                        assert retired_meta["processed_review_comment_ids"] == [
                            comment_id
                        ]
                        assert (
                            not {"pending_review_builder_route", "review_round"}
                            & retired_meta.keys()
                        )
                        fence = retired_meta["review_approval_requires_head"]
                        assert fence["pr_url"] == pr_url
                        assert "approved_head" not in fence
                        # A later poll must not fall back to the aggregate verdict.
                        assert run_dispatch_cycle(db_path)["ok"] is True
                        assert _read_task(db_path, task_id) == retired
                        assert dirty_file.read_text(encoding="utf-8") == dirty_text
                        remove.assert_not_called()
                        setup.assert_not_called()
                        automerge.assert_not_called()
                    reviews.append(approval(now + 1, "fresh"))
                approved, decision, activity = True, "APPROVED", "approved"
            assert run_dispatch_cycle(db_path)["ok"] is True
        if conflict:
            conflict_route = _read_task(db_path, task_id)
            spawn.assert_not_called()
            assert run_dispatch_cycle(db_path)["ok"] is True
            if (
                not persistent_conflict
            ):  # Return to review after the transient conflict clears.
                poll = {}
                with sqlite3.connect(db_path) as conn:
                    conn.execute(
                        "UPDATE tasks SET status='blocked', assignee='zf-reviewer'"
                    )
                returned = _read_task(db_path, task_id)
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert _read_task(db_path, task_id) == returned

    if conflict:
        spawn.assert_called_once()
        args = spawn.call_args.args
        assert (args[0], args[4], args[5]) == (task_id, "zf-builder", str(workspace))
        assert json.loads(spawn.call_args.kwargs["metadata"])[
            "processed_review_comment_ids"
        ] == [comment_id]
    else:
        spawn.assert_not_called()
    if automerge_on_fresh:
        # Only the fresh GitHub review authorizes the new head in this case.
        automerge.assert_called_once_with(pr_url, git_repo, expected_head=head)
    else:
        automerge.assert_not_called()
    task = conflict_route or _read_task(db_path, task_id)
    with sqlite3.connect(db_path) as conn:
        history = list(conn.execute("SELECT action, details FROM task_activity"))
        actions = [action for action, _ in history]
        comments = [text for (text,) in conn.execute("SELECT body FROM task_comments")]
        probes = [key for (key,) in conn.execute("SELECT key FROM settings")]
    if outcome == "feedback":
        remove.assert_not_called()
        setup.assert_not_called()
        assert task == seeded and not actions and not comments
        return

    if outcome != "standing-approval-incomplete":
        assert len(pr_views) == (
            1
            + (delayed or retry)
            + len(extra_polls)
            + (outcome == "saved-pr-fallback")
            + (1 + (not persistent_conflict) if conflict else 0)
            + 2 * stale_old_head
            + stale_pending
        )
    refresh_retired = outcome == "new-head-approval" or stale_old_head
    if outcome == "audit":
        # A rejected route publication must not delete the replacement on retry.
        remove.assert_called_once()
        entry = workspace.stat()
        assert (entry.st_dev, entry.st_ino) == audit_checkout
    elif refresh_retired:
        # Fresh approval settles the review, not the retired refresh's local checkout.
        remove.assert_not_called()
        setup.assert_not_called()
    else:
        remove.assert_called_once()
        assert setup.call_count == int(not approved)
    for phase, mock in (("remove", remove), ("setup", setup)):
        assert sum(key.startswith(f"{phase}-") for key in probes) == mock.call_count
    assert ("worker_recovered" in actions) == (reason is None)
    assert (task["status"], task["assignee"]) == (
        ("blocked", "human") if approved else ("todo", "zf-builder")
    )
    assert task["workspace_path"] == (
        None if approved and not refresh_retired else str(workspace)
    )
    assert actions.count(activity) == 1
    if approved:
        meta = json.loads(task["metadata"])
        if refresh_retired:
            assert meta["terminal_pr_cleanup"] is False
            assert "review_park_cleanup" not in meta
            assert git(workspace, "rev-parse", "HEAD").strip() == head
            assert tracked_file.read_text(encoding="utf-8") == tracked_text
            assert git(workspace, "status", "--porcelain") == (
                "?? uncommitted.txt\n" if stale_old_head else ""
            )
            if stale_old_head:
                assert dirty_file.read_text(encoding="utf-8") == dirty_text
        else:
            assert not workspace.exists()
            park = meta["review_park_cleanup"]
            assert park["checkout_anchor"] == str(workspace)
            assert park["pr_url"] == polled_pr_url
            assert park["owner"]["workspace_path"] is None
        assert task["blocked_reason"] == approval_reason
        assert [detail for action, detail in history if action == "blocked"] == [
            approval_reason
        ]
    if superseding:
        assert (
            actions.count("blocked")
            == actions.count("review_comment")
            == len(comments)
            == 1
        )
        assert "changes_requested" not in actions
        meta = json.loads(task["metadata"])
        assert meta["processed_review_comment_ids"] == [comment_id]
        assert not {"pending_review_builder_route", "review_round"} & meta.keys()
    elif not approved:
        assert task["blocked_reason"] is None
        assert "approved" not in actions and actions.count("pr_conflict") == int(
            conflict
        )
        meta = json.loads(task["metadata"])
        assert meta["review_round"] == meta["commit_review_count"] == 1
        assert meta["last_reviewed_commit"] == head
        if outcome == "standing-approval-incomplete":
            assert task["pr_url"] == pr_url
            assert "pending_review_builder_route" not in meta
            assert git(workspace, "rev-parse", "HEAD").strip() == head
        expected_ids = (
            [comment_id, note["comment_id"]]
            if outcome == "resolution-note"
            else [comment_id]
        )
        assert sorted(meta["processed_review_comment_ids"]) == expected_ids
        assert actions.count("review_comment") == 1 and len(comments) == len(
            expected_ids
        ) + int(conflict)
        if conflict:
            assert (
                meta["conflict_retries"] == 1
                and "pending_review_builder_route" not in meta
            )
            assert ("blocked", reason) in history and sum(
                body in text for text in comments
            ) == 1
        if outcome == "resolution-note":
            assert any(note["body"] in text for text in comments)
        assert git(workspace, "status", "--porcelain") == (
            "UU README.md\n" if persistent_conflict else ""
        )
        assert tracked_file.read_text(encoding="utf-8") == tracked_text


@pytest.mark.parametrize(
    ("automerge_enabled", "queued"),
    [(False, False), (True, False), (True, True)],
    ids=["off", "failed", "queued"],
)
@pytest.mark.parametrize(
    "audit_barrier",
    [
        None,
        "title-only",
        "legacy-ambiguous-update",
        "new-reason",
        "left-blocked",
        "relinked",
        "workspace-replaced",
        "late-workspace-replaced",
        "late-title-only",
        "late-reapproved",
        "post-merge-workspace-replaced",
    ],
)
def test_local_approval_after_changed_head_feedback(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    automerge_enabled: bool,
    queued: bool,
    audit_barrier: str | None,
):
    import dispatcher
    from dashboard.models import TaskUpdate
    from dashboard.routes.tasks import update_task
    from dispatcher.github_pr import _AUTOMERGE_QUEUED
    from dispatcher.scheduler import _poll_pr_and_route_review, _review_checkout_fence

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id, pr_url = "t-local-approval", "https://github.com/foo/bar/pull/50"
    saved_pr_url = pr_url + "/files" if audit_barrier == "title-only" else pr_url
    workspace_root = tmp_path / "workspaces"
    workspace = workspace_root / "b1" / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    monkeypatch.setenv("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2")
    git_run = subprocess.run

    def git(cwd, *args):
        return git_run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    branch = f"task/{task_id}"
    git(git_repo, "worktree", "add", "-b", branch, str(workspace))
    original_head = git(workspace, "rev-parse", "HEAD")
    now = int(time.time())
    _insert_task(
        db_path,
        id=task_id,
        title="Review fix",
        status="blocked",
        assignee="human",
        workspace_path=str(workspace),
        pr_url=saved_pr_url,
        branch_name=branch,
        tags='["automerge"]' if automerge_enabled else "[]",
        blocked_reason="approved",
        metadata=json.dumps(
            dict(blocked_reason="approved", blocked_reason_type="approved")
        ),
        created_at=now,
        updated_at=now,
    )

    def record_local_block(conn):
        return conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'zf-reviewer', 'blocked', 'approved', ?)",
            (task_id, now),
        ).lastrowid

    with sqlite3.connect(db_path) as conn:
        record_local_block(conn)

    pr = dict(
        state="OPEN",
        url=pr_url,
        mergeable="UNKNOWN",
        headRefOid=original_head,
        reviewDecision="APPROVED",
        reviews=[
            dict(id="old-review", state="APPROVED", commit={"oid": original_head})
        ],
    )
    comments = [
        dict(
            comment_id="first-feedback",
            type="pr_comment",
            author="zf-reviewer",
            state="COMMENTED",
            body="[AI:zf-reviewer] [Reviewer Feedback] Please add coverage.",
        )
    ]

    def run_command(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            return MagicMock(returncode=0, stdout=json.dumps(pr))
        return git_run(cmd, *args, **kwargs)

    def setup_worktree(*_args, **_kwargs):
        git(git_repo, "worktree", "add", str(workspace), branch)
        return str(workspace)

    def poll():
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            _poll_pr_and_route_review(
                conn,
                cursor,
                row,
                json.loads(row["metadata"]),
                row["workspace_path"],
                git_repo,
                "b1",
                None,
                db_path,
                now,
            )
        return _read_task(db_path, task_id)

    automerge = MagicMock()
    inject_race = False
    replace_after_merge = False
    is_automerge_enabled = dispatcher.is_task_automerge_enabled

    def edit_during_poll():
        # Both edits occur in the same second; the final task row is identical.
        before = _read_task(db_path, task_id)
        with (
            _dispatch_context(db_path, tmp_path, MagicMock()),
            patch(
                "dashboard.routes.tasks.time.time", return_value=before["updated_at"]
            ),
        ):
            if audit_barrier in {
                "late-workspace-replaced",
                "post-merge-workspace-replaced",
            }:
                update_task(task_id, TaskUpdate(workspace_path=str(workspace.parent)))
                update_task(task_id, TaskUpdate(workspace_path=str(workspace)))
            elif audit_barrier == "late-reapproved":
                with sqlite3.connect(db_path) as conn:
                    record_local_block(conn)
            else:
                update_task(task_id, TaskUpdate(title=before["title"]))
        assert _read_task(db_path, task_id) == before

    def check_automerge(*args):
        nonlocal inject_race
        if inject_race:
            inject_race = False
            edit_during_poll()
        return is_automerge_enabled(*args)

    @contextmanager
    def checkout_fence(*args):
        nonlocal replace_after_merge
        with _review_checkout_fence(*args) as fd:
            yield fd
        if replace_after_merge and automerge.called:
            replace_after_merge = False
            edit_during_poll()

    def merge_with_fence(*_args, expected_head):
        assert expected_head == fixed_head
        with closing(sqlite3.connect(db_path, timeout=0)) as conn, conn:
            # GitHub I/O holds a committed checkout fence, not a writer.
            conn.execute("BEGIN IMMEDIATE")
            with pytest.raises(
                sqlite3.IntegrityError, match="checkout refresh in progress"
            ):
                conn.execute(
                    "UPDATE tasks SET workspace_path = NULL WHERE id = ?", (task_id,)
                )
        return (True, _AUTOMERGE_QUEUED) if queued else (False, "merge failed")

    automerge.side_effect = merge_with_fence
    with (
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
        patch("dispatcher.scheduler._review_checkout_fence", checkout_fence),
        patch.multiple(
            dispatcher,
            fetch_pr_review_comments=lambda **_: comments,
            setup_worktree=setup_worktree,
            attempt_pr_automerge=automerge,
            is_task_automerge_enabled=check_automerge,
        ),
    ):
        pending = json.loads(poll()["metadata"])["pending_review_builder_route"]
        assert pending["head"] == original_head

        git(workspace, "commit", "--allow-empty", "-m", "Updated PR")
        pr.update(headRefOid=git(workspace, "rev-parse", "HEAD"), mergeable="MERGEABLE")
        stale = poll()
        assert "pending_review_builder_route" not in json.loads(stale["metadata"])
        assert stale["workspace_path"] == str(workspace)
        assert poll() == stale
        automerge.assert_not_called()

        comments.append(dict(comments[0], comment_id="changed-head-feedback"))
        builder = poll()
        assert (builder["status"], builder["assignee"]) == ("todo", "zf-builder")
        assert (
            "changed-head-feedback"
            in json.loads(builder["metadata"])["processed_review_comment_ids"]
        )
        automerge.assert_not_called()

        # Model the persisted reviewer block after the builder's fix and handoff.
        # The old and new local block events deliberately share the same clock.
        git(workspace, "commit", "--allow-empty", "-m", "Builder fix")
        fixed_head = git(workspace, "rev-parse", "HEAD")
        with sqlite3.connect(db_path) as conn:
            meta = dict(
                json.loads(builder["metadata"]),
                blocked_reason="approved",
                blocked_reason_type="approved",
            )
            if audit_barrier == "title-only":
                meta["review_approval_requires_head"]["pr_url"] = saved_pr_url
            conn.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', "
                "metadata = ?, blocked_reason = 'approved' WHERE id = ?",
                (json.dumps(meta), task_id),
            )
            local_approval_id = record_local_block(conn)
            barrier = {
                "new-reason": ("blocked", "Needs another review"),
                "left-blocked": ("status_change", "blocked -> todo"),
                "legacy-ambiguous-update": ("update", "title updated"),
            }.get(audit_barrier)
            if barrier is not None:
                conn.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'user', ?, ?, ?)",
                    (task_id, *barrier, now),
                )
        if audit_barrier in {"title-only", "relinked", "workspace-replaced"}:
            with _dispatch_context(db_path, tmp_path, MagicMock()):
                update_task(task_id, TaskUpdate(title="Clarified title"))
                if audit_barrier == "relinked":
                    update_task(
                        task_id, TaskUpdate(pr_url=pr_url.replace("/50", "/51"))
                    )
                    update_task(task_id, TaskUpdate(pr_url=pr_url))
                elif audit_barrier == "workspace-replaced":
                    update_task(
                        task_id,
                        TaskUpdate(
                            title="Replacement", workspace_path=str(workspace.parent)
                        ),
                    )
                    update_task(
                        task_id,
                        TaskUpdate(title="Restored", workspace_path=str(workspace)),
                    )
            with sqlite3.connect(db_path) as conn:
                updates = [
                    row[0]
                    for row in conn.execute(
                        "SELECT details FROM task_activity WHERE task_id = ? AND action = 'update' ORDER BY id",
                        (task_id,),
                    )
                ]
            assert updates[0] == "title updated; checkout ownership unchanged"
            if audit_barrier != "title-only":
                assert len(updates) == 3 and all(
                    "checkout ownership changed" in detail for detail in updates[1:]
                )
        with sqlite3.connect(db_path) as conn:
            # The dashboard writes a blocked audit even for a same-reason operator move.
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'blocked', 'approved', ?)",
                (task_id, now),
            )

        # A fresh event from the checkout must still not approve a different head.
        assert poll()["workspace_path"] == str(workspace)
        automerge.assert_not_called()
        dirty_file = workspace / "uncommitted.txt"
        if not automerge_enabled:
            dirty_file.write_text("keep this", encoding="utf-8")
        pr["headRefOid"] = fixed_head
        if audit_barrier in {
            "late-workspace-replaced",
            "late-title-only",
            "late-reapproved",
        }:
            inject_race = True
        if audit_barrier == "post-merge-workspace-replaced" and automerge_enabled:
            replace_after_merge = True
            without_approval = poll()
            assert not replace_after_merge
            automerge.assert_called_once_with(
                pr_url, git_repo, expected_head=fixed_head
            )
            assert without_approval["blocked_reason"] == "approved"
            assert without_approval["workspace_path"] == str(workspace)
            assert (
                "approved_head"
                not in json.loads(without_approval["metadata"])[
                    "review_approval_requires_head"
                ]
            )
            assert poll() == without_approval
            automerge.assert_called_once_with(
                pr_url, git_repo, expected_head=fixed_head
            )
            automerge.reset_mock()
            with sqlite3.connect(db_path) as conn:
                local_approval_id = record_local_block(conn)
        elif audit_barrier not in {
            None,
            "title-only",
            "late-title-only",
            "post-merge-workspace-replaced",
        }:
            without_approval = poll()
            assert not inject_race
            assert without_approval["blocked_reason"] == "approved"
            assert without_approval["workspace_path"] == str(workspace)
            assert (
                "approved_head"
                not in json.loads(without_approval["metadata"])[
                    "review_approval_requires_head"
                ]
            )
            automerge.assert_not_called()
            with sqlite3.connect(db_path) as conn:
                local_approval_id = record_local_block(conn)
        approved = poll()
        assert not inject_race
        expected = "approved"
        if automerge_enabled:
            expected = (
                "Reviewer approved; waiting for GitHub auto-merge"
                if queued
                else "Reviewer approved; auto-merge failed (merge failed); awaiting human merge"
            )
            automerge.assert_called_once_with(
                pr_url, git_repo, expected_head=fixed_head
            )
        else:
            automerge.assert_not_called()
        assert (
            approved["status"],
            approved["assignee"],
            approved["blocked_reason"],
        ) == (
            "blocked",
            "human",
            expected,
        )
        assert approved["pr_url"] == saved_pr_url
        approval = json.loads(approved["metadata"])["review_approval_requires_head"]
        assert approval["approved_head"] == fixed_head
        assert approval["block_id"] == local_approval_id
        if automerge_enabled:
            assert approved["workspace_path"] is None
        else:
            assert approved["workspace_path"] == str(workspace)
            assert dirty_file.read_text(encoding="utf-8") == "keep this"

        def assert_same_approval(actual):
            actual_meta = json.loads(actual["metadata"])
            approved_meta = json.loads(approved["metadata"])
            assert sorted(actual_meta.pop("processed_review_comment_ids")) == sorted(
                approved_meta.pop("processed_review_comment_ids")
            )
            assert dict(actual, metadata=actual_meta) == dict(
                approved, metadata=approved_meta
            )

        # Both failed and queued merges keep the exact approval on the selected head.
        assert_same_approval(poll())
        assert automerge.call_count == 2 * int(automerge_enabled)

        # Neither a stale GitHub verdict nor the now-parked local one covers H4.
        pr["headRefOid"] = "new-unreviewed-head"
        assert_same_approval(poll())
        assert automerge.call_count == 2 * int(automerge_enabled)


@pytest.mark.parametrize("legacy_queue", [False, True])
def test_same_head_rereview_cannot_revive_ready_builder_route(
    tmp_path: Path,
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_queue: bool,
):
    import dispatcher
    from dispatcher.scheduler import _poll_pr_and_route_review
    from dispatcher.state_machine import transition_task

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id, pr_url = "same-head-rereview", "https://github.com/foo/bar/pull/52"
    branch = f"task/{task_id}"
    workspace_root = tmp_path / "workspaces"
    workspace = workspace_root / "b1" / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    git_run = subprocess.run
    git_run(
        ["git", "worktree", "add", "-b", branch, str(workspace)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    head = git_run(
        ["git", "rev-parse", "HEAD"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    now = int(time.time())
    processed_id = "already-accepted"
    verdict = dict(
        pr_url=pr_url, decision="CHANGES_REQUESTED", approval_id=None, approval_at=None
    )
    pending = dict(
        source=["blocked", "human", pr_url, "approved"],
        head=head,
        builder="zf-builder",
        round=1,
        verdict=verdict,
        detail="Previously accepted feedback",
    )
    _insert_task(
        db_path,
        id=task_id,
        status="blocked",
        assignee="human",
        blocked_reason="approved",
        board_slug="b1",
        workspace_path=str(workspace),
        pr_url=pr_url,
        branch_name=branch,
        metadata=json.dumps(
            dict(
                pending_review_builder_route=pending,
                processed_review_comment_ids=[processed_id],
                blocked_reason="approved",
                blocked_reason_type="approved",
                review_approval_requires_head=dict(pr_url=pr_url, block_id=0),
            )
        ),
        created_at=now,
        updated_at=now,
    )
    comments = [
        dict(
            comment_id=processed_id,
            type="pr_comment",
            author="zf-reviewer",
            state="COMMENTED",
            body="[AI:zf-reviewer] [Reviewer Feedback] Please add coverage.",
        )
    ]
    pr = dict(
        state="OPEN",
        url=pr_url,
        mergeable="MERGEABLE",
        headRefOid=head,
        reviewDecision="CHANGES_REQUESTED",
        reviews=[],
    )

    def run_command(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            return MagicMock(returncode=0, stdout=json.dumps(pr))
        return git_run(cmd, *args, **kwargs)

    remove = MagicMock()
    setup = MagicMock()
    spawn = MagicMock(return_value=(None, None))
    with (
        closing(sqlite3.connect(db_path)) as conn,
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=lambda: tmp_path / "dispatcher.lock",
            resolve_task_repo_path=lambda *_, **__: git_repo,
            fetch_pr_review_comments=lambda **_: comments,
            setup_worktree=setup,
            _remove_worktree=remove,
            spawn_agent_worker=spawn,
        ),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
    ):
        conn.row_factory = sqlite3.Row
        if legacy_queue:
            # Model a queued re-review created before the authorization fix.
            with conn:
                conn.execute(
                    "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', blocked_reason = NULL "
                    "WHERE id = ?",
                    (task_id,),
                )
            monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
            assert run_dispatch_cycle(db_path)["ok"] is True
            spawn.assert_called_once()
            assert "pending_review_builder_route" not in json.loads(
                spawn.call_args.kwargs["metadata"]
            )
        else:
            transition_task(
                conn, task_id, "todo", target_assignee="zf-reviewer", actor="user"
            )
        assert "pending_review_builder_route" not in json.loads(
            _read_task(db_path, task_id)["metadata"]
        )

        # Restore the same source tuple by recording the new reviewer's verdict.
        transition_task(
            conn,
            task_id,
            "blocked",
            target_assignee="human",
            blocked_reason="approved",
            metadata_patch={"blocked_reason_type": "approved"},
            actor="zf-reviewer",
        )
        cursor = conn.cursor()
        with conn:
            row = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            _poll_pr_and_route_review(
                conn,
                cursor,
                row,
                json.loads(row["metadata"]),
                row["workspace_path"],
                git_repo,
                "b1",
                None,
                db_path,
                now,
            )

        final = _read_task(db_path, task_id)
        assert (
            final["status"],
            final["assignee"],
            final["pr_url"],
            final["blocked_reason"],
        ) == tuple(pending["source"])
        assert final["workspace_path"] == str(workspace)
        meta = json.loads(final["metadata"])
        assert meta["review_approval_requires_head"]["approved_head"] == head
        assert meta["processed_review_comment_ids"] == [processed_id]
        assert "pending_review_builder_route" not in meta
        assert not cursor.execute("SELECT 1 FROM task_comments").fetchone()
        assert not cursor.execute(
            "SELECT 1 FROM task_activity WHERE action IN ('review_comment', 'changes_requested')"
        ).fetchone()
        remove.assert_not_called()
        setup.assert_not_called()


@pytest.mark.parametrize(
    ("park", "probe", "expected"),
    [
        ("quiet", "entry", "queue"),
        ("quiet", "auto", "queue"),
        ("legacy", "entry", "queue"),
        ("queued", "entry", "queue"),
        ("quiet", "absent", "manual"),
        ("canceled", "absent", "manual"),
        ("quiet", "missing-entry", "unknown"),
        ("quiet", "missing-auto", "unknown"),
        ("quiet", "wrong-node", "unknown"),
        ("quiet", "wrong-url", "unknown"),
        ("quiet", "wrong-head", "unknown"),
        ("quiet", "closed", "unknown"),
        ("stale-queued", "entry", "unknown"),
        ("wrong-queued-url", "entry", "unknown"),
        ("blocked", "absent", "blocked"),
    ],
)
def test_approved_park_display_requires_bound_merge_probe(
    tmp_path,
    monkeypatch,
    park,
    probe,
    expected,
):
    import dispatcher
    from dispatcher import pipeline_observation, scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-approved-display"
    head, pr_id = "a" * 40, "PR_approved"
    pr_url = "https://github.com/foo/bar/pull/52"
    other_url = "https://github.com/foo/bar/pull/53"
    meta = {"blocked_reason_type": "approved"}
    _insert_task(
        db_path,
        id=task_id,
        title="Approved PR",
        status="blocked",
        assignee="human",
        workspace_path=None,
        pr_url=pr_url,
        metadata=json.dumps(meta),
        created_at=1,
        updated_at=1,
    )
    if park == "legacy":
        meta["review_park_cleanup"] = dict(
            pr_id=pr_id,
            pr_url=pr_url,
            automerge_queued=True,
            repo_path=str(tmp_path.resolve()),
            checkout_anchor=str(tmp_path / "retired-checkout"),
            owner=dict(
                scheduler._terminal_checkout_owner(_read_task(db_path, task_id)),
                worker={"worker_pid": None, "started_at": None},
                worker_execution_id=None,
                worker_process_identity=None,
                worker_metadata_pid=None,
            ),
        )
    elif park in ("queued", "stale-queued", "wrong-queued-url", "canceled"):
        meta["review_queued_approval"] = dict(
            pr_id=pr_id,
            pr_url=other_url if park == "wrong-queued-url" else pr_url,
            head="b" * 40 if park == "stale-queued" else head,
            canceled=park == "canceled",
        )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id)
        )
    before = _read_task(db_path, task_id)

    pr = dict(
        id=pr_id,
        url=pr_url,
        state="OPEN",
        headRefOid=head,
        autoMergeRequest=None,
        mergeStateStatus="BLOCKED" if park == "blocked" else "CLEAN",
        isDraft=False,
        mergeable="MERGEABLE",
        reviewDecision="APPROVED",
        reviews=[{"id": "R_approval", "state": "APPROVED", "commit": {"oid": head}}],
    )
    node = dict(
        id=pr_id,
        url=pr_url,
        state="OPEN",
        headRefOid=head,
        autoMergeRequest=None,
        mergeQueueEntry=None,
    )
    if probe in ("entry", "missing-auto"):
        node["mergeQueueEntry"] = {"id": "MQE_active"}
    if probe == "auto":
        node["autoMergeRequest"] = {"enabledAt": "2026-01-01T00:00:00Z"}
    if probe == "missing-entry":
        del node["mergeQueueEntry"]
    elif probe == "missing-auto":
        del node["autoMergeRequest"]
    elif probe == "wrong-node":
        node["id"] = "PR_other"
    elif probe == "wrong-url":
        node["url"] = other_url
    elif probe == "wrong-head":
        node["headRefOid"] = "b" * 40
    elif probe == "closed":
        node["state"] = "CLOSED"

    probes = []

    def run(cmd, **_kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = pr
        elif cmd[:3] == ["gh", "api", "graphql"]:
            fields = dict(arg.split("=", 1) for arg in cmd if "=" in arg)
            assert fields["id"] == pr_id
            probes.append(fields["id"])
            payload = {"data": {"node": node}}
        else:
            pytest.fail(f"Unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    published = []
    monkeypatch.setattr(scheduler.subprocess, "run", run)
    monkeypatch.setattr(dispatcher, "fetch_pr_review_comments", lambda **_: [])
    monkeypatch.setattr(
        pipeline_observation, "begin_pr_observation", lambda *_: ("park", 0)
    )
    monkeypatch.setattr(
        pipeline_observation,
        "publish_pr_observation",
        lambda *args: published.append(args[-1]),
    )
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert scheduler._poll_pr_and_route_review(
            conn,
            cursor,
            row,
            meta,
            None,
            tmp_path,
            "b1",
            None,
            db_path,
            2,
        )

    assert [fact["result"] for fact in published] == [expected]
    assert probes == ([] if park in ("blocked", "wrong-queued-url") else [pr_id])
    assert _read_task(db_path, task_id) == before


def test_dispatch_cycle_bounds_optional_approved_park_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import dispatcher
    from dispatcher import scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE task_pr_observations (task_id TEXT PRIMARY KEY, "
            "revision INTEGER, audit_watermark INTEGER, details TEXT)"
        )

    quiet_ids = {f"PR_{n}" for n in range(1, 7)}
    queued_id = "PR_queued"
    prs_by_ref = {}
    prs_by_id = {}
    for number, pr_id in enumerate([*sorted(quiet_ids), queued_id], 1):
        pr_url = f"https://github.com/foo/bar/pull/{number}"
        head = f"{number:040x}"
        pr = dict(
            id=pr_id,
            url=pr_url,
            state="OPEN",
            headRefOid=head,
            mergeStateStatus="CLEAN",
            isDraft=False,
            mergeable="MERGEABLE",
            reviewDecision="APPROVED",
            reviews=[
                {"id": f"R_{number}", "state": "APPROVED", "commit": {"oid": head}}
            ],
        )
        prs_by_ref[f"task/{pr_id}"] = prs_by_ref[pr_url] = prs_by_id[pr_id] = pr
        meta = {"blocked_reason_type": "approved"}
        if pr_id == queued_id:
            meta["review_queued_approval"] = dict(pr_id=pr_id, pr_url=pr_url, head=head)
        _insert_task(
            db_path,
            id=pr_id,
            title="Approved PR",
            status="blocked",
            assignee="human",
            pr_url=pr_url,
            metadata=json.dumps(meta),
            created_at=1,
            updated_at=1,
        )

    probes = []
    pr_views = []
    queue_active = True

    def run(cmd, **_kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = prs_by_ref[cmd[3]]
            pr_views.append(payload["id"])
        elif cmd[:3] == ["gh", "api", "graphql"]:
            pr_id = next(
                arg.removeprefix("id=") for arg in cmd if arg.startswith("id=")
            )
            probes.append(pr_id)
            node = dict(prs_by_id[pr_id], autoMergeRequest=None, mergeQueueEntry=None)
            if pr_id == queued_id and queue_active:
                node["mergeQueueEntry"] = {"id": "MQE_active"}
            payload = {"data": {"node": node}}
        else:
            pytest.fail(f"Unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setattr(scheduler.subprocess, "run", run)
    monkeypatch.setattr(dispatcher, "resolve_task_repo_path", lambda *_, **__: tmp_path)
    monkeypatch.setattr(dispatcher, "fetch_pr_review_comments", lambda **_: [])
    monkeypatch.setattr(dispatcher, "is_task_automerge_enabled", lambda *_: False)
    before = {pr_id: _read_task(db_path, pr_id) for pr_id in prs_by_id}
    covered = set()
    routing_order = None
    with _dispatch_context(
        db_path,
        tmp_path,
        MagicMock(),
        ZEROFACTORY_SKIP_GIT="",
        ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
    ):
        for cycle in range(4):
            # Keep three rounds identical, then exercise routing cancellation
            # with the optional budget still in use.
            queue_active = cycle < 3
            probes.clear()
            pr_views.clear()
            assert run_dispatch_cycle(db_path)["ok"] is True
            if routing_order is None:
                routing_order = pr_views.copy()
            assert pr_views == routing_order
            assert set(pr_views) == set(prs_by_id)
            assert probes.count(queued_id) == 1
            optional_probes = {probe for probe in probes if probe != queued_id}
            assert len(probes) == 3
            assert len(optional_probes) == 2
            if queue_active:
                assert optional_probes.isdisjoint(covered)
                covered.update(optional_probes)
                assert _read_task(db_path, queued_id) == before[queued_id]
            with closing(sqlite3.connect(db_path)) as conn:
                observations = dict(
                    conn.execute("SELECT task_id, details FROM task_pr_observations")
                )
            assert {
                pr_id: json.loads(observations[pr_id])["result"] for pr_id in quiet_ids
            } == {
                pr_id: "manual" if pr_id in optional_probes else "unknown"
                for pr_id in quiet_ids
            }

    assert covered == quiet_ids
    queued = _read_task(db_path, queued_id)
    assert json.loads(queued["metadata"])["review_queued_approval"]["canceled"] is True
    assert {pr_id: _read_task(db_path, pr_id) for pr_id in quiet_ids} == {
        pr_id: before[pr_id] for pr_id in quiet_ids
    }


def test_run_dispatch_cycle_reclaims_stalled_packaging_slot(tmp_path: Path):
    """Expired workerless packaging is reaped before another task is dispatched."""
    import dispatcher
    from dispatcher.config import _active_workers

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = int(time.time())
    workspace_root = tmp_path / "workspaces"
    next_workspace = _task_workspace(workspace_root, "t-next")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running, created_at, updated_at) VALUES ('b1', 'Board', 3, ?, ?)",
            (now - 1000, now - 1000),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-stalled-packaging', 'Stalled packaging', '', 'running', 'zf-builder', 'P2', ?, '[]', '', '', '', 'b1', '', '', ?, ?)",
            (json.dumps({"awaiting_pr": True, "sessions": []}), now - 600, now - 600),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-capacity-holder', 'Capacity holder', '', 'running', 'zf-builder', 'P1', ?, '[]', '', '', '', 'b1', '', '', ?, ?)",
            (
                json.dumps(
                    {
                        "worker_pid": 5555,
                        "started_at": now - 5,
                        "sessions": [{"status": "ongoing"}],
                    }
                ),
                now - 5,
                now - 5,
            ),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-next', 'Next task', '', 'todo', 'zf-builder', 'P0', '{}', '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (str(next_workspace), now, now),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '2')"
        )
        conn.commit()

    capacity_proc = MagicMock()
    capacity_proc.pid = 5555
    capacity_proc.poll.return_value = None

    reap_workers = dispatcher.reap_active_workers

    def reap_preserving_capacity_holder(cursor, *args, **kwargs):
        excluded = set(kwargs.get("excluded_task_ids", ()))
        excluded.add("t-capacity-holder")
        kwargs["excluded_task_ids"] = excluded
        return reap_workers(cursor, *args, **kwargs)

    lock_file = tmp_path / "dispatcher.lock"
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=lock_file
            ),
            patch.object(
                dispatcher,
                "reap_active_workers",
                side_effect=reap_preserving_capacity_holder,
            ),
            patch.dict(dispatcher.config._active_workers),
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
            patch.object(
                dispatcher,
                "spawn_agent_worker",
                side_effect=_spawn_registered_test_worker,
            ) as mock_spawn,
        ):
            _active_workers["t-capacity-holder"] = capacity_proc
            result = run_dispatch_cycle(db_path)
            assert result["ok"] is True
            mock_spawn.assert_called_once()
    finally:
        _active_workers.pop("t-capacity-holder", None)

    with sqlite3.connect(str(db_path)) as conn:
        tasks = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT id, status, assignee FROM tasks")
        }
        assert tasks["t-stalled-packaging"] == ("todo", "zf-builder")
        assert tasks["t-next"] == ("running", "zf-builder")
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-stalled-packaging' AND action = 'worker_recovered'"
            ).fetchone()[0]
            == 1
        )


def test_run_dispatch_cycle_allows_fresh_workerless_packaging(tmp_path: Path):
    """Fresh packaging gets a cycle to progress before orphan recovery."""
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = int(time.time())
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-healthy-packaging")
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running, created_at, updated_at) VALUES ('b1', 'Board', 3, ?, ?)",
            (now - 1000, now - 1000),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-healthy-packaging', 'Healthy packaging', '', 'running', 'zf-builder', 'P1', ?, '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (
                json.dumps({"awaiting_pr": True, "sessions": []}),
                str(workspace),
                now - 30,
                now - 30,
            ),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    fake_subprocess_run = lambda cmd, *args, **kwargs: MagicMock(
        returncode=1, stdout="", stderr=""
    )
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch(
            "dispatcher.scheduler._package_candidate_safely", return_value=False
        ) as mock_package,
    ):
        result = run_dispatch_cycle(db_path)
        assert result["ok"] is True
        mock_package.assert_called_once()

    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-healthy-packaging'"
        ).fetchone()
        assert row[0] == "running"
        assert json.loads(row[1])["awaiting_pr"] is True
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-healthy-packaging' AND action = 'worker_recovered'"
            ).fetchone()[0]
            == 0
        )


def test_run_dispatch_cycle_per_board_idle_scanning(tmp_path: Path):
    """Dispatcher respects each board scanner cron's scan_on_idle config when triggering idle scanners."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    lock_file = tmp_path / "dispatcher.lock"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO boards (slug, name)
            VALUES
                ('idle-board-enabled', 'Enabled'),
                ('idle-board-zero-cap', 'Zero cap'),
                ('idle-board-disabled', 'Disabled')
            """
        )
        conn.commit()

    import dispatcher

    spawned_slugs = []

    def mock_spawn(board_slug, repo_path, *, db_path=None):
        spawned_slugs.append(board_slug)
        return 99999

    def mock_get_scanner_cron_config(board_slug, *, db_path=None):
        if board_slug == "idle-board-enabled":
            return {
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 2,
                "enabled": True,
            }
        if board_slug == "idle-board-zero-cap":
            return {
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 0,
                "enabled": True,
            }
        return {
            "scan_on_idle": False,
            "idle_scan_cooldown_minutes": 15,
            "idle_scan_max_todo": 2,
            "enabled": True,
        }

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_board_scanner", side_effect=mock_spawn),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            side_effect=mock_get_scanner_cron_config,
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        # Enabled board triggers scanner, disabled board does not
        assert "idle-board-enabled" in spawned_slugs
        assert "idle-board-zero-cap" not in spawned_slugs
        assert "idle-board-disabled" not in spawned_slugs
        assert res["scans_triggered"] == 1


def test_run_dispatch_cycle_skips_idle_scan_without_resolved_repo(tmp_path: Path):
    """An enabled idle scan is not spawned when its board repo is unresolved."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    lock_file = tmp_path / "dispatcher.lock"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name) VALUES ('unresolved-board', 'Unresolved')"
        )
        conn.commit()

    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_board_scanner") as mock_spawn,
        patch.object(dispatcher, "resolve_task_repo_path", return_value=None),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 2,
                "enabled": True,
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == 0
    mock_spawn.assert_not_called()


def test_run_dispatch_cycle_skips_idle_scan_when_todo_count_fails(
    tmp_path: Path, caplog
):
    """Unknown Todo backlog fails closed and logs instead of spawning a scanner."""
    from types import SimpleNamespace

    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    lock_file = tmp_path / "dispatcher.lock"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name) VALUES ('count-failure-board', 'Count failure')"
        )
        conn.commit()

    class FailingTodoCountCursor(sqlite3.Cursor):
        def execute(self, sql, parameters=()):
            if "COUNT(*) AS cnt FROM tasks WHERE status = 'todo'" in sql:
                raise sqlite3.OperationalError("injected Todo count failure")
            return super().execute(sql, parameters)

    class FailingTodoCountConnection(sqlite3.Connection):
        def cursor(self, factory=None):
            return super().cursor(factory or FailingTodoCountCursor)

    real_connect = sqlite3.connect

    def failing_todo_count_connect(*args, **kwargs):
        kwargs["factory"] = FailingTodoCountConnection
        return real_connect(*args, **kwargs)

    with (
        patch.object(
            scheduler,
            "sqlite3",
            SimpleNamespace(
                connect=failing_todo_count_connect,
                Row=sqlite3.Row,
                OperationalError=sqlite3.OperationalError,
            ),
        ),
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_board_scanner") as mock_spawn,
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 2,
                "enabled": True,
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == 0
    mock_spawn.assert_not_called()
    assert "Failed to query Todo counts for idle scanner check" in caplog.text
    assert "injected Todo count failure" in caplog.text


def test_run_dispatch_cycle_skips_idle_scan_at_positive_todo_cap(tmp_path: Path):
    """A successfully counted Todo backlog at a positive cap suppresses scanning."""
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    lock_file = tmp_path / "dispatcher.lock"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name) VALUES ('at-cap-board', 'At cap')"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, board_slug) "
            "VALUES ('todo-at-cap', 'Todo at cap', 'todo', 'zf-reviewer', ?, 'at-cap-board')",
            (json.dumps({"reviewer_orphan_recovered": True}),),
        )
        conn.commit()

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_board_scanner") as mock_spawn,
        patch.object(dispatcher, "spawn_agent_worker") as mock_spawn_worker,
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 15,
                "idle_scan_max_todo": 1,
                "enabled": True,
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == 0
    mock_spawn.assert_not_called()
    mock_spawn_worker.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = 'todo-at-cap'"
        ).fetchone()
    assert row[0:2] == ("todo", "zf-reviewer")
    assert json.loads(row[2])["reviewer_orphan_recovered"] is True


def test_run_dispatch_cycle_relates_to_does_not_block_task(tmp_path: Path):
    """A soft peer link (relates_to) does not block a task, while 'blocks' link does."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES ('b1', 'Board 1', 10)"
        )
        # Parent 1: done
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('p-done', 'Parent Done', '', 'done', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        # Parent 2: running (unfinished)
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('p-running', 'Parent Running', '', 'running', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        # Child 1: blocked on p-running (link_type = 'blocks') -> must STAY blocked
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('c-blocked', 'Child Blocked', '', 'blocked', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES ('p-running', 'c-blocked', 'blocks', ?)",
            (now,),
        )
        # Child 2: blocked on p-done (link_type = 'blocks') and relates to p-running (relates_to) -> must UNBLOCK
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('c-relates', 'Child Relates', '', 'blocked', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES ('p-done', 'c-relates', 'blocks', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES ('p-running', 'c-relates', 'relates_to', ?)",
            (now,),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        # c-relates is unblocked because p-done is done and p-running is only 'relates_to'
        assert res.get("unblocked", 0) >= 1

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        c_blocked = conn.execute(
            "SELECT status FROM tasks WHERE id = 'c-blocked'"
        ).fetchone()
        assert c_blocked["status"] == "blocked"

        c_relates = conn.execute(
            "SELECT status FROM tasks WHERE id = 'c-relates'"
        ).fetchone()
        assert c_relates["status"] in ("todo", "running")


def test_zf_board_git_url_resolves_from_board_repositories(tmp_path: Path):
    """_zf_board_git_url falls back to board_repositories when boards has no git_url."""
    from dispatcher.scheduler import _zf_board_git_url

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO boards (slug, name) VALUES ('br-board', 'BR Board')")
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url) VALUES ('br-board', 'alias1', 'git@github.com:foo/bar.git')"
        )
        conn.commit()
        cursor = conn.cursor()
        url = _zf_board_git_url(cursor, "br-board")
        assert url == "git@github.com:foo/bar.git"


def test_run_dispatch_cycle_respects_scanner_last_run_cooldown(tmp_path: Path):
    """Dispatcher respects last_run_timestamp in scanner cron config to honor cooldown."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    lock_file = tmp_path / "dispatcher.lock"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name) VALUES ('recent-board', 'Recent')"
        )
        conn.commit()

    import time
    import dispatcher

    spawned = []
    now = int(time.time())

    def mock_spawn(board_slug, repo_path, *, db_path=None):
        spawned.append(board_slug)
        return 12345

    # last run was 60 seconds ago; cooldown is 15 minutes (900 seconds)
    recent_cfg = {
        "scan_on_idle": True,
        "idle_scan_cooldown_minutes": 15,
        "idle_scan_max_todo": 2,
        "enabled": True,
        "last_run_timestamp": now - 60,
    }

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "spawn_board_scanner", side_effect=mock_spawn),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher, "get_scanner_cron_config", return_value=recent_cfg
        ) as cron_config,
        patch.object(dispatcher, "_global_llm_occupancy", return_value=0) as occupancy,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["scans_triggered"] == 0
        assert "recent-board" not in spawned
        assert occupancy.call_count == 2
        assert all(
            call.kwargs["db_path"] == db_path for call in occupancy.call_args_list
        )
        cron_config.assert_called_once_with("recent-board", db_path=db_path)


def test_handle_packaging_failure_increments_and_blocks(tmp_path: Path):
    """_handle_packaging_failure increments retry count and blocks task on exhausting retries."""
    from dispatcher.scheduler import _handle_packaging_failure

    db_path = tmp_path / "test_pkg_fail.db"
    _init_test_db(db_path)
    meta = {"awaiting_pr": True}
    _insert_packaging_task(db_path, "t-pkg", "Pkg Task", meta)

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        select_task = "SELECT * FROM tasks WHERE id = 't-pkg'"

        # Attempt 1
        row = cursor.execute(select_task).fetchone()
        _handle_packaging_failure(cursor, row, "push failed", 1000, meta)
        assert meta["packaging_retries"] == 1
        assert meta["last_packaging_error"] == "push failed"

        row = cursor.execute(select_task).fetchone()
        assert row["status"] == "running"

        # Attempt 2
        _handle_packaging_failure(cursor, row, "push failed 2", 1010, meta)
        assert meta["packaging_retries"] == 2
        conn.commit()

        # Refusing the reason-history row must also refuse the capped retry.
        cursor.execute(
            "CREATE TRIGGER reject_packaging_history BEFORE INSERT ON task_activity "
            "WHEN NEW.action = 'blocked' BEGIN SELECT RAISE(ABORT, 'history rejected'); END"
        )
        row = cursor.execute(select_task).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="history rejected"), conn:
            _handle_packaging_failure(cursor, row, "push failed 3", 1020, meta)
        assert cursor.execute(select_task).fetchone() == row
        cursor.execute("DROP TRIGGER reject_packaging_history")

        # Attempt 3 - should block
        stale_row = cursor.execute(select_task).fetchone()
        _handle_packaging_failure(cursor, stale_row, "push failed 3", 1020, meta)
        assert meta["packaging_retries"] == 3
        assert meta["permanently_blocked"] is True
        assert (
            meta["blocked_reason"]
            == "PR packaging failed after 3 attempts: push failed 3"
        )
        assert meta["blocked_reason_type"] == "stuck"
        assert "awaiting_pr" not in meta

        row = cursor.execute(select_task).fetchone()
        assert (row["status"], row["assignee"], row["blocked_reason"]) == (
            "blocked",
            "human",
            meta["blocked_reason"],
        )
        assert json.loads(row["metadata"]) == meta

        # The earlier attempt cannot rewrite the exhausted row or its history.
        stale_meta = json.loads(stale_row["metadata"])
        _handle_packaging_failure(cursor, stale_row, "push failed 3", 1030, stale_meta)
        assert cursor.execute(select_task).fetchone() == row
        assert [
            event for event in _task_activity(conn, "t-pkg") if event[1] == "blocked"
        ] == [
            (
                "dispatcher",
                "blocked",
                "PR packaging failed after 3 attempts: push failed 3",
                1020,
            ),
        ]


def test_packaging_passes_repo_target_to_precommit_slop_and_merge(tmp_path: Path):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    workspace = _task_workspace(tmp_path, "package")
    meta = {"awaiting_pr": True}
    _insert_packaging_task(
        db_path,
        "package",
        "Package",
        meta,
        workspace_path=str(workspace),
        repo_alias="release-repo",
    )
    with (
        sqlite3.connect(db_path) as conn,
        _mock_packaging_git(
            pull_and_merge_main=MagicMock(return_value=(False, [], "stop before push")),
            _handle_local_merge_conflict=MagicMock(),
        ),
        patch(
            "dispatcher.scheduler.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=""),
        ),
    ):
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) "
            "VALUES ('b1', 'primary', 'primary', 'main'), "
            "('b1', 'release-repo', 'release-repo', 'release')"
        )
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 'package'").fetchone()
        assert not _package_test_task(
            cursor, row, meta, tmp_path, db_path, 100, board_slug="b1"
        )
        dispatcher.run_deterministic_precommit.assert_called_once_with(
            workspace, target_branch="release"
        )
        dispatcher.run_deterministic_slop_gate.assert_called_once_with(
            workspace,
            target_branch="release",
            spec_text="",
            skip_untested_check=False,
            db_path=db_path,
        )
        dispatcher.pull_and_merge_main.assert_called_once_with(
            workspace, tmp_path, default_branch="release"
        )


@pytest.mark.parametrize(
    ("outcome", "retries"),
    [
        ("timeout", 1),
        ("timeout", 3),
        ("test-failure", 1),
        ("superseded", 1),
        ("stop-refused", 1),
        ("conflict", 3),
        ("history-rejected", 3),
    ],
)
def test_packaging_retry_preserves_reason_and_timeout_semantics(
    tmp_path, monkeypatch, outcome, retries
):
    import shutil

    from dispatcher.scheduler import _package_and_open_pr

    timeout_retry = outcome == "timeout" and retries == 1

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    workspace = _task_workspace(tmp_path, "package")
    build = workspace / "build"
    build.mkdir()
    conflict = outcome == "conflict"
    retry_key = "conflict_retries" if conflict else "precommit_retries"
    meta = {"awaiting_pr": True, "orchestrator_recovery_count": 1, retry_key: retries}
    _insert_packaging_task(
        db_path,
        "package",
        "Package",
        meta,
        workspace_path=f"{workspace}/." if timeout_retry else str(workspace),
    )
    original = _read_task(db_path, "package")
    monkeypatch.setenv("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "3")
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")

    def stop(task_id, cursor, *, worker_teardown_snapshot, **_kwargs):
        assert worker_teardown_snapshot["metadata"] == original["metadata"]
        assert not cursor.connection.in_transaction
        assert build.is_dir()
        if outcome == "superseded":
            with sqlite3.connect(db_path, timeout=0) as other:
                other.execute(
                    "UPDATE tasks SET workspace_path = NULL WHERE id = ?", (task_id,)
                )
        return outcome != "stop-refused"

    remove = shutil.rmtree

    def cleanup(path):
        assert path == build
        stop_worker.assert_called_once()
        with sqlite3.connect(db_path, timeout=0) as other:
            other.execute("BEGIN IMMEDIATE")
            assert _task_activity(other, "package") == []
        remove(path)

    stop_worker = MagicMock(side_effect=stop)
    with (
        sqlite3.connect(db_path) as conn,
        _mock_packaging_git(
            conflicts=MagicMock(
                return_value=(True, ["file.py"] if conflict else [], "")
            ),
            precommit=(False, "gate failed", 1 if outcome == "test-failure" else -1),
            stop_task_worker=stop_worker,
            resolve_task_repo_path=MagicMock(return_value=tmp_path),
        ),
        patch("shutil.rmtree", side_effect=cleanup) as rmtree,
    ):
        if outcome == "history-rejected":
            conn.execute(
                "CREATE TRIGGER fail_retry BEFORE INSERT ON task_activity "
                "WHEN NEW.action = 'precommit_failed' BEGIN SELECT RAISE(ABORT, 'history rejected'); END"
            )
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'package'").fetchone()
        assert not _package_and_open_pr(
            conn,
            conn.cursor(),
            row,
            meta,
            str(workspace),
            tmp_path,
            None,
            None,
            db_path,
            100,
        )
        assert not conn.in_transaction
        events = _task_activity(conn, "package")

    stop_worker.assert_called_once()
    if timeout_retry:
        rmtree.assert_called_once_with(build)
        assert not build.exists()
    else:
        rmtree.assert_not_called()
        assert build.is_dir()

    final = _read_task(db_path, "package")
    if outcome in {"history-rejected", "superseded", "stop-refused"}:
        if outcome == "superseded":
            original["workspace_path"] = None
        assert final == original
        assert not events
        return

    final_meta = json.loads(final["metadata"])
    assert final_meta[retry_key] == retries + 1
    assert "packaging_retries" not in final_meta
    blocked = [event[:3] for event in events if event[1] == "blocked"]
    if retries == 3:
        reason = (
            "Merge conflict resolution exceeded 3 attempts in: file.py"
            if conflict
            else "Deterministic precommit failed after 3 attempts"
        )
        assert (final["status"], final["assignee"], final["blocked_reason"]) == (
            "blocked",
            "human",
            reason,
        )
        assert final_meta["blocked_reason"] == reason
        assert blocked == [("dispatcher", "blocked", reason)]
    else:
        assert (final["status"], final["assignee"], final["blocked_reason"]) == (
            "todo",
            "zf-builder",
            None,
        )
        assert not {"awaiting_pr", "blocked_reason"} & final_meta.keys()
        assert not blocked
        assert [event[1] for event in events].count("precommit_failed_retry") == 1


@pytest.mark.parametrize(
    ("operator_park", "retries"), [(False, None), (True, None), (False, 0), (False, 2)]
)
@pytest.mark.parametrize(
    ("phase", "reason", "conflict_details"),
    [
        (
            "precheck",
            "Worktree conflict state unverifiable; manual resolution required: git index unavailable",
            "Worktree conflict state could not be verified; left in blocked state (fail-closed): git index unavailable",
        ),
        (
            "post-merge",
            "Post-merge conflict state unverifiable; manual resolution required: git index unavailable",
            "Post-merge conflict state could not be verified; not pushing (fail-closed): git index unavailable",
        ),
    ],
)
def test_packaging_unverifiable_conflict_records_reason_through_recovery(
    tmp_path, phase, reason, conflict_details, operator_park, retries, caplog
):
    from dashboard.models import TaskRecoverRequest
    from dashboard.routes.tasks import recover_task
    from dispatcher.state_machine import transition_task

    db_path = tmp_path / "test_conflict_unverifiable.db"
    _init_test_db(db_path)
    meta = {"awaiting_pr": True}
    if retries is not None:
        meta["packaging_retries"] = retries
    now = int(time.time())
    post_merge = phase == "post-merge"
    conflict_checks = iter(
        [(True, [], "")] * post_merge + [(False, [], "git index unavailable")]
    )

    def check_conflicts(_path):
        result = next(conflict_checks)
        if operator_park and not result[0]:
            with sqlite3.connect(db_path, timeout=0) as other:
                transition_task(
                    other,
                    "t-conflict",
                    "blocked",
                    target_assignee="human",
                    blocked_reason="Operator pause",
                    metadata_patch={"awaiting_pr": None, "operator_pr_hold": True},
                    actor="human",
                    worker_teardown_done=True,
                )
        return result

    _insert_packaging_task(
        db_path,
        "t-conflict",
        "Conflict task",
        meta,
        workspace_path=str(tmp_path),
        board_slug=None,
        priority="P1",
        pr_url=None,
    )
    run = MagicMock(
        return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")
    )
    with (
        sqlite3.connect(db_path) as conn,
        _mock_packaging_git(
            conflicts=MagicMock(side_effect=check_conflicts),
            pull_and_merge_main=MagicMock(return_value=(True, [], "")),
        ),
        patch("dispatcher.scheduler.subprocess.run", run),
    ):
        if retries is not None:
            conn.executescript(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES ('t-conflict', 'human', 'blocked', 'Previous park', 99);"
                "CREATE TRIGGER reject_conflict BEFORE INSERT ON task_activity "
                "WHEN NEW.action = 'conflict_unverifiable' "
                "BEGIN SELECT RAISE(ABORT, 'conflict audit rejected'); END;"
            )
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-conflict'").fetchone()
        assert not _package_test_task(cursor, row, meta, tmp_path, db_path, now)
        commands = [call.args[0] for call in run.call_args_list]
        assert commands == [["git", "status", "--porcelain"]] * post_merge
        if retries is not None:
            assert (
                "could not record conflict park: conflict audit rejected" in caplog.text
            )
            assert not conn.in_transaction
            assert _read_task(db_path, "t-conflict") == dict(row)
            with sqlite3.connect(db_path) as other:
                assert _task_activity(other, "t-conflict") == [
                    ("human", "blocked", "Previous park", 99)
                ]
            return

    def conflict_history():
        with sqlite3.connect(db_path) as conn:
            return [
                event
                for event in _task_activity(conn, "t-conflict")
                if event[1] in ("blocked", "conflict_unverifiable")
            ]

    parked = _read_task(db_path, "t-conflict")
    assert (parked["status"], parked["assignee"]) == ("blocked", "human")
    if operator_park:
        assert parked["blocked_reason"] == "Operator pause"
        assert json.loads(parked["metadata"]) == {
            "blocked_reason": "Operator pause",
            "operator_pr_hold": True,
        }
        assert [event[:3] for event in conflict_history()] == [
            ("human", "blocked", "Operator pause")
        ]
        return
    assert (parked["blocked_reason"], parked["updated_at"]) == (reason, now)
    assert json.loads(parked["metadata"])["blocked_reason"] == reason

    with _dispatch_context(db_path, tmp_path, MagicMock()):
        recover_task("t-conflict", TaskRecoverRequest(actor="human"))

    recovered = _read_task(db_path, "t-conflict")
    assert (recovered["status"], recovered["assignee"]) == ("todo", "zf-builder")
    assert recovered["blocked_reason"] is None
    assert "blocked_reason" not in json.loads(recovered["metadata"])
    assert conflict_history() == [
        ("dispatcher", "blocked", reason, now),
        ("dispatcher", "conflict_unverifiable", conflict_details, now),
    ]


def test_marker_failure_after_pr_discovery_defers_reviewer_handoff(
    tmp_path: Path,
):
    """A failed stop marker after locating the PR must not spend packaging retries."""
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import StopMarkerError

    db_path = tmp_path / "test_marker_handoff.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    worker_pid = 54330
    identity = {
        "pid": worker_pid,
        "db_path": scheduler._database_identity(db_path),
    }
    metadata = {
        "awaiting_pr": True,
        "packaging_retries": 2,
        "worker_pid": worker_pid,
        "worker_process_identity": identity,
    }
    _insert_packaging_task(
        db_path,
        "t-marker",
        "Marker task",
        metadata,
        workspace_path=str(workspace),
        worker_pid=worker_pid,
        pr_url=None,
        board_slug=None,
    )
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        query = "SELECT * FROM tasks WHERE id = 't-marker'"
        row = cursor.execute(query).fetchone()

        def fake_run(cmd, **_kwargs):
            if cmd[:2] == ["git", "status"]:
                return MagicMock(returncode=0, stdout="")
            if cmd[:2] == ["git", "push"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if cmd[:3] == ["gh", "pr", "view"]:
                return MagicMock(
                    returncode=0,
                    stdout=json.dumps({"url": "https://github.com/o/r/pull/1"}),
                )
            raise AssertionError(f"unexpected subprocess command: {cmd}")

        stop_worker = MagicMock(
            side_effect=StopMarkerError("marker storage unavailable")
        )
        remove_worktree = MagicMock()
        with (
            _mock_packaging_git(
                format_conventional_message=MagicMock(
                    return_value=("feat: marker", "")
                ),
                pull_and_merge_main=MagicMock(return_value=(True, [], "")),
                stop_task_worker=stop_worker,
                _remove_worktree=remove_worktree,
            ),
            patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run),
        ):
            assert not _package_test_task(cursor, row, metadata, tmp_path, db_path, 100)

        state = cursor.execute(query).fetchone()
        persisted = json.loads(state["metadata"])
        assert (state["status"], state["assignee"]) == ("running", "zf-builder")
        assert state["pr_url"] == "https://github.com/o/r/pull/1"
        assert persisted["packaging_retries"] == 2
        assert persisted["awaiting_pr"] is True
        assert persisted["reviewer_handoff_pending"] is True
        assert persisted["reviewer_handoff_worker_stop_unconfirmed"] is True
        stop_worker.assert_called_once()
        remove_worktree.assert_not_called()
        with (
            patch.object(
                dispatcher, "clean_stale_git_locks", side_effect=AssertionError
            ),
            patch.object(dispatcher, "stop_task_worker") as retry_stop,
            patch.object(dispatcher, "_remove_worktree"),
            patch.object(dispatcher, "setup_worktree"),
        ):
            assert _package_test_task(cursor, state, persisted, tmp_path, db_path, 101)
        retry_stop.assert_called_once()
        routed = cursor.execute(query).fetchone()
        routed_meta = json.loads(routed["metadata"])
        assert (routed["status"], routed["assignee"]) == ("todo", "zf-reviewer")
        assert routed["pr_url"] == "https://github.com/o/r/pull/1"
        assert "reviewer_handoff_pending" not in routed_meta
        assert "packaging_retries" not in routed_meta


@pytest.mark.parametrize("superseded", [False, True])
def test_handoff_deferral_cas_preserves_concurrent_builder_verdict(
    tmp_path: Path, superseded: bool
):
    from dispatcher.scheduler import _defer_reviewer_handoff

    db_path = tmp_path / "handoff-verdict.sqlite"
    _init_test_db(db_path)
    accepted_pr = "https://github.com/o/r/pull/9"
    metadata = {"awaiting_pr": True, "worker_execution_id": "builder-execution"}
    verdict = {"status": "blocked", "worker_execution_id": "builder-execution"}
    concurrent_metadata = (
        {"blocked_reason_type": "human-gate"}
        if superseded
        else {**metadata, "pending_worker_transition": verdict}
    )
    concurrent_status = "blocked" if superseded else "running"

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) "
            "VALUES ('t-handoff', 'Handoff', 'running', 'zf-builder', ?)",
            (json.dumps(metadata),),
        )
        conn.commit()
        cursor = conn.cursor()
        original = cursor.execute(
            "SELECT * FROM tasks WHERE id = 't-handoff'"
        ).fetchone()

        class InterleavedCursor:
            wrote_verdict = False

            @property
            def rowcount(self):
                return cursor.rowcount

            def execute(self, sql, parameters):
                if not self.wrote_verdict and sql.startswith("UPDATE tasks SET pr_url"):
                    with sqlite3.connect(db_path) as external:
                        external.execute(
                            "UPDATE tasks SET status = ?, metadata = ? "
                            "WHERE id = 't-handoff'",
                            (concurrent_status, json.dumps(concurrent_metadata)),
                        )
                    self.wrote_verdict = True
                return cursor.execute(sql, parameters)

        interleaved = InterleavedCursor()
        _defer_reviewer_handoff(
            conn, interleaved, "t-handoff", accepted_pr, 100, "stop failed", original
        )
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-handoff'").fetchone()
        saved = json.loads(row["metadata"])

    assert row["status"] == concurrent_status
    if superseded:
        assert row["pr_url"] is None
        assert saved == concurrent_metadata
    else:
        assert row["pr_url"] == accepted_pr
        assert saved["pending_worker_transition"] == verdict
        assert saved["reviewer_handoff_pending"] is True


@pytest.mark.parametrize("initial_status", ["blocked", "todo"])
@pytest.mark.parametrize("replacement", [False, True])
def test_reviewer_handoff_compares_observed_builder_state(
    tmp_path: Path, initial_status: str, replacement: bool
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.state_machine import transition_task

    db_path = tmp_path / f"test_{initial_status}.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pr_url = "https://github.com/o/r/pull/13"
    worker_pid = 54331
    identity = {
        "pid": worker_pid,
        "db_path": scheduler._database_identity(db_path),
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "worker_pid": worker_pid,
        "worker_execution_id": "builder-execution",
        "worker_process_identity": identity,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path, pr_url, worker_pid) "
            "VALUES ('t-handoff', 'Accepted PR', ?, 'zf-builder', ?, ?, ?, ?)",
            (initial_status, json.dumps(metadata), str(workspace), pr_url, worker_pid),
        )
        if replacement:
            conn.execute(
                """
                CREATE TRIGGER attach_new_execution_after_stop
                AFTER UPDATE OF worker_pid ON tasks
                WHEN OLD.worker_pid IS NOT NULL AND NEW.worker_pid IS NULL
                BEGIN
                    UPDATE tasks SET worker_pid = 54330,
                        metadata = json_set(metadata, '$.worker_execution_id', 'new-execution')
                    WHERE id = OLD.id;
                END
                """
            )
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-handoff'").fetchone()
        with (
            patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(dispatcher, "setup_worktree"),
        ):
            routed = _package_test_task(cursor, row, metadata, tmp_path, db_path, 100)

        state = cursor.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = 't-handoff'"
        ).fetchone()
        if not replacement:
            transition_task(conn, "t-handoff", "done", actor="user")
            assert (
                cursor.execute(
                    "SELECT status FROM tasks WHERE id = 't-handoff'"
                ).fetchone()[0]
                == "done"
            )

    assert routed is not replacement
    persisted = json.loads(state["metadata"])
    if replacement:
        assert tuple(state)[:3] == (initial_status, "zf-builder", 54330)
        assert persisted["worker_execution_id"] == "new-execution"
        remove_worktree.assert_not_called()
    else:
        assert tuple(state)[:3] == ("todo", "zf-reviewer", None)
        assert "worker_execution_id" not in persisted
        remove_worktree.assert_called_once()
    stop.assert_called_once()


def test_packaging_handoff_preserves_checkouts_after_recover_retires_authority(
    tmp_path, git_repo, monkeypatch
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-handoff-after-recover"
    root = tmp_path / "workspaces"
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(root))
    workspace = root / "b1" / "worktrees" / task_id / git_repo.name
    sibling = workspace.with_name("kept-sibling")
    workspace.parent.mkdir(parents=True)
    for checkout, branch in (
        (workspace, f"task/{task_id}"),
        (sibling, "operator-work"),
    ):
        subprocess.run(
            ["git", "worktree", "add", "-b", branch, str(checkout)],
            cwd=git_repo,
            check=True,
            capture_output=True,
        )
    kept = sibling / "unpublished.txt"
    kept.write_text("operator's unpublished work")
    pr_url = "https://github.com/o/r/pull/13"
    meta = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "terminal_pr_cleanup": False,
    }
    _insert_task(
        db_path,
        id=task_id,
        title="Recovered task",
        status="todo",
        assignee="zf-builder",
        board_slug="b1",
        metadata=json.dumps(meta),
        workspace_path=str(workspace),
        pr_url=pr_url,
    )
    with (
        closing(sqlite3.connect(db_path)) as conn,
        conn,
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(dispatcher, "setup_worktree"),
    ):
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert _package_test_task(
            cursor, row, meta, git_repo, db_path, 100, board_slug="b1"
        )
    stop.assert_called_once()
    assert _read_task(db_path, task_id)["assignee"] == "zf-reviewer"
    assert workspace.is_dir()
    assert kept.read_text() == "operator's unpublished work"


def test_pending_reviewer_handoff_preserves_manual_hold(tmp_path: Path):
    import dispatcher

    db_path = tmp_path / "test_manual_hold.db"
    _init_test_db(db_path)
    metadata = json.dumps({"awaiting_pr": True, "reviewer_handoff_pending": True})
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) "
            "VALUES ('parent', 'Parent', 'done', 'zf-builder', '{}')"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, pr_url) "
            "VALUES ('t-held', 'Held task', 'blocked', 'human', ?, "
            "'https://github.com/o/r/pull/7')",
            (metadata,),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type) "
            "VALUES ('parent', 't-held', 'blocks')"
        )
        conn.commit()

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(tmp_path / "workspaces"),
            },
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "stop_task_worker") as stop_worker,
        patch.object(dispatcher, "_remove_worktree") as remove_worktree,
        patch.object(dispatcher, "setup_worktree") as setup_worktree,
    ):
        result = run_dispatch_cycle(db_path)
        assert result["ok"] is True

    with sqlite3.connect(str(db_path)) as conn:
        state = conn.execute(
            "SELECT status, assignee, pr_url, metadata FROM tasks WHERE id = 't-held'"
        ).fetchone()
    assert state[:3] == (
        "blocked",
        "human",
        "https://github.com/o/r/pull/7",
    )
    assert json.loads(state[3])["reviewer_handoff_pending"] is True
    stop_worker.assert_not_called()
    remove_worktree.assert_not_called()
    setup_worktree.assert_not_called()


@pytest.mark.parametrize(
    "owned_worker", [True, False], ids=["owned-handoff", "workerless-handoff"]
)
def test_handoff_and_dependency_unblock_allow_same_cycle_timeout(
    tmp_path: Path, owned_worker
):
    import dispatcher
    from dispatcher.config import _active_workers
    from dispatcher.scheduler import _database_identity

    db_path = tmp_path / "handoff-timeout.db"
    _init_test_db(db_path)
    pr_url = "https://github.com/o/r/pull/8"
    accepted = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "packaging_retries": 2,
    }
    worker_pid = 54332 if owned_worker else None
    if owned_worker:
        accepted.update(
            worker_pid=worker_pid,
            worker_process_identity={
                "pid": worker_pid,
                "db_path": _database_identity(db_path),
            },
        )
    else:
        accepted["sessions"] = [{"pid": 54332, "status": "finished", "ended_at": 100}]
    builder = {"assignee": "zf-builder"}
    _insert_task(
        db_path,
        id="t-accepted",
        title="Accepted PR",
        status="running",
        metadata=json.dumps(accepted),
        pr_url=pr_url,
        workspace_path=None,
        worker_pid=worker_pid,
        **builder,
    )
    _insert_task(
        db_path,
        id="t-parent",
        title="Parent",
        status="done",
        workspace_path=None,
        **builder,
    )
    _insert_task(db_path, id="t-child", title="Child", status="blocked", **builder)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type) "
            "VALUES ('t-parent', 't-child', 'blocks')"
        )

    def assert_routed():
        row = _read_task(db_path, "t-accepted")
        assert (row["status"], row["assignee"], row["pr_url"]) == (
            "todo",
            "zf-reviewer",
            pr_url,
        )
        assert "packaging_retries" not in json.loads(row["metadata"])

    reap = dispatcher.reap_active_workers

    def observe_reap(*args, **kwargs):
        assert_routed()
        return reap(*args, **kwargs)

    def stop_timed_out_worker(proc, pid, *, task_id, **kwargs):
        assert task_id == "t-timeout"
        # A separate reader sees both scheduler writes and the exact timeout
        # intent before the reaper is allowed to stop this worker.
        assert_routed()
        assert _read_task(db_path, "t-child")["status"] == "todo"
        metadata = json.loads(_read_task(db_path, task_id)["metadata"])
        assert metadata["pending_worker_timeout"]["pid"] == pid
        assert metadata["pending_worker_timeout"]["worker_execution_id"] == execution_id
        return True

    execution_id = "timeout-execution"
    worker_meta = json.dumps({"worker_execution_id": execution_id})
    observe = MagicMock(side_effect=observe_reap)
    stop = MagicMock(side_effect=stop_timed_out_worker)
    with (
        patch.dict(_active_workers),
        patch.dict(
            os.environ,
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_SKIP_WORKER_SPAWN="1",
            ZEROFACTORY_MAX_WORKER_RETRIES="3",
            HERMES_HOME=str(tmp_path / "hermes"),
        ),
        patch.multiple(
            dispatcher,
            get_dispatcher_lock_path=MagicMock(return_value=tmp_path / "lock"),
            reap_active_workers=observe,
            stop_task_worker=MagicMock(return_value=True),
            reap_active_scanners=MagicMock(),
            resolve_task_repo_path=MagicMock(return_value=tmp_path),
            _remove_worktree=MagicMock(),
            setup_worktree=MagicMock(return_value=None),
            _compute_stuck_state=MagicMock(return_value=(True, "timed out", 0)),
            terminate_worker_process=stop,
        ),
    ):
        pid, _ = _spawn_registered_test_worker(
            "t-timeout", metadata=worker_meta, db_path=db_path
        )
        _insert_task(
            db_path,
            id="t-timeout",
            title="Unrelated timed-out worker",
            status="running",
            metadata=worker_meta,
            worker_pid=pid,
            **builder,
        )
        result = run_dispatch_cycle(db_path)
        assert result["ok"] is True, result
        assert result["prs_opened"] == result["unblocked"] == result["reaped"] == 1
        stop.assert_called_once()
        observe.assert_called_once()
        assert "t-timeout" not in _active_workers
    assert_routed()

    timed_out = _read_task(db_path, "t-timeout")
    assert timed_out["worker_pid"] is None
    metadata = json.loads(timed_out["metadata"])
    assert metadata["worker_failure_retries"] == 1
    assert "pending_worker_timeout" not in metadata


@pytest.mark.parametrize("caller_transaction", [False, True])
def test_review_park_success_stays_pending_for_caller(tmp_path, caller_transaction):
    from dispatcher.scheduler import _persist_review_park

    db_path = tmp_path / "review-park.db"
    _init_test_db(db_path)
    _insert_task(
        db_path, id="t-review", title="Review", status="todo", assignee="zf-reviewer"
    )
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if caller_transaction:
            conn.execute("UPDATE tasks SET title = 'Edited by caller'")
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-review'").fetchone()
        assert (
            _persist_review_park(
                cursor,
                row,
                {"blocked_reason": "Needs human review"},
                100,
                replace_workspace=True,
            )
            is True
        )
        assert conn.in_transaction
        assert (
            cursor.execute("SELECT action FROM task_activity").fetchone()[0]
            == "blocked"
        )
        uncommitted = _read_task(db_path, "t-review")
        assert (uncommitted["title"], uncommitted["status"]) == ("Review", "todo")
        conn.rollback()

    assert _read_task(db_path, "t-review") == uncommitted


def test_pending_reviewer_handoff_does_not_block_unrelated_reaping_or_spawn(
    tmp_path: Path,
):
    import dispatcher
    from dispatcher.process_manager import StopMarkerError

    db_path = tmp_path / "test_handoff_marker_failure.db"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    next_workspace = workspaces / "b2" / "worktrees" / "t-next" / "repo"
    next_workspace.mkdir(parents=True)
    pr_url = "https://github.com/o/r/pull/9"
    metadata = json.dumps(
        {
            "awaiting_pr": True,
            "reviewer_handoff_pending": True,
            "packaging_retries": 2,
        }
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES "
            "('b1', 'Board 1', 10), ('b2', 'Board 2', 10)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug) "
            "VALUES ('t-pending', 'Accepted PR', 'running', 'zf-builder', ?, ?, 'b1')",
            (metadata, pr_url),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug) "
            "VALUES ('t-running', 'Unrelated worker', 'running', 'zf-builder', '{}', 'b2')"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, workspace_path, board_slug) "
            "VALUES ('t-next', 'Next builder', 'todo', 'zf-builder', ?, 'b2')",
            (str(next_workspace),),
        )
        conn.commit()

    visible_to_reaper = []

    def observe_reaper(cursor, *args, **kwargs):
        rows = cursor.execute(
            "SELECT id, status FROM tasks WHERE status = 'running' ORDER BY id"
        ).fetchall()
        excluded = set(kwargs.get("excluded_task_ids", ()))
        assert "t-pending" in excluded
        assert {row["id"]: row["status"] for row in rows}["t-pending"] == "running"
        visible_to_reaper.append(
            [row["id"] for row in rows if row["id"] not in excluded]
        )
        return 0

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", side_effect=observe_reaper),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(
            dispatcher,
            "stop_task_worker",
            side_effect=StopMarkerError("marker unavailable"),
        ),
        patch.object(dispatcher, "_remove_worktree") as remove_worktree,
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(12345, "sess-next")
        ) as spawn_worker,
        patch.object(
            dispatcher,
            "setup_worktree",
            side_effect=partial(_publish_test_checkout, next_workspace),
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["dispatched"] == 1
    assert visible_to_reaper == [["t-running"]]
    assert spawn_worker.call_count == 1
    assert spawn_worker.call_args.args[0] == "t-next"
    remove_worktree.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        state = conn.execute(
            "SELECT status, assignee, pr_url, metadata FROM tasks WHERE id = 't-pending'"
        ).fetchone()
        next_state = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = 't-next'"
        ).fetchone()
    persisted = json.loads(state[3])
    assert state[:3] == ("running", "zf-builder", pr_url)
    assert persisted["reviewer_handoff_pending"] is True
    assert persisted["packaging_retries"] == 2
    assert next_state == ("running", "zf-builder")


def test_reviewer_handoff_preserves_hold_set_during_builder_stop(tmp_path: Path):
    import dispatcher

    db_path = tmp_path / "test_hold_during_stop.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pr_url = "https://github.com/o/r/pull/11"
    initial_meta = {"awaiting_pr": True, "reviewer_handoff_pending": True}
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path, pr_url) "
            "VALUES ('t-held-during-stop', 'Held task', 'running', 'zf-builder', ?, ?, ?)",
            (json.dumps(initial_meta), str(workspace), pr_url),
        )
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT * FROM tasks WHERE id = 't-held-during-stop'"
        ).fetchone()

        def set_manual_hold(*_args, **_kwargs):
            conn.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', "
                "metadata = ?, updated_at = 101 WHERE id = 't-held-during-stop'",
                (json.dumps({"operator_note": "hold during stop"}),),
            )
            return True

        with (
            patch.object(dispatcher, "stop_task_worker", side_effect=set_manual_hold),
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(dispatcher, "setup_worktree") as setup_worktree,
        ):
            assert not _package_test_task(
                cursor, row, initial_meta, tmp_path, db_path, 100
            )

        state = cursor.execute(
            "SELECT status, assignee, pr_url, metadata "
            "FROM tasks WHERE id = 't-held-during-stop'"
        ).fetchone()

    persisted = json.loads(state["metadata"])
    assert (state["status"], state["assignee"], state["pr_url"]) == (
        "blocked",
        "human",
        pr_url,
    )
    assert persisted == {"operator_note": "hold during stop"}
    remove_worktree.assert_not_called()
    setup_worktree.assert_not_called()


def test_superseded_worker_quarantine_persistence_uses_row_cas(tmp_path: Path):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "superseded-persist-cas.sqlite"
    _init_test_db(db_path)
    task_id = "t-superseded-persist-cas"
    pid = 67889
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata) "
            "VALUES (?, 'Task changed during stop persistence', 'running', "
            "'zf-builder', ?, ?)",
            (task_id, pid, json.dumps({"worker_execution_id": "spawned-execution"})),
        )
        conn.commit()

    operator_metadata = {
        "operator_note": "manual completion",
        "superseded_worker_stop_pending": {
            "pid": 67880,
            "identity": None,
            "worker_execution_id": "older-execution",
            "assignee": "zf-reviewer",
        },
    }

    class InterleavingCursor:
        def __init__(self, connection):
            self._cursor = connection.cursor()
            self.connection = connection
            self._interleave = True
            self._snapshot = None

        def execute(self, sql, parameters=()):
            self._snapshot = None
            self._cursor.execute(sql, parameters)
            if self._interleave and sql.startswith(
                "SELECT status, assignee, worker_pid, metadata"
            ):
                self._snapshot = self._cursor.fetchall()
                self._interleave = False
                with sqlite3.connect(str(db_path)) as external:
                    external.execute(
                        "UPDATE tasks SET status = 'done', assignee = 'human', "
                        "worker_pid = NULL, metadata = ? WHERE id = ?",
                        (json.dumps(operator_metadata), task_id),
                    )
                    external.commit()
            return self

        def fetchone(self):
            if self._snapshot is not None:
                return self._snapshot.pop(0) if self._snapshot else None
            return self._cursor.fetchone()

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    quarantine_key = (
        scheduler._database_identity(db_path),
        task_id,
        "spawned-execution",
    )
    original_registry = scheduler._superseded_worker_quarantine
    original_entry = original_registry.pop(quarantine_key, None)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            scheduler._quarantine_superseded_worker(
                InterleavingCursor(conn),
                task_id,
                pid,
                identity,
                "spawned-execution",
                "zf-builder",
                101,
                db_path,
            )

        assert scheduler._superseded_worker_quarantine[quarantine_key] == (
            pid,
            identity,
            "spawned-execution",
            "zf-builder",
            None,
        )
        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert state[:3] == ("done", "human", None)
        expected_marker = {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": "spawned-execution",
            "assignee": "zf-builder",
        }
        expected_metadata = dict(operator_metadata)
        expected_metadata["superseded_worker_stop_pending"] = expected_marker
        assert json.loads(state[3]) == expected_metadata

        # A new scheduler process has no in-memory quarantine; it must recover
        # this worker stop from the row merged with the concurrent operator edit.
        scheduler._superseded_worker_quarantine = {}
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
        assert scheduler._superseded_worker_quarantine[quarantine_key] == (
            pid,
            identity,
            "spawned-execution",
            "zf-builder",
            None,
        )
    finally:
        scheduler._superseded_worker_quarantine = original_registry
        original_registry.pop(quarantine_key, None)
        if original_entry is not None:
            original_registry[quarantine_key] = original_entry


def test_superseded_worker_stop_persistence_fails_closed_after_cas_retries(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "superseded-persist-retries.sqlite"
    _init_test_db(db_path)
    task_id = "t-superseded-persist-retries"
    pid = 67890
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata) "
            "VALUES (?, 'Task with repeated metadata races', 'running', "
            "'zf-builder', ?, ?)",
            (task_id, pid, json.dumps({"worker_execution_id": "spawned-execution"})),
        )
        conn.commit()

    class ChurningCursor:
        def __init__(self, connection):
            self._cursor = connection.cursor()
            self.connection = connection
            self.conflicts = 0
            self._snapshot = None

        def execute(self, sql, parameters=()):
            self._snapshot = None
            self._cursor.execute(sql, parameters)
            if sql.startswith("SELECT status, assignee, worker_pid, metadata"):
                # Finish the read and release any failed CAS transaction before
                # the external writer changes metadata.
                self._snapshot = self._cursor.fetchall()
                self.connection.commit()
                self.conflicts += 1
                with sqlite3.connect(str(db_path)) as external:
                    external.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps({"operator_note": self.conflicts}), task_id),
                    )
                    external.commit()
            return self

        def fetchone(self):
            if self._snapshot is not None:
                return self._snapshot.pop(0) if self._snapshot else None
            return self._cursor.fetchone()

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    quarantine_key = (
        scheduler._database_identity(db_path),
        task_id,
        "spawned-execution",
    )
    original_registry = scheduler._superseded_worker_quarantine
    original_entry = original_registry.pop(quarantine_key, None)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = ChurningCursor(conn)
            with pytest.raises(RuntimeError, match="after 5 compare-and-swap attempts"):
                scheduler._quarantine_superseded_worker(
                    cursor,
                    task_id,
                    pid,
                    None,
                    "spawned-execution",
                    "zf-builder",
                    102,
                    db_path,
                )
            assert cursor.conflicts == 5

        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert state[:3] == ("running", "zf-builder", pid)
        assert json.loads(state[3]) == {"operator_note": 5}
        with sqlite3.connect(str(db_path)) as conn:
            ledger = conn.execute(
                "SELECT task_id, pid, worker_execution_id, assignee "
                "FROM superseded_worker_stops"
            ).fetchone()
        assert ledger == (
            task_id,
            pid,
            "spawned-execution",
            "zf-builder",
        )

        # A scheduler restart recovers quarantine from the independent ledger,
        # despite the failed task-metadata CAS.
        scheduler._superseded_worker_quarantine = {}
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
        assert scheduler._superseded_worker_quarantine[quarantine_key] == (
            pid,
            None,
            "spawned-execution",
            "zf-builder",
            None,
        )
        assert quarantine_key in scheduler._superseded_worker_quarantine
    finally:
        scheduler._superseded_worker_quarantine = original_registry
        original_registry.pop(quarantine_key, None)
        if original_entry is not None:
            original_registry[quarantine_key] = original_entry


def test_superseded_worker_ledger_write_failure_survives_restart_after_task_deleted(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "superseded-ledger-write-failure.sqlite"
    _init_test_db(db_path)
    task_id = "t-superseded-ledger-write-failure"
    execution_id = "spawned-execution"
    pid = 67891
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata, board_slug) "
            "VALUES (?, 'Task with failed ledger write', 'running', "
            "'zf-builder', ?, '{}', 'b1')",
            (task_id, pid),
        )
        scheduler._reserve_superseded_worker_stop_ledger(
            conn.cursor(), task_id, execution_id, "zf-builder", "b1", 102
        )
        conn.execute(
            "CREATE TRIGGER fail_superseded_worker_stop_insert "
            "BEFORE INSERT ON superseded_worker_stops "
            "BEGIN SELECT RAISE(ABORT, 'ledger write failed'); END"
        )
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()

    quarantine_key = (
        scheduler._database_identity(db_path),
        task_id,
        execution_id,
    )
    original_registry = scheduler._superseded_worker_quarantine
    original_entry = original_registry.pop(quarantine_key, None)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            with pytest.raises(sqlite3.IntegrityError, match="ledger write failed"):
                scheduler._quarantine_superseded_worker(
                    conn.cursor(),
                    task_id,
                    pid,
                    None,
                    execution_id,
                    "zf-builder",
                    103,
                    db_path,
                    "b1",
                )

        # The insert/update failed after spawn, but the committed reservation
        # is independent of the deleted task row and survives a restart.
        scheduler._superseded_worker_quarantine = {}
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            ledger = conn.execute(
                "SELECT pid, identity, assignee, board_slug, state "
                "FROM superseded_worker_stops WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
            rows = scheduler._quarantined_worker_rows(conn.cursor(), db_path)
        assert tuple(ledger) == (0, None, "zf-builder", "b1", "reserved")
        assert scheduler._superseded_worker_quarantine[quarantine_key] == (
            0,
            None,
            execution_id,
            "zf-builder",
            "b1",
        )
        assert list(rows) == [(task_id, execution_id)]
        assert scheduler._task_has_quarantined_worker(db_path, task_id)
    finally:
        scheduler._superseded_worker_quarantine = original_registry
        original_registry.pop(quarantine_key, None)
        if original_entry is not None:
            original_registry[quarantine_key] = original_entry


def test_superseded_quarantine_reload_preserves_identity_after_write_failure(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "superseded-reload-preserves-identity.sqlite"
    _init_test_db(db_path)
    task_id = "t-superseded-reload-preserves-identity"
    execution_id = "execution-known-identity"
    pid = 67901
    db_identity = scheduler._database_identity(db_path)
    identity = {
        "version": 2,
        "db_path": db_identity,
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata, board_slug) "
            "VALUES (?, 'Task with reserved worker', 'running', ?, ?, '{}', ?)",
            (task_id, "zf-builder", pid, "b1"),
        )
        scheduler._reserve_superseded_worker_stop_ledger(
            conn.cursor(), task_id, execution_id, "zf-builder", "b1", 102
        )
        conn.commit()

    key = (db_identity, task_id, execution_id)
    registry = scheduler._superseded_worker_quarantine
    previous = registry.pop(key, None)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            with patch.object(
                scheduler,
                "_persist_superseded_worker_stop_ledger",
                side_effect=OSError("transient ledger write failure"),
            ):
                with pytest.raises(OSError, match="transient ledger write failure"):
                    scheduler._quarantine_superseded_worker(
                        conn.cursor(),
                        task_id,
                        pid,
                        identity,
                        execution_id,
                        "zf-builder",
                        103,
                        db_path,
                        "b1",
                    )

        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
            ledger = conn.execute(
                "SELECT pid, identity, state FROM superseded_worker_stops "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            assert tuple(ledger) == (0, None, "reserved")
            assert scheduler._superseded_worker_quarantine[key] == (
                pid,
                identity,
                execution_id,
                "zf-builder",
                "b1",
            )

            with patch.object(
                scheduler, "_stop_worker_for_cleanup", return_value=True
            ) as stop:
                scheduler._retry_superseded_worker_stops(conn.cursor(), 104, db_path)

            stop.assert_called_once_with(
                task_id,
                None,
                "dispatch.spawn_superseded_retry",
                pid=pid,
                identity=identity,
                db_path=db_path,
                execution_id=execution_id,
            )
            assert key not in scheduler._superseded_worker_quarantine
            assert (
                conn.execute(
                    "SELECT 1 FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                is None
            )
    finally:
        registry.pop(key, None)
        if previous is not None:
            registry[key] = previous


def test_windows_quarantine_persists_identity_when_job_transfer_fails(
    tmp_path: Path,
):
    from unittest.mock import MagicMock

    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "windows-quarantine-transfer-race.sqlite"
    _init_test_db(db_path)
    task_id = "t-windows-quarantine-transfer-race"
    execution_id = "execution-windows-transfer-race"
    pid = 67902
    db_identity = scheduler._database_identity(db_path)
    identity = {
        "version": 4,
        "platform": "windows",
        "db_path": db_identity,
        "pid": pid,
        "token": "0123456789abcdef0123456789abcdef",
        "creation_time": 123,
    }
    proc = MagicMock()
    proc.pid = pid
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata, board_slug) "
            "VALUES (?, 'Task with worker handle', 'running', ?, ?, '{}', ?)",
            (task_id, "zf-builder", pid, "b1"),
        )
        scheduler._reserve_superseded_worker_stop_ledger(
            conn.cursor(), task_id, execution_id, "zf-builder", "b1", 102
        )
        conn.commit()

    key = (db_identity, task_id, execution_id)
    registry = scheduler._superseded_worker_quarantine
    previous_quarantine = registry.pop(key, None)
    active_workers = scheduler._active_workers
    previous_proc = active_workers.get(task_id)
    active_workers[task_id] = proc
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            with patch(
                "dispatcher.process_manager.transfer_windows_job_handle_to_guardian",
                return_value=False,
            ):
                scheduler._quarantine_superseded_worker(
                    conn.cursor(),
                    task_id,
                    pid,
                    identity,
                    execution_id,
                    "zf-builder",
                    103,
                    db_path,
                    "b1",
                )

            assert active_workers[task_id] is proc
            ledger = conn.execute(
                "SELECT pid, identity, state FROM superseded_worker_stops "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            assert ledger["pid"] == pid
            assert json.loads(ledger["identity"]) == identity
            assert ledger["state"] == "quarantined"

            def stop_with_owned_handle(*args, **kwargs):
                assert active_workers[task_id] is proc
                return True

            with patch.object(
                scheduler,
                "_stop_worker_for_cleanup",
                side_effect=stop_with_owned_handle,
            ) as stop:
                scheduler._retry_superseded_worker_stops(conn.cursor(), 104, db_path)

            stop.assert_called_once_with(
                task_id,
                None,
                "dispatch.spawn_superseded_retry",
                pid=pid,
                identity=identity,
                db_path=db_path,
                execution_id=execution_id,
            )
            assert key not in scheduler._superseded_worker_quarantine
            assert (
                conn.execute(
                    "SELECT 1 FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                is None
            )
    finally:
        active_workers.pop(task_id, None)
        if previous_proc is not None:
            active_workers[task_id] = previous_proc
        registry.pop(key, None)
        if previous_quarantine is not None:
            registry[key] = previous_quarantine


def test_superseded_worker_retries_each_execution_independently(tmp_path: Path):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "multiple-superseded-executions.sqlite"
    _init_test_db(db_path)
    task_id = "t-multiple-superseded-executions"
    executions = ("execution-one", "execution-two")
    db_identity = scheduler._database_identity(db_path)
    identities = {
        execution_id: {
            "version": 1,
            "db_path": db_identity,
            "pid": pid,
            "pgid": pid,
            "start_time": 123,
            "boot_id": "test-boot",
            "token": f"{pid:032x}",
        }
        for execution_id, pid in zip(executions, (54331, 54332), strict=True)
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) "
            "VALUES (?, 'Multiple quarantined executions', 'running', "
            "'zf-builder', '{}')",
            (task_id,),
        )
        for execution_id, identity in identities.items():
            scheduler._persist_superseded_worker_stop_ledger(
                conn.cursor(),
                task_id,
                identity["pid"],
                identity,
                execution_id,
                "zf-builder",
                100,
                "b1",
            )

    _clear_task_quarantine(scheduler, db_path, task_id)
    original_registry = scheduler._superseded_worker_quarantine
    calls = []

    def confirm_only_second(*_args, **kwargs):
        calls.append(kwargs["execution_id"])
        return kwargs["execution_id"] == "execution-two"

    try:
        scheduler._superseded_worker_quarantine = {}
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            scheduler._load_superseded_worker_stops(cursor, db_path)
            rows = scheduler._quarantined_worker_rows(cursor, db_path)
            assert set(rows) == {(task_id, execution_id) for execution_id in executions}
            assert len(rows) == 2
            assert scheduler._task_has_quarantined_worker(db_path, task_id)
            with patch.object(
                scheduler,
                "_stop_worker_for_cleanup",
                side_effect=confirm_only_second,
            ):
                scheduler._retry_superseded_worker_stops(cursor, 101, db_path)
                conn.commit()
            remaining = cursor.execute(
                "SELECT worker_execution_id FROM superseded_worker_stops "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchall()
            rows_after_retry = scheduler._quarantined_worker_rows(cursor, db_path)

        assert len(calls) == 2
        assert set(calls) == {"execution-one", "execution-two"}
        assert [row[0] for row in remaining] == ["execution-one"]
        assert list(scheduler._superseded_worker_quarantine) == [
            (db_identity, task_id, "execution-one")
        ]
        assert list(rows_after_retry) == [(task_id, "execution-one")]
        assert scheduler._task_has_quarantined_worker(db_path, task_id)
    finally:
        scheduler._superseded_worker_quarantine = original_registry
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_quarantine_reservation_failure_prevents_worker_spawn(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "quarantine-reservation-failure.sqlite"
    _init_test_db(db_path)
    task_id = "t-quarantine-reservation-failure"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 2)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, board_slug, metadata) "
            "VALUES (?, 'No reservation, no worker', 'todo', 'zf-builder', "
            "'P0', 'b1', '{}')",
            (task_id,),
        )
        scheduler._ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "CREATE TRIGGER fail_worker_reservation "
            "BEFORE INSERT ON superseded_worker_stops "
            "BEGIN SELECT RAISE(ABORT, 'reservation unavailable'); END"
        )
        conn.commit()

    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "spawn_agent_worker") as spawn,
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
        ):
            result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        spawn.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            task = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM superseded_worker_stops"
            ).fetchone()[0]
        assert task[0] == "todo"
        assert "worker_execution_id" not in json.loads(task[1])
        assert ledger_count == 0
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


@pytest.mark.parametrize("delete_task", [False, True], ids=["moved", "deleted"])
def test_quarantine_charges_original_board_after_task_moves_or_deletes(
    tmp_path: Path, delete_task: bool
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "quarantine-original-board.sqlite"
    _init_test_db(db_path)
    quarantined_task = "t-moved-quarantine"
    queued_task = "t-original-board-queued"
    old_execution = "old-execution"
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": 54333,
        "pgid": 54333,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Original board', 1)"
        )
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b2', 'Current board', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, board_slug, metadata) "
            "VALUES (?, 'Replacement worker', 'running', 'zf-builder', "
            "'P0', 'b2', ?)",
            (
                quarantined_task,
                json.dumps({"worker_execution_id": "replacement-execution"}),
            ),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, board_slug, metadata) "
            "VALUES (?, 'Original board task', 'todo', 'zf-builder', "
            "'P1', 'b1', '{}')",
            (queued_task,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '10')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '10')"
        )
        scheduler._persist_superseded_worker_stop_ledger(
            conn.cursor(),
            quarantined_task,
            identity["pid"],
            identity,
            old_execution,
            "zf-builder",
            100,
            "b1",
        )
        if delete_task:
            conn.execute("DELETE FROM tasks WHERE id = ?", (quarantined_task,))

    _clear_task_quarantine(scheduler, db_path, quarantined_task)
    spawned = []
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "stop_task_worker", return_value=False),
            patch.object(
                dispatcher,
                "spawn_agent_worker",
                side_effect=lambda task_id, *_a, **_k: spawned.append(task_id),
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
        ):
            result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        assert spawned == []
        with sqlite3.connect(str(db_path)) as conn:
            status = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (queued_task,)
            ).fetchone()[0]
            conn.row_factory = sqlite3.Row
            rows = scheduler._quarantined_worker_rows(conn.cursor(), db_path)
        assert status == "todo"
        quarantined_row = rows[(quarantined_task, old_execution)][2]
        assert (quarantined_row is None) is delete_task
        assert list(rows) == [(quarantined_task, old_execution)]
        assert (
            scheduler._quarantined_worker_original_board(
                db_path, quarantined_task, old_execution
            )
            == "b1"
        )
    finally:
        _clear_task_quarantine(scheduler, db_path, quarantined_task)


def test_superseded_spawn_stop_failure_is_quarantined_and_retried(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import StopMarkerError

    db_path = tmp_path / "test_superseded_quarantine.db"
    _init_test_db(db_path)
    task_id = "t-superseded"
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    pid = 67890
    proc = MagicMock()
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    proc.pid = pid
    proc.poll.return_value = 0
    spawned_execution_ids: list[str] = []
    _clear_task_quarantine(scheduler, db_path, task_id)
    dispatcher._active_workers.pop(task_id, None)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, workspace_path, board_slug, metadata) "
            "VALUES (?, 'Superseded worker', 'todo', 'zf-builder', ?, 'b1', '{}')",
            (task_id, str(workspace)),
        )
        conn.commit()

    def spawn_then_reroute(*_args, **_kwargs):
        spawned_execution_ids.append(
            json.loads(_kwargs["metadata"])["worker_execution_id"]
        )
        with sqlite3.connect(str(db_path)) as external:
            external.execute(
                "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?",
                (task_id,),
            )
        dispatcher._active_workers[task_id] = proc
        return pid, "sess-superseded"

    visible_to_reaper = []

    def observe_reaper(cursor, *args, **kwargs):
        rows = cursor.execute(
            "SELECT id, status FROM tasks WHERE status = 'running'"
        ).fetchall()
        excluded = set(kwargs.get("excluded_task_ids", ()))
        current_status = cursor.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["status"]
        if task_id in excluded:
            assert current_status == "running"
        else:
            assert current_status == "todo"
        visible_to_reaper.append(
            (excluded, [row["id"] for row in rows if row["id"] not in excluded])
        )
        assert dispatcher._active_workers.get(task_id) is None
        return 0

    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_SKIP_GIT": "1",
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                },
            ),
            patch.object(dispatcher, "reap_active_workers", side_effect=observe_reaper),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher, "spawn_agent_worker", side_effect=spawn_then_reroute
            ),
            patch.object(
                scheduler, "get_worker_process_identity", return_value=identity
            ),
            patch.object(
                dispatcher,
                "stop_task_worker",
                side_effect=StopMarkerError("marker unavailable"),
            ) as stop_worker,
        ):
            first = run_dispatch_cycle(db_path)
            assert first["ok"] is True
            quarantine_key = (
                scheduler._database_identity(db_path),
                task_id,
                spawned_execution_ids[0],
            )
            assert scheduler._superseded_worker_quarantine[quarantine_key][0] == pid
            assert dispatcher._active_workers.get(task_id) is None
            with sqlite3.connect(str(db_path)) as conn:
                meta = json.loads(
                    conn.execute(
                        "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()[0]
                )
            assert meta["superseded_worker_stop_pending"] == {
                "pid": pid,
                "identity": identity,
                "worker_execution_id": spawned_execution_ids[0],
                "assignee": "zf-builder",
            }

            # The persisted PID is reloaded on a later cycle even without the
            # original in-memory process handle.
            scheduler._superseded_worker_quarantine.pop(quarantine_key, None)
            second = run_dispatch_cycle(db_path)
            assert second["ok"] is True

        assert stop_worker.call_count == 2
        assert all(
            call.kwargs["identity"] == identity for call in stop_worker.call_args_list
        )
        assert all(
            call.kwargs["execution_id"] == spawned_execution_ids[0]
            for call in stop_worker.call_args_list
        )
        assert all(call.args[1] is None for call in stop_worker.call_args_list)
        assert visible_to_reaper == [(set(), []), ({task_id}, [])]
        proc.poll.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert state[:2] == ("running", "zf-reviewer")
        pending = json.loads(state[2])["superseded_worker_stop_pending"]
        assert pending["pid"] == pid
        assert pending["identity"] == identity
        assert pending["worker_execution_id"] == spawned_execution_ids[0]
        assert pending["assignee"] == "zf-builder"
    finally:
        scheduler._superseded_worker_quarantine.pop(quarantine_key, None)
        dispatcher._active_workers.pop(task_id, None)


def test_confirmed_superseded_stop_clears_only_matching_durable_marker(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "confirmed-superseded-stop.sqlite"
    _init_test_db(db_path)
    task_id = "t-confirmed-superseded-stop"
    old_pid = 67888
    replacement_pid = 67887
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": old_pid,
        "pgid": old_pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    replacement_identity = {
        **identity,
        "pid": replacement_pid,
        "pgid": replacement_pid,
        "start_time": 456,
        "token": "1123456789abcdef0123456789abcdef",
    }
    operator_note = {"text": "metadata before external edit"}
    newer_operator_note = {
        "text": "operator edit during stop cleanup",
        "revision": 2,
    }
    pending = {
        "pid": old_pid,
        "identity": identity,
        "worker_execution_id": "old-execution",
        "assignee": "zf-builder",
    }
    metadata = {
        "worker_execution_id": "replacement-execution",
        "worker_pid": replacement_pid,
        "worker_process_identity": replacement_identity,
        "sessions": [
            {
                "session_id": "replacement-session",
                "status": "ongoing",
                "pid": replacement_pid,
            }
        ],
        "operator_note": operator_note,
        "superseded_worker_stop_pending": pending,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, worker_pid, metadata) "
            "VALUES (?, 'Replacement', 'blocked', 'human', ?, ?)",
            (task_id, replacement_pid, json.dumps(metadata)),
        )
        conn.commit()

    class InterleavingCursor:
        def __init__(self, connection):
            self._cursor = connection.cursor()
            self._interleave = True
            self._snapshot = None

        def execute(self, sql, parameters=()):
            self._snapshot = None
            self._cursor.execute(sql, parameters)
            if self._interleave and sql.startswith(
                "SELECT status, assignee, metadata, worker_pid"
            ):
                self._snapshot = self._cursor.fetchall()
                self._interleave = False
                current = json.loads(self._snapshot[0]["metadata"])
                current["operator_note"] = newer_operator_note
                with sqlite3.connect(str(db_path)) as external:
                    external.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps(current), task_id),
                    )
                    external.commit()
            return self

        def fetchone(self):
            if self._snapshot is not None:
                return self._snapshot.pop(0) if self._snapshot else None
            return self._cursor.fetchone()

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    quarantine_key = (
        scheduler._database_identity(db_path),
        task_id,
        "old-execution",
    )
    scheduler._superseded_worker_quarantine[quarantine_key] = (
        old_pid,
        identity,
        "old-execution",
        "zf-builder",
        None,
    )
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = InterleavingCursor(conn)
            with patch.object(
                scheduler, "_stop_worker_for_cleanup", return_value=True
            ) as stop_worker:
                scheduler._retry_superseded_worker_stops(cursor, 102, db_path)
                conn.commit()
                assert quarantine_key not in scheduler._superseded_worker_quarantine

                # A restarted dispatcher reloads durable markers before retrying.
                scheduler._load_superseded_worker_stops(cursor, db_path)
                scheduler._retry_superseded_worker_stops(cursor, 103, db_path)
                stop_worker.assert_called_once()

            row = cursor.execute(
                "SELECT worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        persisted = json.loads(row["metadata"])
        assert row["worker_pid"] == replacement_pid
        assert "superseded_worker_stop_pending" not in persisted
        assert persisted["worker_execution_id"] == "replacement-execution"
        assert persisted["worker_process_identity"] == replacement_identity
        assert persisted["sessions"] == metadata["sessions"]
        assert persisted["operator_note"] == newer_operator_note
    finally:
        scheduler._superseded_worker_quarantine.pop(quarantine_key, None)


@pytest.mark.parametrize("marker_persisted", [False, True])
def test_quarantine_keeps_unattached_verdict_bound_until_reaper_commits(
    tmp_path: Path, marker_persisted: bool
):
    import dispatcher.reaper as reaper
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "unattached-verdict.sqlite"
    _init_test_db(db_path)
    task_id, execution_id, pid = "t-unattached-verdict", "builder-execution", 54388
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    verdict = {
        "status": "blocked",
        "target_assignee": "human",
        "actor": "zf-builder",
        "blocked_reason": "Need a decision",
        "metadata_patch": {"blocked_reason_type": "human-gate"},
        "worker_execution_id": execution_id,
    }
    meta = {
        "spawning_at": 90,
        "worker_execution_id": execution_id,
        "pending_worker_transition": verdict,
    }
    if marker_persisted:
        meta["superseded_worker_stop_pending"] = {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": execution_id,
        }
    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO tasks (id, title, status, assignee, metadata) "
                "VALUES (?, 'Unattached verdict', 'running', 'zf-builder', ?)",
                (task_id, json.dumps(meta)),
            )
            scheduler._persist_superseded_worker_stop_ledger(
                cursor, task_id, pid, identity, execution_id, "zf-builder", 99
            )
            with patch.object(
                scheduler, "_stop_worker_for_cleanup", return_value=True
            ) as stop_worker:
                for now in (100, 101):
                    _clear_task_quarantine(scheduler, db_path, task_id)
                    scheduler._load_superseded_worker_stops(cursor, db_path)
                    assert scheduler._retry_superseded_worker_stops(
                        cursor, now, db_path
                    ) == {task_id}
                    row = cursor.execute(
                        "SELECT * FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()
                    saved = json.loads(row["metadata"])
                    assert row["worker_pid"] == saved["worker_pid"] == pid
                    assert saved["worker_execution_id"] == execution_id
                    assert saved["worker_process_identity"] == identity
                    assert saved["pending_worker_transition"] == verdict
                    assert (
                        scheduler._count_running_agent_tasks(cursor, db_path=db_path)
                        == 1
                    )
                    assert scheduler._quarantined_task_ids(db_path) == {task_id}
                stop_worker.assert_called_once()

                callbacks = []
                with (
                    patch.object(reaper, "_probe_worker", return_value=(0, None)),
                    patch.object(
                        reaper, "_terminate_exited_worker_group", return_value=True
                    ),
                    patch.object(reaper, "_has_deliberate_stop", return_value=True),
                ):
                    ready = scheduler._retry_superseded_worker_stops(
                        cursor, 102, db_path
                    )
                    assert (
                        scheduler._reap_active_workers_excluding(
                            cursor,
                            102,
                            db_path,
                            {task_id},
                            scheduler._quarantined_task_ids(db_path) - ready,
                            callbacks,
                        )
                        == 1
                    )
                conn.commit()
                row = cursor.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                saved = json.loads(row["metadata"])
                assert (row["status"], row["assignee"]) == ("blocked", "human")
                assert saved["blocked_reason_type"] == "human-gate"
                assert "pending_worker_transition" not in saved
                assert (
                    scheduler._retry_superseded_worker_stops(cursor, 103, db_path)
                    == set()
                )
                stop_worker.assert_called_once()
                assert not scheduler._quarantined_task_ids(db_path)
                assert (
                    cursor.execute("SELECT 1 FROM superseded_worker_stops").fetchone()
                    is None
                )
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_quarantined_done_task_skips_terminal_cleanup(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test_quarantined_done.db"
    _init_test_db(db_path)
    task_id = "t-quarantined-done"
    pid = 67891
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    metadata = {
        "superseded_worker_stop_pending": {
            "pid": pid,
            "identity": {
                "version": 1,
                "db_path": scheduler._database_identity(db_path),
                "pid": pid,
                "pgid": pid,
                "start_time": 123,
                "boot_id": "test-boot",
                "token": "0123456789abcdef0123456789abcdef",
            },
            "worker_execution_id": "old-execution",
        }
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, workspace_path, metadata) "
            "VALUES (?, 'Completed task', 'done', 'zf-builder', ?, ?)",
            (task_id, str(workspace), json.dumps(metadata)),
        )
        conn.commit()

    exclusions = []

    def observe_reaper(_cursor, *args, **kwargs):
        exclusions.append(set(kwargs.get("excluded_task_ids", ())))
        return 0

    try:
        with (
            patch.object(
                dispatcher,
                "get_dispatcher_lock_path",
                return_value=tmp_path / "lock",
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "", "ZEROFACTORY_SKIP_WORKER_SPAWN": "1"},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", side_effect=observe_reaper),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(
                dispatcher, "resolve_task_repo_path", return_value=tmp_path
            ) as resolve_repo,
            patch.object(scheduler, "_finalize_terminal_done") as finalize,
            patch.object(scheduler, "_package_candidate_safely") as package,
        ):
            result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        assert exclusions == [{task_id}]
        stop.assert_called_once()
        assert stop.call_args.args[1] is None
        assert stop.call_args.kwargs["execution_id"] == "old-execution"
        remove_worktree.assert_not_called()
        resolve_repo.assert_not_called()
        finalize.assert_not_called()
        package.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert state[:2] == ("done", str(workspace))
        pending = json.loads(state[2])["superseded_worker_stop_pending"]
        assert pending["pid"] == pid
        assert pending["identity"]["db_path"] == scheduler._database_identity(db_path)
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_superseded_worker_quarantine_is_scoped_to_resolved_database(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    first_db = tmp_path / "first.db"
    second_db = tmp_path / "second.db"
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(first_db),
        "pid": 67892,
        "pgid": 67892,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    for db_path, metadata in (
        (
            first_db,
            {
                "superseded_worker_stop_pending": {
                    "pid": 67892,
                    "identity": identity,
                    "worker_execution_id": "old-execution",
                }
            },
        ),
        (second_db, {}),
    ):
        _init_test_db(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, metadata) "
                "VALUES ('shared-id', 'Same task id', 'running', 'zf-reviewer', ?)",
                (json.dumps(metadata),),
            )
            conn.commit()

    quarantine_key = (
        scheduler._database_identity(first_db),
        "shared-id",
        "old-execution",
    )
    scheduler._superseded_worker_quarantine[quarantine_key] = (
        67892,
        identity,
        "old-execution",
        "zf-reviewer",
        None,
    )
    reaper_exclusions = []
    try:
        with (
            patch.object(
                dispatcher,
                "get_dispatcher_lock_path",
                return_value=tmp_path / "lock",
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": "1"},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(
                dispatcher,
                "reap_active_workers",
                side_effect=lambda _cursor, *a, **kw: (
                    reaper_exclusions.append(set(kw.get("excluded_task_ids", ()))) or 0
                ),
            ),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
        ):
            assert run_dispatch_cycle(second_db)["ok"] is True
            assert stop.call_count == 0
            assert run_dispatch_cycle(first_db)["ok"] is True

        assert reaper_exclusions == [set(), {"shared-id"}]
        stop.assert_called_once()
        assert stop.call_args.kwargs["identity"] == identity
        assert stop.call_args.args[1] is None
        assert stop.call_args.kwargs["execution_id"] == "old-execution"
    finally:
        scheduler._superseded_worker_quarantine.pop(quarantine_key, None)


@pytest.mark.parametrize("status", ["running", "blocked"])
def test_unconfirmed_worker_stop_defers_reviewer_handoff(tmp_path: Path, status: str):
    import dispatcher
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    db_path = tmp_path / "test_unconfirmed_handoff.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    task_id = "t-unconfirmed"
    pid = 54329
    identity = {
        "version": 1,
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    pr_url = "https://github.com/o/r/pull/10"
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "packaging_retries": 2,
        "worker_process_identity": identity,
        "worker_pid": pid,
    }
    metadata["worker_execution_id"] = "builder-execution"
    if status == "blocked":
        metadata["blocked_reason_type"] = "changes-requested"
        metadata["sessions"] = [
            {"agent": "zf-builder", "status": "finished", "pid": 54328, "ended_at": 99}
        ]
    teardown_error = WorkerTeardownUnconfirmed(
        "builder teardown unconfirmed",
        task_id=task_id,
        pid=pid,
        identity=identity,
        db_path=db_path,
        session_id=None,
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path, pr_url, worker_pid) "
            "VALUES (?, 'Unconfirmed', ?, 'zf-builder', ?, ?, ?, ?)",
            (task_id, status, json.dumps(metadata), str(workspace), pr_url, pid),
        )
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        with (
            patch.object(
                dispatcher, "stop_task_worker", side_effect=teardown_error
            ) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(dispatcher, "setup_worktree") as setup_worktree,
        ):
            assert not _package_test_task(cursor, row, metadata, tmp_path, db_path, 100)
        stop.assert_called_once()
        assert stop.call_args.kwargs["identity"] == identity
        assert stop.call_args.kwargs["pid"] == pid
        remove_worktree.assert_not_called()
        setup_worktree.assert_not_called()

        state = cursor.execute(
            "SELECT status, assignee, pr_url, workspace_path, metadata "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    persisted = json.loads(state["metadata"])
    assert (state["status"], state["assignee"], state["pr_url"]) == (
        status,
        "zf-builder",
        pr_url,
    )
    assert state["workspace_path"] == str(workspace)
    assert persisted["reviewer_handoff_pending"] is True
    assert persisted["packaging_retries"] == 2
    assert persisted["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert persisted["worker_process_identity"] == identity
    assert persisted["worker_execution_id"] == "builder-execution"


def test_no_diff_preserves_worktree_when_worker_stop_is_unconfirmed(
    tmp_path: Path,
):
    import dispatcher
    from dispatcher.scheduler import _package_and_open_pr

    db_path = tmp_path / "test_no_diff_unconfirmed.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    metadata = {"awaiting_pr": True, "packaging_retries": 2}
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path) "
            "VALUES ('t-no-diff', 'No diff', 'running', 'zf-builder', ?, ?)",
            (json.dumps(metadata), str(workspace)),
        )
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-no-diff'").fetchone()
        with (
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "get_git_dir", return_value=None),
            patch.object(dispatcher, "get_status_files", return_value=([], [])),
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
            patch.object(
                dispatcher, "run_deterministic_precommit", return_value=(True, "", 0)
            ),
            patch.object(
                dispatcher, "run_deterministic_slop_gate", return_value=(True, "", 0)
            ),
            patch.object(
                dispatcher,
                "format_conventional_message",
                return_value=("feat: empty", ""),
            ),
            patch.object(
                dispatcher,
                "pull_and_merge_main",
                side_effect=subprocess.CalledProcessError(
                    1, ["git", "merge"], stderr="No commits between"
                ),
            ),
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch(
                "dispatcher.scheduler.subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            assert not _package_and_open_pr(
                conn,
                cursor,
                row,
                metadata,
                str(workspace),
                tmp_path,
                None,
                None,
                db_path,
                100,
            )

        state = cursor.execute(
            "SELECT status, assignee, workspace_path, metadata "
            "FROM tasks WHERE id = 't-no-diff'"
        ).fetchone()
        assert state["status"] == "running"
        assert state["assignee"] == "zf-builder"
        assert state["workspace_path"] == str(workspace)
        persisted = json.loads(state["metadata"])
        assert persisted["packaging_retries"] == 2
        assert "no_commit_retries" not in persisted
        stop.assert_called_once()
        remove_worktree.assert_not_called()


@pytest.mark.parametrize(
    ("no_commit_retries", "pending_outcome", "expected_status"),
    [
        (0, None, "todo"),
        (1, None, "blocked"),
        (0, "pending_worker_transition", "running"),
        (0, "pending_worker_timeout", "running"),
    ],
)
def test_no_diff_requires_confirmed_reap_without_unresolved_outcomes(
    tmp_path: Path,
    no_commit_retries: int,
    pending_outcome: str | None,
    expected_status: str,
):
    import dispatcher
    from dispatcher.scheduler import _package_and_open_pr

    db_path = tmp_path / "test_no_diff_reaped.db"
    _init_test_db(db_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    metadata = {
        "awaiting_pr": True,
        "packaging_retries": 2,
        "last_packaging_error": "prior package failure",
        "sessions": [
            {
                "session_id": None,
                "status": "finished",
                "pid": 54329,
                "ended_at": 99,
            }
        ],
    }
    if no_commit_retries:
        metadata["no_commit_retries"] = no_commit_retries
    pid = 54329
    execution_id = "builder-execution"
    pending_evidence = {"worker_execution_id": execution_id}
    if pending_outcome == "pending_worker_timeout":
        pending_evidence.update(pid=pid, reason="Worker timed out")
    raced_metadata = None
    log_path = tmp_path / "worker.log"
    log_path.write_text(
        "Last worker message: blocked pending approval", encoding="utf-8"
    )
    if pending_outcome:
        raced_metadata = {
            **metadata,
            "worker_execution_id": execution_id,
            "worker_pid": pid,
            "worker_process_identity": {"db_path": str(db_path.resolve()), "pid": pid},
            "sessions": [{"session_id": None, "status": "ongoing", "pid": pid}],
            pending_outcome: pending_evidence,
        }

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path) "
            "VALUES ('t-no-diff-reaped', 'No diff', 'running', 'zf-builder', ?, ?)",
            (json.dumps(metadata), str(workspace)),
        )
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT * FROM tasks WHERE id = 't-no-diff-reaped'"
        ).fetchone()

        def no_diff_with_optional_pending_outcome(*_args, **_kwargs):
            if raced_metadata is not None:
                conn.execute(
                    "UPDATE tasks SET worker_pid = ?, metadata = ? "
                    "WHERE id = 't-no-diff-reaped'",
                    (pid, json.dumps(raced_metadata)),
                )
            raise subprocess.CalledProcessError(
                1, ["git", "merge"], stderr="No commits between"
            )

        with (
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "get_git_dir", return_value=None),
            patch.object(dispatcher, "get_status_files", return_value=([], [])),
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
            patch.object(
                dispatcher, "run_deterministic_precommit", return_value=(True, "", 0)
            ),
            patch.object(
                dispatcher, "run_deterministic_slop_gate", return_value=(True, "", 0)
            ),
            patch.object(
                dispatcher,
                "format_conventional_message",
                return_value=("feat: empty", ""),
            ),
            patch.object(
                dispatcher,
                "pull_and_merge_main",
                side_effect=no_diff_with_optional_pending_outcome,
            ),
            patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(dispatcher, "_worker_log_path", return_value=log_path),
            patch(
                "dispatcher.scheduler.subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            assert not _package_and_open_pr(
                conn,
                cursor,
                row,
                metadata,
                str(workspace),
                tmp_path,
                None,
                None,
                db_path,
                100,
            )

        state = cursor.execute(
            "SELECT status, assignee, workspace_path, worker_pid, started_at, blocked_reason, metadata "
            "FROM tasks WHERE id = 't-no-diff-reaped'"
        ).fetchone()
        persisted = json.loads(state["metadata"])
        assert state["status"] == expected_status
        if expected_status == "running":
            assert state["assignee"] == "zf-builder"
            assert state["workspace_path"] == str(workspace)
            assert state["worker_pid"] == pid
            assert persisted == raced_metadata
            stop.assert_not_called()
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-no-diff-reaped'"
                ).fetchone()[0]
                == 0
            )
            remove_worktree.assert_not_called()
        else:
            assert state["workspace_path"] == str(workspace)
            assert persisted["no_commit_retries"] == 1
            assert "awaiting_pr" not in persisted
            assert "packaging_retries" not in persisted
            assert "last_packaging_error" not in persisted
            assert state["worker_pid"] is state["started_at"] is None
            stop.assert_not_called()
            remove_worktree.assert_not_called()
            action = (
                "no_commits_retry"
                if expected_status == "todo"
                else "no_commits_blocked"
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = ?",
                    ("t-no-diff-reaped", action),
                ).fetchone()[0]
                == 1
            )
            if expected_status == "blocked":
                assert state["assignee"] == "human"
                assert persisted["blocked_reason_type"] == "no-commits"
                assert state["blocked_reason"] == persisted["blocked_reason"]
                comment = conn.execute(
                    "SELECT body FROM task_comments WHERE task_id = 't-no-diff-reaped'"
                ).fetchone()[0]
                assert "Last worker message: blocked pending approval" in comment
                conn.execute(
                    "INSERT INTO tasks (id, title, status) VALUES ('parent', 'Parent', 'done')"
                )
                conn.execute(
                    "INSERT INTO task_links (parent_id, child_id, link_type) "
                    "VALUES ('parent', 't-no-diff-reaped', 'blocks')"
                )
                conn.commit()
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert (
                    conn.execute(
                        "SELECT status FROM tasks WHERE id = 't-no-diff-reaped'"
                    ).fetchone()[0]
                    == "blocked"
                )
                comments = conn.execute(
                    "SELECT body FROM task_comments WHERE task_id = 't-no-diff-reaped'"
                )
                assert [entry[0] for entry in comments] == [comment]
            else:
                assert state["assignee"] == "zf-builder"


@pytest.mark.parametrize(
    "outcome_key",
    ["pending_worker_transition", "pending_worker_timeout"],
)
@pytest.mark.parametrize(
    ("status", "assignee"), [("todo", "zf-reviewer"), ("running", "zf-builder")]
)
def test_pending_reviewer_handoff_leaves_worker_outcome_for_reaper(
    tmp_path: Path, outcome_key: str, status: str, assignee: str
):
    import dispatcher

    db_path = tmp_path / "pending_handoff.db"
    _init_test_db(db_path)
    task_id = "t-worker-outcome"
    pid = 54329
    execution_id = "builder-execution"
    pending_evidence = {"worker_execution_id": execution_id}
    if outcome_key == "pending_worker_timeout":
        pending_evidence.update(pid=pid, reason="Worker timed out")
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "worker_execution_id": execution_id,
        "worker_pid": pid,
        "worker_process_identity": {"db_path": str(db_path.resolve()), "pid": pid},
        outcome_key: pending_evidence,
    }

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, worker_pid) "
            "VALUES (?, 'Accepted PR', ?, ?, ?, ?, ?)",
            (
                task_id,
                status,
                assignee,
                json.dumps(metadata),
                "https://github.com/example/repo/pull/99",
                pid,
            ),
        )
    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "", "ZEROFACTORY_SKIP_WORKER_SPAWN": "1"},
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0) as reaper,
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(dispatcher, "_remove_worktree") as remove_worktree,
        patch.object(dispatcher, "setup_worktree") as setup_worktree,
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["prs_opened"] == 0
    reaper.assert_called_once()
    if status == "running":
        assert task_id not in reaper.call_args.kwargs["excluded_task_ids"]
    stop.assert_not_called()
    remove_worktree.assert_not_called()
    setup_worktree.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        state = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()

    assert (state["status"], state["assignee"], state["worker_pid"]) == (
        status,
        assignee,
        pid,
    )
    assert json.loads(state["metadata"]) == metadata


def test_pending_handoff_exposes_only_exact_legacy_workers_to_reaper(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "pending-legacy-handoff.sqlite"
    _init_test_db(db_path)
    pid = 54329
    legacy = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "worker_pid": str(pid),
    }
    candidates = {
        "legacy": legacy,
        "quarantined": legacy,
        "conflicting-pid": {**legacy, "worker_pid": pid + 1},
        "new-execution": {**legacy, "worker_execution_id": "new"},
    }
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO tasks (id, status, assignee, worker_pid, metadata) "
            "VALUES (?, 'running', 'zf-builder', ?, ?)",
            ((task_id, pid, json.dumps(meta)) for task_id, meta in candidates.items()),
        )
        with patch.object(dispatcher, "reap_active_workers", return_value=0) as reaper:
            scheduler._reap_active_workers_excluding(
                conn.cursor(), 1000, db_path, set(candidates), {"quarantined"}, []
            )
    assert reaper.call_args.kwargs["excluded_task_ids"] == {
        "quarantined",
        "conflicting-pid",
        "new-execution",
    }


@pytest.mark.parametrize(
    ("session_status", "already_marked_unconfirmed", "unresolved_teardown"),
    [
        ("finished", False, False),
        ("finished", True, False),
        ("timed_out", False, False),
        ("timed_out", True, True),
    ],
)
def test_operator_requeue_requires_confirmed_builder_teardown(
    tmp_path: Path,
    session_status: str,
    already_marked_unconfirmed: bool,
    unresolved_teardown: bool,
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.state_machine import transition_task

    db_path = tmp_path / "requeued-builder.db"
    _init_test_db(db_path)
    task_id = "t-requeued"
    workspaces = tmp_path / "workspaces"
    workspace = _task_workspace(workspaces, task_id)
    pr_url = "https://github.com/o/r/pull/9"
    session = {
        "pid": 54328,
        "session_id": "ended-builder",
        "status": session_status,
        "ended_at": 99,
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "last_reviewer_handoff_error": "waiting for the reaper",
        "blocked_reason_type": "human-gate",
        "sessions": [session],
    }
    if already_marked_unconfirmed:
        metadata["reviewer_handoff_worker_stop_unconfirmed"] = True
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO settings (key, value) VALUES "
            "('max_active_tasks', '1'), ('max_concurrent_llm_workers', '1')"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, workspace_path, board_slug) "
            "VALUES (?, 'Requeued builder', 'blocked', 'human', ?, ?, ?, 'b1')",
            (task_id, json.dumps(metadata), pr_url, str(workspace)),
        )
        transition_task(
            conn, task_id, "todo", target_assignee="zf-builder", actor="user"
        )
        if unresolved_teardown:
            conn.execute(
                "UPDATE tasks SET metadata = json_set(metadata, "
                "'$.worker_teardown_unconfirmed', json('true')) WHERE id = ?",
                (task_id,),
            )

    with (
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(54329, "new-builder")
        ) as spawn,
        patch.object(scheduler, "get_worker_process_identity", return_value=None),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["prs_opened"] == 0
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT status, assignee, worker_pid, pr_url, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    persisted = json.loads(state[4])
    if unresolved_teardown:
        spawn.assert_not_called()
        assert state[:4] == ("todo", "zf-builder", None, pr_url)
        assert persisted["sessions"] == [session]
        assert persisted["worker_teardown_unconfirmed"] is True
        assert persisted["reviewer_handoff_pending"] is True
        return
    stop.assert_not_called()
    spawn.assert_called_once()
    assert state[:4] == ("running", "zf-builder", 54329, pr_url)
    assert persisted["sessions"][0] == session
    assert (
        not {
            "reviewer_handoff_pending",
            "reviewer_handoff_worker_stop_unconfirmed",
            "last_reviewer_handoff_error",
        }
        & persisted.keys()
    )


def test_stop_marker_error_isolated_per_packaging_candidate(tmp_path: Path):
    import dispatcher
    from dispatcher.process_manager import StopMarkerError

    db_path = tmp_path / "test_packaging_marker_isolation.db"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    failed_workspace = _task_workspace(workspaces, "t-failed")
    later_workspace = _task_workspace(workspaces, "t-later")
    with sqlite3.connect(str(db_path)) as conn:
        for task_id, workspace in (
            ("t-failed", failed_workspace),
            ("t-later", later_workspace),
        ):
            conn.execute(
                "INSERT INTO tasks "
                "(id, title, status, assignee, metadata, workspace_path, board_slug) "
                "VALUES (?, ?, 'running', 'zf-builder', ?, ?, 'b1')",
                (
                    task_id,
                    task_id,
                    json.dumps({"awaiting_pr": True, "packaging_retries": 2}),
                    str(workspace),
                ),
            )
        conn.commit()

    packaged = []

    def fake_package(conn, cursor, row, meta, *args, **kwargs):
        task_id = row["id"]
        packaged.append(task_id)
        if task_id == "t-failed":
            raise StopMarkerError("marker unavailable")
        return True

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch(
            "dispatcher.scheduler.subprocess.run",
            return_value=MagicMock(returncode=1, stdout=""),
        ),
        patch("dispatcher.scheduler._package_and_open_pr", side_effect=fake_package),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["prs_opened"] == 1
    assert set(packaged) == {"t-failed", "t-later"}
    with sqlite3.connect(str(db_path)) as conn:
        failed = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = 't-failed'"
        ).fetchone()
    assert failed[0] == "running"
    assert json.loads(failed[1])["packaging_retries"] == 2


def test_superseded_spawn_stops_the_new_pid(tmp_path: Path):
    import dispatcher

    db_path = tmp_path / "test_superseded_pid.db"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    workspace = _task_workspace(workspaces, "t-spawn")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, workspace_path, board_slug, worker_pid) "
            "VALUES ('t-spawn', 'Spawn race', 'todo', 'zf-builder', '{}', ?, 'b1', 1234)",
            (str(workspace),),
        )
        conn.commit()

    def supersede_during_spawn(*args, **kwargs):
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE tasks SET assignee = 'human' WHERE id = 't-spawn'")
            conn.commit()
        return 4321, "new-worker-session"

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=supersede_during_spawn
        ),
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop_worker,
    ):
        result = run_dispatch_cycle(db_path)
        assert result["ok"] is True

    stop_worker.assert_called_once()
    assert stop_worker.call_args.kwargs["pid"] == 4321
    with sqlite3.connect(str(db_path)) as conn:
        state = conn.execute(
            "SELECT status, assignee, worker_pid FROM tasks WHERE id = 't-spawn'"
        ).fetchone()
    assert state == ("todo", "human", None)


def test_run_dispatch_cycle_rejects_db_alias_into_reserved_marker_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    marker_root = hermes_home / "zerofactory-stop-markers"
    marker_root.mkdir(parents=True)
    alias = tmp_path / "hermes-alias"
    try:
        alias.symlink_to(marker_root, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    db_path = alias / "nested" / "tasks.db"
    with pytest.raises(ValueError, match="marker"):
        run_dispatch_cycle(db_path)


def test_dispatch_aborts_when_worktree_setup_fails(tmp_path: Path):
    """When setup_worktree returns None for zf-builder, dispatch aborts without setting running or spawning."""
    import dispatcher

    db_path = tmp_path / "test_abort_dispatch.db"
    _init_test_db(db_path)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata) VALUES ('t-fail', 'Task Fail', 'todo', 'zf-builder', 'P0', '{}')"
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "", "ZEROFACTORY_SKIP_WORKER_SPAWN": "1"},
        ),
        patch.object(dispatcher, "setup_worktree", return_value=None),
        patch.object(dispatcher, "spawn_agent_worker") as mock_spawn,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["dispatched"] == 0
        assert not mock_spawn.called

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        task = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = 't-fail'"
        ).fetchone()
        assert task["status"] == "todo"
        assert task["assignee"] == "zf-builder"


def test_dispatch_does_not_provision_task_moved_to_human_after_selection(
    tmp_path: Path,
    git_repo: Path,
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-held-before-setup"
    _insert_task(
        db_path, id=task_id, title="Held", status="todo", assignee="zf-builder"
    )
    real_setup = dispatcher.setup_worktree

    def move_to_human(*args, **kwargs):
        with sqlite3.connect(db_path, timeout=0) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human' WHERE id = ?",
                (task_id,),
            )
        return real_setup(*args, **kwargs)

    spawn = MagicMock()
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(dispatcher, "setup_worktree", side_effect=move_to_human) as setup,
        patch.object(dispatcher, "resolve_task_repo_path", return_value=git_repo),
        patch.object(dispatcher, "sync_repo_main", return_value="main") as sync,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    setup.assert_called_once()
    sync.assert_not_called()
    spawn.assert_not_called()
    row = _read_task(db_path, task_id)
    assert (row["status"], row["assignee"], row["workspace_path"]) == (
        "blocked",
        "human",
        "",
    )
    assert json.loads(row["metadata"]) == {}
    assert not (tmp_path / "b1" / "worktrees" / task_id / git_repo.name).exists()


@pytest.mark.parametrize(
    ("column", "replacement"),
    [("workspace_path", None), ("workspace_kind", "other"), ("title", "New title")],
)
def test_dispatch_claim_rejects_task_changes_after_setup(
    tmp_path: Path, column: str, replacement: str | None
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-checkout-claim-race"
    _insert_task(
        db_path, id=task_id, title="Claim race", status="todo", assignee="zf-builder"
    )
    workspace = _task_workspace(tmp_path, task_id)
    if column == "workspace_path":
        replacement_workspace = workspace.with_name("replacement")
        replacement_workspace.mkdir()
        replacement = str(replacement_workspace)

    def replace_task_field(path):
        assert path == workspace
        with sqlite3.connect(db_path, timeout=0) as conn:
            conn.execute(
                f"UPDATE tasks SET {column} = ? WHERE id = ?",
                (replacement, task_id),
            )
        return True, [], None

    spawn = MagicMock()
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(
            dispatcher,
            "setup_worktree",
            side_effect=partial(_publish_test_checkout, workspace),
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(
            dispatcher,
            "check_unresolved_conflicts_safe",
            side_effect=replace_task_field,
        ) as inspect,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    inspect.assert_called_once()
    spawn.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["status"] == "todo"
    assert row[column] == replacement


def test_packaging_defers_fallback_when_provisioning_starts_after_selection(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-package-checkout-race"
    _insert_task(
        db_path, id=task_id, title="Pack", status="blocked", assignee="zf-builder"
    )
    workspace = _task_workspace(tmp_path, task_id)
    (workspace / ".git").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    pending = {"pending_checkout_add": {"phase": "adding"}}

    def concurrent_setup(*args, **kwargs):
        with sqlite3.connect(db_path, timeout=0) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(pending), task_id),
            )
        return repo

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(),
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(
            dispatcher, "resolve_task_repo_path", side_effect=concurrent_setup
        ) as resolve,
        patch.object(
            dispatcher, "_find_checked_out_worktree", return_value=workspace
        ) as find,
        patch.object(scheduler, "_package_candidate_safely") as package,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True
    resolve.assert_called_once()
    find.assert_not_called()
    package.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["workspace_path"] == ""
    assert json.loads(row["metadata"]) == pending


@pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
def test_terminal_poll_preserves_checkout_claim_created_during_view(
    tmp_path: Path,
    git_repo: Path,
    pr_state: str,
):
    import dispatcher
    from dispatcher import scheduler, worktree

    if not worktree.supports_durable_checkout_add():
        pytest.skip("requires durable checkout add support")
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-checkout-during-pr-view"
    pr_url = "https://github.com/o/r/pull/29"
    meta = {"awaiting_pr": True}
    _insert_task(
        db_path,
        id=task_id,
        title="Pack",
        status="running",
        assignee="zf-builder",
        board_slug="",
        pr_url=pr_url,
        metadata=json.dumps(meta),
    )
    checkout = git_repo.parent / f"{git_repo.name}-worktrees" / task_id / git_repo.name
    real_run = subprocess.run
    claimed = None

    class InterruptedAfterAdd(BaseException):
        pass

    def poll(command, *args, **kwargs):
        nonlocal claimed
        if command[:3] == ["gh", "pr", "view"]:
            assert not checkout.exists()
            # A second packaging cycle can begin an add after the first found
            # no workspace. Use the real protocol on an independent connection.
            with sqlite3.connect(db_path, timeout=0) as other:
                other.row_factory = sqlite3.Row
                with pytest.raises(InterruptedAfterAdd):
                    dispatcher.setup_worktree(
                        other.cursor(),
                        task_id,
                        "Pack",
                        "zf-builder",
                        "",
                        db_path,
                        board_slug="",
                        repo_path=git_repo,
                    )
            claimed = _read_task(db_path, task_id)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps({"state": pr_state, "url": pr_url}),
            )
        result = real_run(command, *args, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            raise InterruptedAfterAdd
        return result

    with (
        _dispatch_context(db_path, tmp_path, MagicMock(), ZEROFACTORY_SKIP_GIT=""),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=git_repo),
        patch.object(dispatcher, "sync_repo_main", return_value="main"),
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(
            dispatcher, "_remove_worktree", wraps=dispatcher._remove_worktree
        ) as remove,
        patch.object(dispatcher, "_delete_remote_branch") as delete,
        patch.object(scheduler.subprocess, "run", side_effect=poll),
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    assert claimed is not None
    latest = _read_task(db_path, task_id)
    assert latest == claimed
    assert latest["status"] == "running"
    assert latest["workspace_path"] == ""
    journal = json.loads(latest["metadata"])["pending_checkout_add"]
    assert journal["phase"] == "adding"
    administrative_dir = (
        (checkout / ".git").read_text().strip().removeprefix("gitdir: ")
    )
    assert (checkout / administrative_dir / "locked").is_file()
    stop.assert_not_called()
    remove.assert_not_called()
    delete.assert_not_called()


@pytest.mark.parametrize("replacement", ["during-view", "during-merge", "other-pr"])
def test_approval_automerge_serializes_pr_replacement(tmp_path: Path, replacement: str):
    import dispatcher
    from dispatcher import scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-automerge-pr-binding"
    pr_url = "https://github.com/o/r/pull/29"
    replacement_url = "https://github.com/o/r/pull/30"
    workspace = _task_workspace(tmp_path, task_id)
    _insert_task(
        db_path,
        id=task_id,
        title="Approved",
        status="blocked",
        assignee="zf-reviewer",
        pr_url=pr_url,
        workspace_path=str(workspace),
    )

    real_run = subprocess.run

    def replace_pr():
        with sqlite3.connect(db_path, timeout=0) as other:
            other.execute(
                "UPDATE tasks SET pr_url = ? WHERE id = ?", (replacement_url, task_id)
            )

    def poll(command, **kwargs):
        if command[:2] == ["git", "rev-parse"]:
            return real_run(command, **kwargs)
        assert command[:3] == ["gh", "pr", "view"]
        if replacement == "during-view":
            replace_pr()
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                    "mergeable": "MERGEABLE",
                    "url": replacement_url if replacement == "other-pr" else pr_url,
                }
            ),
        )

    def merge(url, _repo):
        assert url == pr_url
        with pytest.raises(
            sqlite3.IntegrityError, match="task checkout refresh in progress"
        ):
            replace_pr()
        return True, "merged"

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(),
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "is_task_automerge_enabled", return_value=True),
        patch.object(dispatcher, "fetch_pr_review_comments", return_value=[]),
        patch.object(dispatcher, "attempt_pr_automerge", side_effect=merge) as attempt,
        patch.object(dispatcher, "stop_task_worker", return_value=True),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "_delete_remote_branch"),
        patch.object(scheduler.subprocess, "run", side_effect=poll),
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    row = _read_task(db_path, task_id)
    if replacement == "during-merge":
        attempt.assert_called_once_with(pr_url, tmp_path)
        assert (row["status"], row["pr_url"]) == ("done", pr_url)
    else:
        attempt.assert_not_called()
        expected_url = replacement_url if replacement == "during-view" else pr_url
        assert (row["status"], row["pr_url"]) == ("blocked", expected_url)


@pytest.mark.parametrize(
    ("status", "handoff", "unconfirmed_stop", "should_retry"),
    [
        ("todo", False, False, True),
        ("blocked", False, False, True),
        ("blocked", False, True, False),
        ("blocked", True, False, False),
        ("done", False, False, False),
    ],
)
def test_pending_checkout_add_fences_existing_workspace(
    tmp_path: Path,
    status: str,
    handoff: bool,
    unconfirmed_stop: bool,
    should_retry: bool,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-pending-checkout"
    workspace = _task_workspace(tmp_path, task_id)
    # Even a malformed marker must not make an existing path usable.
    metadata = {"pending_checkout_add": None}
    if handoff:
        metadata["reviewer_handoff_pending"] = True
    if unconfirmed_stop:
        metadata["worker_teardown_unconfirmed"] = True
    _insert_task(
        db_path,
        id=task_id,
        title="Pending checkout",
        status=status,
        assignee="zf-builder",
        metadata=json.dumps(metadata),
        workspace_path=str(workspace),
        pr_url="https://github.com/o/r/pull/7" if handoff else "",
    )
    spawn = MagicMock()
    with (
        _dispatch_context(db_path, tmp_path, spawn, ZEROFACTORY_SKIP_GIT=""),
        patch.object(dispatcher, "setup_worktree", return_value=None) as setup,
        patch.object(scheduler, "_package_candidate_safely") as package,
        patch.object(scheduler, "_poll_pr_and_route_review") as poll,
        patch.object(scheduler, "_finalize_terminal_done") as finalize,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    if should_retry:
        setup.assert_called_once()
        assert setup.call_args.args[1] == task_id
    else:
        setup.assert_not_called()
    spawn.assert_not_called()
    package.assert_not_called()
    poll.assert_not_called()
    finalize.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["status"] == status
    assert json.loads(row["metadata"]) == metadata


@pytest.mark.parametrize("lane", ["recorded", "fallback", "replay", "stale-alias"])
def test_pr_conflict_refuses_board_alias_retarget(tmp_path: Path, lane: str):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-conflict-retarget"
    pr_url = "https://github.com/o/r/pull/7"
    primary_repo = tmp_path / "primary"
    if lane == "stale-alias":
        prior_repo = tmp_path / "b1" / "repos" / "linked"
        prior_repo.parent.mkdir(parents=True)
        old_link = "https://github.com/o/prior.git"
        new_link = "https://github.com/o/primary.git"
    else:
        prior_repo = tmp_path / "prior"
        old_link = str(prior_repo)
        new_link = str(primary_repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url) VALUES (?, ?, ?)",
            ("b1", "linked", old_link),
        )
    for repo in (prior_repo, primary_repo):
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if lane == "stale-alias":
        subprocess.run(
            ["git", "remote", "add", "origin", old_link], cwd=prior_repo, check=True
        )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "Initial",
            "--allow-empty",
        ],
        cwd=prior_repo,
        check=True,
    )
    workspace = tmp_path / "b1" / "worktrees" / task_id / "linked"
    workspace.parent.mkdir(parents=True)
    branch = f"task/{task_id}"
    subprocess.run(
        ["git", "worktree", "add", "-qb", branch, str(workspace)],
        cwd=prior_repo,
        check=True,
    )
    metadata = {}
    if lane == "replay":
        metadata["pending_checkout_add"] = {
            "phase": "claimed",
            "purpose": "pr_conflict",
            "destination": [str(prior_repo), str(workspace), f"refs/heads/{branch}"],
        }
    _insert_task(
        db_path,
        id=task_id,
        title="Conflict",
        status="blocked",
        assignee="human",
        repo_alias="linked",
        branch_name=branch,
        pr_url=pr_url,
        workspace_path=None if lane == "fallback" else str(workspace),
        metadata=json.dumps(metadata),
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE board_repositories SET git_url = ? WHERE board_slug = 'b1' AND repo_alias = 'linked'",
            (new_link,),
        )
    before = _read_task(db_path, task_id)
    run = subprocess.run
    polls = []

    def poll(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            polls.append(Path(kwargs["cwd"]))
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "url": pr_url,
                        "mergeable": "CONFLICTING",
                    }
                ),
                "",
            )
        return run(cmd, *args, **kwargs)

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(),
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(subprocess, "run", side_effect=poll),
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop,
        patch.object(dispatcher, "_remove_worktree") as remove,
        patch.object(dispatcher, "setup_worktree") as setup,
        patch.object(
            dispatcher,
            "_handle_pr_conflict_from_github",
            wraps=dispatcher._handle_pr_conflict_from_github,
        ) as conflict,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    assert polls == ([prior_repo] if lane in ("recorded", "stale-alias") else [])
    for mutation in (conflict, stop, remove, setup):
        mutation.assert_not_called()
    assert _read_task(db_path, task_id) == before
    assert workspace.is_dir()
    with sqlite3.connect(db_path) as conn:
        assert not conn.execute(
            "SELECT 1 FROM task_activity WHERE task_id = ?",
            (task_id,),
        ).fetchone()


@pytest.mark.parametrize(
    ("origin", "local_link", "admit"),
    [
        ("https://github.com/o/replacement.git", False, False),
        ("https://github.com/o/replacement.git", True, False),
        ("https://elsewhere.example/o/prior.git", True, False),
        ("https://github.com/O/Prior.git", False, True),
        ("git@github.com:o/prior.git", True, True),
        ("ssh://git@ssh.github.com:443/O/Prior.git", False, True),
        ("ssh://git@SSH.GITHUB.COM:443/O/Prior.git", False, True),
        ("ssh://git@ssh.github.com:0443/o/prior.git", False, True),
        ("https://ssh.github.com:443/o/prior.git", False, False),
        ("ssh://git@ssh.github.com/o/prior.git", False, False),
        ("ssh://git@ssh.github.com:22/o/prior.git", False, False),
        ("ssh://git@ssh.github.com:invalid/o/prior.git", False, False),
        ("ssh://git@ssh.github.com:65536/o/prior.git", False, False),
        ("ssh://other@ssh.github.com:443/o/prior.git", False, False),
        ("ssh://git:password@ssh.github.com:443/o/prior.git", False, False),
        ("ssh://git:@ssh.github.com:443/o/prior.git", False, False),
        ("ssh://git@ssh.elsewhere.example:443/o/prior.git", False, False),
    ],
)
def test_checkout_less_conflict_requires_saved_pr_repository(
    tmp_path: Path,
    git_repo: Path,
    origin: str,
    local_link: bool,
    admit: bool,
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-conflict-missing-checkout"
    pr_url = "https://github.com/o/prior/pull/7"
    primary = git_repo
    if not local_link:
        primary = tmp_path / "b1" / "repos" / "linked"
        primary.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(primary)], check=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=primary, check=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url) VALUES (?, ?, ?)",
            ("b1", "linked", str(primary) if local_link else origin),
        )
    _insert_task(
        db_path,
        id=task_id,
        title="Conflict without checkout",
        status="blocked",
        assignee="human",
        repo_alias="linked",
        pr_url=pr_url,
        workspace_path=str(tmp_path / "b1" / "worktrees" / task_id / "linked"),
    )
    before = _read_task(db_path, task_id)
    run = subprocess.run
    selectors = []

    def poll(cmd, *args, **kwargs):
        if cmd[:3] != ["gh", "pr", "view"]:
            return run(cmd, *args, **kwargs)
        assert Path(kwargs["cwd"]) == primary
        selectors.append(cmd[3])
        if cmd[3] != pr_url:
            return subprocess.CompletedProcess(cmd, 1, "", "no matching branch PR")
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "state": "OPEN",
                    "url": pr_url,
                    "mergeable": "CONFLICTING",
                }
            ),
            "",
        )

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(),
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(subprocess, "run", side_effect=poll),
        patch.object(dispatcher, "_handle_pr_conflict_from_github") as conflict,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    assert selectors == [f"task/{task_id}", pr_url]
    if admit:
        conflict.assert_called_once()
        assert conflict.call_args.args[4] == primary
        assert conflict.call_args.kwargs["expected_snapshot"] == _review_poll_snapshot(
            before
        )
        assert conflict.call_args.kwargs["expected_checkout"] is None
        assert conflict.call_args.kwargs["expected_source"] == {
            "workspace": before["workspace_path"],
            "inventory": {},
        }
        assert conflict.call_args.kwargs["pr_url"] == pr_url
    else:
        conflict.assert_not_called()
        assert _read_task(db_path, task_id) == before


@pytest.mark.parametrize(
    ("pr_state", "foreign_primary", "status", "operator_hold"),
    [
        ("MERGED", False, "blocked", False),
        ("CLOSED", False, "blocked", False),
        ("MERGED", True, "blocked", False),
        ("OPEN", False, "blocked", False),
        ("MERGED", False, "triage", False),
        ("MERGED", False, "triage", True),
    ],
)
def test_pr_poll_ignores_sibling_without_adopting_it(
    tmp_path: Path,
    git_repo: Path,
    pr_state: str,
    foreign_primary: bool,
    status: str,
    operator_hold: bool,
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-terminal-with-sibling"
    pr_url = "https://github.com/o/r/pull/18"
    main_alias = "primary"
    # A sibling alias can legally coincide with the primary clone's basename.
    sibling_alias = git_repo.name
    sibling_repo = tmp_path / "other-repo"
    subprocess.run(["git", "clone", "-q", str(git_repo), str(sibling_repo)], check=True)
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url) VALUES (?, ?, ?)",
            [
                ("b1", main_alias, str(git_repo)),
                ("b1", sibling_alias, str(sibling_repo)),
            ],
        )
    task_root = tmp_path / "b1" / "worktrees" / task_id
    task_root.mkdir(parents=True)
    primary_checkout = task_root / main_alias
    leftover = primary_checkout if foreign_primary else task_root / sibling_alias
    subprocess.run(
        ["git", "worktree", "add", "-qb", f"task/{task_id}", str(leftover)],
        cwd=sibling_repo,
        check=True,
    )
    _insert_task(
        db_path,
        id=task_id,
        title="Terminal PR",
        status=status,
        assignee="human",
        repo_alias=main_alias,
        pr_url=pr_url,
        metadata=json.dumps({"operator_pr_hold": True} if operator_hold else {}),
        workspace_path=None if foreign_primary else str(primary_checkout),
    )
    before = _read_task(db_path, task_id)
    run = subprocess.run
    selectors = []

    def poll(cmd, *args, **kwargs):
        if cmd[:3] != ["gh", "pr", "view"]:
            return run(cmd, *args, **kwargs)
        assert Path(kwargs["cwd"]) == git_repo
        selectors.append(cmd[3])
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "state": pr_state,
                    "url": pr_url,
                    **(
                        {"reviewDecision": "CHANGES_REQUESTED"}
                        if pr_state == "OPEN"
                        else {}
                    ),
                }
            ),
            "",
        )

    with (
        _dispatch_context(
            db_path,
            tmp_path,
            MagicMock(),
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(subprocess, "run", side_effect=poll),
        patch.object(dispatcher, "_remove_worktree") as remove,
        patch.object(dispatcher, "_delete_remote_branch") as delete,
        patch.object(dispatcher, "setup_worktree") as setup,
        patch.object(
            dispatcher, "fetch_pr_review_comments", return_value=[]
        ) as feedback,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    remove.assert_not_called()
    delete.assert_not_called()
    setup.assert_not_called()
    feedback.assert_not_called()
    assert (leftover / ".git").is_file()
    latest = _read_task(db_path, task_id)
    if foreign_primary or (status == "triage" and not operator_hold):
        assert selectors == []
        assert latest == before
    elif pr_state == "OPEN":
        assert selectors == [f"task/{task_id}"]
        assert latest == before
        with sqlite3.connect(db_path) as conn:
            assert not conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ?",
                (task_id,),
            ).fetchone()
    else:
        assert selectors == [pr_url if operator_hold else f"task/{task_id}"]
        assert (latest["status"], latest["workspace_path"], latest["pr_url"]) == (
            "done",
            None,
            pr_url,
        )
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ? AND action = ?",
                (task_id, pr_state.lower()),
            ).fetchone()


@pytest.mark.parametrize(
    ("status", "valid_workspace", "operator_hold"),
    [("todo", True, False), ("done", False, False), ("blocked", True, True)],
)
def test_pending_pr_conflict_resumes_only_in_conflict_lane(
    tmp_path: Path, status: str, valid_workspace: bool, operator_hold: bool
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-pending-pr-conflict"
    if valid_workspace:
        workspace = _task_workspace(tmp_path, task_id)
    else:
        workspace = tmp_path / "outside-task-root"
        workspace.mkdir()
    metadata = {
        "pending_checkout_add": {
            "purpose": "pr_conflict",
            "phase": "claimed",
            "destination": [
                str(tmp_path),
                str(workspace),
                f"refs/heads/task/{task_id}",
            ],
        }
    }
    if operator_hold:
        metadata["operator_pr_hold"] = True
    _insert_task(
        db_path,
        id=task_id,
        title="Resume PR conflict",
        status=status,
        assignee="zf-builder",
        metadata=json.dumps(metadata),
        workspace_path=str(workspace),
        pr_url="https://github.com/o/r/pull/7",
    )

    def resume_conflict(
        cursor,
        resumed_id,
        _title,
        observed_workspace,
        observed_repo,
        *_args,
        expected_task,
        expected_repository,
    ):
        assert observed_repo == tmp_path
        assert expected_repository == ("b1", None, None)
        assert resumed_id == task_id
        assert observed_workspace == (str(workspace) if valid_workspace else None)
        assert not cursor.connection.in_transaction
        with closing(sqlite3.connect(db_path, timeout=0)) as reader, reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN IMMEDIATE")
            assert dict(expected_task) == dict(
                reader.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            )

    spawn = MagicMock()
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "setup_worktree") as setup,
        patch.object(
            dispatcher,
            "_handle_pr_conflict_from_github",
            side_effect=resume_conflict,
        ) as conflict,
        patch.object(scheduler, "_package_candidate_safely") as package,
        patch.object(scheduler, "_poll_pr_and_route_review") as poll,
        patch.object(scheduler, "_finalize_terminal_done") as finalize,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    if operator_hold:
        conflict.assert_not_called()
    else:
        conflict.assert_called_once()
    for consumer in (setup, spawn, package, poll, finalize):
        consumer.assert_not_called()


@pytest.mark.parametrize("same_path", [False, True], ids=["new-path", "same-path"])
def test_conflict_checkout_repair_only_rebinds_an_absent_old_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_path: bool,
):
    from dispatcher import scheduler, worktree, worktree_provision

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-repair-conflict"
    repo = tmp_path / "checkout-repo"
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    common_dir = (repo / ".git").resolve()
    common_stat = common_dir.stat()
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(tmp_path))
    previous = _task_workspace(tmp_path, task_id)
    previous.rmdir()
    replacement = previous if same_path else previous.with_name("replacement")
    branch = f"task/{task_id}"
    _insert_task(
        db_path,
        id=task_id,
        title="Reconcile pinned conflict checkout",
        status="blocked",
        assignee="human",
        board_slug="b1",
        workspace_path=str(previous),
        branch_name=branch,
    )
    intent = worktree_provision.CheckoutAddIntent(
        repo=str(repo),
        checkout=str(replacement),
        branch_ref=f"refs/heads/{branch}",
        nonce="add",
        directory_id="1:2",
        directory_witness="workspace",
        common_dir=str(repo / ".git"),
        common_dir_id="1:3",
        common_dir_witness="common",
    )
    key = "pr_conflict_checkout_journal"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        source = {
            "workspace": str(previous),
            "checkout_add": vars(intent),
            "repository": {
                "common_dir": str(common_dir),
                "common_dir_inode": f"{common_stat.st_dev}:{common_stat.st_ino}",
            },
        }
        with conn:
            event_id, saved_source = worktree._record_review_refresh_source(
                cursor,
                task_id,
                "original-owner",
                source,
                fix=False,
            )
            metadata = {
                key: {
                    "id": event_id,
                    "owner": "original-owner",
                    "repo_path": str(repo),
                    "binding": worktree._active_review_journal_binding(row),
                }
            }
            cursor.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(metadata), task_id),
            )
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        def load_checkout_add(observed):
            assert observed == intent
            replacement.mkdir()
            return worktree_provision.CheckoutAddProof(
                "git-dir", "1:4", "1:5", locked=False
            )

        with patch.object(
            worktree_provision, "load_checkout_add", side_effect=load_checkout_add
        ):
            repaired = scheduler._repair_conflict_checkout_path(
                cursor, row, metadata, repo, db_path
            )
        latest = cursor.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        latest_meta = json.loads(latest["metadata"])
        if same_path:
            assert repaired is None
            assert dict(latest) == dict(row)
        else:
            assert repaired == (dict(latest), latest_meta)
            assert latest["workspace_path"] == str(replacement)
        assert replacement.is_dir()
        assert latest_meta[key]["binding"] == worktree._active_review_journal_binding(
            latest
        )
        assert (
            worktree._active_review_journal_source(
                cursor, latest, latest_meta, repo, fix=False
            )
            == saved_source
        )


def test_failed_checkout_setup_cannot_make_old_path_usable(tmp_path: Path):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-interrupted-checkout"
    workspace = tmp_path / "b1" / "worktrees" / task_id / "repo"
    _insert_task(
        db_path,
        id=task_id,
        title="Interrupted checkout",
        status="todo",
        assignee="zf-builder",
        workspace_path=str(workspace),
    )
    metadata = {"pending_checkout_add": {"version": 1}}

    def interrupt_setup(cursor, *args, **kwargs):
        cursor.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        cursor.connection.commit()
        workspace.mkdir(parents=True)
        return None

    spawn = MagicMock()
    with (
        _dispatch_context(
            db_path,
            tmp_path,
            spawn,
            ZEROFACTORY_SKIP_GIT="",
            ZEROFACTORY_WORKSPACES_DIR=str(tmp_path),
        ),
        patch.object(dispatcher, "setup_worktree", side_effect=interrupt_setup),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "check_unresolved_conflicts_safe") as inspect_checkout,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    assert workspace.exists()
    inspect_checkout.assert_not_called()
    spawn.assert_not_called()
    row = _read_task(db_path, task_id)
    assert row["status"] == "todo"
    assert json.loads(row["metadata"]) == metadata


@pytest.mark.parametrize("setup_state", ["new", "pending", "retired-cap-pending"])
def test_dispatch_uses_fresh_workspace_snapshot_after_setup(
    tmp_path: Path, setup_state: str
):
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    task_id = "t-resumed-checkout"
    workspace = _task_workspace(tmp_path, task_id)
    metadata: dict[str, object] = {"category": "fix"}
    if setup_state != "new":
        metadata["pending_checkout_add"] = {"version": 1}
    if setup_state == "retired-cap-pending":
        metadata["review_cap_checkout"] = {
            "path": str(workspace),
            "pr_url": "",
            "revision": None,
            "recovery": True,
        }
    _insert_task(
        db_path,
        id=task_id,
        title="Resume checkout",
        status="todo",
        assignee="zf-builder",
        workspace_path=str(workspace) if setup_state != "new" else None,
        metadata=json.dumps(metadata),
    )
    branch = f"task/{task_id}"

    def finish_setup(cursor, setup_id, *_args, **kwargs):
        assert setup_id == task_id
        if "pending_checkout_add" in metadata:
            expected = kwargs["expected_task"]
            assert expected["id"] == task_id
            assert json.loads(expected["metadata"]) == metadata
        cursor.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps({"category": "fix"}), task_id),
        )
        return _publish_test_checkout(workspace, cursor, task_id)

    spawn = MagicMock(side_effect=_spawn_registered_test_worker)
    with (
        _dispatch_context(db_path, tmp_path, spawn, ZEROFACTORY_SKIP_GIT=""),
        patch.dict(dispatcher.config._active_workers),
        patch.dict(os.environ, {"ZEROFACTORY_WORKSPACES_DIR": str(tmp_path)}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], None)
        ),
        patch.object(dispatcher, "pull_and_merge_main", return_value=(True, [], "")),
        patch.object(dispatcher, "setup_worktree", side_effect=finish_setup) as setup,
    ):
        assert run_dispatch_cycle(db_path)["ok"] is True

    setup.assert_called_once()
    spawn.assert_called_once()
    assert spawn.call_args.args[5:7] == (str(workspace), branch)
    for key in ("pending_checkout_add", "review_cap_checkout"):
        assert key not in json.loads(spawn.call_args.kwargs["metadata"])
    row = _read_task(db_path, task_id)
    assert row["status"] == "running"
    for key in ("pending_checkout_add", "review_cap_checkout"):
        assert key not in json.loads(row["metadata"])


@pytest.mark.parametrize("assignee", ["zf-builder", "unassigned"])
def test_packaging_reprovisions_worktree_when_pr_url_is_none(
    tmp_path: Path, assignee: str
):
    """When awaiting_pr is True and workspace_path is None, packaging attempts setup_worktree even if pr_url is None."""
    import dispatcher

    db_path = tmp_path / "test_reprovision.db"
    _init_test_db(db_path)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()

    ws_mock_dir = tmp_path / "ws_mock"
    ws_mock_dir.mkdir()
    now = int(time.time())
    skills = json.dumps(["build"])

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, skills, workspace_path, pr_url, tenant, updated_at, created_at) "
            "VALUES ('t-pkg-no-pr', 'Task Packaging', 'running', ?, 'P0', '{\"awaiting_pr\": true}', ?, NULL, NULL, ?, ?, ?)",
            (assignee, skills, str(repo_dir), now, now),
        )
        conn.commit()

    called_setup = []

    def mock_setup_wt(cursor, task_id, *_args, **_kwargs):
        called_setup.append(True)
        assert not cursor.connection.in_transaction
        if assignee == "unassigned":
            cursor.execute(
                "UPDATE tasks SET assignee = 'zf-builder', skills = '[]' WHERE id = ?",
                (task_id,),
            )
        return _publish_test_checkout(ws_mock_dir, cursor, task_id)

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "setup_worktree", side_effect=mock_setup_wt),
        patch(
            "dispatcher.scheduler._package_candidate_safely", return_value=True
        ) as package,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert len(called_setup) == 1
        package.assert_called_once()
        published = package.call_args.args[2]
        assert published["assignee"] == "zf-builder"
        assert published["skills"] == ("[]" if assignee == "unassigned" else skills)
    with sqlite3.connect(str(db_path)) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-pkg-no-pr' AND action = 'worker_recovered'"
            ).fetchone()[0]
            == 0
        )


def test_run_dispatch_cycle_repairs_todo_human_and_dispatches_recovery(tmp_path: Path):
    """Verify todo task with assignee='human' is auto-repaired to 'zf-builder', while recovery todo task stays assigned to 'zf-orchestrator'."""
    import dispatcher

    db_path = tmp_path / "test_repair.db"
    _init_test_db(db_path)
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running, created_at, updated_at) VALUES ('b1', 'B1', 5, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-stray', 'Stray Todo', '', 'todo', 'human', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-rec', 'Recovery Todo', '', 'todo', 'zf-orchestrator', 'P1', '{\"triage_phase\": \"recovery\"}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now + 1),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.dict(dispatcher.config._active_workers),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=_spawn_registered_test_worker
        ),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        r1 = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = 't-stray'"
        ).fetchone()
        assert r1["status"] == "running"
        assert r1["assignee"] == "zf-builder"

        r2 = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = 't-rec'"
        ).fetchone()
        assert r2["status"] == "running"
        assert r2["assignee"] == "zf-orchestrator"


@pytest.mark.parametrize(
    ("execution", "package_outcome"),
    [
        ("clean", "pr"),
        ("attached-verdict", "pr"),
        ("attached-verdict", "retry"),
        ("attached-verdict", "done"),
        ("pre-attachment", "pr"),
        ("pre-attachment", "retry"),
        ("pre-attachment", "done"),
        ("pre-attachment", "unconfirmed"),
    ],
)
def test_reaped_builder_is_packaged(
    tmp_path: Path, execution: str, package_outcome: str
):
    """Packaging reuses exact teardown, including verdicts recorded before attachment."""
    import dispatcher
    import dispatcher.reaper as reaper
    import dispatcher.scheduler as scheduler
    from dispatcher.config import _active_workers
    from dispatcher.process_manager import (
        _pid_namespace_identity,
        _register_active_worker,
    )
    from dispatcher.state_machine import transition_task

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    workspace_root = tmp_path / "workspaces"
    ws = _task_workspace(workspace_root, "t-gh91")

    now = 1000
    pid = 4321
    execution_id = "exec-gh91"
    pre_attachment = execution == "pre-attachment"
    changes_requested = execution != "clean"
    confirmed = package_outcome != "unconfirmed"
    no_diff = package_outcome in ("retry", "done")

    worker_identity = {
        "version": 2,
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": list(_pid_namespace_identity(os.getpid()) or (1, 2)),
    }
    metadata = {"worker_execution_id": execution_id}
    if package_outcome == "done":
        metadata["no_commit_retries"] = 1
    if pre_attachment:
        metadata["spawning_at"] = now - 60
        # A finished session from a previous run is not proof for this claim.
        previous_session = {
            "session_id": "sess-old",
            "agent": "zf-builder",
            "status": "finished",
            "started_at": now - 300,
            "ended_at": now - 240,
            "pid": 1234,
        }
        metadata["sessions"] = [previous_session]
    else:
        metadata.update(
            worker_pid=pid,
            worker_process_identity=worker_identity,
            session_id="sess-retry",
            started_at=now - 60,
            sessions=[
                {
                    "session_id": "sess-retry",
                    "agent": "zf-builder",
                    "status": "ongoing",
                    "started_at": now - 60,
                    "pid": pid,
                }
            ],
        )
    if not changes_requested:
        metadata.update(
            builder_completion_reported=execution_id,
            worker_failure_retries=1,
            last_worker_failure={"retcode": 130, "failed_at": now - 300},
        )
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-gh91', 'Recovered Builder', '', 'running', 'zf-builder', 'P0', "
            + "?, '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (json.dumps(metadata), str(ws), now - 60, now - 60),
        )
        if not pre_attachment:
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, started_at = ? WHERE id = 't-gh91'",
                (pid, now - 60),
            )
        if changes_requested:
            verdict = transition_task(
                conn,
                "t-gh91",
                "blocked",
                blocked_reason="changes-requested",
                metadata_patch={
                    "blocked_reason": "changes-requested",
                    "blocked_reason_type": "changes-requested",
                },
                actor="zf-builder",
                worker_execution_id=execution_id,
            )
            assert verdict["pending_transition"] is True
        if pre_attachment:
            assert verdict["worker_pid"] is None
            assert verdict["metadata"]["sessions"] == [previous_session]
            scheduler._persist_superseded_worker_stop_ledger(
                conn.cursor(),
                "t-gh91",
                pid,
                worker_identity,
                execution_id,
                "zf-builder",
                now,
                stopped=True,
            )
        conn.commit()

    if not pre_attachment:
        mock_proc = MagicMock()
        mock_proc.pid = pid
        mock_proc.poll.return_value = 0
        mock_proc._zerofactory_worker_execution_id = execution_id
        assert _register_active_worker(
            "t-gh91", mock_proc, db_path, identity=worker_identity
        )
    try:
        with (
            ExitStack() as stack,
            patch.object(
                dispatcher, "terminate_worker_process", return_value=confirmed
            ) as terminate_worker,
            patch("dispatcher.reaper.consume_deliberate_stop"),
            patch(
                "dispatcher.reaper.consume_residual_group_cleanup"
            ) as consume_cleanup,
        ):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                if pre_attachment:
                    # Restart: only the committed ledger and pending verdict
                    # survive, not an attached worker or its local handle.
                    stack.enter_context(
                        patch.object(reaper, "_probe_worker", return_value=(0, None))
                    )
                    scheduler._load_superseded_worker_stops(cursor, db_path)
                    ready = scheduler._retry_superseded_worker_stops(
                        cursor, now, db_path
                    )
                    assert ready == {"t-gh91"}
                    callbacks = []
                    assert scheduler._reap_active_workers_excluding(
                        cursor,
                        now,
                        db_path,
                        set(),
                        scheduler._quarantined_task_ids(db_path) - ready,
                        callbacks,
                    ) == int(confirmed)
                    conn.commit()
                    for callback in callbacks:
                        callback()
                    if confirmed:
                        # The next scheduler cycle retires the stopped ledger.
                        assert (
                            scheduler._retry_superseded_worker_stops(
                                cursor, now + 1, db_path
                            )
                            == set()
                        )
                        assert not scheduler._quarantined_task_ids(db_path)
                else:
                    assert reaper.reap_active_workers(cursor, now=now) == 1
                    conn.commit()
            teardown = terminate_worker.call_args
            assert teardown.kwargs["task_id"] == "t-gh91"
            assert teardown.kwargs["identity"] == worker_identity
            assert Path(teardown.kwargs["db_path"]).resolve() == db_path.resolve()
            assert teardown.kwargs["cleanup_only"] is True
            assert teardown.kwargs["execution_id"] == execution_id
            if confirmed:
                consume_cleanup.assert_called_once()
            else:
                consume_cleanup.assert_not_called()
    finally:
        _active_workers.pop("t-gh91", None)
        _clear_task_quarantine(scheduler, db_path, "t-gh91")

    pr_url = "https://github.com/o/r/pull/91"

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["git", "status"]:
            return MagicMock(returncode=0, stdout="")
        if cmd[:2] == ["git", "push"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            if no_diff:
                return MagicMock(returncode=1)
            return MagicMock(returncode=0, stdout=json.dumps({"url": pr_url}))
        if no_diff and cmd[:3] == ["gh", "pr", "create"]:
            raise subprocess.CalledProcessError(
                1, cmd, stderr="No commits between main and task/t-gh91"
            )
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        reaped = cursor.execute("SELECT * FROM tasks WHERE id = 't-gh91'").fetchone()
        reaped_meta = json.loads(reaped["metadata"])
        if not confirmed:
            assert reaped["status"] == "running"
            assert reaped["worker_pid"] == pid
            assert (
                reaped_meta["pending_worker_transition"]
                == verdict["metadata"]["pending_worker_transition"]
            )
            assert reaped_meta["spawning_at"] == now - 60
            assert reaped_meta["sessions"] == [previous_session]
        elif changes_requested:
            assert reaped["status"] == "blocked"
            assert reaped["started_at"] is None
            assert reaped_meta["blocked_reason_type"] == "changes-requested"
            assert "pending_worker_transition" not in reaped_meta
            assert reaped_meta["sessions"][-1]["ended_at"] is not None
        else:
            assert reaped["status"] == "running"
            assert reaped_meta["awaiting_pr"] is True
            assert reaped_meta["sessions"][-1]["ended_at"] == now
        if confirmed:
            assert reaped["worker_pid"] is None
            assert reaped_meta["sessions"][-1]["status"] == "finished"
            assert reaped_meta["sessions"][-1]["agent"] == "zf-builder"
            assert reaped_meta["sessions"][-1]["pid"] == pid
            assert "worker_process_identity" not in reaped_meta
            assert "worker_execution_id" not in reaped_meta
            assert "spawning_at" not in reaped_meta
            if pre_attachment:
                assert reaped_meta["sessions"][:-1] == [previous_session]
                session = reaped_meta["sessions"][-1]
                assert session["worker_execution_id"] == execution_id
                assert session["session_id"] is session["started_at"] is None

        with (
            patch.dict(os.environ, {"ZEROFACTORY_WORKSPACES_DIR": str(workspace_root)}),
            _mock_packaging_git(
                format_conventional_message=MagicMock(
                    return_value=("fix: recovered builder", "")
                ),
                pull_and_merge_main=MagicMock(return_value=(True, [], "")),
            ),
            patch.object(dispatcher, "stop_task_worker") as stop_worker,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(
                dispatcher,
                "setup_worktree",
                side_effect=partial(_publish_test_checkout, ws),
            ) as setup_worktree,
            patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run) as run,
        ):
            assert _package_test_task(
                cursor,
                reaped,
                reaped_meta,
                ws,
                db_path,
                now + 2,
                board_slug="b1",
            ) is (package_outcome == "pr")
        stop_worker.assert_not_called()

        routed = cursor.execute(
            "SELECT status, assignee, pr_url, metadata, workspace_path, blocked_reason "
            "FROM tasks WHERE id = 't-gh91'"
        ).fetchone()
        routed_meta = json.loads(routed["metadata"])
        if not confirmed:
            assert tuple(routed) == (
                "running",
                "zf-builder",
                "",
                reaped["metadata"],
                str(ws),
                None,
            )
            run.assert_not_called()
            remove_worktree.assert_not_called()
            setup_worktree.assert_not_called()
            return
        if no_diff:
            retrying = package_outcome == "retry"
            remove_worktree.assert_not_called()
            assert (routed["status"], routed["assignee"], routed["pr_url"]) == (
                "todo" if retrying else "blocked",
                "zf-builder" if retrying else "human",
                "",
            )
            assert routed["workspace_path"] == str(ws)
            assert "awaiting_pr" not in routed_meta
            if retrying:
                assert routed["blocked_reason"] is None
                assert "blocked_reason_type" not in routed_meta
                assert "blocked_reason" not in routed_meta
            else:
                assert routed["blocked_reason"] == routed_meta["blocked_reason"]
                assert routed_meta["blocked_reason_type"] == "no-commits"
            assert routed_meta["no_commit_retries"] == 1
            action = "no_commits_retry" if retrying else "no_commits_blocked"
            assert (
                cursor.execute(
                    "SELECT COUNT(*) FROM task_activity WHERE task_id = 't-gh91' AND action = ?",
                    (action,),
                ).fetchone()[0]
                == 1
            )
            setup_worktree.assert_not_called()
            return
        remove_worktree.assert_called_once_with(str(ws), ws, task_root=ws.parent)
        setup_worktree.assert_called_once()
        assert (routed["status"], routed["assignee"], routed["pr_url"]) == (
            "todo",
            "zf-reviewer",
            pr_url,
        )
        assert "awaiting_pr" not in routed_meta
        assert "worker_process_identity" not in routed_meta
        assert "worker_execution_id" not in routed_meta
        assert "blocked_reason_type" not in routed_meta


@pytest.mark.parametrize(
    ("stop_unconfirmed", "worker_pid", "pid_alive", "expected_status"),
    [
        (True, None, False, "todo"),
        (None, 12345, True, "todo"),
        (False, None, False, "running"),
    ],
)
def test_pending_awaiting_pr_worker_occupies_llm_capacity(
    tmp_path: Path,
    stop_unconfirmed: bool | None,
    worker_pid: int | None,
    pid_alive: bool,
    expected_status: str,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "pending_occupancy.db"
    _init_test_db(db_path)
    next_workspace = _task_workspace(tmp_path / "workspaces", "t-next")
    pending_meta = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
    }
    if stop_unconfirmed is not None:
        pending_meta["reviewer_handoff_worker_stop_unconfirmed"] = stop_unconfirmed

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, worker_pid) "
            "VALUES ('t-pending', 'Accepted PR', 'running', 'zf-builder', ?, ?, 'b1', ?)",
            (
                json.dumps(pending_meta),
                "https://github.com/o/r/pull/20",
                worker_pid,
            ),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, board_slug, workspace_path) "
            "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', '{}', 'b1', ?)",
            (str(next_workspace),),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(54321, "sess-next")
        ),
        patch.object(scheduler, "is_pid_alive", return_value=pid_alive),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        status = conn.execute(
            "SELECT status FROM tasks WHERE id = 't-next'"
        ).fetchone()[0]
    assert status == expected_status


@pytest.mark.parametrize(
    ("stop_unconfirmed", "worker_pid", "pid_alive", "expected_scans"),
    [
        (True, None, False, 0),
        (None, 12345, True, 0),
        (False, None, False, 1),
    ],
)
def test_pending_awaiting_pr_worker_occupies_idle_scanner_capacity(
    tmp_path: Path,
    stop_unconfirmed: bool | None,
    worker_pid: int | None,
    pid_alive: bool,
    expected_scans: int,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "pending_scanner_occupancy.db"
    _init_test_db(db_path)
    pending_meta = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
    }
    if stop_unconfirmed is not None:
        pending_meta["reviewer_handoff_worker_stop_unconfirmed"] = stop_unconfirmed
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, worker_pid) "
            "VALUES ('t-pending', 'Accepted PR', 'running', 'zf-builder', ?, ?, 'b1', ?)",
            (
                json.dumps(pending_meta),
                "https://github.com/o/r/pull/21",
                worker_pid,
            ),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 0,
                "idle_scan_max_todo": 2,
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "spawn_board_scanner", return_value=54322) as spawn,
        patch.object(scheduler, "is_pid_alive", return_value=pid_alive),
        patch.dict(scheduler._last_idle_scan_times, {}, clear=True),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == expected_scans
    assert spawn.called is bool(expected_scans)


@pytest.mark.parametrize("handoff_status", ["blocked", "todo"])
@pytest.mark.parametrize(
    ("stop_unconfirmed", "worker_pid", "pid_alive", "expected_scans"),
    [
        (True, None, False, 0),
        (None, 12345, True, 0),
        (False, None, False, 1),
    ],
)
def test_nonrunning_pending_handoff_occupies_idle_scanner_capacity(
    tmp_path: Path,
    handoff_status: str,
    stop_unconfirmed: bool | None,
    worker_pid: int | None,
    pid_alive: bool,
    expected_scans: int,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    task_id = f"t-pending-{handoff_status}-{stop_unconfirmed}-{worker_pid}"
    db_path = (
        tmp_path
        / f"nonrunning-scan-{handoff_status}-{stop_unconfirmed}-{worker_pid}.sqlite"
    )
    _init_test_db(db_path)
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_orphan_recovered": True,
    }
    if stop_unconfirmed is not None:
        metadata["reviewer_handoff_worker_stop_unconfirmed"] = stop_unconfirmed
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug, worker_pid) "
            "VALUES (?, 'Accepted PR', ?, 'zf-reviewer', ?, 'b1', ?)",
            (task_id, handoff_status, json.dumps(metadata), worker_pid),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 0,
                "idle_scan_max_todo": 2,
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "spawn_board_scanner", return_value=54322) as spawn,
        patch.object(scheduler, "is_pid_alive", return_value=pid_alive),
        patch.dict(scheduler._last_idle_scan_times, {}, clear=True),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    assert result["scans_triggered"] == expected_scans
    assert spawn.called is bool(expected_scans)


@pytest.mark.parametrize("handoff_status", ["blocked", "todo"])
def test_nonrunning_pending_handoff_occupies_dispatch_active_capacity(
    tmp_path: Path, handoff_status: str
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"dispatch-capacity-{handoff_status}.sqlite"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    next_workspace = _task_workspace(workspaces, "t-next")
    now = 1000
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_orphan_recovered": True,
        "worker_pid": 12345,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, worker_pid, updated_at, created_at) "
            "VALUES ('t-pending', 'Accepted PR', ?, 'zf-reviewer', ?, ?, 'b1', 12345, ?, ?)",
            (
                handoff_status,
                json.dumps(metadata),
                "https://github.com/o/r/pull/24",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug, workspace_path, updated_at, created_at) "
            "VALUES ('t-next', 'Queued', 'todo', 'zf-builder', '{}', 'b1', ?, ?, ?)",
            (str(next_workspace), now, now),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '5')"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(54321, "sess")
        ) as spawn,
        patch.object(scheduler, "get_worker_process_identity", return_value=None),
        patch.object(scheduler, "is_pid_alive", return_value=True),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={"enabled": False, "scan_on_idle": False},
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        states = dict(
            conn.execute(
                "SELECT id, status FROM tasks WHERE id IN ('t-pending', 't-next')"
            )
        )
    assert states == {"t-pending": handoff_status, "t-next": "todo"}


@pytest.mark.parametrize("handoff_status", ["blocked", "todo"])
def test_nonrunning_pending_handoff_counts_toward_board_dispatch_cap(
    tmp_path: Path, handoff_status: str
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"board-dispatch-capacity-{handoff_status}.sqlite"
    _init_test_db(db_path)
    workspaces = tmp_path / "workspaces"
    same_board_workspace = _task_workspace(workspaces, "t-same-board")
    other_board_workspace = _task_workspace(workspaces, "t-other-board")
    now = 1000
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_orphan_recovered": True,
        "worker_pid": 12345,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.executemany(
            "INSERT INTO boards (slug, name, max_concurrent_running) VALUES (?, ?, 1)",
            [("b1", "Board 1"), ("b2", "Board 2")],
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, worker_pid, updated_at, created_at) "
            "VALUES ('t-pending', 'Accepted PR', ?, 'zf-reviewer', ?, ?, 'b1', 12345, ?, ?)",
            (
                handoff_status,
                json.dumps(metadata),
                "https://github.com/o/r/pull/24",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug, workspace_path, updated_at, created_at) "
            "VALUES ('t-same-board', 'Queued on full board', 'todo', 'zf-builder', '{}', 'b1', ?, ?, ?)",
            (str(same_board_workspace), now, now),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug, workspace_path, updated_at, created_at) "
            "VALUES ('t-other-board', 'Queued on available board', 'todo', 'zf-builder', '{}', 'b2', ?, ?, ?)",
            (str(other_board_workspace), now + 1, now + 1),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '5')"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(54321, "sess")
        ) as spawn,
        patch.object(scheduler, "get_worker_process_identity", return_value=None),
        patch.object(scheduler, "is_pid_alive", return_value=True),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={"enabled": False, "scan_on_idle": False},
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_called_once()
    with sqlite3.connect(str(db_path)) as conn:
        states = dict(
            conn.execute(
                "SELECT id, status FROM tasks "
                "WHERE id IN ('t-pending', 't-same-board', 't-other-board')"
            )
        )
    assert states == {
        "t-pending": handoff_status,
        "t-same-board": "todo",
        "t-other-board": "running",
    }


def test_stale_reviewer_handoff_cas_miss_excludes_task_from_dispatch(
    tmp_path: Path,
):
    import dispatcher

    task_id = "t-routed-cas-miss"
    workspaces = tmp_path / "workspaces"
    workspace = _task_workspace(workspaces, task_id)
    repo = tmp_path / "repo"
    repo.mkdir()
    db_path = tmp_path / "handoff-cas-miss.sqlite"
    _init_test_db(db_path)
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "last_reviewer_handoff_error": "state changed while stopping",
        "reviewer_handoff_worker_stop_unconfirmed": False,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, "
            "board_slug, pr_url) "
            "VALUES (?, 'Accepted PR', 'todo', 'zf-reviewer', 'P0', ?, ?, 'b1', ?)",
            (
                task_id,
                json.dumps(metadata),
                str(workspace),
                "https://github.com/o/r/pull/23",
            ),
        )
        conn.execute(
            """
            CREATE TRIGGER keep_stale_handoff_pending
            BEFORE UPDATE OF metadata ON tasks
            WHEN OLD.id = 't-routed-cas-miss'
              AND OLD.status = 'todo'
              AND NEW.status = 'todo'
              AND OLD.assignee = 'zf-reviewer'
            BEGIN
                SELECT RAISE(IGNORE);
            END
            """
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '5')"
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
        patch.object(dispatcher, "spawn_agent_worker") as spawn,
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspaces),
            },
        ),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={"scan_on_idle": False},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        state = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert (state[0], state[1]) == ("todo", "zf-reviewer")
    assert json.loads(state[2])["reviewer_handoff_pending"] is True


@pytest.mark.parametrize("legacy_detachment", [False, True])
def test_confirmed_reaped_reviewer_handoff_cas_miss_retries_without_worker_stop(
    tmp_path: Path, git_repo: Path, legacy_detachment: bool
):
    import dispatcher
    from dispatcher.scheduler import _package_and_open_pr

    db_path = tmp_path / "reaped-handoff-cas.db"
    _init_test_db(db_path)
    pr_url = "https://github.com/o/r/pull/24"
    workspace = (
        git_repo.resolve().with_name(f"{git_repo.name}-worktrees")
        / "t-reaped"
        / git_repo.name
    )
    workspace.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "task/t-reaped", str(workspace)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "sessions": [
            {
                "session_id": "finished-builder",
                "pid": 54329,
                "status": "finished",
                "ended_at": 99,
            }
        ],
    }
    if legacy_detachment:
        metadata.pop("sessions")
        metadata["legacy_packaging_worker_detached"] = True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, pr_url, workspace_path) "
            "VALUES ('t-reaped', 'Accepted PR', 'running', 'zf-builder', ?, ?, ?)",
            (json.dumps(metadata), pr_url, str(workspace)),
        )
        conn.execute(
            """
            CREATE TRIGGER change_metadata_during_handoff
            BEFORE UPDATE OF updated_at ON tasks
            WHEN OLD.id = 't-reaped'
              AND NEW.metadata IS OLD.metadata
              AND json_extract(OLD.metadata, '$.metadata_revision') IS NULL
            BEGIN
                UPDATE tasks SET metadata = json_set(metadata, '$.metadata_revision', 1)
                WHERE id = OLD.id;
                SELECT RAISE(IGNORE);
            END
            """
        )
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = 't-reaped'").fetchone()
        with (
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
            patch.object(
                dispatcher, "_remove_worktree", wraps=dispatcher._remove_worktree
            ) as remove_worktree,
            patch.object(dispatcher, "setup_worktree") as setup_worktree,
        ):
            assert not _package_and_open_pr(
                conn,
                cursor,
                row,
                metadata,
                str(workspace),
                git_repo,
                None,
                None,
                db_path,
                100,
            )
            row = cursor.execute("SELECT * FROM tasks WHERE id = 't-reaped'").fetchone()
            persisted = json.loads(row["metadata"])
            assert (
                row["status"],
                row["assignee"],
                row["worker_pid"],
                row["pr_url"],
            ) == ("running", "zf-builder", None, pr_url)
            assert persisted.get("sessions") == metadata.get("sessions")
            assert persisted.get("legacy_packaging_worker_detached") == metadata.get(
                "legacy_packaging_worker_detached"
            )
            assert persisted["metadata_revision"] == 1
            assert persisted["reviewer_handoff_pending"] is True
            assert "reviewer_handoff_worker_stop_unconfirmed" not in persisted
            stop.assert_not_called()
            remove_worktree.assert_not_called()
            setup_worktree.assert_not_called()
            assert workspace.is_dir()

            assert _package_and_open_pr(
                conn,
                cursor,
                row,
                persisted,
                str(workspace),
                git_repo,
                None,
                None,
                db_path,
                101,
            )
        routed = cursor.execute("SELECT * FROM tasks WHERE id = 't-reaped'").fetchone()
    assert (routed["status"], routed["assignee"], routed["pr_url"]) == (
        "todo",
        "zf-reviewer",
        pr_url,
    )
    routed_meta = json.loads(routed["metadata"])
    assert routed_meta.get("sessions") == metadata.get("sessions")
    assert "legacy_packaging_worker_detached" not in routed_meta
    stop.assert_not_called()
    remove_worktree.assert_called_once_with(
        str(workspace), git_repo, task_root=workspace.parent
    )
    setup_worktree.assert_called_once()
    assert not workspace.exists()


def test_pending_handoff_is_cleared_after_operator_routes_task_to_reviewer(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "reviewer_already_routed.db"
    _init_test_db(db_path)
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "last_reviewer_handoff_error": "state changed while stopping",
        "reviewer_handoff_worker_stop_unconfirmed": False,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url) "
            "VALUES ('t-routed', 'Accepted PR', 'todo', 'zf-reviewer', ?, ?)",
            (json.dumps(metadata), "https://github.com/o/r/pull/22"),
        )
        conn.commit()

        pending, attempted, recovered = scheduler._recover_pending_reviewer_handoffs(
            conn, conn.cursor(), db_path, 100
        )
        state = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = 't-routed'"
        ).fetchone()

    persisted = json.loads(state["metadata"])
    assert (state["status"], state["assignee"]) == ("todo", "zf-reviewer")
    assert pending == set()
    assert attempted == set()
    assert recovered == 0
    assert (
        not {
            "awaiting_pr",
            "reviewer_handoff_pending",
            "last_reviewer_handoff_error",
            "reviewer_handoff_worker_stop_unconfirmed",
        }
        & persisted.keys()
    )


def test_pending_reviewer_handoff_preserves_unconfirmed_worker_evidence(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "unconfirmed_reviewer_handoff.db"
    _init_test_db(db_path)
    task_id = "t-reviewer-unconfirmed"
    pid = 54329
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "worker_process_identity": identity,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, worker_pid, pr_url) "
            "VALUES (?, 'Unconfirmed handoff', 'todo', 'zf-reviewer', ?, ?, ?)",
            (
                task_id,
                json.dumps(metadata),
                pid,
                "https://github.com/example/repo/pull/99",
            ),
        )
        conn.commit()
        with (
            patch.object(
                scheduler,
                "is_pid_alive",
                side_effect=AssertionError(
                    "capacity recovery must not probe PID liveness"
                ),
            ) as pid_probe,
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
        ):
            pending, attempted, recovered = (
                scheduler._recover_pending_reviewer_handoffs(
                    conn, conn.cursor(), db_path, 100
                )
            )
        stop.assert_called_once()
        assert stop.call_args.kwargs["pid"] == pid
        assert stop.call_args.kwargs["identity"] == identity
        pid_probe.assert_not_called()
        state = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()

    assert pending == {task_id}
    assert attempted == {task_id}
    assert recovered == 0
    assert (state["status"], state["assignee"], state["worker_pid"]) == (
        "todo",
        "zf-reviewer",
        pid,
    )
    assert json.loads(state["metadata"]) == metadata


def test_capacity_probe_is_read_only_and_database_scoped(tmp_path: Path):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "capacity_scope.db"
    _init_test_db(db_path)
    task_id = "shared-id"
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": 54330,
        "pgid": 54330,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    metadata = {"reviewer_handoff_pending": True}
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) "
            "VALUES (?, 'Pending reviewer', 'todo', 'zf-reviewer', ?)",
            (task_id, json.dumps(metadata)),
        )
        conn.commit()

        old_handle = dispatcher._active_workers.pop(task_id, None)
        handle = MagicMock()
        handle.poll.side_effect = AssertionError("capacity probe polled a process")
        dispatcher._active_workers[task_id] = handle
        try:
            with patch.object(
                scheduler,
                "is_pid_alive",
                side_effect=AssertionError("capacity probe checked PID liveness"),
            ) as pid_probe:
                assert (
                    scheduler._count_running_agent_tasks(conn.cursor(), db_path=db_path)
                    == 0
                )
                metadata["worker_process_identity"] = identity
                conn.execute(
                    "UPDATE tasks SET metadata = ? WHERE id = ?",
                    (json.dumps(metadata), task_id),
                )
                conn.commit()
                assert (
                    scheduler._count_running_agent_tasks(conn.cursor(), db_path=db_path)
                    == 1
                )

                metadata["worker_process_identity"] = {
                    **identity,
                    "db_path": scheduler._database_identity(tmp_path / "other.db"),
                }
                conn.execute(
                    "UPDATE tasks SET metadata = ? WHERE id = ?",
                    (json.dumps(metadata), task_id),
                )
                conn.commit()
                assert (
                    scheduler._count_running_agent_tasks(conn.cursor(), db_path=db_path)
                    == 0
                )
                pid_probe.assert_not_called()
            handle.poll.assert_not_called()
        finally:
            dispatcher._active_workers.pop(task_id, None)
            if old_handle is not None:
                dispatcher._active_workers[task_id] = old_handle


def test_dependency_unblock_preserves_unconfirmed_worker_evidence(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "blocked_unconfirmed_worker.db"
    _init_test_db(db_path)
    task_id = "child-unconfirmed"
    pid = 54331
    identity = {
        "version": 1,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    metadata = {
        "worker_teardown_unconfirmed": True,
        "worker_process_identity": identity,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee) "
            "VALUES ('parent-ready', 'Parent', 'done', 'zf-builder')"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, worker_pid, board_slug) "
            "VALUES (?, 'Blocked worker', 'blocked', 'zf-builder', ?, ?, 'b1')",
            (task_id, json.dumps(metadata), pid),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type) "
            "VALUES ('parent-ready', ?, 'blocks')",
            (task_id,),
        )
        conn.commit()

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": "1"},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        state = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    persisted = json.loads(state["metadata"])
    assert state["status"] == "blocked"
    assert state["worker_pid"] == pid
    assert persisted["worker_teardown_unconfirmed"] is True
    assert persisted["worker_process_identity"] == identity


def test_same_cycle_spawn_stop_failure_defers_terminal_cleanup(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    class TaggedStopMarkerError(Exception):
        is_stop_marker_error = True

    db_path = tmp_path / "terminal_quarantine_race.db"
    _init_test_db(db_path)
    task_id = "t-terminal-race"
    pid = 54323
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    workspace = tmp_path / "repo-worktrees" / task_id
    workspace.mkdir(parents=True)
    (workspace / ".git").write_text("gitdir: ../repo/.git\n")
    _clear_task_quarantine(scheduler, db_path, task_id)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, workspace_path, metadata) "
            "VALUES (?, 'Terminal race', 'todo', 'zf-builder', ?, '{}')",
            (task_id, str(workspace)),
        )
        conn.commit()

    spawned_execution_ids: list[str] = []

    def spawn_then_complete(*_args, **_kwargs):
        spawned_execution_ids.append(
            json.loads(_kwargs["metadata"])["worker_execution_id"]
        )
        with sqlite3.connect(str(db_path)) as external:
            external.execute(
                "UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,)
            )
            external.commit()
        return pid, "sess-terminal-race"

    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
            patch.object(
                dispatcher, "pull_and_merge_main", return_value=(True, [], "")
            ),
            patch.object(
                dispatcher, "spawn_agent_worker", side_effect=spawn_then_complete
            ),
            patch.object(
                scheduler, "get_worker_process_identity", return_value=identity
            ),
            patch.object(
                dispatcher,
                "stop_task_worker",
                side_effect=TaggedStopMarkerError("marker unavailable"),
            ) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove_worktree,
            patch.object(scheduler, "_finalize_terminal_done") as finalize,
            patch.object(scheduler, "_package_candidate_safely") as package,
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        ):
            result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        stop.assert_called_once()
        assert stop.call_args.args[1] is None
        assert stop.call_args.kwargs["execution_id"] == spawned_execution_ids[0]
        quarantine_key = (
            scheduler._database_identity(db_path),
            task_id,
            spawned_execution_ids[0],
        )
        assert quarantine_key in scheduler._superseded_worker_quarantine
        remove_worktree.assert_not_called()
        finalize.assert_not_called()
        package.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        assert state[0] == "done"
        assert json.loads(state[1])["superseded_worker_stop_pending"] == {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": spawned_execution_ids[0],
            "assignee": "zf-builder",
        }
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_tagged_stop_marker_exception_is_deferred_but_other_errors_propagate(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    class PackageCopyStopMarkerError(Exception):
        is_stop_marker_error = True

    db_path = tmp_path / "tagged_stop_marker.db"
    _init_test_db(db_path)
    metadata = {"awaiting_pr": True, "packaging_retries": 2}
    pr_url = "https://github.com/o/r/pull/23"
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url) "
            "VALUES ('t-tagged', 'Marker task', 'running', 'zf-builder', ?, ?)",
            (json.dumps(metadata), pr_url),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = 't-tagged'").fetchone()
        with patch.object(
            scheduler,
            "_package_and_open_pr",
            side_effect=PackageCopyStopMarkerError("marker unavailable"),
        ):
            assert not scheduler._package_candidate_safely(
                conn,
                conn.cursor(),
                row,
                metadata,
                None,
                tmp_path,
                None,
                None,
                db_path,
                100,
            )
        state = conn.execute("SELECT * FROM tasks WHERE id = 't-tagged'").fetchone()
        persisted = json.loads(state["metadata"])

        with patch.object(
            scheduler, "_package_and_open_pr", side_effect=RuntimeError("other")
        ) as package:
            # The deferral changed the row, so the old candidate must not run again.
            assert not scheduler._package_candidate_safely(
                conn,
                conn.cursor(),
                row,
                metadata,
                None,
                tmp_path,
                None,
                None,
                db_path,
                101,
            )
            package.assert_not_called()
            with pytest.raises(RuntimeError, match="other"):
                scheduler._package_candidate_safely(
                    conn,
                    conn.cursor(),
                    state,
                    persisted,
                    None,
                    tmp_path,
                    None,
                    None,
                    db_path,
                    101,
                )
            package.assert_called_once()
    assert (state["status"], state["assignee"]) == ("running", "zf-builder")
    assert persisted["packaging_retries"] == 2
    assert persisted["reviewer_handoff_pending"] is True
    assert persisted["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert persisted["last_reviewer_handoff_error"] == "marker unavailable"


@pytest.mark.parametrize("concurrent_execution_id", [None, "new-execution"])
def test_pending_reviewer_handoff_retries_stop_and_clears_evidence_after_success(
    tmp_path: Path,
    concurrent_execution_id: str | None,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "reviewer_stop_retry.db"
    _init_test_db(db_path)
    task_id = "t-reviewer-stop-retry"
    pid = 54331
    identity = {
        "version": 1,
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "worker_process_identity": identity,
        "worker_pid": pid,
        "worker_execution_id": "builder-execution",
        "sessions": [
            {"pid": pid, "session_id": "builder-session", "status": "ongoing"}
        ],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, worker_pid, pr_url) "
            "VALUES (?, 'Accepted PR', 'todo', 'zf-reviewer', ?, ?, ?)",
            (task_id, json.dumps(metadata), pid, "https://example.test/pr/1"),
        )
        if concurrent_execution_id is not None:
            conn.execute(
                """
                CREATE TRIGGER replace_execution_after_stop
                AFTER UPDATE OF worker_pid ON tasks
                WHEN OLD.worker_pid IS NOT NULL AND NEW.worker_pid IS NULL
                BEGIN
                    UPDATE tasks SET metadata = json_set(
                        NEW.metadata, '$.worker_execution_id', 'new-execution'
                    ) WHERE id = NEW.id;
                END
                """
            )
        conn.commit()
        with patch.object(
            dispatcher, "stop_task_worker", side_effect=[False, True]
        ) as stop:
            pending, attempted, recovered = (
                scheduler._recover_pending_reviewer_handoffs(
                    conn, conn.cursor(), db_path, 100
                )
            )
            assert (pending, attempted, recovered) == ({task_id}, {task_id}, 0)
            pending, attempted, recovered = (
                scheduler._recover_pending_reviewer_handoffs(
                    conn, conn.cursor(), db_path, 101
                )
            )
        assert stop.call_count == 2
        assert all(call.kwargs["identity"] == identity for call in stop.call_args_list)
        assert all(call.kwargs["pid"] == pid for call in stop.call_args_list)
        remaining = {task_id} if concurrent_execution_id is not None else set()
        assert (pending, attempted, recovered) == (remaining, remaining, 0)
        state = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()

    persisted = json.loads(state["metadata"])
    assert (state["status"], state["assignee"], state["worker_pid"]) == (
        "todo",
        "zf-reviewer",
        None,
    )
    assert "worker_process_identity" not in persisted
    assert "worker_pid" not in persisted
    assert "reviewer_handoff_worker_stop_unconfirmed" not in persisted
    if concurrent_execution_id is None:
        assert "worker_execution_id" not in persisted
        assert "reviewer_handoff_pending" not in persisted
    else:
        assert persisted["worker_execution_id"] == concurrent_execution_id
        assert persisted["reviewer_handoff_pending"] is True
    assert persisted["sessions"][0]["status"] == "finished"
    assert persisted["sessions"][0]["ended_at"] == 101


def test_pending_reviewer_handoff_without_resolved_target_preserves_markers(
    tmp_path: Path,
):
    import dispatcher

    task_id = "t-reviewer-no-stop-target"
    db_path = tmp_path / "reviewer_no_stop_target.sqlite"
    _init_test_db(db_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "last_reviewer_handoff_error": "builder termination was not confirmed",
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, pr_url, "
            "board_slug, workspace_path) "
            "VALUES (?, 'Accepted PR', 'todo', 'zf-reviewer', 'P0', ?, ?, 'b1', ?)",
            (
                task_id,
                json.dumps(metadata),
                "https://github.com/example/repo/pull/99",
                str(workspace),
            ),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '5')"
        )
        conn.commit()

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
        patch.object(
            dispatcher, "setup_worktree", return_value=str(workspace)
        ) as setup_worktree,
        patch.object(
            dispatcher,
            "spawn_agent_worker",
            return_value=(54329, "reviewer-session"),
        ) as spawn,
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher, "get_scanner_cron_config", return_value={"scan_on_idle": False}
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(tmp_path / "workspaces"),
            },
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    spawn.assert_not_called()
    setup_worktree.assert_not_called()
    with sqlite3.connect(str(db_path)) as conn:
        state = conn.execute(
            "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    assert (state[0], state[1], state[2]) == ("todo", "zf-reviewer", None)
    assert json.loads(state[3]) == metadata


@pytest.mark.skipif(not hasattr(os, "WNOWAIT"), reason="requires non-reaping waitid")
def test_run_dispatch_cycle_reconciles_linked_terminal_pr_while_worker_active(
    tmp_path: Path, git_repo: Path
):
    """Review round 2: the reaper guard sits at the worktree-mutating packaging
    entry, not before the linked-PR poll. A running task with an existing PR is
    still polled while its worker evidence is unresolved — an externally merged
    PR reconciles and packaging stays deferred."""
    import dispatcher
    from dispatcher import pipeline_observation, scheduler
    from dispatcher.process_manager import (
        _WORKER_IDENTITY_VERSION,
        _register_active_worker,
    )

    db_path = tmp_path / "active-pr-poll.db"
    _init_test_db(db_path)
    task_id = "t-active-pr-poll"
    workspace = _task_workspace(tmp_path, task_id)
    subprocess.run(
        ["git", "worktree", "add", "--detach", workspace],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    pr_url = "https://github.com/example/repo/pull/9"
    now = int(time.time())
    # A real, live worker in its own process group, registered like the
    # spawner would: the merged-PR reconciliation must be able to stop and
    # confirm it while packaging stays deferred.
    worker = subprocess.Popen(
        [sys.executable, "-c", "input(); raise SystemExit(17)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    identity = {
        "version": _WORKER_IDENTITY_VERSION,
        "db_path": str(db_path.resolve()),
        "pid": worker.pid,
        "pgid": worker.pid,
        "start_time": 100,
        "boot_id": "test-boot-id",
        "pid_namespace": [0, 0],
        "token": hashlib.sha256(f"test-{task_id}".encode("utf-8")).hexdigest()[:32],
    }
    assert _register_active_worker(task_id, worker, db_path, identity=identity)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO boards (slug, name) VALUES ('b1', 'Board 1')")
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, board_slug, "
            "workspace_path, pr_url, started_at, updated_at, created_at) "
            "VALUES (?, 'Active poll', 'running', 'zf-builder', ?, 'b1', ?, ?, ?, ?, ?)",
            (
                task_id,
                json.dumps(
                    {
                        "awaiting_pr": True,
                        "worker_pid": worker.pid,
                        "worker_execution_id": "exec-active-pr-poll",
                        "worker_process_identity": identity,
                        "started_at": now,
                        "sessions": [
                            {"session_id": "sess-active", "status": "ongoing"}
                        ],
                    }
                ),
                str(workspace),
                pr_url,
                now,
                now,
                now,
            ),
        )

    pr_data = {
        "id": "PR_active",
        "url": pr_url,
        "state": "MERGED",
        "headRefOid": "c" * 40,
        "reviews": [],
    }
    views: list[list[str]] = []
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if cmd[:2] == ["gh", "pr"] or cmd[:2] == ["gh", "api"]:
            views.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pr_data), "")
        return real_run(cmd, **kwargs)

    try:
        with (
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "resolve_task_repo_path", return_value=git_repo),
            patch.object(dispatcher, "spawn_agent_worker") as spawn,
            patch.object(scheduler, "_package_candidate_safely") as package,
            patch.object(scheduler.subprocess, "run", run),
            patch("dispatcher.fetch_pr_review_comments", lambda **_: []),
            patch.object(
                pipeline_observation, "begin_pr_observation", lambda *_: ("park", 0)
            ),
            patch.object(
                pipeline_observation, "publish_pr_observation", lambda *a: None
            ),
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_WORKSPACES_DIR": str(tmp_path),
                    "ZEROFACTORY_SKIP_GIT": "",
                },
            ),
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
    finally:
        if worker.stdin:
            worker.stdin.close()
        worker.wait(timeout=5)

    spawn.assert_not_called()
    package.assert_not_called()
    assert views, "the linked-PR poll must run while the worker is active"
    row = _read_task(db_path, task_id)
    assert row["status"] == "done"


@pytest.mark.skipif(not hasattr(os, "WNOWAIT"), reason="requires non-reaping waitid")
def test_package_phase_waits_for_worker_reconciliation(tmp_path: Path, git_repo: Path):
    import dispatcher
    from dispatcher.process_manager import is_pid_alive

    db_path = tmp_path / "live-packaging.db"
    _init_test_db(db_path)
    task_id = "t-live-package"
    workspace = _task_workspace(tmp_path, task_id)
    subprocess.run(
        ["git", "worktree", "add", "--detach", workspace],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO boards (slug, name) VALUES ('b1', 'Board 1')")
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, board_slug, "
            "workspace_path, updated_at, created_at) "
            "VALUES (?, 'Live package', 'todo', 'zf-builder', '{}', 'b1', ?, ?, ?)",
            (task_id, str(workspace), now, now),
        )

    with (
        subprocess.Popen(
            [sys.executable, "-c", "input(); raise SystemExit(17)"],
            stdin=subprocess.PIPE,
        ) as worker,
        patch.object(dispatcher, "reap_active_workers", return_value=0) as reap,
        patch.object(dispatcher, "resolve_task_repo_path", return_value=git_repo),
        patch.object(dispatcher, "spawn_agent_worker") as spawn,
        patch("dispatcher.scheduler._package_candidate_safely") as package,
        patch.dict(os.environ, {"ZEROFACTORY_WORKSPACES_DIR": str(tmp_path)}),
    ):
        spawn.return_value = (worker.pid, "test-session")
        assert run_dispatch_cycle(db_path)["ok"] is True
        spawn.assert_called_once()
        with sqlite3.connect(db_path) as conn:
            status, pid, raw_meta = conn.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            assert (status, pid) == ("running", worker.pid)
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(dict(json.loads(raw_meta), awaiting_pr=True)), task_id),
            )

        os.environ["ZEROFACTORY_SKIP_GIT"] = ""
        assert run_dispatch_cycle(db_path)["ok"] is True
        package.assert_not_called()

        def exit_during_reap(*args, **kwargs):
            assert worker.stdin is not None
            worker.stdin.write(b"\n")
            worker.stdin.flush()
            os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT)
            assert not is_pid_alive(worker.pid)
            return 0  # The exit happened after this cycle's reaper probe.

        reap.side_effect = exit_during_reap
        assert run_dispatch_cycle(db_path)["ok"] is True
        package.assert_not_called()
        assert worker.wait(timeout=5) == 17

        # With the worker detached, the same checkout reaches the package call.
        reap.side_effect = None
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET worker_pid = NULL, metadata = ? WHERE id = ?",
                (json.dumps({"awaiting_pr": True}), task_id),
            )
        assert run_dispatch_cycle(db_path)["ok"] is True
        package.assert_called_once()


def test_scanner_uses_capacity_after_packaging_persists_unconfirmed_handoff(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "post_packaging_scanner_capacity.db"
    _init_test_db(db_path)
    task_id = "t-new-pending-handoff"
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace = _task_workspace(tmp_path, task_id)
    pid = 54332
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 1)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, board_slug) "
            "VALUES (?, 'Builder', 'blocked', 'zf-builder', ?, 'b1')",
            (task_id, json.dumps({"awaiting_pr": True})),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '5')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_concurrent_llm_workers', '1')"
        )
        conn.commit()

    def record_unconfirmed_handoff(conn, cursor, row, meta, *_args, **_kwargs):
        pending = dict(meta)
        pending.update(
            reviewer_handoff_pending=True,
            reviewer_handoff_worker_stop_unconfirmed=True,
            worker_pid=pid,
        )
        cursor.execute(
            "UPDATE tasks SET metadata = ?, worker_pid = ? WHERE id = ?",
            (json.dumps(pending), pid, task_id),
        )
        return False

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo),
        patch.object(
            dispatcher,
            "setup_worktree",
            side_effect=partial(_publish_test_checkout, workspace),
        ),
        patch.object(dispatcher, "get_active_scanner_pids", return_value={}),
        patch.object(dispatcher.scanner, "get_active_scanner_pids", return_value={}),
        patch.object(
            dispatcher,
            "get_scanner_cron_config",
            return_value={
                "scan_on_idle": True,
                "idle_scan_cooldown_minutes": 0,
                "idle_scan_max_todo": 2,
            },
        ),
        patch.object(
            dispatcher,
            "_global_llm_occupancy",
            side_effect=lambda count, *, db_path=None: count,
        ),
        patch.object(
            scheduler,
            "_package_candidate_safely",
            side_effect=record_unconfirmed_handoff,
        ) as package,
        patch.object(dispatcher, "spawn_board_scanner", return_value=54333) as spawn,
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "", "ZEROFACTORY_WORKSPACES_DIR": str(tmp_path)},
        ),
        patch.dict(scheduler._last_idle_scan_times, {}, clear=True),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    package.assert_called_once()
    assert result["scans_triggered"] == 0
    spawn.assert_not_called()


def test_spawn_attachment_preserves_pending_verdict_written_after_claim(
    tmp_path: Path,
):
    import dispatcher

    db_path = tmp_path / "pending-verdict-attachment.sqlite"
    _init_test_db(db_path)
    task_id = "t-pending-verdict-attachment"
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    old_metadata = {"worker_execution_id": "old-execution"}
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_kind, workspace_path, branch_name, board_slug) "
            "VALUES (?, 'Pending verdict', 'todo', 'zf-builder', 'P0', ?, 'dir', ?, ?, 'b1')",
            (task_id, json.dumps(old_metadata), str(workspace), f"task/{task_id}"),
        )

    verdict = {
        "worker_execution_id": None,
        "target_status": "blocked",
        "reason": "worker verdict",
    }
    timeout = {"worker_execution_id": None, "deadline": 123456}

    def spawn_and_write_verdict(*args, **kwargs):
        claimed = json.loads(kwargs["metadata"])
        assert claimed["worker_execution_id"] != "old-execution"
        assert "pending_worker_transition" not in claimed
        assert "pending_worker_timeout" not in claimed
        execution_id = claimed["worker_execution_id"]
        pid, _ = _spawn_registered_test_worker(*args, **kwargs)
        verdict["worker_execution_id"] = execution_id
        timeout.update(worker_execution_id=execution_id, pid=pid)
        with sqlite3.connect(str(db_path)) as external:
            row = external.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            current = json.loads(row[0])
            assert current["worker_execution_id"] == execution_id
            current["pending_worker_transition"] = dict(verdict)
            current["pending_worker_timeout"] = dict(timeout)
            external.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(current), task_id),
            )
        return pid, "sess-pending-verdict"

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=spawn_and_write_verdict
        ),
        patch.dict(dispatcher.config._active_workers),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    meta = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["worker_pid"] == timeout["pid"]
    assert meta["pending_worker_transition"] == verdict
    assert meta["pending_worker_timeout"] == timeout
    assert meta["worker_execution_id"] == verdict["worker_execution_id"]
    assert meta["session_id"] == "sess-pending-verdict"


def test_superseded_unconfirmed_spawn_does_not_attach_to_replacement_claim(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    db_path = tmp_path / "superseded-unconfirmed-claim.sqlite"
    _init_test_db(db_path)
    task_id = "t-replacement-claim"
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    pid = 45672
    replacement_pid = 45673
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
            "VALUES (?, 'Replacement claim', 'todo', 'zf-builder', 'P0', '{}', ?, 'b1')",
            (task_id, str(workspace)),
        )

    replacement_identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": replacement_pid,
        "pgid": replacement_pid,
        "start_time": 456,
        "boot_id": "replacement-boot",
        "pid_namespace": [1, 2],
        "token": "1123456789abcdef0123456789abcdef",
    }
    replacement_metadata = {
        "worker_execution_id": "replacement-execution",
        "pending_worker_transition": {
            "execution_id": "replacement-execution",
            "target_status": "blocked",
        },
        "worker_pid": replacement_pid,
        "worker_process_identity": replacement_identity,
        "session_id": "replacement-session",
        "sessions": [
            {
                "session_id": "replacement-session",
                "status": "ongoing",
                "pid": replacement_pid,
            }
        ],
    }

    spawned_execution_ids: list[str] = []

    def spawn_then_replace_claim(*_args, **_kwargs):
        spawned_execution_ids.append(
            json.loads(_kwargs["metadata"])["worker_execution_id"]
        )
        with sqlite3.connect(str(db_path)) as external:
            external.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', "
                "worker_pid = ?, metadata = ? WHERE id = ?",
                (replacement_pid, json.dumps(replacement_metadata), task_id),
            )
        raise WorkerTeardownUnconfirmed(
            "worker teardown could not be confirmed",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=db_path,
            session_id="old-session",
        )

    _clear_task_quarantine(scheduler, db_path, task_id)
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher, "spawn_agent_worker", side_effect=spawn_then_replace_claim
            ),
            patch.object(
                dispatcher, "stop_task_worker", return_value=False
            ) as stop_worker,
        ):
            result = run_dispatch_cycle(db_path)
            retry_result = run_dispatch_cycle(db_path)

        assert result["ok"] is True
        assert retry_result["ok"] is True
        quarantine_key = (
            scheduler._database_identity(db_path),
            task_id,
            spawned_execution_ids[0],
        )
        assert scheduler._superseded_worker_quarantine[quarantine_key] == (
            pid,
            identity,
            spawned_execution_ids[0],
            "zf-builder",
            "b1",
        )
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status, assignee, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        meta = json.loads(row["metadata"])
        assert (row["status"], row["assignee"], row["worker_pid"]) == (
            "blocked",
            "human",
            replacement_pid,
        )
        assert meta["worker_execution_id"] == "replacement-execution"
        assert (
            meta["pending_worker_transition"]
            == replacement_metadata["pending_worker_transition"]
        )
        assert meta["worker_pid"] == replacement_pid
        assert meta["session_id"] == "replacement-session"
        assert meta["sessions"] == replacement_metadata["sessions"]
        assert meta["worker_process_identity"] == replacement_identity
        assert meta["superseded_worker_stop_pending"] == {
            "pid": pid,
            "identity": identity,
            "worker_execution_id": spawned_execution_ids[0],
            "assignee": "zf-builder",
        }
        stop_worker.assert_called_once()
        assert stop_worker.call_args.args[1] is None
        assert stop_worker.call_args.kwargs["identity"] == identity
        assert stop_worker.call_args.kwargs["execution_id"] == spawned_execution_ids[0]
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_quarantined_superseded_worker_consumes_dispatch_capacity(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import StopMarkerError

    db_path = tmp_path / "quarantine-capacity.sqlite"
    _init_test_db(db_path)
    task_id = "t-quarantine-capacity"
    next_task_id = "t-next-after-quarantine"
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    next_workspace = _task_workspace(tmp_path / "workspaces", next_task_id)
    pid = 45674
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
            "VALUES (?, 'Superseded worker', 'todo', 'zf-builder', 'P0', '{}', ?, 'b1')",
            (task_id, str(workspace)),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
            "VALUES (?, 'Next worker', 'todo', 'zf-builder', 'P1', '{}', ?, 'b1')",
            (next_task_id, str(next_workspace)),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '5')"
        )
        conn.commit()

    spawned = []
    spawned_execution_ids: list[str] = []
    stop_calls = []

    def spawn_then_reassign(spawned_task_id, *_args, **_kwargs):
        spawned.append(spawned_task_id)
        spawned_execution_ids.append(
            json.loads(_kwargs["metadata"])["worker_execution_id"]
        )
        if spawned_task_id != task_id:
            return pid, "sess-next"
        with sqlite3.connect(str(db_path)) as external:
            row = external.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (spawned_task_id,)
            ).fetchone()
            current = json.loads(row[0])
            current["worker_execution_id"] = "replacement-execution"
            external.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', metadata = ? "
                "WHERE id = ?",
                (json.dumps(current), spawned_task_id),
            )
        return pid, "sess-quarantined"

    def stop_once_then_confirm(*args, **kwargs):
        stop_calls.append((args, kwargs))
        if len(stop_calls) == 1:
            raise StopMarkerError("marker unavailable")
        return True

    _clear_task_quarantine(scheduler, db_path, task_id)
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher, "spawn_agent_worker", side_effect=spawn_then_reassign
            ),
            patch.object(
                scheduler, "get_worker_process_identity", return_value=identity
            ),
            patch.object(
                dispatcher,
                "stop_task_worker",
                side_effect=stop_once_then_confirm,
            ),
        ):
            first = run_dispatch_cycle(db_path)
            assert first["ok"] is True
            assert spawned == [task_id]
            with sqlite3.connect(str(db_path)) as conn:
                assert (
                    conn.execute(
                        "SELECT status FROM tasks WHERE id = ?", (next_task_id,)
                    ).fetchone()[0]
                    == "todo"
                )

            second = run_dispatch_cycle(db_path)
            assert second["ok"] is True
            assert spawned == [task_id, next_task_id]
            assert len(stop_calls) == 2
            for args, kwargs in stop_calls:
                assert args[1] is None
                assert kwargs["identity"] == identity
                assert kwargs["execution_id"] == spawned_execution_ids[0]
            with sqlite3.connect(str(db_path)) as conn:
                assert (
                    conn.execute(
                        "SELECT status FROM tasks WHERE id = ?", (next_task_id,)
                    ).fetchone()[0]
                    == "running"
                )
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


def test_quarantined_orchestrator_role_keeps_triage_capacity_after_task_deletion(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "quarantined-orchestrator-capacity.sqlite"
    _init_test_db(db_path)
    quarantined_task_id = "t-quarantined-orchestrator"
    next_task_id = "t-next-triage"
    workspace = _task_workspace(tmp_path / "workspaces", quarantined_task_id)
    pid = 45710
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, workspace_path, board_slug) "
            "VALUES (?, 'Quarantined triage', 'triage', 'zf-orchestrator', "
            "'P0', '{}', ?, 'b1')",
            (quarantined_task_id, str(workspace)),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Next triage', 'triage', 'zf-orchestrator', 'P1', '{}', 'b1')",
            (next_task_id,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '10')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '10')"
        )
        conn.commit()

    spawned = []

    def spawn_then_delete(task_id, *_args, **_kwargs):
        spawned.append(task_id)
        if task_id == quarantined_task_id:
            with sqlite3.connect(str(db_path)) as external:
                external.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
                external.commit()
        return pid, "sess-quarantined-orchestrator"

    original_registry = scheduler._superseded_worker_quarantine
    original_entries = {
        key: original_registry.pop(key)
        for key in _task_quarantine_keys(scheduler, db_path, quarantined_task_id)
    }
    scheduler._superseded_worker_quarantine = {}
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", return_value=0),
            patch.object(
                scheduler, "get_worker_process_identity", return_value=identity
            ),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher, "spawn_agent_worker", side_effect=spawn_then_delete
            ),
            patch.object(dispatcher, "stop_task_worker", return_value=False),
        ):
            first = run_dispatch_cycle(db_path)
            assert first["ok"] is True
            assert spawned == [quarantined_task_id]
            quarantine_key = _only_task_quarantine_key(
                scheduler, db_path, quarantined_task_id
            )
            assert scheduler._superseded_worker_quarantine[quarantine_key][3] == (
                "zf-orchestrator"
            )
            with sqlite3.connect(str(db_path)) as conn:
                assert (
                    conn.execute(
                        "SELECT 1 FROM tasks WHERE id = ?", (quarantined_task_id,)
                    ).fetchone()
                    is None
                )

            spawned_entry = scheduler._superseded_worker_quarantine[quarantine_key]
            assert spawned_entry[3] == "zf-orchestrator"
            assert spawned_entry[1] == identity
            scheduler._superseded_worker_quarantine.clear()
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
            assert scheduler._superseded_worker_quarantine[quarantine_key] == (
                pid,
                identity,
                spawned_entry[2],
                "zf-orchestrator",
                "b1",
            )
            with sqlite3.connect(str(db_path)) as conn:
                quarantined_rows = scheduler._quarantined_worker_rows(
                    conn.cursor(), db_path
                )
            assert len(quarantined_rows) == 1
            quarantined_id, execution_id, quarantined_row, assignee = next(
                iter(quarantined_rows.values())
            )
            assert (quarantined_id, quarantined_row, assignee) == (
                quarantined_task_id,
                None,
                "zf-orchestrator",
            )
            assert not scheduler._quarantined_worker_is_counted_for_active(
                quarantined_id, quarantined_row, set(), execution_id
            )
            assert not scheduler._quarantined_worker_is_counted_for_llm(
                quarantined_row, db_path, execution_id
            )

            second = run_dispatch_cycle(db_path)

        assert second["ok"] is True
        assert spawned == [quarantined_task_id]
        with sqlite3.connect(str(db_path)) as conn:
            assert (
                conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (next_task_id,)
                ).fetchone()[0]
                == "triage"
            )
    finally:
        scheduler._superseded_worker_quarantine = original_registry
        original_registry.pop(quarantine_key, None)
        original_registry.update(original_entries)


def test_unknown_spawn_teardown_is_quarantined_without_attaching_or_releasing(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    db_path = tmp_path / "unknown-spawn-teardown.sqlite"
    _init_test_db(db_path)
    task_id = "t-unknown-spawn-teardown"
    next_task_id = "t-after-unknown-spawn"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Unknown worker', 'todo', 'zf-builder', 'P0', '{}', 'b1')",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Next worker', 'todo', 'zf-builder', 'P1', '{}', 'b1')",
            (next_task_id,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '5')"
        )
        conn.commit()

    pid = 45711
    spawned = []
    reaper_exclusions = []

    def spawn_with_unknown_teardown(spawned_task_id, *_args, **_kwargs):
        spawned.append(spawned_task_id)
        raise WorkerTeardownUnconfirmed(
            "identity-unknown worker teardown was not confirmed",
            task_id=spawned_task_id,
            pid=pid,
            identity=None,
            db_path=db_path,
        )

    def observe_reaper(_cursor, *args, **kwargs):
        reaper_exclusions.append(set(kwargs.get("excluded_task_ids", ())))
        return 0

    _clear_task_quarantine(scheduler, db_path, task_id)
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", side_effect=observe_reaper),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher,
                "spawn_agent_worker",
                side_effect=spawn_with_unknown_teardown,
            ),
            patch.object(dispatcher, "stop_task_worker") as stop_worker,
        ):
            first = run_dispatch_cycle(db_path)
            assert first["ok"] is True
            second = run_dispatch_cycle(db_path)

        assert second["ok"] is True
        assert spawned == [task_id]
        assert reaper_exclusions == [set(), {task_id}]
        stop_worker.assert_not_called()
        quarantine_key = _only_task_quarantine_key(scheduler, db_path, task_id)
        quarantined = scheduler._superseded_worker_quarantine[quarantine_key]
        assert quarantined[:2] == (pid, None)
        assert quarantined[2]
        with sqlite3.connect(str(db_path)) as conn:
            state = conn.execute(
                "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            next_status = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (next_task_id,)
            ).fetchone()[0]
        metadata = json.loads(state[2])
        assert state[:2] == ("running", None)
        assert "sessions" not in metadata
        assert "worker_process_identity" not in metadata
        pending = metadata["superseded_worker_stop_pending"]
        assert pending["pid"] == pid
        assert pending["identity"] is None
        assert pending["assignee"] == "zf-builder"
        assert pending["worker_execution_id"] == metadata["worker_execution_id"]
        assert next_status == "todo"
    finally:
        _clear_task_quarantine(scheduler, db_path, task_id)


@pytest.mark.parametrize(
    ("hold", "held_status", "pr_state", "review_decision", "mergeable"),
    [
        ("legacy", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("legacy", "blocked", "OPEN", "APPROVED", "MERGEABLE"),
        ("operator", "blocked", "OPEN", "APPROVED", "MERGEABLE"),
        ("operator", "blocked", "OPEN", "CHANGES_REQUESTED", "CONFLICTING"),
        ("operator", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("operator", "triage", "CLOSED", "", "UNKNOWN"),
        ("operator-recovered", "blocked", "CLOSED", "", "UNKNOWN"),
        ("operator-replaced-pr", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("operator-mismatched-response", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("operator-wrong-number", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("operator-missing-response", "blocked", "CLOSED", "", "UNKNOWN"),
        ("operator-renamed", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
        ("operator-renamed", "triage", "CLOSED", "", "UNKNOWN"),
        ("operator-rename-unverified", "blocked", "MERGED", "APPROVED", "MERGEABLE"),
    ],
)
def test_manual_reviewer_handoff_hold_polls_only_terminal_pr_state(
    tmp_path: Path,
    hold: str,
    held_status: str,
    pr_state: str,
    review_decision: str,
    mergeable: str,
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"manual-hold-pr-{pr_state.lower()}.sqlite"
    _init_test_db(db_path)
    task_id = "t-manual-hold-pr"
    pr_url = "https://github.com/o/r/pull/17"
    metadata = {"operator_note": "keep this hold"}
    stored_pr = (
        f"{pr_url}/files/{'b' * 40}" if hold.startswith("operator-rename") else pr_url
    )
    operator_terminal = hold in {"operator", "operator-renamed"} and pr_state in {
        "MERGED",
        "CLOSED",
    }
    if hold == "legacy":
        metadata.update(awaiting_pr=True, reviewer_handoff_pending=True)
    else:
        metadata["operator_pr_hold"] = True
    if operator_terminal:
        # Simulate a close intent written after the hold was created.
        metadata["close_pr"] = True
    workspace = _task_workspace(tmp_path / "workspaces", task_id)
    entry = workspace.lstat()
    checkout_identity = {
        "workspace": str(workspace),
        "workspace_inode": f"{entry.st_dev}:{entry.st_ino}",
    }
    checkout_inventory = {str(workspace): checkout_identity}
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("ALTER TABLE boards ADD COLUMN automerge INTEGER")
        conn.execute("INSERT INTO boards (slug, automerge) VALUES ('b1', 1)")
        conn.execute(
            "INSERT INTO tasks (id, status) VALUES ('completed-parent', 'done')"
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type) "
            "VALUES ('completed-parent', ?, 'blocks')",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, metadata, pr_url, board_slug, workspace_path) "
            "VALUES (?, 'Manual hold PR', ?, 'human', ?, ?, 'b1', ?)",
            (task_id, held_status, json.dumps(metadata), stored_pr, str(workspace)),
        )
        conn.commit()

    reported_pr = {
        "operator-mismatched-response": "https://github.com/o/other/pull/17",
        "operator-wrong-number": "https://github.com/o/other/pull/18",
        "operator-missing-response": None,
        "operator-renamed": "https://github.com/o/renamed/pull/17",
        "operator-rename-unverified": "https://github.com/o/renamed/pull/17",
    }.get(hold, pr_url)
    pr_data = {
        "id": "PR_observed",
        "state": pr_state,
        "reviewDecision": review_decision,
        "url": reported_pr,
        "mergeable": mergeable,
        "headRefOid": "a" * 40,
        "headRefName": f"task/{task_id}",
        "isCrossRepository": False,
        "headRepository": {"id": "R_observed"},
        "reviews": [],
    }
    gh_result = subprocess.CompletedProcess(
        args=["gh", "pr", "view"],
        returncode=0,
        stdout=json.dumps(pr_data),
        stderr="",
    )

    recovered_meta = {"orchestrator_guidance": "Retain recovery after this poll"}
    replacement_pr = "https://github.com/o/r/pull/18"

    def poll(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert hold in {
                "operator-renamed",
                "operator-mismatched-response",
                "operator-rename-unverified",
            }
            assert cmd[3:5] == ["--hostname", "github.com"]
            assert "followRenames: true" in cmd[6]
            assert cmd[7:] == ["-f", "owner=o", "-f", "repo=r", "-F", "number=17"]
            if hold == "operator-rename-unverified":
                payload = {"errors": [{"message": "Unable to resolve repository"}]}
            else:
                resolved_id = (
                    "PR_observed" if hold == "operator-renamed" else "PR_original"
                )
                payload = {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "id": resolved_id,
                                "url": reported_pr,
                            }
                        }
                    }
                }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        if cmd[:3] == ["gh", "pr", "view"]:
            assert "id" in cmd[5].split(",")
            # Commit a concurrent operator action before the old result returns.
            with sqlite3.connect(str(db_path), timeout=0.1) as conn:
                if hold == "operator-recovered":
                    conn.execute(
                        "UPDATE tasks SET status = 'todo', assignee = 'zf-builder', "
                        "metadata = ?, workspace_path = ? WHERE id = ?",
                        (
                            json.dumps(recovered_meta),
                            str(tmp_path / "new-worktree"),
                            task_id,
                        ),
                    )
                elif hold == "operator-replaced-pr":
                    conn.execute(
                        "UPDATE tasks SET pr_url = ? WHERE id = ?",
                        (replacement_pr, task_id),
                    )
        return gh_result

    def remove_after_terminal_commit(*_args, expected_inventory):
        assert expected_inventory == checkout_inventory
        with sqlite3.connect(str(db_path), timeout=0) as other:
            assert other.execute(
                "SELECT status, pr_url FROM tasks WHERE id = ?", (task_id,)
            ).fetchone() == ("done", stored_pr)
            with pytest.raises(
                sqlite3.IntegrityError, match="task checkout refresh in progress"
            ):
                other.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            other.execute(
                "UPDATE tasks SET title = 'Cleanup observed' WHERE id = 'completed-parent'"
            )
        workspace.rmdir()
        return True

    def delete_after_terminal_commit(*_args):
        with sqlite3.connect(str(db_path), timeout=0) as other:
            other.execute("BEGIN IMMEDIATE")
            with pytest.raises(
                sqlite3.IntegrityError, match="task checkout refresh in progress"
            ):
                other.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return True

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_SKIP_WORKER_SPAWN": "1",
                "ZEROFACTORY_WORKSPACES_DIR": str(tmp_path / "workspaces"),
            },
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(dispatcher, "get_scanner_cron_config", return_value={}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch.object(dispatcher, "stop_task_worker", return_value=True) as stop_worker,
        patch(
            "dispatcher.worktree._terminal_worktree_identity",
            return_value=checkout_identity,
        ),
        patch(
            "dispatcher.worktree._terminal_worktree_inventory",
            return_value=checkout_inventory,
        ),
        patch(
            "dispatcher.worktree._remove_terminal_task_checkout",
            side_effect=remove_after_terminal_commit,
        ) as remove_worktree,
        patch(
            "dispatcher.scheduler._delete_terminal_pr_branch",
            side_effect=delete_after_terminal_commit,
        ) as delete_branch,
        patch.object(dispatcher, "setup_worktree") as setup_worktree,
        patch.object(scheduler.subprocess, "run", side_effect=poll) as gh_view,
        patch.object(scheduler, "_package_candidate_safely") as package,
        patch.object(dispatcher, "attempt_pr_automerge") as automerge,
        patch.object(dispatcher, "_handle_pr_conflict_from_github") as route_conflict,
        patch.object(
            dispatcher, "fetch_pr_review_comments", return_value=[]
        ) as feedback,
    ):
        result = run_dispatch_cycle(db_path)
        if operator_terminal:
            assert run_dispatch_cycle(db_path)["ok"] is True

    assert result["ok"] is True
    selectors = [
        call.args[0][3]
        for call in gh_view.call_args_list
        if call.args[0][:3] == ["gh", "pr", "view"]
    ]
    assert selectors == ([f"task/{task_id}"] if hold == "legacy" else [stored_pr])
    package.assert_not_called()
    setup_worktree.assert_not_called()
    automerge.assert_not_called()
    route_conflict.assert_not_called()
    feedback.assert_not_called()
    stale_poll = hold in {
        "operator-recovered",
        "operator-replaced-pr",
        "operator-mismatched-response",
        "operator-wrong-number",
        "operator-missing-response",
        "operator-rename-unverified",
    }
    if pr_state in {"MERGED", "CLOSED"} and not stale_poll:
        stop_worker.assert_called_once()
        if hold == "legacy":
            remove_worktree.assert_called_once()
            assert remove_worktree.call_args.args[:4] == (
                str(workspace),
                tmp_path,
                "b1",
                task_id,
            )
            delete_branch.assert_called_once()
            assert delete_branch.call_args.args[:3] == (
                task_id,
                pr_url,
                {
                    "remote": "https://github.com/o/r.git",
                    "head": "a" * 40,
                    "repo_id": "R_observed",
                },
            )
        else:
            remove_worktree.assert_not_called()
            delete_branch.assert_not_called()
            assert not any(
                call.args[0][:2] == ["git", "push"]
                or call.args[0][:3] == ["gh", "pr", "close"]
                for call in gh_view.call_args_list
            )
    else:
        remove_worktree.assert_not_called()
        stop_worker.assert_not_called()
        delete_branch.assert_not_called()

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, assignee, metadata, pr_url, worker_pid, workspace_path "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if hold == "legacy" and pr_state in {"MERGED", "CLOSED"}:
            assert (
                conn.execute(
                    "SELECT title FROM tasks WHERE id = 'completed-parent'"
                ).fetchone()[0]
                == "Cleanup observed"
            )
        elif stale_poll:
            assert not conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ?", (task_id,)
            ).fetchone()
            assert not any(
                call.args[0][:2] == ["git", "push"]
                or call.args[0][:3] == ["gh", "pr", "close"]
                for call in gh_view.call_args_list
            )
    persisted = json.loads(row["metadata"])
    if hold == "operator-recovered":
        assert (row["status"], row["assignee"], row["pr_url"]) == (
            "todo",
            "zf-builder",
            pr_url,
        )
        assert row["workspace_path"] == str(tmp_path / "new-worktree")
        assert persisted == recovered_meta
        return
    if hold == "operator-replaced-pr":
        assert (row["status"], row["assignee"], row["pr_url"]) == (
            held_status,
            "human",
            replacement_pr,
        )
        assert persisted == metadata
        return
    if stale_poll:
        assert (row["status"], row["assignee"], row["pr_url"]) == (
            held_status,
            "human",
            stored_pr,
        )
        assert row["workspace_path"] == str(workspace)
        assert persisted == metadata
        return
    assert (row["status"], row["assignee"]) == (
        held_status if pr_state == "OPEN" else "done",
        "human",
    )
    assert row["pr_url"] == stored_pr
    assert row["worker_pid"] is None
    if pr_state == "OPEN":
        assert persisted == metadata
    else:
        assert "operator_pr_hold" not in persisted
        if operator_terminal:
            assert workspace.is_dir()
            assert row["workspace_path"] == str(workspace)
            assert persisted["terminal_pr_cleanup"] is False
            assert "close_pr" not in persisted
        else:
            assert row["workspace_path"] is None
        assert persisted["operator_note"] == metadata["operator_note"]


def test_unconfirmed_registered_child_is_attached_with_durable_identity(
    tmp_path: Path,
):
    import dispatcher
    import dispatcher.scheduler as scheduler
    from dispatcher.process_manager import WorkerTeardownUnconfirmed

    db_path = tmp_path / "known-spawn-child.sqlite"
    _init_test_db(db_path)
    task_id = "t-known-spawn-child"
    pid = 45712
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 1],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 5)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Registered child', 'todo', 'zf-builder', 'P0', '{}', 'b1')",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '5')"
        )

    def fail_after_registration(spawned_task_id, *_args, **_kwargs):
        raise WorkerTeardownUnconfirmed(
            "profile state discovery failed after child registration",
            task_id=spawned_task_id,
            pid=pid,
            identity=identity,
            db_path=db_path,
            session_id=None,
        )

    with (
        patch.object(
            dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
        ),
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
        ),
        patch.object(dispatcher, "clean_stale_git_locks"),
        patch.object(dispatcher, "reap_active_workers", return_value=0),
        patch.object(dispatcher, "reap_active_scanners"),
        patch.object(
            dispatcher, "spawn_agent_worker", side_effect=fail_after_registration
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert (row["status"], row["worker_pid"]) == ("running", pid)
    assert metadata["worker_pid"] == pid
    assert metadata["worker_process_identity"] == identity
    assert metadata["worker_execution_id"]


def test_child_free_spawn_failure_ignores_other_database_or_execution_handle(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "requested.sqlite"
    other_db = tmp_path / "other.sqlite"
    task_id = "t-scoped-active-handle"
    proc = MagicMock()
    proc._zerofactory_worker_execution_id = "other-execution"
    proc._zerofactory_worker_db_path = str(other_db.resolve())
    with patch.dict(scheduler._active_workers, {task_id: proc}):
        assert scheduler._spawn_failure_has_no_child_evidence(
            task_id, RuntimeError("Popen failed"), db_path, "requested-execution"
        )
        proc._zerofactory_worker_execution_id = "requested-execution"
        assert scheduler._spawn_failure_has_no_child_evidence(
            task_id, RuntimeError("Popen failed"), db_path, "requested-execution"
        )
        proc._zerofactory_worker_db_path = str(db_path.resolve())
        assert not scheduler._spawn_failure_has_no_child_evidence(
            task_id, RuntimeError("Popen failed"), db_path, "requested-execution"
        )


def test_reload_evicts_resolved_ledger_reservation_but_preserves_known_identity(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "ledger-reload.sqlite"
    _init_test_db(db_path)
    task_id = "t-ledger-reload"
    execution_id = "execution-reload"
    pid = 45713
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "1123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 1],
    }
    cache_key = (scheduler._database_identity(db_path), task_id, execution_id)
    preserved_value = (pid, identity, execution_id, "zf-builder", "b1")
    old_value = scheduler._superseded_worker_quarantine.pop(cache_key, None)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            scheduler._reserve_superseded_worker_stop_ledger(
                cursor, task_id, execution_id, "zf-builder", "b1", 100
            )
            scheduler._superseded_worker_quarantine[cache_key] = preserved_value
            scheduler._load_superseded_worker_stops(cursor, db_path)
            assert scheduler._superseded_worker_quarantine[cache_key] == preserved_value

            with sqlite3.connect(str(db_path)) as resolved:
                resolved.execute(
                    "DELETE FROM superseded_worker_stops "
                    "WHERE task_id = ? AND worker_execution_id = ?",
                    (task_id, execution_id),
                )
                resolved.commit()
            scheduler._load_superseded_worker_stops(cursor, db_path)
            assert cache_key not in scheduler._superseded_worker_quarantine
    finally:
        scheduler._superseded_worker_quarantine.pop(cache_key, None)
        if old_value is not None:
            scheduler._superseded_worker_quarantine[cache_key] = old_value


@pytest.mark.parametrize("failure_point", ["update", "commit"])
def test_spawn_attachment_failure_quarantines_child_across_restart(
    tmp_path: Path, failure_point: str
):
    import dispatcher
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"attachment-{failure_point}.sqlite"
    _init_test_db(db_path)
    task_id = f"t-attachment-{failure_point}"
    next_task_id = f"t-after-attachment-{failure_point}"
    pid = 45714
    identity = {
        "version": 2,
        "db_path": scheduler._database_identity(db_path),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": "test-boot",
        "token": "2123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 1],
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running) "
            "VALUES ('b1', 'Board 1', 3)"
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Attach failure', 'todo', 'zf-builder', 'P0', '{}', 'b1')",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, 'Task after attachment', 'todo', 'zf-builder', 'P1', '{}', 'b1')",
            (next_task_id,),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('max_active_tasks', '1')"
        )
        conn.execute(
            "INSERT INTO settings (key, value) "
            "VALUES ('max_concurrent_llm_workers', '3')"
        )
        if failure_point == "update":
            conn.execute(
                "CREATE TRIGGER fail_spawn_attachment "
                "BEFORE UPDATE OF worker_pid ON tasks "
                f"WHEN NEW.id = '{task_id}' AND NEW.worker_pid = {pid} "
                "BEGIN SELECT RAISE(ABORT, 'injected attachment update failure'); END"
            )

    real_connect = sqlite3.connect

    class CursorProxy:
        def __init__(self, connection, cursor):
            self._connection = connection
            self._cursor = cursor

        @property
        def connection(self):
            return self._connection

        def execute(self, sql, parameters=()):
            self._cursor.execute(sql, parameters)
            if sql.lstrip().upper().startswith("UPDATE TASKS SET WORKER_PID"):
                self._connection._attachment_update_seen = True
            return self

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    class ConnectionProxy:
        def __init__(self, connection):
            self._connection = connection
            self._attachment_update_seen = False
            self._fail_commit = failure_point == "commit"

        @property
        def row_factory(self):
            return self._connection.row_factory

        @row_factory.setter
        def row_factory(self, value):
            self._connection.row_factory = value

        def cursor(self, *args, **kwargs):
            return CursorProxy(self, self._connection.cursor(*args, **kwargs))

        def execute(self, sql, parameters=()):
            return CursorProxy(self, self._connection.execute(sql, parameters))

        def commit(self):
            if self._fail_commit and self._attachment_update_seen:
                self._fail_commit = False
                raise sqlite3.OperationalError("injected attachment commit failure")
            return self._connection.commit()

        def rollback(self):
            return self._connection.rollback()

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._connection.__exit__(exc_type, exc_value, traceback)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        return ConnectionProxy(connection) if failure_point == "commit" else connection

    registry = scheduler._superseded_worker_quarantine
    original_registry = dict(registry)
    registry.clear()
    reaper_exclusions = []

    def observe_reaper(_cursor, *args, **kwargs):
        reaper_exclusions.append(set(kwargs.get("excluded_task_ids", ())))
        return 0

    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=tmp_path / "lock"
            ),
            patch.dict(
                os.environ,
                {"ZEROFACTORY_SKIP_GIT": "1", "ZEROFACTORY_SKIP_WORKER_SPAWN": ""},
            ),
            patch.object(dispatcher, "clean_stale_git_locks"),
            patch.object(dispatcher, "reap_active_workers", side_effect=observe_reaper),
            patch.object(dispatcher, "reap_active_scanners"),
            patch.object(
                dispatcher, "spawn_agent_worker", return_value=(pid, None)
            ) as spawn,
            patch.object(
                scheduler, "get_worker_process_identity", return_value=identity
            ),
            patch.object(dispatcher, "stop_task_worker", return_value=False) as stop,
            patch.object(scheduler.sqlite3, "connect", side_effect=connect),
        ):
            first = run_dispatch_cycle(db_path)
            assert first["ok"] is True
            with real_connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                ledger = conn.execute(
                    "SELECT pid, identity, worker_execution_id, state "
                    "FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                next_row = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (next_task_id,)
                ).fetchone()
            execution_id = json.loads(row["metadata"])["worker_execution_id"]
            quarantine_key = (
                scheduler._database_identity(db_path),
                task_id,
                execution_id,
            )
            assert row["status"] == "running"
            assert next_row["status"] == "todo"
            assert tuple(ledger) == (
                pid,
                json.dumps(identity),
                execution_id,
                "quarantined",
            )

            # Simulate a new dispatcher process: identity must come from SQLite,
            # not from the previous process's local quarantine registry.
            registry.clear()
            second = run_dispatch_cycle(db_path)
            assert second["ok"] is True

        assert reaper_exclusions == [set(), {task_id}]
        assert spawn.call_count == 1
        assert stop.call_count == 1
        assert stop.call_args.kwargs["identity"] == identity
        assert stop.call_args.kwargs["execution_id"] == execution_id
        assert quarantine_key in registry
        with real_connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            pending = json.loads(
                conn.execute(
                    "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()["metadata"]
            )["superseded_worker_stop_pending"]
            ledger = conn.execute(
                "SELECT pid, identity, worker_execution_id, state "
                "FROM superseded_worker_stops WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert pending["pid"] == pid
        assert pending["identity"] == identity
        assert pending["worker_execution_id"] == execution_id
        assert tuple(ledger) == (
            pid,
            json.dumps(identity),
            execution_id,
            "quarantined",
        )
    finally:
        registry.clear()
        registry.update(original_registry)


def _seed_reserved_dispatch_claim(
    db_path: Path,
    task_id: str,
    execution_id: str,
    assignee: str,
    boot_id: str | None,
    extra_metadata: dict | None = None,
):
    import dispatcher.scheduler as scheduler

    _init_test_db(db_path)
    now = 1000
    metadata = {
        "worker_execution_id": execution_id,
        "spawning_at": now,
        "operator_note": "preserve",
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug, "
            "worker_pid, started_at, updated_at, created_at) "
            "VALUES (?, ?, 'running', ?, 'P1', ?, 'b1', NULL, NULL, ?, ?)",
            (
                task_id,
                task_id,
                assignee,
                json.dumps(metadata),
                now,
                now,
            ),
        )
        conn.commit()
    with patch.object(scheduler, "_current_boot_identity", return_value=boot_id):
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            scheduler._reserve_superseded_worker_stop_ledger(
                conn.cursor(), task_id, execution_id, assignee, "b1", now
            )


@pytest.mark.parametrize(
    ("assignee", "phase", "expected_status"),
    [
        ("zf-builder", None, "todo"),
        ("zf-orchestrator", None, "triage"),
        ("zf-orchestrator", "elephant_drafting", "triage"),
        ("zf-orchestrator", "recovery", "todo"),
    ],
)
def test_interrupted_published_spawn_restores_own_stage(
    tmp_path: Path, assignee: str, phase: str | None, expected_status: str
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "interrupted-published-spawn.sqlite"
    task_id = "t-interrupted"
    execution_id = "interrupted-execution"
    boot_id = "11111111-1111-4111-8111-111111111111"
    stage_metadata = {"triage_phase": phase} if phase else {}
    _seed_reserved_dispatch_claim(
        db_path, task_id, execution_id, assignee, boot_id, stage_metadata
    )
    pid = 54320
    worker_identity = {
        "version": 2,
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 123,
        "boot_id": boot_id,
        "token": "0123456789abcdef0123456789abcdef",
        "pid_namespace": [1, 2],
    }
    with (
        patch.object(scheduler, "_superseded_worker_quarantine", {}),
        sqlite3.connect(db_path) as conn,
    ):
        conn.row_factory = sqlite3.Row
        assert (
            scheduler._promote_superseded_worker_stop_reservation(
                conn.cursor(),
                task_id,
                execution_id,
                pid,
                worker_identity,
                assignee,
                "b1",
                db_path,
            )
            == worker_identity
        )

    # Restart after the child was published but before its attachment.
    with (
        patch.object(scheduler, "_superseded_worker_quarantine", {}),
        patch.object(scheduler, "_stop_worker_for_cleanup", return_value=True) as stop,
        sqlite3.connect(db_path) as conn,
    ):
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        scheduler._load_superseded_worker_stops(cursor, db_path)
        assert scheduler._retry_superseded_worker_stops(cursor, 1001, db_path) == set()
        stop.assert_called_once_with(
            task_id,
            None,
            "dispatch.spawn_superseded_retry",
            pid=pid,
            identity=worker_identity,
            db_path=db_path,
            execution_id=execution_id,
        )
        assert not scheduler._task_has_quarantined_worker(db_path, task_id)
        assert (
            conn.execute(
                "SELECT 1 FROM superseded_worker_stops WHERE task_id = ?", (task_id,)
            ).fetchone()
            is None
        )

    task = _read_task(db_path, task_id)
    assert (task["status"], task["assignee"], task["worker_pid"]) == (
        expected_status,
        assignee,
        None,
    )
    assert json.loads(task["metadata"]) == {
        "operator_note": "preserve",
        **stage_metadata,
    }


@pytest.mark.parametrize(
    ("assignee", "expected_status"),
    [("zf-builder", "todo"), ("zf-orchestrator", "triage")],
)
def test_prior_boot_reservation_reclaims_exact_phantom_claim(
    tmp_path: Path, assignee: str, expected_status: str
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"prior-boot-{assignee}.sqlite"
    task_id = f"t-prior-boot-{assignee}"
    execution_id = f"execution-{assignee}"
    old_boot_id = "11111111-1111-4111-8111-111111111111"
    current_boot_id = "22222222-2222-4222-8222-222222222222"
    _seed_reserved_dispatch_claim(db_path, task_id, execution_id, assignee, old_boot_id)
    key = (scheduler._database_identity(db_path), task_id, execution_id)

    with patch.dict(scheduler._superseded_worker_quarantine):
        with patch.object(
            scheduler, "_current_boot_identity", return_value=current_boot_id
        ):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
                task = conn.execute(
                    "SELECT status, metadata, worker_pid, started_at "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                reservation = conn.execute(
                    "SELECT 1 FROM superseded_worker_stops "
                    "WHERE task_id = ? AND worker_execution_id = ?",
                    (task_id, execution_id),
                ).fetchone()

        assert tuple(task)[0] == expected_status
        assert task["worker_pid"] is None
        assert task["started_at"] is None
        assert json.loads(task["metadata"]) == {"operator_note": "preserve"}
        assert reservation is None
        assert key not in scheduler._superseded_worker_quarantine


def test_prior_boot_reclaim_preserves_autonomous_recovery_phase(tmp_path: Path):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "prior-boot-orchestrator-recovery.sqlite"
    task_id = "t-prior-boot-orchestrator-recovery"
    execution_id = "execution-orchestrator-recovery"
    old_boot_id = "11111111-1111-4111-8111-111111111111"
    current_boot_id = "22222222-2222-4222-8222-222222222222"
    recovery_metadata = {
        "triage_phase": "recovery",
        "recovery_reason": "worker retries exhausted",
    }
    _seed_reserved_dispatch_claim(
        db_path,
        task_id,
        execution_id,
        "zf-orchestrator",
        old_boot_id,
        recovery_metadata,
    )
    key = (scheduler._database_identity(db_path), task_id, execution_id)

    with patch.dict(scheduler._superseded_worker_quarantine):
        with patch.object(
            scheduler, "_current_boot_identity", return_value=current_boot_id
        ):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
                task = conn.execute(
                    "SELECT status, metadata, worker_pid, started_at "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                reservation = conn.execute(
                    "SELECT 1 FROM superseded_worker_stops "
                    "WHERE task_id = ? AND worker_execution_id = ?",
                    (task_id, execution_id),
                ).fetchone()

        assert task["status"] == "todo"
        assert task["worker_pid"] is None
        assert task["started_at"] is None
        assert json.loads(task["metadata"]) == {
            "operator_note": "preserve",
            **recovery_metadata,
        }
        assert reservation is None
        assert key not in scheduler._superseded_worker_quarantine


def test_same_boot_reservation_remains_quarantined(tmp_path: Path):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "same-boot-reservation.sqlite"
    task_id = "t-same-boot-reservation"
    execution_id = "execution-same-boot"
    boot_id = "33333333-3333-4333-8333-333333333333"
    _seed_reserved_dispatch_claim(db_path, task_id, execution_id, "zf-builder", boot_id)
    key = (scheduler._database_identity(db_path), task_id, execution_id)

    with patch.dict(scheduler._superseded_worker_quarantine):
        with patch.object(scheduler, "_current_boot_identity", return_value=boot_id):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
                task_status = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()[0]
                reservation = conn.execute(
                    "SELECT pid, identity, boot_id, state "
                    "FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()

        assert task_status == "running"
        assert tuple(reservation) == (0, None, boot_id, "reserved")
        assert key in scheduler._superseded_worker_quarantine


@pytest.mark.parametrize(
    ("recorded_boot_id", "current_boot_id"),
    [
        (None, "44444444-4444-4444-8444-444444444444"),
        ("legacy-unknown", "44444444-4444-4444-8444-444444444444"),
        (
            "55555555-5555-4555-8555-555555555555",
            None,
        ),
    ],
)
def test_unknown_boot_identity_keeps_reservation_fail_closed(
    tmp_path: Path, recorded_boot_id: str | None, current_boot_id: str | None
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / f"unknown-boot-{recorded_boot_id}.sqlite"
    task_id = "t-unknown-boot"
    execution_id = "execution-unknown-boot"
    _seed_reserved_dispatch_claim(
        db_path, task_id, execution_id, "zf-builder", recorded_boot_id
    )
    key = (scheduler._database_identity(db_path), task_id, execution_id)

    with patch.dict(scheduler._superseded_worker_quarantine):
        with patch.object(
            scheduler, "_current_boot_identity", return_value=current_boot_id
        ):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
                task_status = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()[0]
                reservation = conn.execute(
                    "SELECT boot_id, state FROM superseded_worker_stops "
                    "WHERE task_id = ?",
                    (task_id,),
                ).fetchone()

        assert task_status == "running"
        assert tuple(reservation) == (recorded_boot_id, "reserved")
        assert key in scheduler._superseded_worker_quarantine


def test_legacy_reservation_schema_migrates_without_reclaiming(
    tmp_path: Path,
):
    import dispatcher.scheduler as scheduler

    db_path = tmp_path / "legacy-reservation-schema.sqlite"
    _init_test_db(db_path)
    task_id = "t-legacy-reservation"
    execution_id = "execution-legacy-reservation"
    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, title, status, assignee, priority, metadata, board_slug) "
            "VALUES (?, ?, 'running', 'zf-builder', 'P1', ?, 'b1')",
            (
                task_id,
                task_id,
                json.dumps({"worker_execution_id": execution_id, "spawning_at": now}),
            ),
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
            "(task_id, worker_execution_id, pid, identity, assignee, "
            "created_at, board_slug, state) "
            "VALUES (?, ?, 0, NULL, 'zf-builder', ?, 'b1', 'reserved')",
            (task_id, execution_id, now),
        )
        conn.commit()
    key = (scheduler._database_identity(db_path), task_id, execution_id)

    with patch.dict(scheduler._superseded_worker_quarantine):
        with patch.object(
            scheduler,
            "_current_boot_identity",
            return_value="66666666-6666-4666-8666-666666666666",
        ):
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                scheduler._load_superseded_worker_stops(conn.cursor(), db_path)
                columns = {
                    row[1]
                    for row in conn.execute(
                        "PRAGMA table_info(superseded_worker_stops)"
                    )
                }
                task_status = conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()[0]
                reservation = conn.execute(
                    "SELECT boot_id, state FROM superseded_worker_stops "
                    "WHERE task_id = ?",
                    (task_id,),
                ).fetchone()

        assert "boot_id" in columns
        assert task_status == "running"
        assert tuple(reservation) == (None, "reserved")
        assert key in scheduler._superseded_worker_quarantine
