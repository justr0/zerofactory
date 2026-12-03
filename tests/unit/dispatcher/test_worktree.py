"""Unit tests for dispatcher/worktree.py: worktree provisioning, cleanup, timeouts, and conflict routing."""

import json
import os
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.process_manager import StopMarkerError
from dispatcher.worktree import (
    _delete_remote_branch,
    _handle_pr_conflict_from_github,
    _handle_local_merge_conflict,
    _remove_worktree,
    resolve_board_repo_path,
    resolve_task_repo_path,
    setup_worktree,
)


def _init_tasks_db(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            status TEXT DEFAULT 'todo',
            assignee TEXT,
            skills TEXT,
            metadata TEXT,
            workspace_kind TEXT,
            workspace_path TEXT,
            branch_name TEXT,
            updated_at INTEGER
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
            git_url TEXT,
            target_branch TEXT
        )
        """
    )
    conn.commit()


def _setup_worktree_for_test(
    cursor: sqlite3.Cursor,
    root: Path,
    task_id: str,
    repo_path: Path,
    board_slug: str | None = None,
    repo_alias: str | None = None,
) -> str | None:
    return setup_worktree(
        cursor,
        task_id,
        "Test",
        "zf-builder",
        None,
        root / "tasks.db",
        board_slug,
        repo_path,
        repo_alias,
    )


def _add_repo_rows(conn: sqlite3.Connection, rows: list[tuple[str, str, str]]) -> None:
    conn.execute(
        "CREATE TABLE board_repositories (board_slug TEXT, repo_alias TEXT, git_url TEXT, target_branch TEXT)"
    )
    conn.executemany("INSERT INTO board_repositories VALUES (?, ?, ?, 'main')", rows)


# --- 1. resolve_task_repo_path ---


def test_resolve_board_repo_path_uses_repository_name_from_git_url(tmp_path: Path):
    repo_dir = tmp_path / "widgets"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()
    with patch("paths.get_board_repos_dir", return_value=tmp_path):
        resolved = resolve_board_repo_path(
            {
                "slug": "team-board",
                "repo_alias": "widget-service",
                "git_url": "git@github.com:team/widgets.git/",
            }
        )
    assert resolved == repo_dir.resolve()


def test_resolve_task_repo_path_from_board_git_url(tmp_path: Path):
    """Local repo path in board git_url is preferred when valid."""
    repo = tmp_path / "my_repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute("INSERT INTO boards (slug, git_url) VALUES ('b1', ?)", (str(repo),))
    conn.commit()

    resolved = resolve_task_repo_path(conn.cursor(), "b1", None)
    assert resolved == repo.resolve()


def test_resolve_task_repo_path_from_tenant(tmp_path: Path):
    """Absolute tenant path with .git resolves correctly."""
    repo = tmp_path / "tenant_repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    resolved = resolve_task_repo_path(None, None, str(repo))
    assert resolved == repo


# --- 2. _remove_worktree ---


def test_remove_worktree_missing_path_noops(tmp_path: Path):
    """Missing or empty path does nothing and does not invoke git."""
    repo = tmp_path / "repo"
    repo.mkdir()

    with patch("subprocess.run") as mock_run:
        _remove_worktree(str(tmp_path / "does_not_exist"), repo)
        mock_run.assert_not_called()
        _remove_worktree(None, repo)
        _remove_worktree("", repo)
        mock_run.assert_not_called()


def test_remove_worktree_survives_hanging_remove(tmp_path: Path):
    """Hanging `git worktree remove` is caught by timeout, and fallback `git worktree prune` is called."""
    repo = tmp_path / "repo"
    repo.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()

    prune_called = []
    orig_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "remove"]:
            assert kwargs.get("timeout") is not None
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "prune"]:
            prune_called.append(cmd)
            return orig_run(["git", "--version"], *args, **kwargs)
        return orig_run(cmd, *args, **kwargs)

    with patch("dispatcher.worktree.subprocess.run", side_effect=fake_run):
        # Must not raise
        _remove_worktree(str(wt), repo)

    assert len(prune_called) == 1


# --- 3. _delete_remote_branch ---


def test_delete_remote_branch_timeout_handled(tmp_path: Path):
    """Timeout during remote branch deletion logs a warning and returns cleanly."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def fake_run(cmd, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

    with patch("dispatcher.worktree.subprocess.run", side_effect=fake_run):
        # Must not raise
        _delete_remote_branch("t-123", repo)


