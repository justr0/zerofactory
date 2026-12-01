"""Unit tests for dispatcher/scheduler.py: dispatch cycle, concurrency flock, dependency unblocking, and WIP limits."""

import errno
import json
import os
import sqlite3
import struct
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import fcntl
from dispatcher.scheduler import run_dispatch_cycle


_TASK_COLS = "(id, title, description, status, assignee, priority, metadata, skills, workspace_kind, workspace_path, branch_name, board_slug, tenant, pr_url, updated_at, created_at)"
_SPAWN_FAILURE_KEYS = {
    "spawn_failure_retries",
    "last_spawn_failure",
    "spawn_failure_origin",
}
_SPAWN_RETRY_KEYS = _SPAWN_FAILURE_KEYS - {"last_spawn_failure"}


def _init_test_db(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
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
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE task_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_id TEXT,
                child_id TEXT,
                link_type TEXT,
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
        conn.execute(
            """
            CREATE TABLE boards (
                slug TEXT PRIMARY KEY,
                name TEXT,
                description TEXT,
                max_concurrent_running INTEGER DEFAULT 1,
                created_at INTEGER,
                updated_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE board_repositories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                board_slug TEXT NOT NULL,
                repo_alias TEXT NOT NULL,
                git_url TEXT NOT NULL,
                target_branch TEXT NOT NULL DEFAULT 'main',
                additional_reviewer_usernames TEXT NOT NULL DEFAULT '[]',
                created_at INTEGER,
                updated_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at INTEGER
            )
            """
        )
        conn.commit()


def _task_workspace(root: Path, task_id: str) -> Path:
    workspace = root / "b1" / "worktrees" / task_id / "repo"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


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


def _run_dispatch_cycles(db_path: Path, count: int) -> bool:
    return all(run_dispatch_cycle(db_path)["ok"] for _ in range(count))


def _read_task(db_path: Path, task_id: str) -> dict:
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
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


def test_run_dispatch_cycle_unblocks_prerequisite_dependencies(tmp_path: Path):
    """Task blocked on parent task is automatically unblocked when parent is done."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('parent-1', 'Parent', '', 'done', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('child-1', 'Child', '', 'blocked', 'zf-builder', 'P0', '{}', '[]', '', '', '', 'b1', '', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES ('parent-1', 'child-1', 'blocks', ?)",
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
        assert res.get("unblocked", 0) >= 1

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        child = conn.execute("SELECT status FROM tasks WHERE id = 'child-1'").fetchone()
        # Either unblocked to 'todo' or promoted to 'running'
        assert child["status"] in ("todo", "running")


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
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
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
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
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

    def add_blocking_dependency_during_setup(*args, **kwargs):
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
                "VALUES ('parent', 'child', 'blocks', ?)",
                (now,),
            )
        return str(tmp_path)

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
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
    ):
        result = run_dispatch_cycle(db_path)

    assert result["ok"] is True
    with sqlite3.connect(str(db_path)) as conn:
        todo = conn.execute("SELECT status FROM tasks WHERE id = 't-todo'").fetchone()
    assert todo[0] == expected_todo_status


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
        "reassignment_method",
        "recovered_status",
        "recovered_assignee",
        "recovered_stage",
    ),
    [
        (
            "todo",
            "zf-builder",
            "{}",
            "",
            "patch",
            "todo",
            "zf-goldfish",
            "spec_audit",
        ),
        (
            "todo",
            "zf-builder",
            "{}",
            "",
            "move",
            "todo",
            "zf-goldfish",
            "spec_audit",
        ),
        (
            "triage",
            "zf-orchestrator",
            '{"egm": true}',
            "",
            None,
            "triage",
            "zf-orchestrator",
            "spec_draft",
        ),
        (
            "todo",
            "zf-reviewer",
            '{"review_round": 1, "commit_review_count": 1}',
            "https://github.com/org/repo/pull/1",
            None,
            "todo",
            "zf-reviewer",
            "review",
        ),
        (
            "todo",
            "zf-orchestrator",
            '{"triage_phase": "recovery", "orchestrator_recovery_count": 0, "last_worker_failure": {"error": "traceback"}, "last_precommit_error": "precommit"}',
            "",
            None,
            "todo",
            "zf-orchestrator",
            "recovery",
        ),
        (
            "todo",
            "zf-orchestrator",
            '{"triage_phase": "recovery", "orchestrator_recovery_count": 0, "blocked_reason": "Merge conflict resolution exceeded 3 attempts in: src/conflict.py", "conflict_retries": 4}',
            "",
            None,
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
    reassignment_method: str | None,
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

    from dashboard.models import TaskMove, TaskRecoverRequest, TaskUpdate
    from dashboard.routes.tasks import move_task, recover_task, update_task

    spawn = MagicMock(side_effect=OSError(7, "deterministic spawn failure"))
    reroute = reassignment_method is not None
    with _dispatch_context(db_path, tmp_path, spawn):
        assert _run_dispatch_cycles(db_path, 1 if reroute else 3)
        if reroute:
            if reassignment_method == "move":
                move_task(
                    "t-spawn-e2big",
                    TaskMove(status="todo", assignee="zf-goldfish"),
                )
            else:
                update_task("t-spawn-e2big", TaskUpdate(assignee="zf-goldfish"))
            meta = json.loads(_read_task(db_path, "t-spawn-e2big")["metadata"])
            assert not _SPAWN_FAILURE_KEYS & meta.keys()
            assert _run_dispatch_cycles(db_path, 3)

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
        assert spawn.call_count == 3 + int(reroute)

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

        assert _run_dispatch_cycles(db_path, 3)

    row = _read_task(db_path, "t-spawn-e2big")
    assert row["status"] == "blocked"
    assert json.loads(row["metadata"])["spawn_failure_retries"] == 3


def test_prompt_delivery_timeouts_exhaust_worker_spawn_retry_budget(tmp_path: Path):
    db_path = tmp_path / "spawn-timeout.db"
    _init_test_db(db_path)
    _insert_task(
        db_path,
        id="t-spawn-timeout",
        title="Worker prompt timeout",
        status="todo",
        assignee="zf-builder",
        metadata="{}",
        updated_at=1000,
        created_at=1000,
    )
    spawn = MagicMock(
        side_effect=OSError(errno.ETIMEDOUT, "Timed out delivering worker prompt")
    )

    with _dispatch_context(db_path, tmp_path, spawn):
        assert _run_dispatch_cycles(db_path, 3)

    row = _read_task(db_path, "t-spawn-timeout")
    metadata = json.loads(row["metadata"])
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert "3 attempts" in row["blocked_reason"]
    assert metadata["spawn_failure_retries"] == 3
    assert metadata["last_spawn_failure"]["errno"] == errno.ETIMEDOUT
    assert spawn.call_count == 3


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
        assert conflict_meta["blocked_reason"] == conflict_summary

        assert _run_dispatch_cycles(db_path, 3)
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

        conflict_prompt = (hermes_home / "logs" / f"worker_{task_id}.prompt").read_text(
            encoding="utf-8"
        )
        assert f"- Failure Summary: {conflict_summary}" in conflict_prompt
        assert "src/conflict.py" in conflict_prompt
        assert "Failure Summary: Unknown failure" not in conflict_prompt

        running = _read_task(db_path, task_id)
        assert (running["status"], running["assignee"]) == (
            "running",
            "zf-orchestrator",
        )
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
        assert new_meta["blocked_reason"] == precommit_summary
        assert "failure_summary" not in new_meta

        # Model a legacy stale summary; the new incident's active diagnosis wins
        # when the next launch-failure park snapshots its prompt context.
        new_meta["failure_summary"] = conflict_summary
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(new_meta), task_id),
            )
            conn.commit()
        os.environ["ZEROFACTORY_WORKER_COMMAND"] = str(missing_adapter)
        os.environ["ZEROFACTORY_WORKER_ARGS"] = '["--prompt-file", "{prompt_file}"]'
        assert _run_dispatch_cycles(db_path, 3)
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
        next_prompt = (hermes_home / "logs" / f"worker_{task_id}.prompt").read_text(
            encoding="utf-8"
        )
        assert f"- Failure Summary: {precommit_summary}" in next_prompt
        assert f"- Failure Summary: {conflict_summary}" not in next_prompt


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
    obstructed_file = {
        "prompt-file-failure": "prompt",
        "log-file-failure": "log",
        "launch-ack-failure": "spawn.tmp",
    }.get(worker_kind)
    if obstructed_file:
        (logs / f"worker_t-missing-worker.{obstructed_file}").mkdir()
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
                path == logs / "worker_t-missing-worker.prompt"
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
            assert _run_dispatch_cycles(db_path, 3)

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
                if worker_kind == "prompt-file-failure":
                    (logs / "worker_t-missing-worker.prompt").rmdir()
                elif worker_kind == "log-file-failure":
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

    worker_pid = 43210
    spawn = MagicMock(
        side_effect=[
            OSError(7, "transient deterministic launch failure"),
            (worker_pid, None),
        ]
    )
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

        proc = MagicMock()
        proc.pid = worker_pid
        proc.poll.return_value = 0
        _active_workers[task_id] = proc
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            with (
                patch("dispatcher.reaper.cleanup_process_artifacts"),
                patch("dispatcher.state_machine.terminate_task_worker"),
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


def test_run_dispatch_cycle_routes_blocked_human_pr_conflict_to_builder(tmp_path: Path):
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

    def fake_run(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(tmp_path))
        return MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "state": "OPEN",
                    "mergeable": "CONFLICTING",
                    "url": "https://github.com/foo/bar/pull/20",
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
    with sqlite3.connect(str(db_path)) as conn:
        # 'running' + awaiting_pr marks builder-finished work in the dispatcher
        # packaging phase (PR sync); 'done' is strictly terminal.
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-conf-res', 'Fix feature', 'desc', 'running', 'zf-builder', 'P1', '{\"conflict_retries\": 1, \"awaiting_pr\": true}', '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/50', ?, ?)",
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


def test_run_dispatch_cycle_manual_done_archives_pr_and_stays_done(tmp_path: Path):
    """A human-closed ('done') task with an open PR is archived once (PR closed,
    remote branch deleted) and never dispatched back to todo."""
    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    now = 1000
    with sqlite3.connect(str(db_path)) as conn:
        # 'close_pr' is set by move_task when a human closes a task with an open PR
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-manual-done', 'Ship feature', 'desc', 'done', 'zf-reviewer', 'P1', '{\"close_pr\": true}', '[]', '', NULL, '', 'b1', '', 'https://github.com/foo/bar/pull/77', ?, ?)",
            (now, now),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"
    import dispatcher

    captured = []

    def fake_subprocess_run(cmd, *args, **kwargs):
        captured.append(list(cmd))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "_delete_remote_branch") as mock_del_branch,
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    close_cmds = [c for c in captured if c[:3] == ["gh", "pr", "close"]]
    assert close_cmds, "gh pr close was never invoked for manually-done task"
    assert "https://github.com/foo/bar/pull/77" in close_cmds[0]
    mock_del_branch.assert_called_once()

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
        acts = [
            a["action"]
            for a in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = 't-manual-done'"
            ).fetchall()
        ]
        assert "manual_done" in acts

    # Idempotent: a second cycle must not try to archive the PR again
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=tmp_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "_delete_remote_branch"),
    ):
        res2 = run_dispatch_cycle(db_path)
        assert res2["ok"] is True

    close_cmds_2 = [c for c in captured if c[:3] == ["gh", "pr", "close"]]
    assert len(close_cmds_2) == 1, "PR archival must run exactly once"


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
    ("review_decision", "expected_state", "expected_activity", "delayed"),
    [
        ("CHANGES_REQUESTED", ("todo", "zf-builder"), "changes_requested", False),
        ("APPROVED", ("blocked", "human"), "approved", False),
        ("CHANGES_REQUESTED", ("todo", "zf-builder"), "changes_requested", True),
        ("APPROVED", ("blocked", "human"), "approved", True),
    ],
)
def test_run_dispatch_cycle_routes_feedback_from_workerless_reviewer(
    tmp_path: Path,
    review_decision: str,
    expected_state: tuple[str, str],
    expected_activity: str,
    delayed: bool,
):
    """Recovered reviewers stay pollable through delayed verdicts, without respawn."""
    import dispatcher

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)
    now = int(time.time()) - 600
    workspace_root = tmp_path / "workspaces"
    workspace = _task_workspace(workspace_root, "t-reviewer-orphan")
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, name, max_concurrent_running, created_at, updated_at) "
            "VALUES ('b1', 'Board', 4, ?, ?)",
            (now - 1000, now - 1000),
        )
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-reviewer-orphan', 'Review feedback task', '', 'running', 'zf-reviewer', 'P1', ?, '[]', '', ?, '', 'b1', '', 'https://github.com/foo/bar/pull/50', ?, ?)",
            (
                json.dumps({"sessions": []}),
                str(workspace),
                now - 600,
                now - 600,
            ),
        )
        conn.commit()

    lock_file = tmp_path / "dispatcher.lock"

    decision_state = {"decision": None if delayed else review_decision}
    pr_views = []

    def fake_subprocess_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "gh":
            pr_views.append(cmd)
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "reviewDecision": decision_state["decision"],
                        "url": "https://github.com/foo/bar/pull/50",
                        "mergeable": "MERGEABLE",
                        "headRefOid": "abc1234",
                    }
                ),
            )
        if "rev-parse" in cmd:
            return MagicMock(returncode=0, stdout=str(repo_path))
        return MagicMock(returncode=0, stdout="")

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
                "ZEROFACTORY_SKIP_GIT": "",
            },
        ),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo_path),
        patch.object(
            dispatcher, "spawn_agent_worker", return_value=(None, None)
        ) as mock_spawn,
        patch.object(dispatcher, "setup_worktree", return_value=str(workspace)),
        patch.object(dispatcher, "stop_task_worker"),
        patch.object(dispatcher, "_remove_worktree"),
        patch.object(dispatcher, "fetch_pr_review_comments", return_value=[]),
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
    ):
        result = run_dispatch_cycle(db_path)
        assert result["ok"] is True
        if delayed:
            with sqlite3.connect(str(db_path)) as conn:
                first = conn.execute(
                    "SELECT status, assignee, metadata FROM tasks WHERE id = 't-reviewer-orphan'"
                ).fetchone()
                assert first[0:2] == ("todo", "zf-reviewer")
                assert json.loads(first[2])["reviewer_orphan_recovered"] is True
            decision_state["decision"] = review_decision
            assert run_dispatch_cycle(db_path)["ok"] is True
        mock_spawn.assert_not_called()

    assert len(pr_views) == (2 if delayed else 1)

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        task = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = 't-reviewer-orphan'"
        ).fetchone()
        assert (task["status"], task["assignee"]) == expected_state
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM task_activity WHERE task_id = 't-reviewer-orphan'"
            )
        ]
        assert "worker_recovered" in actions
        assert expected_activity in actions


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
    lock_file = tmp_path / "dispatcher.lock"
    try:
        with (
            patch.object(
                dispatcher, "get_dispatcher_lock_path", return_value=lock_file
            ),
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
            patch.object(
                dispatcher, "spawn_agent_worker", return_value=(None, None)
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
            "dispatcher.scheduler._package_and_open_pr", return_value=False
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

    def mock_spawn(board_slug, repo_path):
        spawned_slugs.append(board_slug)
        return 99999

    def mock_get_scanner_cron_config(board_slug):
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

    def mock_spawn(board_slug, repo_path):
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
        patch.object(dispatcher, "get_scanner_cron_config", return_value=recent_cfg),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert res["scans_triggered"] == 0
        assert "recent-board" not in spawned


def test_handle_packaging_failure_increments_and_blocks(tmp_path: Path):
    """_handle_packaging_failure increments retry count and blocks task on exhausting retries."""
    from dispatcher.scheduler import _handle_packaging_failure

    db_path = tmp_path / "test_pkg_fail.db"
    _init_test_db(db_path)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata) VALUES ('t-pkg', 'Pkg Task', 'running', 'zf-builder', '{}')"
        )
        conn.commit()
        cursor = conn.cursor()

        meta = {}
        # Attempt 1
        _handle_packaging_failure(cursor, conn, "t-pkg", "push failed", 1000, meta)
        assert meta["packaging_retries"] == 1
        assert meta["last_packaging_error"] == "push failed"

        cursor.execute("SELECT status, metadata FROM tasks WHERE id = 't-pkg'")
        row = cursor.fetchone()
        assert row[0] == "running"

        # Attempt 2
        _handle_packaging_failure(cursor, conn, "t-pkg", "push failed 2", 1010, meta)
        assert meta["packaging_retries"] == 2

        # Attempt 3 - should block
        _handle_packaging_failure(cursor, conn, "t-pkg", "push failed 3", 1020, meta)
        assert meta["packaging_retries"] == 3
        assert meta["permanently_blocked"] is True
        assert "PR packaging failed after 3 attempts" in meta["blocked_reason"]
        assert meta["blocked_reason_type"] == "stuck"
        assert "awaiting_pr" not in meta

        cursor.execute("SELECT status, assignee FROM tasks WHERE id = 't-pkg'")
        row = cursor.fetchone()
        assert row[0] == "blocked"
        assert row[1] == "human"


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


def test_packaging_reprovisions_worktree_when_pr_url_is_none(tmp_path: Path):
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

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, workspace_path, pr_url, tenant, updated_at, created_at) "
            "VALUES ('t-pkg-no-pr', 'Task Packaging', 'running', 'zf-builder', 'P0', '{\"awaiting_pr\": true}', NULL, NULL, ?, ?, ?)",
            (str(repo_dir), now, now),
        )
        conn.commit()

    called_setup = []

    def mock_setup_wt(*args, **kwargs):
        called_setup.append(True)
        return str(ws_mock_dir)

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        patch.object(dispatcher, "setup_worktree", side_effect=mock_setup_wt),
        patch("dispatcher.scheduler._package_and_open_pr", return_value=True),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True
        assert len(called_setup) == 1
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
        patch.dict(
            os.environ,
            {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1", "ZEROFACTORY_SKIP_GIT": "1"},
        ),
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


def test_clean_exit_after_prior_failure_is_packaged(tmp_path: Path):
    """End-to-end regression for GitHub #91: a builder task that previously
    failed (stale last_worker_failure in DB) and then exits 0 must have its
    stale failure state deleted so the next dispatch cycle packages the PR."""
    import dispatcher
    from dispatcher.config import _active_workers
    from dispatcher.reaper import reap_active_workers

    db_path = tmp_path / "test.db"
    _init_test_db(db_path)

    workspace_root = tmp_path / "workspaces"
    ws = _task_workspace(workspace_root, "t-gh91")

    now = 1000
    stale_meta = json.dumps(
        {
            "worker_pid": 4321,
            "session_id": "sess-retry",
            "started_at": now - 60,
            "sessions": [
                {
                    "session_id": "sess-retry",
                    "status": "ongoing",
                    "started_at": now - 60,
                }
            ],
            "worker_failure_retries": 1,
            "last_worker_failure": {"retcode": 130, "failed_at": now - 300},
        }
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks "
            + _TASK_COLS
            + " VALUES ('t-gh91', 'Recovered Builder', '', 'running', 'zf-builder', 'P0', "
            + "?, '[]', '', ?, '', 'b1', '', '', ?, ?)",
            (stale_meta, str(ws), now - 60, now - 60),
        )
        conn.commit()

    mock_proc = MagicMock()
    mock_proc.pid = 4321
    mock_proc.poll.return_value = 0
    _active_workers["t-gh91"] = mock_proc
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            assert reap_active_workers(conn.cursor(), now=now) == 1
            conn.commit()
    finally:
        _active_workers.pop("t-gh91", None)

    pkg_calls = []

    def fake_package(conn, cursor, row, meta, *args, **kwargs):
        pkg_calls.append(row["id"])
        return True

    lock_file = tmp_path / "dispatcher.lock"
    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
        patch("dispatcher.scheduler._package_and_open_pr", side_effect=fake_package),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=ws),
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
            },
        ),
    ):
        res = run_dispatch_cycle(db_path)
        assert res["ok"] is True

    assert pkg_calls == ["t-gh91"]