# --- 4. Conflict Handlers ---


def test_handle_local_merge_conflict_increments_retries_and_routes_to_builder():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at) VALUES ('t1', 'Feature 1', 'running', 'zf-builder', '{}', 1000)"
    )
    conn.commit()

    cur = conn.cursor()
    _handle_local_merge_conflict(cur, "t1", ["file.py"], now=1001)
    conn.commit()

    row = conn.execute(
        "SELECT title, status, assignee, metadata FROM tasks WHERE id = 't1'"
    ).fetchone()
    # Conflict state lives in metadata; the handler must not mark the title
    assert "[PR Conflict]" not in row["title"]
    assert row["status"] == "todo"
    assert row["assignee"] == "zf-builder"
    meta = json.loads(row["metadata"])
    assert meta["conflict_retries"] == 1


def test_handle_local_merge_conflict_blocks_when_max_retries_exceeded():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    initial_meta = json.dumps({"conflict_retries": 3})
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at) VALUES ('t2', 'Feature 2', 'running', 'zf-builder', ?, 1000)",
        (initial_meta,),
    )
    conn.commit()

    cur = conn.cursor()
    with patch.dict(os.environ, {"ZEROFACTORY_MAX_CONFLICT_RETRIES": "3"}):
        _handle_local_merge_conflict(cur, "t2", ["file.py"], now=1001)
        conn.commit()

    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't2'"
    ).fetchone()
    assert row["status"] == "todo"
    assert row["assignee"] == "zf-orchestrator"
    meta = json.loads(row["metadata"])
    assert meta["conflict_retries"] == 4
    assert meta["triage_phase"] == "recovery"
    assert meta["failure_summary"] == meta["blocked_reason"]

    # Once orchestrator_recovery_count >= 1, exceeding conflict retries moves to blocked (human)
    meta["orchestrator_recovery_count"] = 1
    meta["conflict_retries"] = 3
    meta.pop("triage_phase", None)
    conn.execute(
        "UPDATE tasks SET status = 'running', assignee = 'zf-builder', metadata = ? WHERE id = 't2'",
        (json.dumps(meta),),
    )
    conn.commit()
    with patch.dict(os.environ, {"ZEROFACTORY_MAX_CONFLICT_RETRIES": "3"}):
        _handle_local_merge_conflict(cur, "t2", ["file.py"], now=1002)
        conn.commit()
    row2 = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = 't2'"
    ).fetchone()
    assert row2["status"] == "blocked"
    assert row2["assignee"] == "human"
    meta2 = json.loads(row2["metadata"])
    assert meta2["conflict_retries"] == 4
    assert meta2["blocked_reason_type"] == "stuck"


def test_resolve_task_repo_path_multi_repo(tmp_path: Path):
    """Board repositories table resolves specific repo aliases correctly."""
    repo_primary = tmp_path / "primary"
    repo_primary.mkdir()
    (repo_primary / ".git").mkdir()

    repo_secondary = tmp_path / "secondary"
    repo_secondary.mkdir()
    (repo_secondary / ".git").mkdir()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute(
        """
        CREATE TABLE board_repositories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            board_slug TEXT,
            repo_alias TEXT,
            git_url TEXT,
            target_branch TEXT,
            additional_reviewer_usernames TEXT DEFAULT '[]'
        )
        """
    )
    conn.execute(
        "INSERT INTO boards (slug, git_url) VALUES ('b-multi', ?)", (str(repo_primary),)
    )
    conn.execute(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) VALUES ('b-multi', 'primary', ?, 'main')",
        (str(repo_primary),),
    )
    conn.execute(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) VALUES ('b-multi', 'secondary', ?, 'main')",
        (str(repo_secondary),),
    )
    conn.commit()

    cur = conn.cursor()
    # Resolve explicit secondary
    res_sec = resolve_task_repo_path(cur, "b-multi", None, repo_alias="secondary")
    assert res_sec == repo_secondary.resolve()

    # Resolve default primary
    res_prim = resolve_task_repo_path(cur, "b-multi", None)
    assert res_prim == repo_primary.resolve()


def test_worktree_rejects_stale_and_unavailable_repo_aliases(tmp_path: Path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute("ALTER TABLE tasks ADD COLUMN repo_alias TEXT")
    _add_repo_rows(
        conn,
        [
            ("board", "requested", "https://example.com/org/other.git"),
            ("board", "other", "https://example.com/org/other.git"),
        ],
    )
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, repo_alias) VALUES ('stale-task', 'Stale alias', 'todo', 'zf-builder', 'removed')"
    )
    conn.commit()
    tenant_repo = tmp_path / "tenant"
    (tenant_repo / ".git").mkdir(parents=True)
    repos_dir = tmp_path / "board-repos"
    other_repo = repos_dir / "other"
    (other_repo / ".git").mkdir(parents=True)

    with (
        patch("dispatcher.worktree.resolve_local_git_checkout", return_value=None),
        patch("dispatcher.worktree._get_board_repos_dir", return_value=repos_dir),
        patch("dispatcher.worktree.subprocess.run") as run,
    ):
        with pytest.raises(ValueError, match="no usable checkout"):
            resolve_task_repo_path(
                conn.cursor(), "board", str(tenant_repo), repo_alias="requested"
            )
        assert (
            _setup_worktree_for_test(
                conn.cursor(), tmp_path, "stale-task", tenant_repo, "board"
            )
            is None
        )
        run.assert_not_called()


def test_setup_worktree_multi_repo_side_by_side(tmp_path: Path):
    """setup_worktree provisions primary writable worktree and sibling read-only detached worktree side-by-side."""
    primary_repo = tmp_path / "prim_repo"
    primary_repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(primary_repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "ZeroFactory"], cwd=str(primary_repo), check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "zf@example.com"],
        cwd=str(primary_repo),
        check=True,
    )
    (primary_repo / "main.txt").write_text("prim init\n")
    subprocess.run(["git", "add", "."], cwd=str(primary_repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "init prim"],
        cwd=str(primary_repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(primary_repo)],
        cwd=primary_repo,
        check=True,
    )

    sibling_repo = tmp_path / "sib_repo"
    sibling_repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(sibling_repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "ZeroFactory"], cwd=str(sibling_repo), check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "zf@example.com"],
        cwd=str(sibling_repo),
        check=True,
    )
    (sibling_repo / "lib.txt").write_text("sib init\n")
    subprocess.run(["git", "add", "."], cwd=str(sibling_repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "init sib"],
        cwd=str(sibling_repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(sibling_repo)],
        cwd=sibling_repo,
        check=True,
    )

    db_path = tmp_path / "tasks.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute(
        """
        CREATE TABLE board_repositories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            board_slug TEXT,
            repo_alias TEXT,
            git_url TEXT,
            target_branch TEXT,
            additional_reviewer_usernames TEXT DEFAULT '[]'
        )
        """
    )
    conn.execute(
        "INSERT INTO boards (slug, git_url, target_branch) VALUES ('test-board', ?, 'main')",
        (str(primary_repo),),
    )
    conn.execute(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) VALUES ('test-board', 'prim', ?, 'main')",
        (str(primary_repo),),
    )
    conn.execute(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) VALUES ('test-board', 'sib', ?, 'main')",
        (str(sibling_repo),),
    )
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, updated_at) VALUES ('t-101', 'Multi Repo Task', 'todo', 'zf-builder', 1000)"
    )
    conn.commit()

    cur = conn.cursor()
    # Intercept home directory to isolate worktrees under tmp_path / "home"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    with (
        patch("dispatcher.worktree.Path.home", return_value=fake_home),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
    ):
        ws_path = setup_worktree(
            cur,
            task_id="t-101",
            title="Multi Repo Task",
            assignee="zf-builder",
            tenant=None,
            db_path=db_path,
            board_slug="test-board",
            repo_alias="prim",
        )
        conn.commit()

        assert ws_path is not None
        prim_dir = Path(ws_path)
        assert prim_dir.exists()
        assert prim_dir.name == "prim"
        task_root = prim_dir.parent
        assert task_root.name == "t-101"

        # Check sibling side-by-side worktree
        sib_dir = task_root / "sib"
        assert sib_dir.exists()
        assert (sib_dir / "lib.txt").exists()

        # Teardown removes primary and sibling worktrees
        _remove_worktree(ws_path, primary_repo)
        assert not prim_dir.exists()
        assert not sib_dir.exists()


def test_setup_worktree_timeout_configured():
    """Ensure worktree add timeout constant is set to 30 seconds."""
    from dispatcher.config import _WORKTREE_ADD_TIMEOUT

    assert _WORKTREE_ADD_TIMEOUT >= 30


def test_setup_worktree_cleans_empty_task_root_on_failure(tmp_path: Path):
    """When setup_worktree encounters a git failure, empty task_root is cleaned up."""
    from dispatcher.worktree import setup_worktree

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Fail git worktree add
    with (
        patch("dispatcher.worktree.Path.home", return_value=fake_home),
        patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["git", "worktree"]),
        ),
    ):
        res = setup_worktree(
            conn.cursor(),
            task_id="t-fail-clean",
            title="Fail and Clean",
            assignee="zf-builder",
            tenant=str(repo),
            db_path=Path("/tmp/dummy.db"),
        )
        assert res is None
        # task_root should not be left behind empty
        task_root = (
            fake_home
            / ".zerofactory"
            / "workspaces"
            / "default"
            / "worktrees"
            / "t-fail-clean"
        )
        assert not task_root.exists()


def test_find_checked_out_worktree(tmp_path: Path):
    """Ensure _find_checked_out_worktree parses git porcelain worktree output."""
    from dispatcher.worktree import _find_checked_out_worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)

    wt = tmp_path / "wt1"
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "task/t-1"], cwd=repo, check=True
    )

    found = _find_checked_out_worktree(repo, "task/t-1")
    assert found == wt
    assert _find_checked_out_worktree(repo, "nonexistent") is None


def test_setup_worktree_reuses_existing_checked_out_worktree(tmp_path: Path):
    """When a branch is already checked out at another path (e.g. repo.name vs repo_alias), setup_worktree reuses it."""
    from dispatcher.worktree import setup_worktree

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    conn.execute(
        "CREATE TABLE board_repositories (board_slug TEXT, repo_alias TEXT, target_branch TEXT)"
    )
    conn.execute(
        "INSERT INTO board_repositories VALUES ('test-board', 'different_alias', 'main')"
    )

    repo = tmp_path / "my_repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(repo)], cwd=repo, check=True)

    fake_home = tmp_path / "home"
    task_root = (
        fake_home
        / ".zerofactory"
        / "workspaces"
        / "test-board"
        / "worktrees"
        / "t-exist"
    )
    task_root.mkdir(parents=True)
    # Checked out at repo.name ('my_repo')
    existing_dir = task_root / "my_repo"
    subprocess.run(
        ["git", "worktree", "add", str(existing_dir), "-b", "task/t-exist"],
        cwd=repo,
        check=True,
    )

    with (
        patch("dispatcher.worktree.Path.home", return_value=fake_home),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
    ):
        # setup_worktree called with repo_alias="different_alias"
        ws_path = setup_worktree(
            conn.cursor(),
            task_id="t-exist",
            title="Existing WT Task",
            assignee="zf-builder",
            tenant=None,
            db_path=tmp_path / "dummy.db",
            board_slug="test-board",
            repo_path=repo,
            repo_alias="different_alias",
        )
        assert ws_path == str(existing_dir)


@pytest.mark.parametrize(
    "target", ["alternate", "same-board-task", "target-link", "sibling"]
)
def test_setup_worktree_rejects_resolved_destinations_outside_task_root(
    tmp_path: Path, target: str, dir_link: Callable[[Path, Path], None]
):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    is_sibling = target == "sibling"
    aliases = (
        [("test-board", "primary", "unused"), ("test-board", "sibling", "unused")]
        if is_sibling
        else [("test-board", "frontend", "unused")]
    )
    _add_repo_rows(conn, aliases)
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace_root = tmp_path / "workspace-root"
    base = workspace_root / "test-board" / "worktrees"
    outside = tmp_path / "outside"
    outside.mkdir()
    task_root = base / "safe-task"
    primary_dir = task_root / "primary"
    if is_sibling:
        primary_dir.mkdir(parents=True)
        (primary_dir / ".git").write_text("gitdir: placeholder\n")
        dir_link(outside, task_root / "sibling")
    elif target == "target-link":
        base.mkdir(parents=True)
        task_root.mkdir()
        dir_link(outside, task_root / "frontend")
    elif target == "same-board-task":
        base.mkdir(parents=True)
        same_board_task = base / "another-task"
        same_board_task.mkdir()
        dir_link(same_board_task, task_root)
    else:
        base.mkdir(parents=True)

    def fake_run(cmd, *args, **kwargs):
        successful = cmd[:3] == ["git", "rev-parse", "--git-dir"]
        return subprocess.CompletedProcess(cmd, 0 if successful else 1, "", "")

    env = {
        "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
        "ZEROFACTORY_SKIP_GIT": "",
    }
    if is_sibling:
        with (
            patch.dict(os.environ, env),
            patch("dispatcher.worktree._d") as dispatcher_module,
            patch("dispatcher.worktree.subprocess.run", side_effect=fake_run) as run,
        ):
            dispatcher_module.return_value.VALID_PROFILES = ("zf-builder",)
            dispatcher_module.return_value.sync_repo_main.return_value = "main"
            dispatcher_module.return_value.pull_and_merge_main.return_value = (
                True,
                [],
                "",
            )
            workspace = _setup_worktree_for_test(
                conn.cursor(), tmp_path, "safe-task", repo, "test-board", "primary"
            )
        assert workspace == str(primary_dir.resolve())
        assert all(
            kwargs.get("cwd") != str(outside)
            and str(outside) not in " ".join(map(str, cmd))
            for cmd, kwargs in run.call_args_list
        )
    else:
        with (
            patch.dict(os.environ, env),
            patch(
                "dispatcher.worktree._find_checked_out_worktree",
                return_value=outside if target == "alternate" else None,
            ),
            patch("dispatcher.worktree.subprocess.run") as run,
        ):
            assert (
                _setup_worktree_for_test(
                    conn.cursor(), tmp_path, "safe-task", repo, "test-board", "frontend"
                )
                is None
            )
            run.assert_not_called()


def test_github_pr_conflict_preserves_worktree_when_worker_stop_is_unconfirmed(
    tmp_path,
):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    task_id = "pr-conflict-stop-unconfirmed"
    worktree = tmp_path / "task-worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    conn.execute(
        """
        INSERT INTO tasks
            (id, title, status, assignee, metadata, workspace_path, updated_at)
        VALUES (?, 'Feature', 'running', 'zf-reviewer', '{}', ?, 1000)
        """,
        (task_id, str(worktree)),
    )
    conn.commit()

    dispatcher = MagicMock()
    dispatcher.stop_task_worker.return_value = False
    with patch("dispatcher.worktree._d", return_value=dispatcher):
        _handle_pr_conflict_from_github(
            conn.cursor(),
            task_id,
            "Feature",
            str(worktree),
            repo,
            None,
            tmp_path / "board.db",
            None,
            1001,
        )

    dispatcher.stop_task_worker.assert_called_once()
    dispatcher._remove_worktree.assert_not_called()
    dispatcher.setup_worktree.assert_not_called()
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    assert json.loads(row["metadata"]) == {}
    assert worktree.is_dir()
    conn.close()


def test_github_pr_conflict_defers_when_worker_stop_marker_fails(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    task_id = "pr-conflict-stop-marker-error"
    worktree = tmp_path / "task-worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    conn.execute(
        """
        INSERT INTO tasks
            (id, title, status, assignee, metadata, workspace_path, updated_at)
        VALUES (?, 'Feature', 'running', 'zf-reviewer', '{}', ?, 1000)
        """,
        (task_id, str(worktree)),
    )
    conn.commit()

    dispatcher = MagicMock()
    dispatcher.stop_task_worker.side_effect = StopMarkerError(
        "marker store unavailable"
    )
    with patch("dispatcher.worktree._d", return_value=dispatcher):
        _handle_pr_conflict_from_github(
            conn.cursor(),
            task_id,
            "Feature",
            str(worktree),
            repo,
            None,
            tmp_path / "board.db",
            None,
            1001,
        )

    dispatcher.stop_task_worker.assert_called_once()
    dispatcher._remove_worktree.assert_not_called()
    dispatcher.setup_worktree.assert_not_called()
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    assert json.loads(row["metadata"]) == {}
    assert worktree.is_dir()
    conn.close()


def test_github_pr_conflict_defers_for_tagged_stop_marker_from_other_import(
    tmp_path,
):
    class ForeignStopMarkerError(RuntimeError):
        is_stop_marker_error = True

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    task_id = "pr-conflict-foreign-stop-marker-error"
    worktree = tmp_path / "task-worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    conn.execute(
        """
        INSERT INTO tasks
            (id, title, status, assignee, metadata, workspace_path, updated_at)
        VALUES (?, 'Feature', 'running', 'zf-reviewer', '{}', ?, 1000)
        """,
        (task_id, str(worktree)),
    )
    conn.commit()

    dispatcher = MagicMock()
    dispatcher.stop_task_worker.side_effect = ForeignStopMarkerError(
        "marker store unavailable"
    )
    with patch("dispatcher.worktree._d", return_value=dispatcher):
        _handle_pr_conflict_from_github(
            conn.cursor(),
            task_id,
            "Feature",
            str(worktree),
            repo,
            None,
            tmp_path / "board.db",
            None,
            1001,
        )

    dispatcher.stop_task_worker.assert_called_once()
    dispatcher._remove_worktree.assert_not_called()
    dispatcher.setup_worktree.assert_not_called()
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    assert json.loads(row["metadata"]) == {}
    assert worktree.is_dir()
    conn.close()


def test_github_pr_conflict_propagates_unrelated_worker_stop_error(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    task_id = "pr-conflict-unrelated-stop-error"
    worktree = tmp_path / "task-worktree"
    worktree.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    conn.execute(
        """
        INSERT INTO tasks
            (id, title, status, assignee, metadata, workspace_path, updated_at)
        VALUES (?, 'Feature', 'running', 'zf-reviewer', '{}', ?, 1000)
        """,
        (task_id, str(worktree)),
    )
    conn.commit()

    dispatcher = MagicMock()
    dispatcher.stop_task_worker.side_effect = RuntimeError("unexpected")
    with patch("dispatcher.worktree._d", return_value=dispatcher):
        with pytest.raises(RuntimeError, match="unexpected"):
            _handle_pr_conflict_from_github(
                conn.cursor(),
                task_id,
                "Feature",
                str(worktree),
                repo,
                None,
                tmp_path / "board.db",
                None,
                1001,
            )

    dispatcher.stop_task_worker.assert_called_once()
    dispatcher._remove_worktree.assert_not_called()
    dispatcher.setup_worktree.assert_not_called()
    row = conn.execute(
        "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["status"] == "running"
    assert row["assignee"] == "zf-reviewer"
    assert json.loads(row["metadata"]) == {}
    assert worktree.is_dir()
    conn.close()
