"""Unit tests for dispatcher/worktree.py: worktree provisioning, cleanup, timeouts, and conflict routing."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import pull_and_merge_main, worktree_provision
from dispatcher.process_manager import StopMarkerError
from dispatcher.scheduler import _checkout_revision, _safe_task_workspace_path
from dispatcher.worktree import (
    _checkout_file_lock,
    _delete_remote_branch,
    _handle_local_merge_conflict,
    _handle_pr_conflict_from_github,
    _handle_precommit_failure,
    _provisioned_terminal_inventory,
    _remove_terminal_task_checkout,
    _remove_worktree,
    _terminal_worktree_identity,
    _terminal_worktree_inventory,
    resolve_board_repo_path,
    resolve_task_repo_path,
    setup_worktree,
)
from dispatcher.worktree_provision import CheckoutAddIntent, load_checkout_add


def _init_tasks_db(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            description TEXT,
            status TEXT DEFAULT 'todo',
            assignee TEXT,
            tenant TEXT,
            board_slug TEXT,
            repo_alias TEXT,
            pr_url TEXT,
            skills TEXT,
            tags TEXT,
            metadata TEXT,
            workspace_kind TEXT,
            workspace_path TEXT,
            branch_name TEXT,
            worker_pid INTEGER DEFAULT NULL,
            started_at INTEGER DEFAULT NULL,
            blocked_reason TEXT DEFAULT NULL,
            updated_at INTEGER,
            created_at INTEGER NOT NULL DEFAULT 1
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
    repo_path: Path | None,
    board_slug: str | None = None,
    repo_alias: str | None = None,
    *,
    expected_task: sqlite3.Row | None = None,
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
        expected_task=expected_task,
    )


def _add_repo_rows(
    conn: sqlite3.Connection, rows: list[tuple[str, str, str | None]]
) -> None:
    conn.execute(
        "CREATE TABLE board_repositories (id INTEGER PRIMARY KEY, board_slug TEXT, "
        "repo_alias TEXT, git_url TEXT, target_branch TEXT, "
        "additional_reviewer_usernames TEXT DEFAULT '[]')"
    )
    conn.executemany(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) "
        "VALUES (?, ?, ?, 'main')",
        rows,
    )


@pytest.mark.parametrize(
    ("action", "details"),
    [
        ("review_park_cleanup_retired", "Review park checkout cleanup retired"),
        ("terminal_checkout_cleanup_retired", "Terminal checkout cleanup retired"),
        ("move", "Moved from done to todo"),
    ],
)
def test_pruning_keeps_only_the_latest_checkout_retirement_boundary(
    initialized_db, git_repo, tmp_path, action, details,
):
    from dashboard.db import prune_old_activity
    from dispatcher.worktree import _record_review_checkout_provision

    task_id = "zf-retired-checkout"
    checkout = str((tmp_path / "retired").resolve())
    branch = f"task/{task_id}"
    now = int(time.time())
    expired = now - 2 * 86400

    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    def provision(conn):
        identity = _terminal_worktree_identity(checkout)
        assert identity is not None
        inventory = {checkout: identity}
        _record_review_checkout_provision(conn.cursor(), {"id": task_id}, checkout, inventory, now)
        return inventory

    git("worktree", "add", "-b", branch, checkout)
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, workspace_path, created_at, updated_at) "
            "VALUES (?, 'Retired checkout', 'todo', ?, ?, ?)",
            (task_id, checkout, expired, now),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, created_at) "
            "VALUES (?, 'user', 'terminal_checkout_cleanup_retired', ?)",
            (task_id, expired),
        )
        obsolete = provision(conn)
        boundary = conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', ?, ?, ?)",
            (task_id, action, details, expired),
        ).lastrowid
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', 'move', 'Moved from todo to done', ?)",
            (task_id, expired),
        )

        assert prune_old_activity(conn, retention_days=1, vacuum=False) == 2
        assert conn.execute(
            "SELECT id FROM task_activity WHERE task_id = ? AND created_at = ?",
            (task_id, expired),
        ).fetchall() == [(boundary,)]
        # This proof survived pruning by timestamp but predates the boundary in event order.
        assert _provisioned_terminal_inventory(conn.cursor(), task_id, checkout) is None

        conn.execute("UPDATE task_activity SET created_at = ? WHERE action = 'worktree_provisioned'", (expired,))
        assert prune_old_activity(conn, retention_days=1, vacuum=False) == 1
        git("worktree", "remove", checkout)
        git("worktree", "add", checkout, branch)
        fresh = provision(conn)
        assert fresh != obsolete
        assert _provisioned_terminal_inventory(conn.cursor(), task_id, checkout) == fresh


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


def test_first_park_force_removes_only_the_fenced_primary(git_repo: Path):
    task_root = git_repo.parent / "task"
    primary, sibling = task_root / "primary", task_root / "sibling"
    for checkout in (primary, sibling):
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(checkout)],
            cwd=git_repo, check=True, capture_output=True,
        )
        (checkout / "local.txt").write_text("dirty")

    with _checkout_file_lock(git_repo.parent / "park.lock") as fd:
        assert fd is not None
        assert _remove_worktree(str(primary), git_repo, task_root=task_root, park_fence_fd=fd) is True
        assert _remove_worktree(str(primary), git_repo, park_fence_fd=fd) is True
        primary.mkdir()
        assert _remove_worktree(str(primary), git_repo, park_fence_fd=fd) is False
    assert primary.is_dir()
    assert (sibling / "local.txt").read_text() == "dirty"


@pytest.mark.parametrize("layout", ["repo-base", "board-base", "symlinked-board-base"])
def test_remove_legacy_worktree_preserves_dirty_neighbor(
    tmp_path: Path, monkeypatch, git_repo: Path, layout: str,
    dir_link: Callable[[Path, Path], None],
):
    if layout == "repo-base":
        base = git_repo.with_name(f"{git_repo.name}-worktrees")
    else:
        workspaces = tmp_path / "workspaces"
        monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspaces))
        base = workspaces / "demo-board" / "worktrees"
    if layout == "symlinked-board-base":
        physical_base = tmp_path / "external" / "worktrees"
        physical_base.mkdir(parents=True)
        base.parent.mkdir(parents=True)
        dir_link(physical_base, base)
        base = base.resolve()
    else:
        base.mkdir(parents=True)
    checkout, neighbor = base / "finished-task", base / "active-task"
    for path in (checkout, neighbor):
        subprocess.run(
            ["git", "worktree", "add", "-b", f"task/{path.name}", str(path)],
            cwd=git_repo, check=True, capture_output=True,
        )
    dirty_file = neighbor / "uncommitted.txt"
    dirty_file.write_text("neighbor's uncommitted work\n")

    _remove_worktree(str(checkout), git_repo)

    assert not checkout.exists()
    assert dirty_file.read_text() == "neighbor's uncommitted work\n"
    assert subprocess.check_output(
        ["git", "branch", "--show-current"], cwd=neighbor, text=True
    ).strip() == "task/active-task"


def test_remove_worktree_cleans_task_sibling_when_primary_is_missing(git_repo: Path):
    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / "completed-task"
    task_root.mkdir(parents=True)
    sibling = task_root / "sibling"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(sibling)],
        cwd=git_repo, check=True, capture_output=True,
    )

    _remove_worktree(str(task_root / "missing-primary"), git_repo, task_root=task_root)

    assert not sibling.exists()


def test_packaging_cleans_later_sibling_after_unreadable_git_pointer(git_repo: Path):
    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / "completed-task"
    broken, sibling = task_root / "broken", task_root / "sibling"
    broken.mkdir(parents=True)
    (broken / ".git").write_text(f"gitdir: {task_root / 'missing-git-dir'}\n")
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(sibling)],
        cwd=git_repo, check=True, capture_output=True,
    )
    iterdir = Path.iterdir
    with patch.object(Path, "iterdir", lambda path: iter((broken, sibling)) if path == task_root else iterdir(path)):
        _remove_worktree(str(task_root / "missing-primary"), git_repo, task_root=task_root)

    assert (broken / ".git").exists()
    assert not sibling.exists()


@pytest.mark.parametrize("modern", [False, True], ids=["legacy", "per-task"])
@pytest.mark.parametrize("dirty", [False, True])
def test_terminal_cleanup_under_symlinked_base_is_exact_and_clean_only(
    tmp_path: Path, monkeypatch, git_repo: Path, dirty: bool, modern: bool,
    dir_link: Callable[[Path, Path], None],
):
    root = tmp_path / "workspaces"
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(root))
    board_base = root / "demo-board" / "worktrees"
    external_base = tmp_path / "external" / "worktrees"
    board_base.parent.mkdir(parents=True)
    external_base.mkdir(parents=True)
    dir_link(external_base, board_base)

    task_root = external_base / "finished-task"
    neighbor = external_base / "active-task"
    checkout = task_root / "primary" if modern else task_root
    sibling = task_root / "sibling" if modern else None
    if modern:
        task_root.mkdir()
    for branch, path in (("task/finished-task", checkout), ("task/active-task", neighbor)):
        subprocess.run(
            ["git", "worktree", "add", "-b", branch, str(path)],
            cwd=git_repo, check=True, capture_output=True,
        )
    if sibling is not None:
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(sibling)],
            cwd=git_repo, check=True, capture_output=True,
        )
    neighbor_file = neighbor / "uncommitted.txt"
    neighbor_file.write_text("neighbor's uncommitted work\n")
    dirty_file = (sibling or checkout) / "uncommitted.txt"
    if dirty:
        dirty_file.write_text("finished task's uncommitted work\n")

    with _checkout_file_lock(tmp_path / "locks" / "finished-task") as fd:
        workspace_path = str(board_base / checkout.relative_to(external_base))
        inventory = _terminal_worktree_inventory(workspace_path, git_repo, "demo-board", task_root.name)
        assert inventory is not None
        assert set(inventory) == ({str(checkout), str(sibling)} if modern else {str(checkout)})
        assert fd is not None
        removed = _remove_terminal_task_checkout(
            workspace_path, git_repo, "demo-board", task_root.name, fd, expected_inventory=inventory,
        )
    assert removed is (not dirty)
    assert checkout.exists() is dirty
    if sibling is not None:
        assert sibling.exists() is dirty
    if dirty:
        assert dirty_file.read_text() == "finished task's uncommitted work\n"
    assert neighbor_file.read_text() == "neighbor's uncommitted work\n"


@pytest.mark.parametrize(
    "change", ["new-path", "same-path", "primary-already-removed", "repaired-unverified"],
)
def test_terminal_retry_never_adopts_unrecorded_sibling(
    git_repo: Path, tmp_path: Path, change: str,
):
    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / "finished"
    task_root.mkdir(parents=True)
    primary, sibling = task_root / "primary", task_root / "sibling"
    git("worktree", "add", "-b", "task/finished", str(primary))
    git("worktree", "add", "--detach", str(sibling))
    malformed = task_root / "malformed"
    if change == "repaired-unverified":
        malformed.mkdir()
        (malformed / ".git").write_text("gitdir: /nonexistent/terminal-worktree\n")
    dirty_file = primary / "unfinished.txt"
    dirty_file.write_text("unfinished work\n")
    inventory = _terminal_worktree_inventory(str(primary), git_repo, None, task_root.name)
    assert inventory is not None and set(inventory) == {str(primary), str(sibling)}

    def remove_with_fence():
        with _checkout_file_lock(tmp_path / "locks" / "finished") as fd:
            assert fd is not None
            return _remove_terminal_task_checkout(
                str(primary), git_repo, None, task_root.name, fd, expected_inventory=inventory,
            )

    assert not remove_with_fence()
    assert sibling.exists()
    dirty_file.unlink()
    if change == "same-path":
        moved = tmp_path / "original-sibling"
        git("worktree", "move", str(sibling), str(moved))
        new_sibling = sibling
    elif change == "repaired-unverified":
        (malformed / ".git").unlink()
        malformed.rmdir()
        new_sibling = malformed
    else:
        if change == "primary-already-removed":
            git("worktree", "remove", str(primary))
            assert _terminal_worktree_inventory(str(primary), git_repo, None, task_root.name) is None
        new_sibling = task_root / "created-after-intent"
    git("worktree", "add", "--detach", str(new_sibling))

    assert remove_with_fence() is (change != "same-path")
    assert new_sibling.exists()
    assert primary.exists() is (change == "same-path")
    if change == "same-path":
        assert moved.exists()
    else:
        assert not sibling.exists()


@pytest.mark.parametrize("probe", ["repository", "sibling"])
@pytest.mark.parametrize("replacement", [False, True])
def test_terminal_inventory_retries_only_original_candidates_after_git_timeout(
    git_repo: Path, tmp_path: Path, replacement: bool, probe: str,
):
    from dispatcher import worktree

    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / "finished"
    task_root.mkdir(parents=True)
    primary, sibling, other = (task_root / name for name in ("primary", "sibling", "other"))
    git("worktree", "add", "-b", "task/finished", str(primary))
    for checkout in (sibling, other):
        git("worktree", "add", "--detach", str(checkout))
    standalone = task_root / "standalone"
    git("init", str(standalone))

    git_output = worktree._review_git_output

    failing_checkout = git_repo if probe == "repository" else sibling

    def timeout_git_probe(checkout, *args):
        if checkout == failing_checkout:
            raise subprocess.TimeoutExpired(["git", *args], timeout=5)
        return git_output(checkout, *args)

    args = (str(primary), git_repo, None, task_root.name)
    with patch.object(worktree, "_review_git_output", side_effect=timeout_git_probe):
        with pytest.raises(worktree._TerminalInventoryInconclusive) as blocked:
            _terminal_worktree_inventory(*args)
        if probe == "sibling":
            assert _terminal_worktree_identity(str(sibling)) is None
            with pytest.raises(worktree._TerminalInventoryInconclusive):
                _terminal_worktree_identity(str(sibling), strict=True)

    candidates = json.loads(json.dumps(blocked.value.candidates))
    assert set(candidates) == {str(path) for path in (primary, sibling, other)}
    if replacement:
        git("worktree", "move", str(sibling), str(tmp_path / "original-sibling"))
    late_checkout = sibling if replacement else task_root / "late"
    git("worktree", "add", "--detach", str(late_checkout))

    inventory = _terminal_worktree_inventory(*args, expected_candidates=candidates)
    if replacement:
        assert inventory is None
        assert primary.exists() and other.exists()
    else:
        assert inventory == candidates
        with _checkout_file_lock(tmp_path / "locks" / "finished") as fd:
            assert fd is not None
            assert _remove_terminal_task_checkout(*args, fd, expected_inventory=inventory)
        assert not any(path.exists() for path in (primary, sibling, other))
    assert late_checkout.exists() and standalone.exists()


def test_terminal_inventory_cannot_pin_an_unreadable_sibling(git_repo: Path):
    from dispatcher import worktree

    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / "finished"
    task_root.mkdir(parents=True)
    primary, sibling = task_root / "primary", task_root / "sibling"
    for checkout in (primary, sibling):
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(checkout)],
            cwd=git_repo, check=True, capture_output=True,
        )

    lstat = Path.lstat

    def unreadable_gitfile(path):
        if path == sibling / ".git":
            raise PermissionError(f"Access denied: {path}")
        return lstat(path)

    with patch.object(Path, "lstat", unreadable_gitfile):
        with pytest.raises(worktree._TerminalInventoryInconclusive) as blocked:
            _terminal_worktree_inventory(str(primary), git_repo, None, task_root.name)
    assert blocked.value.candidates is None


def test_terminal_checkout_identity_ignores_head_but_rejects_same_path_replacement(
    git_repo: Path, tmp_path: Path,
):
    def git(checkout, *args):
        subprocess.run(["git", *args], cwd=checkout, check=True, capture_output=True)

    checkout, moved = tmp_path / "checkout", tmp_path / "moved"
    branch = "task/finished"
    git(git_repo, "worktree", "add", "-b", branch, str(checkout))
    identity = _terminal_worktree_identity(str(checkout))
    assert identity is not None and identity["branch"] == f"refs/heads/{branch}"
    assert json.loads(json.dumps(identity)) == identity

    git(checkout, "commit", "--allow-empty", "-m", "Advance original branch")
    assert _terminal_worktree_identity(str(checkout)) == identity

    git(git_repo, "worktree", "move", str(checkout), str(moved))
    git(moved, "checkout", "--detach")
    git(git_repo, "worktree", "add", str(checkout), branch)
    replacement = _terminal_worktree_identity(str(checkout))
    assert replacement is not None and replacement["branch"] == identity["branch"]
    assert replacement != identity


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
        """
        INSERT INTO tasks (id, title, status, assignee, metadata, blocked_reason, updated_at)
        VALUES ('t2', 'Feature 2', 'running', 'zf-builder', ?, 'Previous block', 1000)
        """,
        (initial_meta,),
    )
    conn.commit()

    cur = conn.cursor()
    with patch.dict(os.environ, {"ZEROFACTORY_MAX_CONFLICT_RETRIES": "3"}):
        _handle_local_merge_conflict(cur, "t2", ["file.py"], now=1001)
        conn.commit()

    row = conn.execute(
        "SELECT status, assignee, metadata, blocked_reason FROM tasks WHERE id = 't2'"
    ).fetchone()
    assert row["status"] == "todo"
    assert row["assignee"] == "zf-orchestrator"
    meta = json.loads(row["metadata"])
    assert meta["conflict_retries"] == 4
    assert meta["triage_phase"] == "recovery"
    diagnosis = "Merge conflict resolution exceeded 3 attempts in: file.py"
    assert meta["failure_summary"] == diagnosis
    assert row["blocked_reason"] is None
    assert "blocked_reason" not in meta
    assert "Moved to todo for zf-orchestrator recovery." in conn.execute(
        "SELECT details FROM task_activity WHERE action = 'pr_conflict_failed' ORDER BY id DESC"
    ).fetchone()[0]
    assert "**todo** for zf-orchestrator recovery." in conn.execute(
        "SELECT body FROM task_comments ORDER BY id DESC"
    ).fetchone()[0]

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
        "SELECT status, assignee, metadata, blocked_reason FROM tasks WHERE id = 't2'"
    ).fetchone()
    assert row2["status"] == "blocked"
    assert row2["assignee"] == "human"
    meta2 = json.loads(row2["metadata"])
    assert meta2["conflict_retries"] == 4
    assert row2["blocked_reason"] == meta2["blocked_reason"] == diagnosis
    assert meta2["blocked_reason_type"] == "stuck"
    assert "Moved to blocked for manual review and resolution." in conn.execute(
        "SELECT details FROM task_activity WHERE action = 'pr_conflict_failed' ORDER BY id DESC"
    ).fetchone()[0]
    assert "**blocked** for manual review and resolution." in conn.execute(
        "SELECT body FROM task_comments ORDER BY id DESC"
    ).fetchone()[0]


@pytest.mark.parametrize(
    ("recovery_count", "status", "assignee", "purpose"),
    [
        (0, "todo", "zf-orchestrator", "for zf-orchestrator recovery"),
        (1, "blocked", "human", "for inspection"),
    ],
)
def test_precommit_cap_records_actual_destination(
    monkeypatch, recovery_count, status, assignee, purpose
):
    monkeypatch.setenv("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "3")
    meta = {"precommit_retries": 3, "orchestrator_recovery_count": recovery_count}
    diagnosis = "Deterministic precommit failed after 3 attempts"
    with closing(sqlite3.connect(":memory:")) as conn:
        _init_tasks_db(conn)
        conn.execute(
            "INSERT INTO tasks (id, status, assignee, metadata, blocked_reason) "
            "VALUES ('precommit', 'running', 'zf-builder', ?, 'Previous failure')",
            (json.dumps(meta),),
        )
        conn.commit()
        _handle_precommit_failure(conn.cursor(), "precommit", "", "Lint failed", 1001)
        state = conn.execute(
            "SELECT status, assignee, blocked_reason FROM tasks"
        ).fetchone()
        assert state == (status, assignee, diagnosis if status == "blocked" else None)
        assert conn.execute(
            "SELECT details FROM task_activity WHERE action = 'precommit_failed'"
        ).fetchone() == (f"{diagnosis}. Moved to {status} {purpose}.",)
        assert f"Moved task to **{status}** {purpose}." in conn.execute(
            "SELECT body FROM task_comments"
        ).fetchone()[0]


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
    _add_repo_rows(
        conn,
        [
            ("b-multi", "primary", str(repo_primary)),
            ("b-multi", "secondary", str(repo_secondary)),
        ],
    )
    conn.execute(
        "INSERT INTO boards (slug, git_url) VALUES ('b-multi', ?)", (str(repo_primary),)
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


def _git_worktree_record(repo: Path, checkout: Path) -> list[str]:
    listing = subprocess.check_output(
        ["git", "worktree", "list", "--porcelain", "-z"], cwd=repo, text=True,
    )
    record, = (
        entry.split("\0") for entry in listing.split("\0\0")
        if entry.startswith("worktree ") and Path(entry.split("\0", 1)[0][len("worktree "):]) == checkout
    )
    return record


def _assert_checkout_add_witness(intent: CheckoutAddIntent, identity: dict[str, str], *, locked: bool):
    checkout = Path(intent.checkout)
    registration = _git_worktree_record(Path(intent.repo), checkout)
    assert [field for field in registration if field == "locked" or field.startswith("locked ")] == (
        [f"locked {intent.nonce}"] if locked else []
    )
    if intent.detached_oid is not None:
        assert "detached" in registration
        assert f"HEAD {intent.detached_oid}" in registration
    assert _terminal_worktree_identity(str(checkout)) == identity
    assert (intent.checkout, intent.common_dir, intent.branch_ref) == (
        identity["workspace"], identity["common_dir"], identity["branch"],
    )
    proof = load_checkout_add(intent)
    assert proof is not None and proof.locked is locked
    assert proof.git_dir == identity["git_dir"]

    def stable_inode(path):
        return f"{os.statvfs(path).f_fsid:x}:{path.stat().st_ino}"

    git_file = checkout / ".git"
    assert intent.directory_id == stable_inode(checkout)
    assert intent.common_dir_id == stable_inode(Path(intent.common_dir))
    assert proof.git_dir_id == stable_inode(Path(proof.git_dir))
    assert proof.git_file_id == f"{stable_inode(git_file)}:{git_file.stat().st_ctime_ns}"
    return proof


def _fenced_git_mutations(run_git):
    # The shared engine uses the same runner for exact registration probes.
    return [
        args[1] for args, _ in run_git.call_args_list
        if args[1][1] not in ("rev-parse", "show-ref")
        and args[1][1:] not in (
            ["symbolic-ref", "HEAD"],
            ["symbolic-ref", "-q", "HEAD"],
            ["config", "--local", "--get", "extensions.refStorage"],
        )
    ]


def _interrupt_after_legacy_parent_mkdir(db_path, task, journal_key, root, identity):
    def interrupt(*_args, **_kwargs):
        assert root.is_dir() and not list(root.iterdir())
        with closing(sqlite3.connect(db_path, timeout=0)) as observer:
            metadata = json.loads(observer.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task,),
            ).fetchone()[0])
            details = json.loads(observer.execute(
                "SELECT details FROM task_activity WHERE id = ?",
                (metadata[journal_key]["id"],),
            ).fetchone()[0])
            assert details["inventory"] == {str(root): identity}
            assert details["legacy_root_retired"] is True
            assert "checkout_add" not in details
        raise InterruptedRefresh

    return patch("dispatcher.worktree.plan_checkout_add", side_effect=interrupt)


@pytest.mark.parametrize("layout", ["multi-repo", "interrupted", "legacy"])
def test_polled_github_conflict_recreates_primary_multi_repo_worktree(
    tmp_path: Path, monkeypatch, initialized_db, git_repo, layout
):
    _assert_polled_github_conflict_recreates_multi_repo_worktree(
        tmp_path, monkeypatch, initialized_db, git_repo, layout,
    )


@pytest.mark.parametrize("replace_sibling", [False, True], ids=["same-sibling", "replaced-sibling"])
def test_unlocked_sibling_replay_preserves_proof_after_transient_git_probe(
    tmp_path: Path, monkeypatch, initialized_db, git_repo, replace_sibling,
):
    _assert_polled_github_conflict_recreates_multi_repo_worktree(
        tmp_path, monkeypatch, initialized_db, git_repo, "unlocked-sibling",
        replace_sibling=replace_sibling,
    )


@pytest.mark.parametrize("inconclusive", [False, True], ids=["inventory", "candidates"])
def test_polled_github_conflict_preserves_sibling_replaced_during_pr_view(
    tmp_path: Path, monkeypatch, initialized_db, git_repo, inconclusive,
):
    _assert_polled_github_conflict_recreates_multi_repo_worktree(
        tmp_path, monkeypatch, initialized_db, git_repo, "replace-during-poll",
        inconclusive=inconclusive,
    )


def _assert_polled_github_conflict_recreates_multi_repo_worktree(
    tmp_path, monkeypatch, initialized_db, git_repo, layout, *, replace_sibling=False,
    inconclusive=False,
):
    from dispatcher.scheduler import _finalize_terminal_done, _poll_pr_and_route_review

    def git(repo, *args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    primary_repo, sibling_repo = git_repo, tmp_path / "sib_repo"
    git(primary_repo, "remote", "add", "origin", str(primary_repo))
    git(tmp_path, "clone", str(primary_repo), str(sibling_repo))
    (sibling_repo / "README.md").write_text("Sibling source")
    git(sibling_repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
        "commit", "--no-gpg-sign", "-am", "Sibling source")
    git(sibling_repo, "remote", "set-url", "origin", str(sibling_repo))

    legacy_checkout = layout == "legacy"
    interrupt_setup = layout == "interrupted"
    interrupt_unlock = layout == "unlocked-sibling"
    fail_sibling_probe = False
    replace_during_poll = False
    sibling_replacement = None
    added_before_interrupt = []
    run = subprocess.run
    unlink_checkout_lock = worktree_provision._unlink_checkout_lock
    worktree_commands = set()
    mutated_checkouts = []

    def run_with_conflicting_pr(cmd, *args, **kwargs):
        nonlocal fail_sibling_probe, sibling_replacement
        if (
            fail_sibling_probe and Path(kwargs.get("cwd") or ".") == sib_dir
            and cmd[:2] == ["git", "rev-parse"] and "--symbolic-full-name" in cmd
        ):
            fail_sibling_probe = False
            raise subprocess.TimeoutExpired(cmd, timeout=5)
        if cmd[:3] == ["gh", "pr", "view"]:
            assert cmd[3] == pr_url
            if replace_during_poll:
                assert not fail_sibling_probe  # Any deferred candidate was pinned before GitHub.
                assert sibling_replacement is None
                for args in (
                    ("move", str(sib_dir), str(sib_dir.with_name("displaced-sibling"))),
                    ("add", "--detach", str(sib_dir)),
                ):
                    run(["git", "worktree", *args], cwd=sibling_repo, check=True, capture_output=True)
                sibling_replacement = _terminal_worktree_identity(str(sib_dir))
            response = {"state": "OPEN", "mergeable": "CONFLICTING", "headRefOid": pr_head, "id": pr_id}
            if observed_url is not None:
                response["url"] = observed_url
            return subprocess.CompletedProcess(cmd, 0, json.dumps(response))
        if cmd[:2] == ["git", "worktree"] and cmd[2] in {"add", "remove"}:
            with closing(sqlite3.connect(db_path, timeout=0)) as observer:
                observer.execute("BEGIN IMMEDIATE")
                assert observer.execute(
                    "SELECT status, blocked_reason FROM tasks WHERE id = ?", (task,)
                ).fetchone() == ("blocked", "Reviewer park")
                assert not observer.execute(
                    "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
                    (task,),
                ).fetchone()
            worktree_commands.add(cmd[2])
            if cmd[2] == "add":
                mutated_checkouts.append(Path(cmd[-2]))
            else:
                mutated_checkouts.append(Path(cmd[-1]))
        adding_sibling = interrupt_setup and cmd[:3] == ["git", "worktree", "add"] and "--detach" in cmd
        result = run(cmd, *args, **kwargs)
        if adding_sibling:
            assert result.returncode == 0
            added_before_interrupt.append(Path(cmd[-2]))
            if len(added_before_interrupt) == 2:
                # Git registered the sibling; Python has not recorded it.
                raise InterruptedRefresh
        return result

    def unlink_with_interruption(intent, proof):
        nonlocal interrupt_unlock
        checkout = Path(intent.checkout)
        unlink_checkout_lock(intent, proof)
        mutated_checkouts.append(checkout)
        if interrupt_unlock and checkout == sib_dir:
            assert not (Path(proof.git_dir) / "locked").exists()
            recovered = load_checkout_add(intent)
            assert recovered == proof and recovered is not None and not recovered.locked
            interrupt_unlock = False
            raise InterruptedRefresh

    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(tmp_path / "workspaces"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")

    board, task = "test-board", "multi-repo"
    branch, neighbor_branch = f"task/{task}", "task/other-task"
    pr_url = "https://github.com/org/repo/pull/1"
    pr_id = "PR_multi_repo"
    task_root = tmp_path / "workspaces" / board / "worktrees" / task
    prim_dir, sib_dir = task_root / "prim", task_root / "sib"
    neighbor = task_root.with_name("other-task")
    neighbor.parent.mkdir(parents=True)
    git(sibling_repo, "worktree", "add", "-b", neighbor_branch, str(neighbor))
    neighbor_file = neighbor / "uncommitted.txt"
    neighbor_file.write_text("other task's checkout")
    db_path = initialized_db

    def assert_repo_layout():
        for checkout, repo, expected_branch in (
            (prim_dir, primary_repo, branch),
            (sib_dir, sibling_repo, ""),
        ):
            common_dir = git(
                checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
            assert Path(common_dir).resolve() == (repo / ".git").resolve()
            assert git(checkout, "branch", "--show-current") == expected_branch
            assert (checkout / "README.md").read_text() == (repo / "README.md").read_text()

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("INSERT INTO boards (slug, created_at, updated_at) VALUES (?, 1, 1)", (board,))
        sibling_aliases = ("sib", "second", "third") if interrupt_setup else ("sib",)
        conn.executemany(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1)",
            [(board, "prim", str(primary_repo))]
            + [(board, alias, str(sibling_repo)) for alias in sibling_aliases],
        )
        metadata = {"blocked_reason": "Reviewer park", "packaged_by": "zf-builder"}
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, repo_alias, board_slug, "
            "pr_url, blocked_reason, metadata, created_at, updated_at) "
            "VALUES (?, 'Multi Repo Task', 'blocked', 'human', 'prim', ?, "
            "?, 'Reviewer park', ?, 1, 1)",
            (task, board, pr_url, json.dumps(metadata)),
        )
        conn.commit()
        cur = conn.cursor()
        tenant = cur.execute("SELECT tenant FROM tasks WHERE id = ?", (task,)).fetchone()["tenant"]
        if legacy_checkout:
            old_primary = task_root
            git(primary_repo, "worktree", "add", "-b", branch, str(old_primary))
        else:
            workspace = setup_worktree(
                cur, task, "Test", "zf-builder", tenant, db_path, board, primary_repo, "prim"
            )
            assert workspace == str(prim_dir)
            assert_repo_layout()
            old_primary = task_root / "old-primary"
            git(primary_repo, "worktree", "move", str(prim_dir), str(old_primary))
        metadata["terminal_pr_cleanup"] = False
        conn.execute(
            "UPDATE tasks SET assignee = 'human', workspace_path = ?, metadata = ? WHERE id = ?",
            (str(old_primary), json.dumps(metadata), task),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', 'move', 'Moved from done to blocked', 999)",
            (task,),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'reviewer', 'blocked', 'Reviewer park', 1000)",
            (task,),
        )
        conn.commit()

        row = cur.execute("SELECT * FROM tasks").fetchone()
        pr_head = git(old_primary, "rev-parse", "HEAD")

        def poll():
            with (
                patch("dispatcher.scheduler.subprocess.run", side_effect=run_with_conflicting_pr),
                patch.object(worktree_provision, "_unlink_checkout_lock", side_effect=unlink_with_interruption),
            ):
                return _poll_pr_and_route_review(
                    conn, cur, row, json.loads(row["metadata"]), str(old_primary),
                    primary_repo, board, tenant, db_path, 1001,
                )

        def checkpoint_after_interrupt():
            saved = cur.execute("SELECT * FROM tasks").fetchone()
            saved_metadata = json.loads(saved["metadata"])
            journal = saved_metadata.pop("pr_conflict_checkout_journal")
            assert (journal["pr_url"], journal["pr_id"]) == (pr_url, pr_id)
            assert dict(saved, metadata=saved_metadata) == dict(row, metadata=json.loads(row["metadata"]))
            return saved, journal["id"]

        def sibling_add_intents(journal_id):
            details = json.loads(cur.execute(
                "SELECT details FROM task_activity WHERE id = ?", (journal_id,),
            ).fetchone()[0])
            return {
                path: CheckoutAddIntent(**intent)
                for path, intent in details["sibling_checkout_adds"].items()
            }

        # Neither an incomplete response nor a response for a different PR
        # may authorize replacement, even with the same head and conflict.
        old_identity = _terminal_worktree_identity(str(old_primary))
        assert old_identity is not None
        for observed_url in (None, "https://github.com/org/repo/pull/2"):
            assert poll()
            assert cur.execute("SELECT * FROM tasks").fetchone() == row
            assert not worktree_commands
            assert _terminal_worktree_identity(str(old_primary)) == old_identity
        observed_url = pr_url

        if layout == "replace-during-poll":
            original_sibling = _terminal_worktree_identity(str(sib_dir))
            assert original_sibling is not None
            replace_during_poll = True
            fail_sibling_probe = inconclusive
            assert poll()
            assert sibling_replacement is not None and sibling_replacement != original_sibling
            assert _terminal_worktree_identity(str(sib_dir)) == sibling_replacement
            assert _terminal_worktree_identity(str(old_primary)) == old_identity
            assert cur.execute("SELECT * FROM tasks").fetchone() == row
            assert not cur.execute(
                "SELECT 1 FROM task_activity WHERE action = 'review_refresh_checkout_captured'",
            ).fetchone()
            assert not worktree_commands
            return

        owned_checkouts = [prim_dir, sib_dir]
        if legacy_checkout:
            with (
                _interrupt_after_legacy_parent_mkdir(
                    db_path, task, "pr_conflict_checkout_journal", task_root, old_identity,
                ),
                pytest.raises(InterruptedRefresh),
            ):
                poll()
            row, _ = checkpoint_after_interrupt()
            assert mutated_checkouts == [task_root]
            task_root.rmdir()
            git(primary_repo, "worktree", "add", "--detach", str(task_root))
            foreign = _terminal_worktree_identity(str(task_root))
            assert foreign is not None and foreign != old_identity
            (task_root / "operator.txt").write_text("uncommitted work")
            assert poll()
            assert cur.execute("SELECT * FROM tasks").fetchone() == row
            assert mutated_checkouts == [task_root]
            assert _terminal_worktree_identity(str(task_root)) == foreign
            assert (task_root / "operator.txt").read_text() == "uncommitted work"
            (task_root / "operator.txt").unlink()
            git(primary_repo, "worktree", "remove", str(task_root))
            task_root.mkdir()
        if interrupt_setup:
            with pytest.raises(InterruptedRefresh):
                poll()
            row, journal_id = checkpoint_after_interrupt()
            assert not old_primary.exists()
            replaced, intact = added_before_interrupt
            resumed_sibling, = {task_root / alias for alias in sibling_aliases} - {intact, replaced}
            assert not resumed_sibling.exists()
            owned_checkouts = [prim_dir, intact, resumed_sibling]
            primary_identity = _terminal_worktree_identity(str(prim_dir))
            intact_identity = _terminal_worktree_identity(str(intact))
            replaced_identity = _terminal_worktree_identity(str(replaced))
            assert primary_identity is not None and primary_identity != old_identity
            assert intact_identity is not None and replaced_identity is not None
            intents = sibling_add_intents(journal_id)
            intact_proof = _assert_checkout_add_witness(intents[str(intact)], intact_identity, locked=True)
            _assert_checkout_add_witness(intents[str(replaced)], replaced_identity, locked=False)
            git(sibling_repo, "worktree", "remove", str(replaced))
            git(sibling_repo, "worktree", "add", "--detach", str(replaced))
            git(sibling_repo, "worktree", "lock", "--reason", intents[str(replaced)].nonce, str(replaced))
            replacement_record = _git_worktree_record(sibling_repo, replaced)
            assert f"locked {intents[str(replaced)].nonce}" in replacement_record
            external_identity = _terminal_worktree_identity(str(replaced))
            assert external_identity is not None and external_identity != replaced_identity
            assert load_checkout_add(intents[str(replaced)]) is None
            interrupt_setup = False
        elif interrupt_unlock:
            with pytest.raises(InterruptedRefresh):
                poll()
            row, journal_id = checkpoint_after_interrupt()
            assert not old_primary.exists()
            primary_identity = _terminal_worktree_identity(str(prim_dir))
            sibling_identity = _terminal_worktree_identity(str(sib_dir))
            assert primary_identity is not None and primary_identity != old_identity
            assert sibling_identity is not None
            sibling_intent = sibling_add_intents(journal_id)[str(sib_dir)]
            sibling_proof = _assert_checkout_add_witness(sibling_intent, sibling_identity, locked=False)
            fail_sibling_probe = True
            assert poll()
            assert not fail_sibling_probe
            assert cur.execute("SELECT * FROM tasks").fetchone() == row
            assert _provisioned_terminal_inventory(cur, task, str(prim_dir)) is None
            assert _assert_checkout_add_witness(sibling_intent, sibling_identity, locked=False) == sibling_proof
            if replace_sibling:
                git(sibling_repo, "worktree", "remove", str(sib_dir))
                git(sibling_repo, "worktree", "add", "--detach", str(sib_dir))
                git(sibling_repo, "worktree", "lock", "--reason", "Operator checkout", str(sib_dir))
                replacement_record = _git_worktree_record(sibling_repo, sib_dir)
                assert "locked Operator checkout" in replacement_record
                replacement_identity = _terminal_worktree_identity(str(sib_dir))
                assert replacement_identity is not None and replacement_identity != sibling_identity
                assert load_checkout_add(sibling_intent) is None
                sibling_identity = replacement_identity
                owned_checkouts = [prim_dir]

        mutated_checkouts.clear()
        handled = poll()
        if layout == "interrupted":
            assert _terminal_worktree_identity(str(prim_dir)) == primary_identity
            assert _assert_checkout_add_witness(intents[str(intact)], intact_identity, locked=False) == intact_proof
            assert _terminal_worktree_identity(str(replaced)) == external_identity
            assert replaced not in mutated_checkouts
            assert _git_worktree_record(sibling_repo, replaced) == replacement_record
        elif layout == "unlocked-sibling":
            assert _terminal_worktree_identity(str(prim_dir)) == primary_identity
            assert _terminal_worktree_identity(str(sib_dir)) == sibling_identity
            if replace_sibling:
                assert sib_dir not in mutated_checkouts
                assert _git_worktree_record(sibling_repo, sib_dir) == replacement_record
            else:
                assert _assert_checkout_add_witness(sibling_intent, sibling_identity, locked=False) == sibling_proof
        assert handled and worktree_commands == {"add", "remove"}
        conn.commit()

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks").fetchone()
        assert (row["status"], row["assignee"], row["blocked_reason"]) == ("todo", "zf-builder", None)
        meta = json.loads(row["metadata"])
        assert meta["conflict_retries"] == 1
        assert "blocked_reason" not in meta
        assert "pr_conflict_checkout_journal" not in meta
        history = conn.execute(
            "SELECT action, actor, details FROM task_activity "
            "WHERE action IN ('blocked', 'pr_conflict') ORDER BY id"
        ).fetchall()
        assert [entry[0] for entry in history] == ["blocked", "pr_conflict"]
        assert tuple(history[0][1:]) == ("reviewer", "Reviewer park")
        assert (row["workspace_path"], row["branch_name"]) == (str(prim_dir), branch)
        assert_repo_layout()
        if not legacy_checkout:
            assert not old_primary.exists()
        assert neighbor_file.read_text() == "other task's checkout"
        assert git(neighbor, "branch", "--show-current") == neighbor_branch

        assert _provisioned_terminal_inventory(conn.cursor(), task, str(prim_dir)) == {
            str(checkout): _terminal_worktree_identity(str(checkout))
            for checkout in owned_checkouts
        }
        unprovisioned = task_root / "operator-sibling"
        git(sibling_repo, "worktree", "add", "--detach", str(unprovisioned))
        with conn:
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task,))
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'move', 'Moved from todo to done', 1002)",
                (task,),
            )
        done = conn.execute("SELECT * FROM tasks").fetchone()
        with patch("dispatcher.stop_task_worker", return_value=True):
            _finalize_terminal_done(conn.cursor(), done, json.loads(done["metadata"]), "prim", 1002)
        assert unprovisioned.is_dir()
        assert conn.execute("SELECT workspace_path FROM tasks").fetchone()[0] is None
        assert all(not checkout.exists() for checkout in owned_checkouts)
        if layout == "interrupted":
            assert _terminal_worktree_identity(str(replaced)) == external_identity
            assert _git_worktree_record(sibling_repo, replaced) == replacement_record
        if replace_sibling:
            assert _terminal_worktree_identity(str(sib_dir)) == sibling_identity
            assert _git_worktree_record(sibling_repo, sib_dir) == replacement_record


@pytest.mark.parametrize("mergeable", ["MERGEABLE", "CONFLICTING"])
@pytest.mark.parametrize(("dirty", "sibling_state"), [
    (None, "valid"), ("primary", "valid"), ("sibling", "valid"),
    (None, "dangling"), ("sibling", "dangling"), (None, "probe-error"),
    (None, "probe-replaced"), (None, "probe-recovered"), (None, "probe-unpinned"),
    (None, "empty-git-dir"), (None, "separate-git-dir"), (None, "invalid-primary"),
    (None, "unrelated-existing-primary"), (None, "wrong-source-branch"),
    (None, "locked-removal"),
    (None, "pre-merge-replacement"), (None, "owner-change"), (None, "journal-lost"),
    (None, "malformed-feedback"),
])
def test_review_handoff_fences_owner_and_preserves_dirty_checkout(
    initialized_db, git_repo, monkeypatch, caplog, mergeable, dirty, sibling_state,
):
    comment_count, fence_present = _assert_review_handoff(
        initialized_db, git_repo, monkeypatch, caplog, mergeable, dirty, sibling_state,
    )
    assert comment_count == 1 and not fence_present


@pytest.mark.parametrize("blocker", [
    "none", "unknown-ignored", "tracked", "tracked-in-cache", "untracked",
    "dirty-sibling", "--assume-unchanged", "--skip-worktree", "stop-unconfirmed",
    "head-changed-during-stop", "pr-changed-during-stop", "head-changed-during-preflight",
    "partial-archive",
])
def test_review_handoff_retains_known_ignored_artifacts(
    initialized_db, git_repo, monkeypatch, caplog, blocker,
):
    comment_count, fence_present = _assert_review_handoff(
        initialized_db, git_repo, monkeypatch, caplog, "MERGEABLE", None, "valid",
        artifact_blocker=blocker,
    )
    assert comment_count == 1 and not fence_present


def _assert_review_handoff(
    initialized_db, git_repo, monkeypatch, caplog, mergeable, dirty, sibling_state,
    *, artifact_blocker=None,
):
    from dashboard.db import prune_old_activity
    from dispatcher import worktree
    from dispatcher.scheduler import _poll_pr_and_route_review, _recover_review_checkout_fence

    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    task = "feedback"
    branch = f"task/{task}"
    pr_url = "https://github.com/org/repo/pull/1"
    subprocess.run(
        ["git", "remote", "add", "origin", (
            "https://github.com/org/repo.git"
            if sibling_state == "unrelated-existing-primary" else str(git_repo)
        )],
        cwd=git_repo, check=True, capture_output=True,
    )
    if sibling_state == "unrelated-existing-primary":
        subprocess.run(
            ["git", "config", "protocol.https.allow", "never"],
            cwd=git_repo, check=True, capture_output=True,
        )
    board_slug = None
    if artifact_blocker is not None:
        board_slug = "artifact-board"
        workspaces = git_repo.parent / "workspaces"
        monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspaces))
        board_workspace = workspaces / board_slug
        archive_root = board_workspace / "review-refresh-artifacts"
        root = board_workspace / "worktrees" / task
        (git_repo / ".gitignore").write_text(
            ".pytest_cache/\n.ruff_cache/\n__pycache__/\nnode_modules/\n.env\n",
            encoding="utf-8",
        )
        for args in [("add", ".gitignore"), ("commit", "-m", "Ignore local artifacts")]:
            subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)
        if artifact_blocker == "tracked-in-cache":
            tracked_cache_file = Path(".pytest_cache/pinned.txt")
            tracked_cache_contents = b"committed in the pinned PR head\n"
            (git_repo / tracked_cache_file).parent.mkdir()
            (git_repo / tracked_cache_file).write_bytes(tracked_cache_contents)
            for args in [
                ("add", "-f", str(tracked_cache_file)),
                ("commit", "-m", "Track a file in the ignored cache"),
            ]:
                subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)
    else:
        root = git_repo.with_name(f"{git_repo.name}-worktrees") / task
    old_primary, sibling = root / "old-primary", root / "sibling"
    root.mkdir(parents=True)
    for checkout, options in [(old_primary, ["-b", branch]), (sibling, ["--detach"])]:
        subprocess.run(
            ["git", "worktree", "add", *options, str(checkout), "HEAD"],
            cwd=git_repo, check=True, capture_output=True,
        )
    other_sibling = root / "other-sibling"
    if sibling_state == "locked-removal":
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(other_sibling), "HEAD"],
            cwd=git_repo, check=True, capture_output=True,
        )
        original_inventory = {
            str(path): _terminal_worktree_identity(str(path))
            for path in (old_primary, sibling, other_sibling)
        }
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=old_primary, text=True).strip()
    if artifact_blocker is not None:
        artifact_paths = (
            ".pytest_cache/v/cache/lastfailed",
            ".ruff_cache/0.16.9/cache",
            "src/pkg/__pycache__/fixture.pyc",
            "node_modules/example/index.js",
        )
        artifacts = {path: f"retained {path}\n".encode() for path in artifact_paths}
        contents = {old_primary / path: data for path, data in artifacts.items()}
        blocker_path = {
            "unknown-ignored": old_primary / ".env",
            "tracked": old_primary / "README.md",
            "untracked": old_primary / "operator.txt",
            "dirty-sibling": sibling / "operator.txt",
            "--assume-unchanged": sibling / "README.md",
            "--skip-worktree": sibling / "README.md",
        }.get(artifact_blocker)
        if blocker_path is not None:
            contents[blocker_path] = b"operator work\n"
        for path, data in contents.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if artifact_blocker in {"--assume-unchanged", "--skip-worktree"}:
            subprocess.run(
                ["git", "update-index", artifact_blocker, "README.md"],
                cwd=sibling, check=True, capture_output=True,
            )
            assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=sibling)
        if artifact_blocker == "tracked-in-cache":
            contents[old_primary / tracked_cache_file] = tracked_cache_contents
            assert not subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=old_primary,
            )
        original_identity = _terminal_worktree_identity(str(old_primary))
        assert original_identity is not None
    if dirty is not None:
        dirty_file = (old_primary if dirty == "primary" else sibling) / "uncommitted.txt"
        dirty_file.write_text("reviewer's local work")
    if sibling_state == "dangling":
        malformed = root / "malformed"
        malformed.mkdir()
        pointer = "gitdir: ../missing-git-dir\n"
        (malformed / ".git").write_text(pointer)
        (malformed / "local.txt").write_text("keep the unverified checkout")
    elif sibling_state in {"empty-git-dir", "invalid-primary"}:
        malformed = old_primary if sibling_state == "invalid-primary" else root / "malformed"
        malformed.mkdir(exist_ok=True)
        (root / "empty-git-dir").mkdir()
        pointer = "gitdir: ../empty-git-dir\n"
        (malformed / ".git").write_text(pointer)
        (malformed / "local.txt").write_text("keep the unverified checkout")
    elif sibling_state == "separate-git-dir":
        malformed = root / "standalone"
        subprocess.run(
            ["git", "clone", "--separate-git-dir", str(root / "standalone-git-dir"),
             str(git_repo), str(malformed)],
            cwd=git_repo, check=True, capture_output=True,
        )
        pointer = (malformed / ".git").read_text()
        assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=malformed)
        independent_readme = (malformed / "README.md").read_text()
    elif sibling_state == "wrong-source-branch":
        subprocess.run(
            ["git", "switch", "-c", "operator-branch"],
            cwd=old_primary, check=True, capture_output=True,
        )
    workspace_path = (
        str(root / "missing-primary") if sibling_state == "unrelated-existing-primary" else str(old_primary)
    )
    unsupported_source = sibling_state in {"unrelated-existing-primary", "wrong-source-branch"}
    retained_identity = _terminal_worktree_identity(str(old_primary)) if unsupported_source else None

    feedback = {
        "comment_id": "review-1", "type": "review", "author": "zf-reviewer",
        "state": "CHANGES_REQUESTED", "body": "Please add focused regression coverage.",
    }
    mergeability = "UNKNOWN"
    remote_head, remote_id = head, "pinned-pr"
    actual_run = subprocess.run
    removals = []
    probe_fails = sibling_state in {"probe-error", "probe-replaced", "probe-recovered"}
    scan_fails = sibling_state == "probe-unpinned"
    read_candidate = worktree._terminal_worktree_candidate

    def observe_candidate(checkout):
        if scan_fails and checkout == sibling:
            raise PermissionError(checkout)
        return read_candidate(checkout)

    if probe_fails or scan_fails:
        initial_candidates = {
            str(path): _terminal_worktree_identity(str(path)) for path in (old_primary, sibling)
        }

    def observe_git(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "state": "OPEN", "url": pr_url, "mergeable": mergeability,
                "reviewDecision": "CHANGES_REQUESTED", "headRefOid": remote_head, "id": remote_id,
            }))
        if (
            probe_fails and kwargs.get("cwd") == sibling
            and cmd[:2] == ["git", "rev-parse"] and "--show-toplevel" in cmd
        ):
            raise subprocess.CalledProcessError(128, cmd, stderr="fatal: failed to read Git config")
        if cmd[:2] == ["git", "worktree"] and cmd[2] in {"add", "remove"}:
            if os.name == "nt":
                assert kwargs["startupinfo"].lpAttributeList["handle_list"]
            else:
                assert len(kwargs["pass_fds"]) == 1
            with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                assert not observer.execute(
                    "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
                    (task,),
                ).fetchone()
            with closing(sqlite3.connect(initialized_db, timeout=0)) as operator, operator:
                operator.execute("BEGIN IMMEDIATE")
                with pytest.raises(sqlite3.IntegrityError, match="checkout refresh in progress"):
                    operator.execute("UPDATE tasks SET assignee = 'human' WHERE id = ?", (task,))
                operator.execute(
                    "UPDATE tasks SET title = 'Unrelated write committed' WHERE id = 'other'"
                )
                operator.commit()
                assert not _recover_review_checkout_fence(operator, task, initialized_db)
            if cmd[2] == "remove":
                assert "--force" not in cmd
                removals.append(Path(cmd[3]))
                if sibling_state == "locked-removal" and len(removals) == 2:
                    with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                        captured = observer.execute(
                            "SELECT details FROM task_activity WHERE task_id = ? "
                            "AND action = 'review_refresh_checkout_captured'",
                            (task,),
                        ).fetchone()
                        assert json.loads(captured[0])["inventory"] == original_inventory
                    actual_run(
                        ["git", "worktree", "lock", cmd[3]], cwd=git_repo,
                        check=True, capture_output=True,
                    )
        return actual_run(cmd, *args, **kwargs)

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        if board_slug is not None:
            conn.execute(
                "INSERT INTO boards (slug, created_at, updated_at) VALUES (?, 1, 1)", (board_slug,),
            )
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, pr_url, workspace_path, "
            "workspace_kind, branch_name, tenant, metadata, created_at, updated_at) "
            "VALUES (?, 'Feature', 'blocked', 'zf-reviewer', ?, ?, 'dir', ?, ?, "
            "'{\"packaged_by\": \"zf-builder\", \"terminal_pr_cleanup\": false}', 1, 1)",
            (task, pr_url, workspace_path, branch, str(git_repo)),
        )
        if board_slug is not None:
            conn.execute("UPDATE tasks SET board_slug = ? WHERE id = ?", (board_slug, task))
        if sibling_state == "malformed-feedback":
            conn.execute(
                "UPDATE tasks SET metadata = json_set(metadata, '$.conflict_review_feedback', 1) "
                "WHERE id = ?", (task,),
            )
        conn.execute(
            "INSERT INTO tasks (id, title, status, created_at, updated_at) "
            "VALUES ('other', 'Unrelated', 'todo', 1, 1)"
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', 'move', 'Moved from done to blocked', 1)",
            (task,),
        )
        conn.commit()
        now = int(time.time())

        def poll(offset):
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
            assert _poll_pr_and_route_review(
                conn, cursor, row, json.loads(row["metadata"]),
                row["workspace_path"], git_repo, board_slug=board_slug, tenant=row["tenant"],
                db_path=initialized_db, now=now + offset,
            )
            conn.commit()

        with (
            patch.object(worktree, "_terminal_worktree_candidate", side_effect=observe_candidate),
            patch("dispatcher.scheduler.subprocess.run", side_effect=observe_git),
            patch("dispatcher.fetch_pr_review_comments", return_value=[feedback]),
            patch("dispatcher.stop_task_worker", return_value=True) as stop_worker,
        ):
            poll(2)
            accepted = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
            pending = json.loads(accepted["metadata"])["pending_review_builder_route"]
            assert pending["round"] == 1
            journal_id = pending["checkout_journal_id"]
            journal = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
            assert journal is not None
            replacement_path = old_primary
            if sibling_state in {"pre-merge-replacement", "owner-change", "journal-lost"}:
                original = json.loads(journal["details"])["inventory"][str(old_primary)]
                actual_run(
                    ["git", "worktree", "remove", str(old_primary)],
                    cwd=git_repo, check=True, capture_output=True,
                )
                if sibling_state == "owner-change":
                    replacement_path = root / "replacement-primary"
                    with conn:
                        conn.execute(
                            "UPDATE tasks SET workspace_path = ?, repo_alias = 'replacement' WHERE id = ?",
                            (str(replacement_path), task),
                        )
                actual_run(
                    ["git", "worktree", "add", str(replacement_path), branch],
                    cwd=git_repo, check=True, capture_output=True,
                )
                replacement_identity = _terminal_worktree_identity(str(replacement_path))
                assert replacement_identity is not None and replacement_identity != original
                if sibling_state == "journal-lost":
                    with conn:
                        conn.execute("DELETE FROM task_activity WHERE id = ?", (journal_id,))
            mergeability = mergeable
            if artifact_blocker == "stop-unconfirmed":
                stop_worker.reset_mock(return_value=True)
                stop_worker.return_value = False
            if artifact_blocker == "head-changed-during-preflight":
                sibling_identity = _terminal_worktree_identity(str(sibling))
                assert sibling_identity is not None
                index_safe = worktree._review_checkout_index_safe

                def advance_head(checkout, roots):
                    nonlocal remote_head
                    safe = index_safe(checkout, roots)
                    if checkout == sibling and safe:
                        remote_head = "f" * 40
                    return safe

                with patch.object(worktree, "_review_checkout_index_safe", side_effect=advance_head):
                    poll(3)
                assert remote_head != head
                assert _terminal_worktree_identity(str(sibling)) == sibling_identity
                assert not archive_root.exists()
            if artifact_blocker in {"head-changed-during-stop", "pr-changed-during-stop"}:
                def stop_and_change_pr(*args, **kwargs):
                    nonlocal remote_head, remote_id
                    if artifact_blocker == "head-changed-during-stop":
                        remote_head = "f" * 40
                    else:
                        remote_id = "replacement-pr"
                    return True

                stop_worker.reset_mock()
                stop_worker.side_effect = stop_and_change_pr
            if artifact_blocker == "partial-archive":
                rename = os.rename

                def fail_second_rename(src, dst, **kwargs):
                    if src == b".ruff_cache":
                        raise OSError("injected archive failure")
                    return rename(src, dst, **kwargs)

                with patch.object(worktree.os, "rename", side_effect=fail_second_rename):
                    poll(3)
                assert conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone() == accepted
                assert not removals
                (first_batch,) = archive_root.iterdir()
                first_path = artifact_paths[0]
                assert (first_batch / first_path).read_bytes() == artifacts[first_path]
                assert not (old_primary / first_path).exists()
                assert all((old_primary / path).read_bytes() == artifacts[path] for path in artifact_paths[1:])
                poll(4)
                retried = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                assert retried is not None
                assert json.loads(retried["details"])["inventory"] == json.loads(journal["details"])["inventory"]
            elif artifact_blocker != "head-changed-during-preflight":
                poll(3)
            if artifact_blocker in {"stop-unconfirmed", "head-changed-during-stop", "pr-changed-during-stop"}:
                stop_worker.assert_called_once()
            if sibling_state in {"pre-merge-replacement", "owner-change", "journal-lost"}:
                poll(4)  # A repeated standing verdict must not reacquire ownership.
                assert _terminal_worktree_identity(str(replacement_path)) == replacement_identity
            if sibling_state == "locked-removal":
                vacated, locked = removals
                assert {vacated, locked} == {sibling, other_sibling}
                assert not vacated.exists() and locked.exists() and old_primary.exists()
                parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
                assert json.loads(parked["metadata"])["pending_review_builder_route"]["round"] == 1
                for args in [("add", "--detach", str(vacated)), ("unlock", str(locked))]:
                    actual_run(["git", "worktree", *args], cwd=git_repo, check=True, capture_output=True)
                replacement = _terminal_worktree_identity(str(vacated))
                assert replacement is not None and replacement != original_inventory[str(vacated)]
                with conn:
                    conn.execute("UPDATE task_activity SET created_at = 0 WHERE id = ?", (journal_id,))
                    prune_old_activity(conn, retention_days=1, vacuum=False)
                retained = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                assert json.loads(retained["details"])["inventory"] == original_inventory
                poll(4)
                assert conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone() == parked
                assert removals == [vacated, locked]
                assert _terminal_worktree_identity(str(vacated)) == replacement
                assert _terminal_worktree_identity(str(locked)) == original_inventory[str(locked)]
                actual_run(
                    ["git", "worktree", "remove", str(vacated)], cwd=git_repo,
                    check=True, capture_output=True,
                )
                poll(5)
                assert removals == [vacated, locked, locked, old_primary]
                with conn:
                    prune_old_activity(conn, retention_days=1, vacuum=False)
                assert not conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
            if sibling_state.startswith("probe-"):
                journal = conn.execute(
                    "SELECT id, details FROM task_activity WHERE task_id = ? "
                    "AND action = 'review_refresh_checkout_captured'",
                    (task,),
                ).fetchone()
                parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
                source = json.loads(journal["details"])
                assert not removals
                assert json.loads(parked["metadata"])["pending_review_builder_route"]["round"] == 1
                if scan_fails:
                    assert source["capture_lost"] is True and "candidates" not in source
                else:
                    assert source["candidates"] == initial_candidates and "inventory" not in source
                if sibling_state in {"probe-replaced", "probe-recovered", "probe-unpinned"}:
                    probe_fails = scan_fails = False
                    late = sibling if sibling_state == "probe-replaced" else root / "late"
                    if late == sibling:
                        actual_run(
                            ["git", "worktree", "move", str(sibling), str(root.parent / "original-sibling")],
                            cwd=git_repo, check=True, capture_output=True,
                        )
                    actual_run(
                        ["git", "worktree", "add", "--detach", str(late)], cwd=git_repo,
                        check=True, capture_output=True,
                    )
                    late_identity = _terminal_worktree_identity(str(late))
                    assert late_identity is not None and late_identity != initial_candidates.get(str(late))
                    poll(4)
                    assert _terminal_worktree_identity(str(late)) == late_identity
                    source = json.loads(conn.execute(
                        "SELECT details FROM task_activity WHERE id = ?", (journal["id"],),
                    ).fetchone()[0])
                    if sibling_state == "probe-recovered":
                        assert removals == [sibling, old_primary]
                        assert source["inventory"] == initial_candidates
                        intent = CheckoutAddIntent(**source["checkout_add"])
                        assert intent.checkout == str(root / git_repo.name)
                        fresh = _terminal_worktree_identity(intent.checkout)
                        assert fresh is not None and fresh != initial_candidates[str(old_primary)]
                        _assert_checkout_add_witness(intent, fresh, locked=False)
                    else:
                        assert not removals
                        assert source["capture_lost"] is True
                        assert conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone() == parked

        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
        metadata = json.loads(row["metadata"])
        comment_count = conn.execute(
            "SELECT count(*) FROM task_comments WHERE task_id = ? AND body LIKE ?",
            (task, "%Please add focused regression coverage.%"),
        ).fetchone()[0]
        fence_present = conn.execute("SELECT 1 FROM zf_checkout_fences").fetchone() is not None
        if sibling_state in {"dangling", "empty-git-dir", "separate-git-dir", "invalid-primary"}:
            assert (malformed / ".git").read_text() == pointer
            if sibling_state == "separate-git-dir":
                assert (malformed / "README.md").read_text() == independent_readme
            else:
                assert (malformed / "local.txt").read_text() == "keep the unverified checkout"
        proof = conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
            (task,),
        ).fetchall()
        if artifact_blocker not in {None, "none", "partial-archive"}:
            assert row == accepted
            assert not proof and not removals
            assert _terminal_worktree_identity(str(old_primary)) == original_identity
            assert {path: path.read_bytes() for path in contents} == contents
            assert not list(archive_root.glob("*"))
        elif sibling_state in {"pre-merge-replacement", "owner-change", "journal-lost"}:
            assert not proof and not removals
            assert sibling.is_dir() and row["workspace_path"] == str(replacement_path)
            assert (row["status"], row["assignee"]) == ("blocked", "zf-reviewer")
            if sibling_state == "pre-merge-replacement":
                assert metadata["pending_review_builder_route"]["checkout_journal_id"] == journal_id
            else:
                assert "pending_review_builder_route" not in metadata
                assert metadata["operator_pr_hold"] is True
                assert metadata["terminal_pr_cleanup"] is False
        elif dirty is not None or unsupported_source or sibling_state in {
            "probe-error", "probe-replaced", "probe-unpinned", "invalid-primary",
        }:
            assert not proof
            assert not removals
            assert old_primary.is_dir() and sibling.is_dir()
            if dirty is not None:
                assert dirty_file.read_text() == "reviewer's local work"
            assert (row["status"], row["assignee"]) == ("blocked", "zf-reviewer")
            assert metadata["pending_review_builder_route"]["round"] == 1
            if unsupported_source:
                assert retained_identity is not None
                assert _terminal_worktree_identity(str(old_primary)) == retained_identity
                assert row["workspace_path"] == workspace_path
                expected = (
                    "no source or refresh proof"
                    if sibling_state == "unrelated-existing-primary" else "unexpected branch"
                )
                assert expected in caplog.text
        else:
            assert set(removals) == (
                {old_primary, sibling, other_sibling} if sibling_state == "locked-removal"
                else {old_primary, sibling}
            )
            assert all(not checkout.exists() for checkout in set(removals))
            assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
            assert Path(row["workspace_path"]).is_dir()
            assert "pending_review_builder_route" not in metadata
            if artifact_blocker in {"none", "partial-archive"}:
                archives = list(archive_root.iterdir())
                assert len(archives) == (2 if artifact_blocker == "partial-archive" else 1)
                assert all(not archive.resolve().is_relative_to(root.parent.resolve()) for archive in archives)
                assert {
                    path: (archive / path).read_bytes()
                    for archive in archives for path in artifacts if (archive / path).is_file()
                } == artifacts
                assert sum((archive / path).is_file() for archive in archives for path in artifacts) == len(artifacts)
                assert not subprocess.check_output(
                    ["git", "status", "--porcelain", "--ignored", "--untracked-files=all"],
                    cwd=row["workspace_path"],
                )
            if sibling_state == "malformed-feedback":
                if mergeable == "CONFLICTING":
                    assert metadata["conflict_review_feedback"]["decision"] == "CHANGES_REQUESTED"
                else:
                    assert "conflict_review_feedback" not in metadata
            assert len(proof) == 1
            assert json.loads(proof[0][0]) == {
                row["workspace_path"]: _terminal_worktree_identity(row["workspace_path"]),
            }
            assert conn.execute(
                "SELECT title FROM tasks WHERE id = 'other'"
            ).fetchone()[0] == "Unrelated write committed"
        conn.execute("UPDATE tasks SET assignee = 'human' WHERE id = ?", (task,))
        conn.commit()
        return comment_count, fence_present


@pytest.mark.parametrize("layout", [
    "legacy", "absent", "historical", "replaced", "same-path-replaced", "new-verdict",
    "source-candidates",
    "post-add-absent", "post-add-legacy", "post-add-canonical", "post-add-replaced",
    "post-add-retained", "post-add-journal-lost",
    "post-fast-forward", "post-clean-merge", "pre-clean-marker", "post-merge-unrelated-head",
    "pre-merge-launch", "pre-merge-launch-dirty", "pre-merge-launch-replaced",
])
def test_clean_fix_refresh_resumes_only_the_accepted_checkout(
    initialized_db: Path, git_repo: Path, monkeypatch, layout: str,
):
    from dashboard.db import prune_old_activity
    from dispatcher import worktree
    from dispatcher import review_cap_arbitration as arb
    from dispatcher.scheduler import _finalize_terminal_done, _poll_pr_and_route_review

    def git(checkout, *args):
        return subprocess.check_output(["git", *args], cwd=checkout, text=True).strip()

    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    task, branch = "clean-fix", "task/clean-fix"
    root = git_repo.with_name(f"{git_repo.name}-worktrees") / task
    replacement = root / git_repo.name
    interrupted_add = layout.startswith("post-add-")
    before_merge_launch = layout.startswith("pre-merge-launch")
    interrupted_merge = layout in {
        "post-fast-forward", "post-clean-merge", "pre-clean-marker", "post-merge-unrelated-head",
    } or before_merge_launch
    interrupted_refresh = interrupted_add or interrupted_merge
    legacy = layout in {
        "legacy", "replaced", "new-verdict", "post-add-legacy", "source-candidates",
    } or interrupted_merge
    canonical = layout in {"same-path-replaced", "post-add-canonical", "post-add-replaced"}
    saved_path = str(root) if legacy else str(replacement) if canonical else None
    root.parent.mkdir()
    git(git_repo, "remote", "add", "origin", str(git_repo))
    if legacy:
        git(git_repo, "worktree", "add", "-b", branch, str(root))
        if layout != "post-fast-forward":
            git(root, "commit", "--allow-empty", "-m", "Task edit")
        git(git_repo, "commit", "--allow-empty", "-m", "Advance base independently")
    elif canonical or layout == "historical":
        root.mkdir()
        git(git_repo, "worktree", "add", "-b", branch, str(replacement))
    else:
        git(git_repo, "branch", branch)
    original_identity = _terminal_worktree_identity(saved_path) if saved_path else None
    if layout == "source-candidates":
        with patch.object(
            worktree, "_confirm_terminal_worktree_candidate",
            side_effect=subprocess.TimeoutExpired(["git", "rev-parse"], timeout=5),
        ):
            source = worktree._capture_review_refresh_source(saved_path, git_repo, None, task)
        assert source == {"workspace": saved_path, "candidates": {saved_path: original_identity}}
    else:
        source = worktree._capture_review_refresh_source(saved_path, git_repo, None, task)
    head = git(git_repo, "rev-parse", branch)
    pr_url, pr_id = "https://github.com/org/repo/pull/1", "PR_accepted"
    checkpoint = {
        "status": arb.STATUS_FIX_REQUESTED,
        "request_key": "accepted-request",
        "request_head": head,
        "request_pr_url": pr_url,
        "request_row_pr_url": pr_url,
        "decision_pr_url": pr_url,
        "decision_pr_id": pr_id,
        "decision_head": head,
        "decision_comment_id": "accepted-verdict",
        "decision_builder": "zf-builder",
        "decision_checkout_source": source,
    }
    metadata = {
        "review_cap_reached": True,
        "terminal_pr_cleanup": False,
        arb.STATE_KEY: checkpoint,
    }
    actual_run = subprocess.run
    failed_read = False
    interrupted = False
    add_intent = None
    original_write_marker = worktree._write_review_refresh_marker

    def observe_marker(git_dir, marker):
        nonlocal interrupted
        if (
            layout == "pre-clean-marker" and not interrupted and "base" not in marker
            and git(replacement, "rev-parse", "HEAD") != head
        ):
            assert marker["inventory"] == {str(replacement): _terminal_worktree_identity(str(replacement))}
            assert not (git_dir / "MERGE_HEAD").exists()
            interrupted = True
            raise InterruptedRefresh
        original_write_marker(git_dir, marker)
        if before_merge_launch and not interrupted and "base" in marker:
            assert git(replacement, "rev-parse", "HEAD") == head
            assert not (git_dir / "MERGE_HEAD").exists()
            interrupted = True
            raise InterruptedRefresh

    def observe_pr(cmd, *args, **kwargs):
        nonlocal add_intent, failed_read, interrupted
        if not failed_read and cmd[:4] == ["git", "worktree", "remove", saved_path]:
            with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                captured = observer.execute(
                    "SELECT id, details FROM task_activity WHERE task_id = ? "
                    "AND action = 'review_fix_checkout_captured'",
                    (task,),
                ).fetchone()
                assert captured is not None
                task_meta = json.loads(observer.execute(
                    "SELECT metadata FROM tasks WHERE id = ?", (task,),
                ).fetchone()[0])
                assert task_meta["review_fix_checkout_journal"]["id"] == captured[0]
                assert json.loads(captured[1])["inventory"] == {saved_path: original_identity}
        if interrupted_add and not interrupted and cmd[:3] == ["git", "worktree", "add"]:
            with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                event = observer.execute(
                    "SELECT details FROM task_activity WHERE task_id = ? "
                    "AND action = 'review_fix_checkout_captured'",
                    (task,),
                ).fetchone()
                details = json.loads(event[0])
                assert details["inventory"] == ({saved_path: original_identity} if saved_path else {})
                add_intent = CheckoutAddIntent(**details["checkout_add"])
                assert add_intent.checkout == cmd[cmd.index("--") + 1] == str(replacement)
                assert add_intent.nonce == cmd[cmd.index("--reason") + 1]
            assert actual_run(cmd, *args, **kwargs).returncode == 0
            interrupted = True
            raise InterruptedRefresh
        if (
            interrupted_merge and layout != "pre-clean-marker" and not interrupted
            and not before_merge_launch
            and cmd[:2] == ["git", "merge"] and Path(kwargs["cwd"]) == replacement
        ):
            result = actual_run(cmd, *args, **kwargs)
            assert result.returncode == 0
            interrupted = True
            raise InterruptedRefresh
        if cmd[:3] != ["gh", "pr", "view"]:
            return actual_run(cmd, *args, **kwargs)
        if (
            not failed_read and not interrupted_refresh and layout != "historical"
            and (replacement / ".git").is_file()
            and _terminal_worktree_identity(str(replacement)) != original_identity
        ):
            with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                assert observer.execute(
                    "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task,),
                ).fetchone()
                assert observer.execute(
                    "SELECT workspace_path FROM tasks WHERE id = ?", (task,),
                ).fetchone()[0] == saved_path
            failed_read = True
            return subprocess.CompletedProcess(cmd, 1, "", "temporary PR read failure")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "state": "OPEN", "url": pr_url, "id": pr_id, "headRefOid": head,
            "mergeable": "MERGEABLE", "reviewDecision": "CHANGES_REQUESTED",
        }))

    with (
        closing(sqlite3.connect(initialized_db)) as conn,
        patch("dispatcher.scheduler.subprocess.run", side_effect=observe_pr),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch.object(worktree, "_run_fenced_checkout_git", wraps=worktree._run_fenced_checkout_git) as writes,
        patch.object(
            worktree_provision, "_unlink_checkout_lock", wraps=worktree_provision._unlink_checkout_lock,
        ) as unlocks,
        patch.object(worktree, "_write_review_refresh_marker", side_effect=observe_marker),
    ):
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, workspace_path, "
                "workspace_kind, branch_name, metadata, created_at, updated_at) "
                "VALUES (?, 'Feature', 'blocked', 'human', ?, ?, 'dir', ?, ?, 1, 1)",
                (task, pr_url, saved_path, branch, json.dumps(metadata)),
            )
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'review_park_cleanup_retired', NULL, 1)",
                (task,),
            )

        def task_row():
            return conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()

        def poll(now):
            row = task_row()
            assert _poll_pr_and_route_review(
                conn, conn.cursor(), row, json.loads(row["metadata"]),
                saved_path, git_repo, None, None, initialized_db, now,
            )

        original = task_row()
        if layout == "legacy":
            with (
                _interrupt_after_legacy_parent_mkdir(
                    initialized_db, task, "review_fix_checkout_journal", root, original_identity,
                ),
                pytest.raises(InterruptedRefresh),
            ):
                poll(2)
            assert [cmd[1:3] for cmd in _fenced_git_mutations(writes)] == [["worktree", "remove"]]
            parked = task_row()
            root.rmdir()
            actual_run(
                ["git", "worktree", "add", "--detach", str(root)],
                cwd=git_repo, check=True, capture_output=True,
            )
            foreign = _terminal_worktree_identity(str(root))
            assert foreign is not None and foreign != original_identity
            (root / "operator.txt").write_text("uncommitted work")
            writes.reset_mock()
            poll(2)
            assert task_row() == parked
            assert not _fenced_git_mutations(writes)
            assert _terminal_worktree_identity(str(root)) == foreign
            assert (root / "operator.txt").read_text() == "uncommitted work"
            (root / "operator.txt").unlink()
            actual_run(
                ["git", "worktree", "remove", str(root)],
                cwd=git_repo, check=True, capture_output=True,
            )
            root.mkdir()
        if interrupted_refresh:
            with pytest.raises(InterruptedRefresh):
                poll(2)
            assert interrupted
        else:
            poll(2)
        assert failed_read == (layout != "historical" and not interrupted_refresh)
        checkpointed = dict(task_row())
        accepted_metadata = json.loads(checkpointed.pop("metadata"))
        journal_id = accepted_metadata.pop("review_fix_checkout_journal")["id"]
        assert accepted_metadata == metadata
        assert checkpointed == {key: original[key] for key in original.keys() if key != "metadata"}
        assert not conn.execute("SELECT 1 FROM zf_checkout_fences").fetchone()
        assert not conn.execute(
            "SELECT 1 FROM task_activity WHERE action = 'worktree_provisioned'"
        ).fetchone()
        identity = _terminal_worktree_identity(str(replacement))
        assert identity is not None
        if layout != "historical":
            assert identity != original_identity
        assert not (Path(identity["git_dir"]) / "MERGE_HEAD").exists()
        assert git(replacement, "status", "--porcelain") == ""
        git_dir = Path(identity["git_dir"])
        if interrupted_add:
            assert add_intent is not None
            add_proof = _assert_checkout_add_witness(add_intent, identity, locked=True)
            assert not (git_dir / worktree._REVIEW_REFRESH_MARKER).exists()
            with conn:
                conn.execute("UPDATE task_activity SET created_at = 0 WHERE id = ?", (journal_id,))
                prune_old_activity(conn, retention_days=1, vacuum=False)
                assert conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                if layout == "post-add-journal-lost":
                    conn.execute("DELETE FROM task_activity WHERE id = ?", (journal_id,))
        if interrupted_merge:
            journal = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
            add_intent = CheckoutAddIntent(**json.loads(journal[0])["checkout_add"])
            _assert_checkout_add_witness(add_intent, identity, locked=False)
            marker = json.loads((git_dir / worktree._REVIEW_REFRESH_MARKER).read_text())
            assert marker["head"] == head
            assert marker["base"] == git(git_repo, "rev-parse", "main")
            assert marker["inventory"] == {str(replacement): identity}
            if layout == "post-merge-unrelated-head":
                git(replacement, "commit", "--allow-empty", "-m", "Unrelated operator commit")
            completed_head = git(replacement, "rev-parse", "HEAD")
            if before_merge_launch:
                assert completed_head == head
                git(git_repo, "commit", "--allow-empty", "-m", "Advance base after checkpoint")
                assert git(git_repo, "rev-parse", "main") != marker["base"]
                if layout == "pre-merge-launch-dirty":
                    (replacement / "operator.txt").write_text("uncommitted work")
            else:
                assert completed_head != head
        if legacy:
            assert not (root / ".git").exists()
        replace_checkout = layout in {
            "replaced", "same-path-replaced", "post-add-replaced", "pre-merge-launch-replaced",
        }
        if replace_checkout:
            if interrupted_add:
                git(git_repo, "worktree", "unlock", str(replacement))
            git(git_repo, "worktree", "remove", str(replacement))
            git(git_repo, "worktree", "add", str(replacement), branch)
            if interrupted_add:
                # Even Git's original nonce cannot attest to a different directory.
                git(git_repo, "worktree", "lock", "--reason", add_intent.nonce, str(replacement))
            replacement_record = _git_worktree_record(git_repo, replacement)
            if add_intent is not None:
                assert load_checkout_add(add_intent) is None
            recreated = _terminal_worktree_identity(str(replacement))
            assert recreated is not None and recreated != identity
            identity = recreated
            if before_merge_launch:
                # A copied intent does not authorize a different incarnation.
                (Path(recreated["git_dir"]) / worktree._REVIEW_REFRESH_MARKER).write_text(
                    json.dumps(marker),
                )
        if layout == "new-verdict":
            checkpoint["decision_comment_id"] = "different-verdict"
            with conn:
                saved_meta = json.loads(task_row()["metadata"])
                saved_meta[arb.STATE_KEY] = checkpoint
                conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(saved_meta), task))

        sentinel = root / "keep.txt"
        sentinel.write_text("not owned by the checkout")
        parked = task_row()
        writes.reset_mock()
        unlocks.reset_mock()
        poll(3)
        mutations = _fenced_git_mutations(writes)
        if interrupted_add and not replace_checkout and layout != "post-add-journal-lost":
            actions = [cmd[1:3] for cmd in mutations]
            unlocks.assert_called_once_with(add_intent, add_proof)
            assert ["worktree", "add"] not in actions
            assert ["worktree", "remove"] not in actions
            assert _assert_checkout_add_witness(add_intent, identity, locked=False) == add_proof
            assert not (git_dir / "locked").exists()
        elif layout == "pre-merge-launch":
            unlocks.assert_not_called()
            assert len(mutations) == 1 and mutations[0][:3] == ["git", "merge", marker["base"]]
        else:
            unlocks.assert_not_called()
            assert not mutations
            if layout == "post-add-journal-lost":
                assert _assert_checkout_add_witness(add_intent, identity, locked=True) == add_proof
        if replace_checkout:
            assert _git_worktree_record(git_repo, replacement) == replacement_record
        assert sentinel.read_text() == "not owned by the checkout"
        assert _terminal_worktree_identity(str(replacement)) == identity
        row = task_row()
        proof = _provisioned_terminal_inventory(conn.cursor(), task, str(replacement))
        if replace_checkout or layout in {
            "historical", "new-verdict", "post-merge-unrelated-head", "pre-merge-launch-dirty",
            "post-add-journal-lost",
        }:
            assert row == parked
            assert proof is None
            if interrupted_merge:
                assert git(replacement, "rev-parse", "HEAD") == completed_head
            if layout == "pre-merge-launch-dirty":
                assert (replacement / "operator.txt").read_text() == "uncommitted work"
        else:
            assert (row["status"], row["assignee"], row["workspace_path"]) == (
                "todo", "zf-builder", str(replacement),
            )
            assert "decision_builder" not in arb.state_of(json.loads(row["metadata"]))
            assert "review_fix_checkout_journal" not in json.loads(row["metadata"])
            if interrupted_add:
                with conn:
                    prune_old_activity(conn, retention_days=1, vacuum=False)
                assert not conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
            assert proof == {str(replacement): identity}
            if interrupted_merge and not before_merge_launch:
                assert git(replacement, "rev-parse", "HEAD") == completed_head
            if layout == "post-fast-forward":
                assert completed_head == git(git_repo, "rev-parse", "main")
            elif legacy:
                assert git(replacement, "rev-parse", "HEAD^1") == head
                expected_base = marker["base"] if before_merge_launch else git(git_repo, "rev-parse", "main")
                assert git(replacement, "rev-parse", "HEAD^2") == expected_base
            if layout == "absent":
                with conn:
                    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task,))
                    conn.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                        "VALUES (?, 'user', 'move', 'Moved from todo to done', 4)",
                        (task,),
                    )
                done = task_row()
                _finalize_terminal_done(conn.cursor(), done, json.loads(done["metadata"]), None, 4)
                assert task_row()["workspace_path"] is None
                assert not replacement.exists()
                assert sentinel.read_text() == "not owned by the checkout"


class InterruptedRefresh(BaseException):
    """Simulate dispatcher death during a checkout refresh."""


@pytest.mark.parametrize(
    "state",
    [
        "owned", "owned-legacy", "owned-repaired", "owned-spec-edit", "unowned",
        "wrong-base", "wrong-head", "wrong-branch", "wrong-pr", "wrong-pr-head",
        "owned-feedback", "different-feedback", "unknown-feedback-head",
    ],
)
def test_conflict_refresh_only_resumes_its_own_git_merge(
    initialized_db: Path, git_repo: Path, monkeypatch, state: str,
):
    from dashboard.db import prune_old_activity
    from dispatcher import worktree
    from dispatcher.scheduler import (
        _recover_review_checkout_fence,
        _review_builder_route_source,
        _review_checkout_fence,
        _review_poll_snapshot,
    )

    def git(checkout, *args):
        return subprocess.check_output(["git", *args], cwd=checkout, text=True).strip()

    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    task, branch = "resume", "task/resume"
    task_root = git_repo.with_name(f"{git_repo.name}-worktrees") / task
    replacement = task_root / git_repo.name
    pr_url = "https://github.com/org/repo/pull/1"
    workspace = {
        "owned-legacy": task_root, "owned-repaired": task_root / "old-layout",
    }.get(state, replacement)
    workspace.parent.mkdir(parents=True)
    git(git_repo, "remote", "add", "origin", str(git_repo))
    git(git_repo, "worktree", "add", "-b", branch, str(workspace))
    (workspace / "README.md").write_text("task edit\n")
    git(workspace, "commit", "-am", "Task edit")
    (git_repo / "README.md").write_text("base edit\n")
    git(git_repo, "commit", "-am", "Base edit")
    source_identity = _terminal_worktree_identity(str(workspace))
    assert source_identity is not None

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, pr_url, workspace_path, "
            "workspace_kind, branch_name, metadata, created_at, updated_at) "
            "VALUES (?, 'Feature', 'blocked', 'zf-reviewer', ?, ?, 'dir', ?, "
            "'{\"terminal_pr_cleanup\": false}', 1, 1)",
            (task, pr_url, str(workspace), branch),
        )
        conn.commit()

        pr_head = git(workspace, "rev-parse", "HEAD") if state == "wrong-pr-head" else None
        pending = None
        if state in {"owned-feedback", "different-feedback", "unknown-feedback-head"}:
            pr_head = git(workspace, "rev-parse", "HEAD")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
            pending = {
                "source": _review_builder_route_source(row),
                "repo_path": str(git_repo.resolve()),
                "builder": "zf-builder",
                "head": pr_head,
                "round": 1,
                "detail": "Changes requested",
                "verdict": {
                    "pr_url": pr_url,
                    "decision": "CHANGES_REQUESTED",
                    "approval_id": "previous-approval",
                },
            }
            with conn:
                owner = worktree._review_refresh_owner(
                    row, initialized_db, None, None, pending["builder"],
                    worktree._review_feedback_refresh_intent(pending),
                )
                pending["checkout_journal_id"], _ = worktree._record_review_refresh_source(
                    conn.cursor(), task, owner,
                    worktree._capture_review_refresh_source(str(workspace), git_repo, None, task),
                    fix=False,
                )
                conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (
                    json.dumps({"pending_review_builder_route": pending, "terminal_pr_cleanup": False}), task,
                ))

        def handle(now):
            polled_source = (
                worktree._capture_review_refresh_source(str(workspace), git_repo, None, task)
                if state == "wrong-pr-head" else None
            )
            _handle_pr_conflict_from_github(
                conn.cursor(), task, "Feature", str(workspace), git_repo, None, initialized_db, None, now,
                pr_url=pr_url if pending is not None else None, pr_head=pr_head,
                expected_source=polled_source,
            )

        def manual_conflict():
            assert subprocess.run(
                ["git", "merge", "--no-edit", "main"],
                cwd=replacement, capture_output=True,
            ).returncode == 1

        run_fenced = worktree._run_fenced_checkout_git
        commands = []

        def interrupt_after_merge(fd, cmd, **kwargs):
            commands.append(cmd[:2])
            result = run_fenced(fd, cmd, **kwargs)
            if cmd[:2] == ["git", "merge"]:
                assert result.returncode == 1
                raise InterruptedRefresh
            return result

        with patch("dispatcher.stop_task_worker", return_value=True):
            if state == "unowned":
                manual_conflict()
            else:
                with (
                    patch.object(worktree, "_run_fenced_checkout_git", side_effect=interrupt_after_merge),
                    pytest.raises(InterruptedRefresh),
                ):
                    if pending is None:
                        handle(2)
                    else:
                        # The earlier MERGEABLE poll checkpointed feedback and
                        # started the normal review checkout refresh.
                        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
                        with _review_checkout_fence(
                            conn, task, initialized_db, _review_poll_snapshot(row),
                        ) as fd:
                            assert fd is not None
                            worktree._refresh_review_checkout(
                                conn.cursor(), row, git_repo, str(workspace), None,
                                initialized_db, None, pending["builder"], fd,
                                intent=worktree._review_feedback_refresh_intent(pending),
                                provisioned={},
                            )
                # The context manager unwinds in this process. Restore the
                # committed fence row a dead dispatcher would leave behind.
                with conn:
                    conn.execute("INSERT INTO zf_checkout_fences (task_id) VALUES (?)", (task,))
                assert commands.count(["git", "merge"]) == 1
            if state == "owned-feedback":
                journal_id = pending["checkout_journal_id"]
                with conn:
                    conn.execute("UPDATE task_activity SET created_at = 0 WHERE id = ?", (journal_id,))
                    prune_old_activity(conn, retention_days=1, vacuum=False)
                event = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                details = json.loads(event["details"])
                assert details["inventory"] == {str(workspace): source_identity}
                fresh = _terminal_worktree_identity(str(replacement))
                assert fresh is not None and fresh != source_identity
                _assert_checkout_add_witness(CheckoutAddIntent(**details["checkout_add"]), fresh, locked=False)
            assert not conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
                (task,),
            ).fetchone()

            assert git(replacement, "diff", "--name-only", "--diff-filter=U") == "README.md"
            if state == "wrong-base":
                git(replacement, "merge", "--abort")
                git(git_repo, "commit", "--allow-empty", "-m", "Different base")
                manual_conflict()
            elif state == "wrong-head":
                git(replacement, "update-ref", f"refs/heads/{branch}", "HEAD^")
            elif state == "wrong-branch":
                git(replacement, "branch", "operator-branch")
                git(replacement, "symbolic-ref", "HEAD", "refs/heads/operator-branch")
            elif state == "wrong-pr":
                # Recover the abandoned fence before changing the PR. The
                # interrupted merge still belongs to PR 1 on this checkout.
                assert _recover_review_checkout_fence(conn, task, initialized_db)
                with conn:
                    conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (
                        "https://github.example/org/repo/pull/2", task,
                    ))
            elif state in {"owned-spec-edit", "wrong-pr-head"}:
                assert _recover_review_checkout_fence(conn, task, initialized_db)
                with conn:
                    conn.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps({
                            "specification": "Clarified acceptance criteria",
                            "terminal_pr_cleanup": False,
                        }), task),
                    )
                if state == "wrong-pr-head":
                    # The live PR advanced without this conflicted local
                    # checkout moving. Its old merge is not the new intent.
                    pr_head = git(git_repo, "rev-parse", "HEAD")
            elif state == "different-feedback":
                assert _recover_review_checkout_fence(conn, task, initialized_db)
                pending["verdict"]["approval_id"] = "other-approval"
                with conn:
                    conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (
                        json.dumps({
                            "pending_review_builder_route": pending, "terminal_pr_cleanup": False,
                        }), task,
                    ))
            elif state == "unknown-feedback-head":
                pr_head = None

            merge_head = git(replacement, "rev-parse", "MERGE_HEAD")
            (replacement / "README.md").write_text("operator's partial resolution\n")
            (replacement / "notes.txt").write_text("do not discard\n")
            if state == "owned-legacy":
                git(replacement, "add", "README.md")

            def recover_with_cycle():
                from dispatcher.scheduler import run_dispatch_cycle

                assert not workspace.exists()
                assert conn.execute(
                    "SELECT workspace_path FROM tasks WHERE id = ?", (task,),
                ).fetchone()[0] == str(workspace)
                real_run = subprocess.run
                polled = []

                def observe_poll(cmd, *args, **kwargs):
                    if cmd[:3] == ["gh", "pr", "view"]:
                        # Discovery must commit the new path before calling GitHub.
                        polled.append(conn.execute(
                            "SELECT workspace_path FROM tasks WHERE id = ?", (task,),
                        ).fetchone()[0])
                        assert not conn.execute("SELECT 1 FROM zf_checkout_fences").fetchone()
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({
                            "state": "OPEN", "url": pr_url, "mergeable": "CONFLICTING",
                        }))
                    assert cmd[0] != "gh", cmd
                    return real_run(cmd, *args, **kwargs)

                monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
                with (
                    patch("dispatcher.scheduler.subprocess.run", side_effect=observe_poll),
                    patch("dispatcher.resolve_task_repo_path", return_value=git_repo),
                    patch("dispatcher.reap_active_workers", return_value=0),
                    patch("dispatcher.reap_active_scanners"),
                    patch("dispatcher.fetch_pr_review_comments", return_value=[]),
                ):
                    assert run_dispatch_cycle(initialized_db)["ok"] is True
                assert polled == [str(replacement)]

            with patch.object(worktree, "_run_fenced_checkout_git", wraps=run_fenced) as git_writes:
                if state == "owned-repaired":
                    recover_with_cycle()
                else:
                    handle(3)
            assert not _fenced_git_mutations(git_writes)

        assert git(replacement, "rev-parse", "MERGE_HEAD") == merge_head
        unresolved = git(replacement, "diff", "--name-only", "--diff-filter=U")
        assert unresolved == ("" if state == "owned-legacy" else "README.md")
        assert (replacement / "README.md").read_text() == "operator's partial resolution\n"
        assert (replacement / "notes.txt").read_text() == "do not discard\n"
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
        assert not conn.execute("SELECT 1 FROM zf_checkout_fences").fetchall()
        proof = conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
            (task,),
        ).fetchone()
        if state.startswith("owned"):
            assert (row["status"], row["assignee"], row["workspace_path"]) == (
                "todo", "zf-builder", str(replacement),
            )
            assert json.loads(row["metadata"])["conflict_retries"] == 1
            assert proof is not None and json.loads(proof[0]) == {
                str(replacement): _terminal_worktree_identity(str(replacement)),
            }
            if state == "owned-spec-edit":
                assert json.loads(row["metadata"])["specification"] == "Clarified acceptance criteria"
            if state == "owned-feedback":
                metadata = json.loads(row["metadata"])
                assert not metadata.get("pending_review_builder_route")
                assert metadata["last_reviewed_commit"] == pr_head
                assert metadata["conflict_review_feedback"] == pending["verdict"]
                assert conn.execute(
                    "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'changes_requested'",
                    (task,),
                ).fetchone()[0] == 1
        else:
            assert proof is None
            assert (row["status"], row["assignee"], row["workspace_path"]) == (
                "blocked", "zf-reviewer", str(workspace),
            )
            assert "conflict_retries" not in json.loads(row["metadata"] or "{}")
            if pending is not None:
                assert json.loads(row["metadata"])["pending_review_builder_route"] == pending
            if state == "wrong-pr":
                assert row["pr_url"] == "https://github.example/org/repo/pull/2"


def test_review_checkout_fence_recovers_only_abandoned_record(tmp_path: Path):
    from dispatcher.scheduler import (
        _recover_review_checkout_fence,
        _review_checkout_fence,
        _review_poll_snapshot,
    )

    db_path = tmp_path / "tasks.db"
    with closing(sqlite3.connect(db_path)) as conn, closing(sqlite3.connect(db_path)) as observer:
        conn.row_factory = sqlite3.Row
        _init_tasks_db(conn)
        conn.execute("INSERT INTO tasks (id, assignee) VALUES ('task', 'zf-reviewer')")
        conn.commit()
        snapshot = _review_poll_snapshot(conn.execute("SELECT * FROM tasks").fetchone())
        with _review_checkout_fence(conn, "task", db_path, snapshot) as fd:
            assert fd is not None
            assert not _recover_review_checkout_fence(observer, "task", db_path)
        assert not observer.execute("SELECT 1 FROM zf_checkout_fences").fetchone()

        # Recreate the committed state left by an interrupted holder, with
        # no dispatcher or Git process retaining its file lock.
        with conn:
            conn.execute("INSERT INTO zf_checkout_fences VALUES ('task')")
        assert _recover_review_checkout_fence(observer, "task", db_path)
        with observer:
            observer.execute("UPDATE tasks SET assignee = 'human' WHERE id = 'task'")


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX inherited file descriptors")
def test_review_checkout_git_child_retains_task_lock(tmp_path: Path):
    from dispatcher.worktree import _run_fenced_checkout_git

    lock_path = tmp_path / "locks" / "task"
    children = []

    def launch(command, **kwargs):
        children.append(subprocess.Popen(command, stdin=subprocess.PIPE, **kwargs))

    try:
        with _checkout_file_lock(lock_path) as fd:
            assert fd is not None
            with patch("dispatcher.worktree.subprocess.run", side_effect=launch):
                _run_fenced_checkout_git(fd, [
                    sys.executable, "-c",
                    "import os, sys; os.fstat(int(sys.argv[1])); sys.stdin.buffer.read(1)",
                    str(fd),
                ])
        with _checkout_file_lock(lock_path) as contender:
            assert contender is None
    finally:
        for child in children:
            try:
                child.communicate(b"x", timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
            assert child.returncode == 0
    with _checkout_file_lock(lock_path) as contender:
        assert contender is not None


def test_setup_worktree_multi_repo_side_by_side(tmp_path: Path, git_repo: Path):
    """Provision the primary checkout and a detached sibling side by side."""
    sibling_repo = tmp_path / "sib_repo"
    subprocess.run(
        ["git", "clone", str(git_repo), str(sibling_repo)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(git_repo)], cwd=git_repo, check=True
    )

    with closing(sqlite3.connect(tmp_path / "tasks.db")) as conn:
        conn.row_factory = sqlite3.Row
        _init_tasks_db(conn)
        _add_repo_rows(
            conn,
            [
                ("test-board", "prim", str(git_repo)),
                ("test-board", "sib", str(sibling_repo)),
            ],
        )
        conn.execute(
            "INSERT INTO boards (slug, git_url, target_branch) VALUES ('test-board', ?, 'main')",
            (str(git_repo),),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, assignee, board_slug, repo_alias) "
            "VALUES ('t-101', 'Multi Repo Task', 'zf-builder', 'test-board', 'prim')"
        )
        conn.commit()
        real_run = subprocess.run

        def interrupt_sibling(command, **kwargs):
            if command[:4] == ["git", "worktree", "add", "--detach"]:
                raise _CheckoutSetupInterrupted
            return real_run(command, **kwargs)

        def setup():
            return _setup_worktree_for_test(
                conn.cursor(), tmp_path, "t-101", None, "test-board", "prim"
            )

        with (
            patch("dispatcher.worktree.Path.home", return_value=tmp_path / "home"),
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
        ):
            with (
                patch("dispatcher.worktree.subprocess.run", side_effect=interrupt_sibling),
                pytest.raises(_CheckoutSetupInterrupted),
            ):
                setup()
            workspace, raw = conn.execute(
                "SELECT workspace_path, metadata FROM tasks WHERE id = 't-101'"
            ).fetchone()
            assert json.loads(raw)["pending_checkout_add"]["phase"] == "published"
            assert not _checkout_git_lock(Path(workspace)).exists()
            assert not (Path(workspace).parent / "sib").exists()

            with patch("dispatcher.worktree.subprocess.run", wraps=real_run) as run:
                ws_path = setup()
            assert ws_path == workspace
            assert _checkout_mutations(run) == ["add"]  # Only the sibling is added.
            raw = conn.execute("SELECT metadata FROM tasks WHERE id = 't-101'").fetchone()[0]
            assert "pending_checkout_add" not in json.loads(raw)

        assert ws_path is not None
        primary = Path(ws_path)
        assert primary.is_dir()
        assert (primary.parent.name, primary.name) == ("t-101", "prim")
        sibling = primary.with_name("sib")
        assert (sibling / "README.md").is_file()
        assert not subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=sibling
        ).strip()

        _remove_worktree(ws_path, git_repo, task_root=primary.parent)
        assert not primary.exists()
        assert not sibling.exists()


def test_setup_worktree_timeout_configured():
    """Ensure worktree add timeout constant is set to 30 seconds."""
    from dispatcher.config import _WORKTREE_ADD_TIMEOUT

    assert _WORKTREE_ADD_TIMEOUT >= 30


def test_setup_worktree_cleans_empty_task_root_on_sync_failure(
    primary_checkout: tuple[Path, Callable[[], str | None]],
):
    checkout, setup = primary_checkout
    checkout.parent.mkdir(parents=True)
    with patch("dispatcher.worktree._d") as dispatcher_module:
        dispatcher_module.return_value.sync_repo_main.side_effect = (
            subprocess.CalledProcessError(1, ["git", "fetch"])
        )
        dispatcher_module.return_value.VALID_PROFILES = ("zf-builder",)
        assert setup() is None
        dispatcher_module.return_value.sync_repo_main.assert_called_once()
    assert not checkout.parent.exists()


def test_find_checked_out_worktree(git_repo: Path, tmp_path: Path):
    """Ensure _find_checked_out_worktree parses git porcelain worktree output."""
    from dispatcher.worktree import _find_checked_out_worktree

    wt = tmp_path / "wt1"
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "task/t-1"], cwd=git_repo, check=True
    )

    found = _find_checked_out_worktree(git_repo, "task/t-1")
    assert found == wt
    assert _find_checked_out_worktree(git_repo, "nonexistent") is None


@pytest.mark.parametrize("persist", [True, False])
def test_setup_worktree_reuses_existing_checked_out_worktree(
    tmp_path: Path, git_repo: Path, persist
):
    """When a branch is already checked out at another path (e.g. repo.name vs repo_alias), setup_worktree reuses it."""
    from dispatcher.worktree import setup_worktree

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    _add_repo_rows(conn, [("test-board", "different_alias", None)])
    conn.execute(
        "INSERT INTO tasks (id, assignee, skills, board_slug, repo_alias) "
        "VALUES ('t-exist', 'unassigned', '[\"previous\"]', 'test-board', 'different_alias')"
    )
    conn.commit()

    subprocess.run(["git", "remote", "add", "origin", str(git_repo)], cwd=git_repo, check=True)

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
    # Use the repository name rather than the configured alias.
    existing_dir = task_root / git_repo.name
    subprocess.run(
        ["git", "worktree", "add", str(existing_dir), "-b", "task/t-exist"],
        cwd=git_repo,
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
            assignee="unassigned",
            tenant=None,
            db_path=tmp_path / "dummy.db",
            board_slug="test-board",
            repo_path=git_repo,
            repo_alias="different_alias",
            persist=persist,
        )
        assert ws_path == str(existing_dir)
        fields = conn.execute(
            "SELECT assignee, skills, workspace_kind, workspace_path, branch_name FROM tasks"
        ).fetchone()
        if persist:
            assert tuple(fields) == ("zf-builder", "[]", "dir", ws_path, "task/t-exist")
        else:
            assert not conn.in_transaction
            assert tuple(fields) == ("unassigned", '["previous"]', None, None, None)


class _CheckoutSetupInterrupted(BaseException):
    """Leave durable state behind without taking the normal error path."""


@pytest.fixture
def primary_checkout(
    tmp_path: Path, git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Callable[[], str | None]]:
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    # Exercise real linked-worktree metadata without a network remote.
    subprocess.run(
        ["git", "remote", "add", "origin", str(git_repo)], cwd=git_repo, check=True
    )
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as conn, conn:
        _init_tasks_db(conn)
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, updated_at) "
            "VALUES ('t-provision', 'Test', 'todo', 'zf-builder', '{}', 1000)"
        )

    def setup() -> str | None:
        # Every call, including a restart, has a fresh connection. Closing it
        # after the injected interruption cannot commit the interrupted call.
        with closing(sqlite3.connect(tmp_path / "tasks.db")) as conn:
            conn.row_factory = sqlite3.Row
            task = conn.execute(
                "SELECT * FROM tasks WHERE id = 't-provision'"
            ).fetchone()
            return _setup_worktree_for_test(
                conn.cursor(), tmp_path, "t-provision", git_repo, expected_task=task
            )

    checkout = (
        git_repo.parent / f"{git_repo.name}-worktrees" / "t-provision" / git_repo.name
    )
    return checkout.resolve(), setup


def _primary_checkout_row(tmp_path: Path) -> tuple:
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as conn:
        return conn.execute(
            "SELECT workspace_kind, workspace_path, branch_name, metadata "
            "FROM tasks WHERE id = 't-provision'"
        ).fetchone()


@pytest.mark.parametrize("repo_alias", [None, "primary"])
@pytest.mark.parametrize("change", ["unlink", "retarget"])
@pytest.mark.usefixtures("primary_checkout")
def test_primary_checkout_rejects_repository_link_changed_at_claim(
    tmp_path: Path,
    change: str,
    git_repo: Path,
    repo_alias: str | None,
):
    from dispatcher import worktree

    db_path = tmp_path / "tasks.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        _add_repo_rows(conn, [("test-board", "primary", str(git_repo))])
        conn.execute(
            "UPDATE tasks SET board_slug = 'test-board', repo_alias = ?",
            (repo_alias,),
        )

    commit = worktree._commit_checkout_owner

    def change_before_claim(*args, **kwargs):
        assert kwargs.get("claim_repository") is not None
        with closing(sqlite3.connect(db_path, timeout=0)) as other, other:
            if change == "unlink":
                other.execute("DELETE FROM board_repositories WHERE repo_alias = 'primary'")
            else:
                other.execute(
                    "UPDATE board_repositories SET target_branch = 'changed' "
                    "WHERE repo_alias = 'primary'"
                )
        return commit(*args, **kwargs)

    with (
        closing(sqlite3.connect(db_path)) as conn,
        patch("dispatcher.worktree.Path.home", return_value=tmp_path),
        patch.object(worktree, "_commit_checkout_owner", side_effect=change_before_claim) as claim,
        patch("dispatcher.sync_repo_main") as sync,
        patch.object(worktree, "_run_fenced_checkout_git") as git,
    ):
        conn.row_factory = sqlite3.Row
        selected = conn.execute("SELECT * FROM tasks").fetchone()
        assert setup_worktree(
            conn.cursor(), "t-provision", "Test", "zf-builder", None, db_path,
            board_slug="test-board", repo_path=git_repo, repo_alias=repo_alias,
            expected_task=selected,
        ) is None
    claim.assert_called_once()
    sync.assert_not_called()
    git.assert_not_called()
    assert _primary_checkout_row(tmp_path) == (None, None, None, "{}")


def _retire_primary_checkout(tmp_path: Path, repo: Path, checkout: Path) -> dict:
    old = checkout.stat()
    fact = {
        "path": str(checkout),
        "pr_url": "https://github.com/example/repo/pull/42",
        "revision": [old.st_dev, old.st_ino, old.st_ctime_ns],
        "recovery": True,
    }
    subprocess.run(["git", "worktree", "remove", str(checkout)], cwd=repo, check=True)
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as conn, conn:
        conn.execute(
            "UPDATE tasks SET pr_url = ?, metadata = ? WHERE id = 't-provision'",
            (fact["pr_url"], json.dumps({"review_cap_checkout": fact})),
        )
    return fact


@pytest.mark.parametrize("replace_retired", [False, True])
def test_primary_checkout_restarts_after_materializing_destination(
    tmp_path: Path,
    git_repo: Path,
    primary_checkout: tuple[Path, Callable[[], str | None]],
    replace_retired: bool,
):
    from dispatcher import worktree

    checkout, setup = primary_checkout
    retired = None
    published = ("dir", str(checkout), "task/t-provision")
    if replace_retired:
        assert setup() == str(checkout)
        retired = _retire_primary_checkout(tmp_path, git_repo, checkout)
    materialize = worktree.materialize_checkout_add

    def interrupt_materialize(plan):
        materialize(plan)
        raise _CheckoutSetupInterrupted

    with (
        patch.object(worktree, "materialize_checkout_add", side_effect=interrupt_materialize),
        pytest.raises(_CheckoutSetupInterrupted),
    ):
        setup()
    before = _primary_checkout_row(tmp_path)
    assert before[:3] == (published if replace_retired else (None,) * 3)
    before_meta = json.loads(before[3])
    pending = before_meta["pending_checkout_add"]
    assert pending["phase"] == "preparing"
    if retired is not None:
        assert before_meta["review_cap_checkout"] == retired
        assert pending["review_cap_checkout"] == retired
        assert pending["purpose"] == "fresh_checkout"
    assert not list(checkout.iterdir())
    original_stat = checkout.stat()

    assert setup() == str(checkout)
    assert os.path.samestat(original_stat, checkout.stat())
    after = _primary_checkout_row(tmp_path)
    assert after[:3] == published
    assert json.loads(after[3]) == {}


def _checkout_git_lock(checkout: Path) -> Path:
    gitdir = (checkout / ".git").read_text(encoding="utf-8").strip()
    assert gitdir.startswith("gitdir: ")
    return checkout / gitdir.removeprefix("gitdir: ") / "locked"


def _checkout_mutations(run: MagicMock) -> list[str]:
    return [
        call.args[0][2]
        for call in run.call_args_list
        if call.args[0][:2] == ["git", "worktree"] and call.args[0][2] != "list"
    ]


@pytest.mark.skipif(
    not worktree_provision.supports_durable_checkout_add(), reason="needs durable Git add",
)
def test_pr_conflict_resumes_parent_checkout_without_refresh(
    initialized_db: Path, git_repo: Path, monkeypatch: pytest.MonkeyPatch,
):
    from dispatcher.worktree import _checkout_metadata_digest, _checkout_owner

    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    task_id, branch = "conflict-cutover", "task/conflict-cutover"
    checkout = git_repo.with_name(f"{git_repo.name}-worktrees") / task_id / git_repo.name
    checkout.parent.mkdir(parents=True)
    subprocess.run(["git", "remote", "add", "origin", str(git_repo)], cwd=git_repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=git_repo, text=True).strip()
    plan = worktree_provision.plan_checkout_add(
        git_repo, checkout, f"refs/heads/{branch}", "zerofactory:conflict-cutover",
        new_branch_from=head,
    )
    meta = {"conflict_retries": 1, "packaged_by": "zf-builder", "terminal_pr_cleanup": False}
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, metadata, created_at, updated_at) "
                "VALUES (?, 'Feature', 'blocked', 'human', 'https://example.test/pr/4', ?, 1, 1)",
                (task_id, json.dumps(meta)),
            )
            owner, _, _ = _checkout_owner(conn.cursor(), task_id, guarded=True)
            meta["pending_checkout_add"] = {
                "owner": owner, "phase": "preparing", "purpose": "pr_conflict",
                "metadata_digest": _checkout_metadata_digest(meta), "plan": asdict(plan),
            }
            conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id))
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        with (
            patch("dispatcher.worktree._refresh_review_checkout") as refresh,
            patch("dispatcher.stop_task_worker") as stop,
            patch("dispatcher.worktree.subprocess.run", wraps=subprocess.run) as git,
        ):
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, row["title"], None, git_repo, row["tenant"], initialized_db,
                row["board_slug"], 1001, expected_task=row,
            )
        refresh.assert_not_called()
        stop.assert_not_called()
        assert _checkout_mutations(git) == ["add"]
        final = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert (final["status"], final["assignee"], final["workspace_path"]) == (
            "todo", "zf-builder", str(checkout),
        )
        final_meta = json.loads(final["metadata"])
        assert "pending_checkout_add" not in final_meta
        assert final_meta["conflict_retries"] == 2
        proof, = conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = 'worktree_provisioned'",
            (task_id,),
        )
        assert json.loads(proof[0]) == {str(checkout): _terminal_worktree_identity(str(checkout))}
        assert not _checkout_git_lock(checkout).exists()


@pytest.mark.parametrize("boundary", ["after-add", "before-unlock", "cap-after-add"])
def test_primary_checkout_restarts_exact_publication(
    tmp_path: Path,
    git_repo: Path,
    primary_checkout: tuple[Path, Callable[[], str | None]],
    boundary: str,
    monkeypatch: pytest.MonkeyPatch,
):
    checkout, setup = primary_checkout
    real_run = subprocess.run
    published = ("dir", str(checkout), "task/t-provision")
    old_workspace = (None,) * 3
    retired = None
    if boundary == "cap-after-add":
        assert setup() == str(checkout)
        retired = _retire_primary_checkout(tmp_path, git_repo, checkout)
        old_workspace = published

    def interrupt(command, **kwargs):
        result = real_run(command, **kwargs)
        if boundary.endswith("after-add") and command[:3] == ["git", "worktree", "add"]:
            raise _CheckoutSetupInterrupted
        return result

    def interrupt_unlock(*args, **kwargs):
        raise _CheckoutSetupInterrupted

    with (
        patch("dispatcher.worktree.subprocess.run", side_effect=interrupt) as run,
        monkeypatch.context() as scoped,
    ):
        if boundary == "before-unlock":
            scoped.setattr(
                "dispatcher.worktree_provision._unlink_checkout_lock",
                interrupt_unlock,
            )
        with pytest.raises(_CheckoutSetupInterrupted):
            setup()
    lock = _checkout_git_lock(checkout)
    lock_reason = lock.read_text(encoding="utf-8").strip()
    assert lock_reason
    add = next(
        call.args[0]
        for call in run.call_args_list
        if call.args[0][:3] == ["git", "worktree", "add"]
    )
    assert "--lock" in add
    assert add[add.index("--reason") + 1] == lock_reason
    assert (checkout / "README.md").read_text(encoding="utf-8") == "# Test Repo\n"
    original_stat = checkout.stat()

    before = _primary_checkout_row(tmp_path)
    assert before[:3] == (published if boundary == "before-unlock" else old_workspace)
    before_meta = json.loads(before[3])
    pending = before_meta["pending_checkout_add"]
    if retired is not None:
        assert pending["phase"] == "adding"
        assert before_meta["review_cap_checkout"] == retired
        assert pending["review_cap_checkout"] == retired
        assert pending["purpose"] == "fresh_checkout"

    unlink = worktree_provision._unlink_checkout_lock

    def observe_publication(intent, proof):
        state = _primary_checkout_row(tmp_path)
        assert state[:3] == published and lock.is_file()
        meta = json.loads(state[3])
        assert "review_cap_checkout" not in meta
        published_add = meta["pending_checkout_add"]
        assert published_add["phase"] == "published"
        assert published_add["purpose"] == "fresh_checkout"
        assert published_add["review_cap_checkout"] == retired
        unlink(intent, proof)

    publication = (
        patch.object(
            worktree_provision, "_unlink_checkout_lock", side_effect=observe_publication
        )
        if retired is not None
        else nullcontext()
    )
    with (
        patch("dispatcher.worktree.subprocess.run", wraps=real_run) as run,
        publication as observed,
    ):
        assert setup() == str(checkout)
    if retired is not None:
        observed.assert_called_once()
    assert _checkout_mutations(run) == []
    assert not lock.exists()
    assert os.path.samestat(original_stat, checkout.stat())
    after = _primary_checkout_row(tmp_path)
    assert after[:3] == published
    after_meta = json.loads(after[3])
    assert "pending_checkout_add" not in after_meta
    assert "review_cap_checkout" not in after_meta


def test_claimed_pr_conflict_rejects_replaced_git_common_dir(
    tmp_path: Path,
    git_repo: Path,
    primary_checkout: tuple[Path, Callable[[], str | None]],
):
    checkout, _ = primary_checkout
    db_path = tmp_path / "tasks.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'zf-reviewer', "
            "pr_url = 'https://github.com/example/repo/pull/42'"
        )

    def route():
        with closing(sqlite3.connect(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks").fetchone()
            _handle_pr_conflict_from_github(
                conn.cursor(), row["id"], row["title"], row["workspace_path"], git_repo,
                None, db_path, None, 1001, expected_task=row,
            )

    def interrupt_sync(*args, **kwargs):
        # The journal must be visible to other connections before network work,
        # and the checkout coordinator must not own the SQLite writer here.
        with closing(sqlite3.connect(db_path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
        raise _CheckoutSetupInterrupted

    with (
        patch("dispatcher.stop_task_worker", return_value=True) as stop,
        patch("dispatcher.sync_repo_main", side_effect=interrupt_sync),
        pytest.raises(_CheckoutSetupInterrupted),
    ):
        route()
    stop.assert_called_once()
    claimed = _primary_checkout_row(tmp_path)
    journal = json.loads(claimed[3])["pending_checkout_add"]
    assert journal["phase"] == "claimed"
    assert journal["purpose"] == "pr_conflict"
    assert journal["plan"]["common_dir"] == str(git_repo / ".git")

    # Replace just the common dir; the checkout's path and root inode remain
    # unchanged, so the repository spelling in the claim still matches.
    original_common = tmp_path / "original-common"
    (git_repo / ".git").rename(original_common)
    subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True, capture_output=True)
    with (
        patch("dispatcher.stop_task_worker") as stop,
        patch("dispatcher.sync_repo_main") as sync,
        patch("dispatcher.worktree.subprocess.run", wraps=subprocess.run) as run,
    ):
        route()
    stop.assert_not_called()
    sync.assert_not_called()
    assert _checkout_mutations(run) == []
    assert _primary_checkout_row(tmp_path) == claimed
    assert not checkout.exists()


@pytest.mark.parametrize("substitute", [None, "missing-receipt", "copied-gitfile"])
def test_guarded_checkout_resumes_after_advancing_task_branch(
    tmp_path: Path,
    git_repo: Path,
    primary_checkout: tuple[Path, Callable[[], str | None]],
    substitute: str | None,
):
    checkout, _ = primary_checkout
    db_path = tmp_path / "tasks.db"
    pr_url = "https://github.com/example/repo/pull/42"
    cap_fact = {"path": None, "pr_url": pr_url, "revision": None}
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'blocked', assignee = 'zf-reviewer', pr_url = ?, metadata = ?",
            (pr_url, json.dumps({"review_cap_checkout": cap_fact})),
        )

    def route():
        with closing(sqlite3.connect(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks").fetchone()
            _handle_pr_conflict_from_github(
                conn.cursor(), row["id"], row["title"], row["workspace_path"], git_repo,
                None, db_path, None, 1001, expected_task=row,
            )

    def route_state():
        with closing(sqlite3.connect(db_path)) as conn:
            return conn.execute(
                "SELECT status, assignee, (SELECT COUNT(*) FROM task_activity), "
                "(SELECT COUNT(*) FROM task_comments) FROM tasks"
            ).fetchone()

    real_run = subprocess.run

    def git_head(path):
        return real_run(
            ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    original_head = git_head(git_repo)
    upstream_contents = b"# Test Repo\nUpstream advance\n"

    def advance_upstream_and_interrupt(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            assert git_head(checkout) == original_head
            (git_repo / "README.md").write_bytes(upstream_contents)
            real_run(
                ["git", "commit", "-am", "Advance default branch after add"],
                cwd=git_repo, check=True, capture_output=True,
            )
        if command[:3] == ["git", "merge", "origin/main"] and Path(kwargs["cwd"]) == checkout:
            result.check_returncode()
            raise _CheckoutSetupInterrupted
        return result

    with (
        patch("dispatcher.worktree.subprocess.run", side_effect=advance_upstream_and_interrupt),
        pytest.raises(_CheckoutSetupInterrupted),
        closing(sqlite3.connect(db_path)) as conn,
    ):
        # Enter the parent provisioning stage directly: the child conflict
        # ingress may replay its journal but cannot claim a legacy cap fact.
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks").fetchone()
        setup_worktree(
            conn.cursor(), row["id"], row["title"], "zf-builder", None, db_path,
            repo_path=git_repo, expected_task=row,
            _before_finish=lambda *_: pytest.fail("conflict route ran after interruption"),
        )

    published = _primary_checkout_row(tmp_path)
    assert published[:3] == ("dir", str(checkout), "task/t-provision")
    published_meta = json.loads(published[3])
    assert "review_cap_checkout" not in published_meta
    journal = published_meta["pending_checkout_add"]
    assert journal["phase"] == "published" and journal["purpose"] == "pr_conflict"
    assert journal["review_cap_checkout"] == cap_fact
    assert journal["intent"]["start_oid"] == original_head
    assert git_head(checkout) == git_head(git_repo) != original_head
    assert route_state() == ("blocked", "zf-reviewer", 0, 0)
    lock = _checkout_git_lock(checkout)
    assert not lock.exists()
    receipt = lock.with_name("zerofactory-checkout-add")
    receipt_bytes = receipt.read_bytes()
    gitfile = (checkout / ".git").read_bytes()
    original_stat = checkout.stat()

    if substitute == "missing-receipt":
        receipt.unlink()
    elif substitute == "copied-gitfile":
        checkout.rename(checkout.with_name("displaced"))
        checkout.mkdir()
        (checkout / ".git").write_bytes(gitfile)
        (checkout / "README.md").write_bytes(upstream_contents)
    destination = checkout.stat()

    with (
        patch("dispatcher.stop_task_worker") as stop,
        patch("dispatcher._remove_worktree") as remove,
        patch("dispatcher.pull_and_merge_main", wraps=pull_and_merge_main) as merge,
        patch("dispatcher.worktree.subprocess.run", wraps=real_run) as run,
    ):
        if substitute is None:
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute(
                    "CREATE TRIGGER reject_route BEFORE INSERT ON task_activity "
                    "WHEN NEW.action = 'pr_conflict' "
                    "BEGIN SELECT RAISE(ABORT, 'conflict audit rejected'); END"
                )
            route()
            assert _primary_checkout_row(tmp_path) == published
            assert route_state() == ("blocked", "zf-reviewer", 0, 0)
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("DROP TRIGGER reject_route")
        route()
    stop.assert_not_called()
    remove.assert_not_called()
    assert _checkout_mutations(run) == []
    assert not lock.exists()
    assert os.path.samestat(checkout.stat(), destination)
    assert (checkout / ".git").read_bytes() == gitfile
    assert (checkout / "README.md").read_bytes() == upstream_contents
    if substitute is not None:
        merge.assert_not_called()
        assert _primary_checkout_row(tmp_path) == published
        assert route_state() == ("blocked", "zf-reviewer", 0, 0)
        if substitute == "missing-receipt":
            assert not receipt.exists()
        else:
            assert os.path.samestat(original_stat, checkout.with_name("displaced").stat())
            assert receipt.read_bytes() == receipt_bytes
    else:
        assert merge.call_count == 2
        final = _primary_checkout_row(tmp_path)
        assert final[:3] == published[:3]
        assert json.loads(final[3]) == {"conflict_retries": 1}
        assert route_state() == ("todo", "zf-builder", 2, 1)
        assert receipt.read_bytes() == receipt_bytes


def test_primary_checkout_does_not_overwrite_concurrent_owner_publication(
    tmp_path: Path, primary_checkout: tuple[Path, Callable[[], str | None]]
):
    checkout, setup = primary_checkout
    owner_dir = tmp_path / "owner-checkout"
    owner_dir.mkdir()
    owner_file = owner_dir / "keep.txt"
    owner_file.write_bytes(b"owner edits\n")
    owner_row = ("dir", str(owner_dir), "owner/branch", '{"owner": "manual"}')
    real_run = subprocess.run

    def owner_edit(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            with (
                closing(sqlite3.connect(tmp_path / "tasks.db", timeout=0)) as conn,
                conn,
            ):
                assert _primary_checkout_row(tmp_path)[:3] == (None,) * 3
                conn.execute(
                    "UPDATE tasks SET workspace_kind = ?, workspace_path = ?, "
                    "branch_name = ?, metadata = ? WHERE id = 't-provision'",
                    owner_row,
                )
        return result

    with patch("dispatcher.worktree.subprocess.run", side_effect=owner_edit) as run:
        assert setup() is None
    assert _checkout_mutations(run) == ["add"]
    assert _primary_checkout_row(tmp_path) == owner_row
    assert owner_file.read_bytes() == b"owner edits\n"
    assert _checkout_git_lock(checkout).is_file()


@pytest.mark.parametrize("hazard", ["replacement", "inconclusive-probe"])
def test_primary_checkout_restart_preserves_unproven_checkout(
    tmp_path: Path,
    primary_checkout: tuple[Path, Callable[[], str | None]],
    hazard: str,
):
    checkout, setup = primary_checkout
    real_run = subprocess.run

    def interrupt(command, **kwargs):
        result = real_run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            raise _CheckoutSetupInterrupted
        return result

    with patch("dispatcher.worktree.subprocess.run", side_effect=interrupt):
        with pytest.raises(_CheckoutSetupInterrupted):
            setup()
    lock = _checkout_git_lock(checkout)
    lock_reason = lock.read_bytes()
    git_link = (checkout / ".git").read_bytes()
    content = (checkout / "README.md").read_bytes()
    before = _primary_checkout_row(tmp_path)

    displaced = checkout.with_name("displaced-by-owner")
    if hazard == "replacement":
        checkout.rename(displaced)
        checkout.mkdir()
        # Spoof the Git backlink and keep the tracked contents clean. Only
        # the destination incarnation, not the visible Git identity, changed.
        (checkout / ".git").write_bytes(git_link)
        (checkout / "README.md").write_bytes(content)
    destination = checkout.stat()
    probe_hit = False

    def retry_probe(command, **kwargs):
        nonlocal probe_hit
        if hazard == "inconclusive-probe" and command[:2] == ["git", "rev-parse"]:
            if Path(kwargs["cwd"]).resolve() == checkout:
                probe_hit = True
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(command, **kwargs)

    with patch("dispatcher.worktree.subprocess.run", side_effect=retry_probe) as run:
        assert setup() is None
    assert probe_hit == (hazard == "inconclusive-probe")
    assert _checkout_mutations(run) == []
    assert _primary_checkout_row(tmp_path) == before
    assert os.path.samestat(destination, checkout.stat())
    assert (checkout / ".git").read_bytes() == git_link
    assert (checkout / "README.md").read_bytes() == content
    assert lock.read_bytes() == lock_reason
    if hazard == "replacement":
        assert (displaced / ".git").read_bytes() == git_link
        assert (displaced / "README.md").read_bytes() == content


@pytest.mark.parametrize("target", ["alternate", "same-board-task", "target-link"])
def test_setup_worktree_rejects_resolved_destinations_outside_task_root(
    tmp_path: Path, target: str, dir_link: Callable[[Path, Path], None]
):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_tasks_db(conn)
    _add_repo_rows(conn, [("test-board", "frontend", "unused")])
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, board_slug, repo_alias) "
        "VALUES ('safe-task', 'Test', 'zf-builder', 'test-board', 'frontend')"
    )
    conn.commit()
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace_root = tmp_path / "workspace-root"
    base = workspace_root / "test-board" / "worktrees"
    outside = tmp_path / "outside"
    outside.mkdir()
    task_root = base / "safe-task"
    if target == "target-link":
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

    env = {
        "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
        "ZEROFACTORY_SKIP_GIT": "",
    }
    with (
        patch.dict(os.environ, env),
        patch(
            "dispatcher.worktree._find_checked_out_worktree",
            return_value=outside if target == "alternate" else None,
        ) as find_checkout,
        patch("dispatcher.worktree.subprocess.run") as run,
    ):
        assert (
            _setup_worktree_for_test(
                conn.cursor(), tmp_path, "safe-task", repo, "test-board", "frontend"
            )
            is None
        )
        run.assert_not_called()
        if target == "alternate":
            find_checkout.assert_called_once()
        else:
            find_checkout.assert_not_called()


def test_setup_worktree_preserves_primary_when_sibling_points_outside_task_root(
    tmp_path: Path, git_repo: Path, dir_link: Callable[[Path, Path], None]
):
    workspace_root = tmp_path / "workspace-root"
    task_root = workspace_root / "test-board" / "worktrees" / "safe-task"
    primary = task_root / "primary"
    task_root.mkdir(parents=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "task/safe-task", str(primary)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_bytes(b"not part of the task")
    dir_link(outside, task_root / "sibling")

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        _init_tasks_db(conn)
        _add_repo_rows(
            conn,
            [
                ("test-board", "primary", str(git_repo)),
                ("test-board", "sibling", "unused"),
            ],
        )
        conn.execute(
            "INSERT INTO tasks (id, title, assignee, board_slug, repo_alias) "
            "VALUES ('safe-task', 'Test', 'zf-builder', 'test-board', 'primary')"
        )
        conn.commit()
        with (
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_WORKSPACES_DIR": str(workspace_root),
                    "ZEROFACTORY_SKIP_GIT": "",
                },
            ),
            patch("dispatcher.worktree._d") as dispatcher_module,
            patch("dispatcher.worktree.subprocess.run", wraps=subprocess.run) as run,
        ):
            dispatcher_module.return_value.VALID_PROFILES = ("zf-builder",)
            dispatcher_module.return_value.sync_repo_main.return_value = "main"
            workspace = _setup_worktree_for_test(
                conn.cursor(), tmp_path, "safe-task", git_repo, "test-board", "primary"
            )

    assert workspace == str(primary.resolve())
    assert _checkout_mutations(run) == []
    dispatcher_module.return_value.resolve_task_repo_path.assert_not_called()
    assert (task_root / "sibling").resolve() == outside.resolve()
    assert sentinel.read_bytes() == b"not part of the task"


def test_github_pr_conflict_preserves_checkout_reassigned_after_poll(
    initialized_db: Path, git_repo: Path
):
    from dispatcher.scheduler import _review_builder_route_source, _review_poll_snapshot

    task_id, branch = "conflict", "task/conflict"
    checkout = git_repo.with_name(f"{git_repo.name}-worktrees") / task_id
    checkout.parent.mkdir()
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(checkout)],
        cwd=git_repo, check=True, capture_output=True,
    )
    dirty_file = checkout / "uncommitted.txt"
    dirty_file.write_text("work from the new owner\n")
    pr_url = "https://github.com/org/repo/pull/1"

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, pr_url, workspace_path, "
            "workspace_kind, branch_name, created_at, updated_at) "
            "VALUES (?, 'Feature', 'todo', 'zf-reviewer', ?, ?, 'dir', ?, 1, 1)",
            (task_id, pr_url, str(checkout), branch),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        meta = {
            "pending_review_builder_route": {
                "source": _review_builder_route_source(row),
                "verdict": {"pr_url": pr_url},
                "head": "reviewed-head",
                "round": 1,
                "detail": "Changes requested",
            }
        }
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id)
        )
        conn.commit()
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        expected_snapshot = _review_poll_snapshot(row)

        with closing(sqlite3.connect(initialized_db)) as operator, operator:
            operator.execute(
                "UPDATE tasks SET assignee = 'human' WHERE id = ?", (task_id,)
            )
        reassigned = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        with patch("dispatcher.stop_task_worker", return_value=True) as stop_worker:
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, "Feature", str(checkout), git_repo,
                None, initialized_db, None, 1001, expected_snapshot=expected_snapshot,
            )

        stop_worker.assert_not_called()
        assert conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone() == reassigned
        assert conn.execute("SELECT 1 FROM task_activity WHERE task_id = ?", (task_id,)).fetchone() is None
    assert dirty_file.read_text() == "work from the new owner\n"


class ForeignStopMarkerError(RuntimeError):
    is_stop_marker_error = True


@pytest.mark.parametrize(
    "outcome",
    [
        "unconfirmed",
        "marker-error",
        "foreign-marker-error",
        "unrelated-error",
        "superseded",
        "superseded-checkout-spelling",
        "superseded-after-setup",
        "workspace-replaced-after-setup",
        "write-during-setup",
        "retry",
        "diagnostic-rejected",
        "recovery",
        "recovery-dot",
        "recovery-unowned",
        "recovery-unsafe",
        "journal-missing",
        "journal-retired",
        "park",
        "history-rejected",
    ],
)
def test_github_pr_conflict_checkout_and_reason_outcomes(tmp_path, git_repo, monkeypatch, outcome):
    from dispatcher import worktree
    from dispatcher.scheduler import _review_checkout_fence

    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    rejection = {
        "marker-error": StopMarkerError,
        "foreign-marker-error": ForeignStopMarkerError,
        "unrelated-error": RuntimeError,
    }.get(outcome)
    stop_fails = rejection is not None or outcome == "unconfirmed"
    recovery = outcome.startswith("recovery")
    at_cap = recovery or outcome in {"park", "history-rejected"}
    unsafe = outcome == "recovery-unsafe"
    recovers = recovery and outcome != "recovery-unowned"
    superseded_after_setup = outcome in {
        "superseded-after-setup", "workspace-replaced-after-setup",
    }
    retries = {"retry", "diagnostic-rejected", "write-during-setup"}
    provisions_checkout = superseded_after_setup or outcome in retries
    removes_checkout = provisions_checkout or (recovers and not unsafe)
    changes_spelling = outcome == "superseded-checkout-spelling"
    status, assignee, reason = (
        ("running", "zf-reviewer", None) if stop_fails else ("blocked", "human", "Reviewer park")
    )
    meta = {}
    if at_cap:
        meta.update(
            blocked_reason=reason, conflict_retries=3, orchestrator_recovery_count=int(not recovery),
        )
    if superseded_after_setup:
        meta["terminal_pr_cleanup"] = False
    db_path, repo = tmp_path / "board.db", git_repo
    checkout = (
        tmp_path / "outside" / "checkout"
        if unsafe else repo.with_name(f"{repo.name}-worktrees") / "conflict" / "checkout"
    )
    refreshed_checkout = checkout.with_name(repo.name)
    git_run = subprocess.run

    def git(*args):
        git_run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("remote", "add", "origin", str(repo))
    dirty_file = checkout / "uncommitted.txt"
    persisted_path = workspace = None
    if outcome not in {"park", "history-rejected"}:
        checkout.parent.mkdir(parents=True)
        git("worktree", "add", "-b", "task/conflict", str(checkout))
        if not removes_checkout:
            dirty_file.write_text("uncommitted worker changes\n")
        equivalent = changes_spelling or outcome == "recovery-dot"
        persisted_path = f"{checkout}/." if equivalent else str(checkout)
        validated_input = persisted_path
        if outcome == "recovery-unowned":
            other_checkout = checkout.with_name("another-checkout")
            other_checkout.mkdir()
            validated_input = str(other_checkout)
        workspace = _safe_task_workspace_path(validated_input, None, "conflict", repo, "test")
        if unsafe:
            assert workspace is None
        else:
            assert workspace == str(Path(validated_input).resolve())
            assert (workspace != persisted_path) == (equivalent or outcome == "recovery-unowned")
    original = _terminal_worktree_identity(str(checkout)) if workspace else None

    def supersede(task_id, **updates):
        assignments = ", ".join(f"{column} = ?" for column in updates)
        with closing(sqlite3.connect(db_path, timeout=0)) as operator, operator:
            operator.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*updates.values(), task_id))
        initial.update(updates)

    def stop(task_id, cursor, *, worker_teardown_snapshot):
        assert not cursor.connection.in_transaction
        assert worker_teardown_snapshot == {
            key: initial[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }
        if rejection:
            raise rejection("stop failed")
        if outcome == "superseded":
            supersede(task_id, blocked_reason="Operator pause")
        if outcome == "superseded-checkout-spelling":
            supersede(task_id, workspace_path=str(checkout))
        return not stop_fails

    removals = []

    def observe_git(cmd, *args, **kwargs):
        if cmd[:3] == ["git", "worktree", "remove"]:
            assert cmd[3:] == [str(checkout)]
            assert Path(kwargs["cwd"]) == repo
            if os.name == "nt":
                assert kwargs["startupinfo"].lpAttributeList["handle_list"]
            else:
                assert len(kwargs["pass_fds"]) == 1
            removals.append(cmd[3])
        return git_run(cmd, *args, **kwargs)

    def setup_checkout(
        cursor, task_id, *args, persist, checkout_fence_fd, **kwargs,
    ):
        assert not cursor.connection.in_transaction
        assert persist is False and checkout_fence_fd is not None
        assert cursor.execute(
            "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
        ).fetchone()
        if outcome == "write-during-setup":
            with closing(sqlite3.connect(db_path, timeout=0)) as operator:
                with pytest.raises(sqlite3.IntegrityError, match="task checkout refresh in progress"):
                    operator.execute(
                        "UPDATE tasks SET blocked_reason = 'Operator pause' WHERE id = ?",
                        (task_id,),
                    )
        return worktree.setup_worktree(
            cursor, task_id, *args, persist=persist, checkout_fence_fd=checkout_fence_fd, **kwargs,
        )

    @contextmanager
    def superseding_fence(conn, task_id, db_path, snapshot):
        with _review_checkout_fence(conn, task_id, db_path, snapshot) as fd:
            yield fd
        if not superseded_after_setup or snapshot is None or fd is None:
            return
        # An operator can write again once the checkout fence is released,
        # but before the retry transaction records the new checkout.
        if outcome == "superseded-after-setup":
            supersede(task_id, blocked_reason="Operator pause")
        else:
            supersede(
                task_id, workspace_path=str(checkout.with_name("operator")),
                branch_name="task/operator",
            )

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        _init_tasks_db(conn)
        conn.execute(
            "INSERT INTO tasks (id, status, assignee, blocked_reason, metadata, workspace_path) "
            "VALUES ('conflict', ?, ?, ?, ?, ?)",
            (status, assignee, reason, json.dumps(meta), persisted_path),
        )
        reject_action = {
            "diagnostic-rejected": "pr_conflict",
            "history-rejected": "pr_conflict_failed",
        }.get(outcome)
        expectation = nullcontext()
        if reject_action:
            conn.execute(
                "CREATE TRIGGER reject_activity BEFORE INSERT ON task_activity "
                f"WHEN NEW.action = '{reject_action}' "
                "BEGIN SELECT RAISE(ABORT, 'cannot write conflict activity'); END"
            )
            expectation = pytest.raises(sqlite3.IntegrityError, match="cannot write conflict activity")
        elif outcome == "unrelated-error":
            expectation = pytest.raises(RuntimeError, match="stop failed")
        if outcome == "journal-missing":
            row = conn.execute("SELECT * FROM tasks").fetchone()
            intent = ("pr_conflict", None, None, 1, None, None, None, None)
            meta["pr_conflict_checkout_journal"] = {
                "id": 1,
                "owner": worktree._review_refresh_owner(row, db_path, None, None, "zf-builder", intent),
                "binding": worktree._active_review_journal_binding(row),
                "repo_path": str(repo.resolve()),
            }
            conn.execute("UPDATE tasks SET metadata = ?", (json.dumps(meta),))
        elif outcome == "journal-retired":
            meta["review_checkout_journal_retired_at"] = 1000
            conn.execute("UPDATE tasks SET metadata = ?", (json.dumps(meta),))
        conn.commit()
        expected_task = conn.execute("SELECT * FROM tasks").fetchone()
        initial = dict(expected_task)
        with (
            patch("dispatcher.stop_task_worker", side_effect=stop) as stopped,
            patch("dispatcher.worktree.subprocess.run", side_effect=observe_git),
            patch("dispatcher.setup_worktree", side_effect=setup_checkout) as setup,
            patch("dispatcher.scheduler._review_checkout_fence", superseding_fence),
            expectation,
        ):
            _handle_pr_conflict_from_github(
                conn.cursor(), "conflict", "Feature", workspace, repo, None, db_path, None, 1001,
                expected_task=expected_task,
            )
        assert not conn.in_transaction
        assert stopped.call_count == int(
            outcome not in {"recovery-unowned", "journal-missing", "journal-retired"}
        )
        final = dict(conn.execute("SELECT * FROM tasks").fetchone())
        journal = [json.loads(row[0]) for row in conn.execute(
            "SELECT details FROM task_activity WHERE action = 'review_refresh_checkout_captured'"
        )]
        audit = [tuple(row) for row in conn.execute(
            "SELECT action, actor, details FROM task_activity "
            "WHERE action <> 'review_refresh_checkout_captured' ORDER BY id"
        )]
        comments = [row[0] for row in conn.execute("SELECT body FROM task_comments")]

    assert setup.call_count == int(provisions_checkout)
    assert removals == ([str(checkout)] if removes_checkout else [])
    assert len(journal) == int(removes_checkout or outcome in {"park", "history-rejected"})
    if provisions_checkout:
        assert journal[0]["inventory"] == {str(checkout): original}
        fresh = _terminal_worktree_identity(str(refreshed_checkout))
        assert fresh is not None and fresh != original
        _assert_checkout_add_witness(CheckoutAddIntent(**journal[0]["checkout_add"]), fresh, locked=False)
    elif journal:
        assert journal[0]["inventory"] == ({str(checkout): original} if recovers else {})
        assert "checkout_add" not in journal[0]
    if removes_checkout:
        assert not checkout.exists()
    elif persisted_path:
        assert dirty_file.read_text() == "uncommitted worker changes\n"

    if outcome in retries:
        assert (final["workspace_kind"], final["workspace_path"], final["branch_name"]) == (
            "dir", str(refreshed_checkout), "task/conflict",
        )
    elif outcome != "park" and not recovers:
        if journal:
            final_metadata = json.loads(final["metadata"])
            assert final_metadata.pop("pr_conflict_checkout_journal")["id"] > 0
            assert final_metadata == json.loads(initial["metadata"])
            final["metadata"] = initial["metadata"]
        assert final == initial and not audit and not comments
        return

    persisted_meta = json.loads(final["metadata"])
    assert "pr_conflict_checkout_journal" not in persisted_meta
    if unsafe:
        assert final["workspace_path"] == persisted_path
    assert persisted_meta["conflict_retries"] == (4 if at_cap else 1)
    state = (final["status"], final["assignee"], final["blocked_reason"])
    if outcome in retries:
        assert state == ("todo", "zf-builder", None)
        assert "blocked_reason" not in persisted_meta
        expected_audit = [("status_change", "dispatcher", "blocked -> todo")]
        if outcome == "diagnostic-rejected":
            assert not comments
        else:
            expected_audit.append((
                "pr_conflict", "dispatcher",
                "GitHub PR is conflicting with main branch. Routed to zf-builder to resolve conflicts.",
            ))
            assert len(comments) == 1
        assert audit == expected_audit
        return

    diagnosis = "GitHub PR conflict resolution exceeded 3 attempts"
    if outcome == "park":
        assert state == ("blocked", "human", diagnosis)
        assert (persisted_meta["blocked_reason_type"], persisted_meta["blocked_reason"]) == ("stuck", diagnosis)
        destination = "for manual review and resolution"
        history = [("blocked", "dispatcher", diagnosis)]
    else:
        assert state == ("todo", "zf-orchestrator", None)
        assert persisted_meta["failure_summary"] == diagnosis and "blocked_reason" not in persisted_meta
        destination = "for zf-orchestrator recovery"
        history = []
    assert audit == [
        ("status_change", "dispatcher", f"blocked -> {state[0]}"),
        *history,
        ("pr_conflict_failed", "dispatcher", f"{diagnosis}. Moved to {state[0]} {destination}."),
    ]
    assert f"**{state[0]}** {destination}." in comments[0]


def test_github_pr_conflict_rejects_repository_retarget_during_worker_stop(tmp_path, git_repo):
    db_path = tmp_path / "tasks.db"
    repo = git_repo
    with closing(sqlite3.connect(db_path)) as conn, conn:
        _init_tasks_db(conn)
        _add_repo_rows(conn, [("test-board", "primary", str(repo))])
        conn.execute(
            "INSERT INTO tasks (id, status, assignee, board_slug, repo_alias, metadata) "
            "VALUES ('conflict', 'blocked', 'zf-reviewer', 'test-board', 'primary', '{}')"
        )

    def retarget(*args, **kwargs):
        with closing(sqlite3.connect(db_path)) as writer, writer:
            writer.execute("UPDATE board_repositories SET git_url = 'another-repository'")
        return True

    with (
        closing(sqlite3.connect(db_path)) as conn,
        patch("dispatcher.stop_task_worker", side_effect=retarget) as stop,
        patch("dispatcher._remove_worktree") as remove,
        patch("dispatcher.setup_worktree") as setup,
    ):
        conn.row_factory = sqlite3.Row
        initial = conn.execute("SELECT * FROM tasks").fetchone()
        _handle_pr_conflict_from_github(
            conn.cursor(), "conflict", "Conflict", None, repo, None, db_path, "test-board", 1001,
            expected_task=initial,
            expected_repository=("test-board", "primary", (1, "primary", str(repo), "main")),
        )
        assert not conn.in_transaction
        assert conn.execute("SELECT * FROM tasks").fetchone() == initial
        assert not conn.execute("SELECT * FROM task_activity").fetchall()
    stop.assert_called_once()
    remove.assert_not_called()
    setup.assert_not_called()


@pytest.mark.parametrize("contender", ["retarget", "reservation", "already-reserved", "common-replaced"])
def test_github_pr_conflict_serializes_exact_cleanup(
    tmp_path: Path, git_repo: Path, monkeypatch: pytest.MonkeyPatch, contender: str,
):
    from dispatcher.scheduler import (
        _ensure_superseded_worker_stop_table,
        _reserve_superseded_worker_stop_ledger,
    )

    db_path = tmp_path / "tasks.db"
    workspace_root = tmp_path / "workspace-root"
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    checkout = workspace_root / "test-board" / "worktrees" / "conflict" / "primary"
    checkout.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "task/conflict", str(checkout)],
        cwd=git_repo, check=True, capture_output=True,
    )
    revision = _checkout_revision(str(checkout))
    assert revision
    with closing(sqlite3.connect(db_path)) as conn, conn:
        _init_tasks_db(conn)
        _add_repo_rows(conn, [("test-board", "primary", str(git_repo))])
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT INTO tasks (id, status, assignee, board_slug, repo_alias, workspace_path, metadata) "
            "VALUES ('conflict', 'blocked', 'zf-reviewer', 'test-board', 'primary', ?, '{}')",
            (str(checkout),),
        )

    def reserve(writer):
        _reserve_superseded_worker_stop_ledger(
            writer.cursor(), "conflict", "replacement", "zf-builder", "test-board", 1001,
        )

    def stop(*args, **kwargs):
        if contender == "common-replaced":
            (git_repo / ".git").rename(tmp_path / "displaced-common")
            subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True, capture_output=True)
            return True
        with closing(sqlite3.connect(db_path, timeout=0)) as writer:
            if contender == "already-reserved":
                reserve(writer)
            else:
                writer.execute("BEGIN IMMEDIATE")
        return True

    def remove(path, repo):
        with (
            closing(sqlite3.connect(db_path, timeout=0)) as writer,
            pytest.raises(sqlite3.OperationalError, match="database is locked"),
        ):
            if contender == "retarget":
                writer.execute("UPDATE board_repositories SET git_url = 'new-repo'")
            else:
                reserve(writer)
        _remove_worktree(path, repo)

    def setup(cursor, *args, **kwargs):
        assert not cursor.connection.in_transaction
        with closing(sqlite3.connect(db_path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
        return None

    with (
        closing(sqlite3.connect(db_path)) as conn,
        patch("dispatcher.stop_task_worker", side_effect=stop) as stopped,
        patch("dispatcher._remove_worktree", side_effect=remove) as removed,
        patch("dispatcher.setup_worktree", side_effect=setup) as provisioned,
    ):
        conn.row_factory = sqlite3.Row
        initial = conn.execute("SELECT * FROM tasks").fetchone()
        _handle_pr_conflict_from_github(
            conn.cursor(), "conflict", "Conflict", str(checkout), git_repo,
            None, db_path, "test-board", 1001,
            expected_checkout=revision, expected_task=initial,
            expected_repository=("test-board", "primary", (1, "primary", str(git_repo), "main")),
        )
        assert not conn.in_transaction
        assert conn.execute("SELECT git_url FROM board_repositories").fetchone()[0] == str(git_repo)
        if contender in {"already-reserved", "common-replaced"}:
            assert conn.execute("SELECT * FROM tasks").fetchone() == initial

    stopped.assert_called_once()
    if contender in {"already-reserved", "common-replaced"}:
        removed.assert_not_called()
        provisioned.assert_not_called()
        assert _checkout_revision(str(checkout)) == revision
    else:
        removed.assert_called_once_with(str(checkout), git_repo)
        provisioned.assert_called_once()
        assert not checkout.exists()


@pytest.mark.parametrize("source", ["bound", "candidates", "foreign", "replaced", "new-occupant", "uncaptured"])
def test_github_pr_conflict_captures_source_under_fence(
    initialized_db, git_repo, tmp_path, monkeypatch, source,
):
    from dispatcher import worktree
    from dispatcher.scheduler import _checkout_revision

    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(tmp_path / "workspaces"))
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    task_id, board = "conflict", "test-board"
    pr_url = "https://github.com/org/repo/pull/1"
    root = tmp_path / "workspaces" / board / "worktrees" / task_id
    root.mkdir(parents=True)
    primary, sibling = root / "primary", root / "sibling"
    source_repo = git_repo
    if source == "foreign":
        source_repo = tmp_path / "foreign"
        subprocess.run(["git", "clone", str(git_repo), str(source_repo)], check=True, capture_output=True)
    for repo, checkout, options in (
        (source_repo, primary, ["-b", f"task/{task_id}"]),
        (git_repo, sibling, ["--detach"]),
    ):
        subprocess.run(
            ["git", "worktree", "add", *options, str(checkout)],
            cwd=repo, check=True, capture_output=True,
        )
    original = {str(path): _terminal_worktree_identity(str(path)) for path in (primary, sibling)}
    assert all(original.values())
    inventory = worktree._terminal_worktree_inventory
    revision = _checkout_revision(str(primary))

    def remove_primary():
        subprocess.run(
            ["git", "worktree", "remove", str(primary)],
            cwd=git_repo, check=True, capture_output=True,
        )

    if source == "new-occupant":
        remove_primary()
        revision = None
    expected_source = (
        None if source == "uncaptured"
        else worktree._capture_review_refresh_source(str(primary), git_repo, board, task_id)
    )
    if source == "candidates":
        expected_source["candidates"] = expected_source.pop("inventory")

    replacement = None

    def stop_worker(*_args, **_kwargs):
        nonlocal replacement
        if source in {"replaced", "new-occupant"}:
            if source == "replaced":
                remove_primary()
            subprocess.run(
                ["git", "worktree", "add", str(primary), f"task/{task_id}"],
                cwd=git_repo, check=True, capture_output=True,
            )
            replacement = _terminal_worktree_identity(str(primary))
            assert replacement is not None and replacement != original[str(primary)]
        return True

    def capture(*args, **kwargs):
        with closing(sqlite3.connect(initialized_db, timeout=0)) as writer, writer:
            with pytest.raises(sqlite3.IntegrityError, match="checkout refresh in progress"):
                writer.execute("UPDATE tasks SET assignee = 'zf-builder' WHERE id = ?", (task_id,))
        return inventory(*args, **kwargs)

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute("INSERT INTO boards (slug, created_at, updated_at) VALUES (?, 1, 1)", (board,))
            conn.execute(
                "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
                "VALUES (?, 'primary', ?, 1, 1)", (board, str(git_repo)),
            )
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, board_slug, repo_alias, workspace_path, "
                "workspace_kind, branch_name, pr_url, metadata, created_at, updated_at) "
                "VALUES (?, 'Feature', 'blocked', 'human', ?, 'primary', ?, 'dir', ?, ?, "
                "'{\"conflict_retries\": 3}', 1, 1)",
                (task_id, board, str(primary), f"task/{task_id}", pr_url),
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        link = worktree._checkout_repository_link(conn.cursor(), board, "primary")
        assert link is not None
        with (
            patch("dispatcher.stop_task_worker", side_effect=stop_worker),
            patch.object(worktree, "_terminal_worktree_inventory", side_effect=capture) as captured,
        ):
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, row["title"], str(primary), git_repo, None,
                initialized_db, board, 2, expected_task=row, expected_repository=(board, "primary", link),
                expected_checkout=revision, pr_url=pr_url, pr_head="observed-head", pr_id="PR_conflict",
                expected_source=expected_source,
            )
        final = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if replacement is not None or source in {"foreign", "uncaptured"}:
            captured.assert_not_called()
            assert final == row
            assert _terminal_worktree_identity(str(primary)) == (replacement or original[str(primary)])
            assert _terminal_worktree_identity(str(sibling)) == original[str(sibling)]
            assert not conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'review_refresh_checkout_captured'",
                (task_id,),
            ).fetchone()
            return
        captured.assert_called_once()
        journal_source = json.loads(conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = 'review_refresh_checkout_captured'",
            (task_id,),
        ).fetchone()[0])
        assert journal_source["inventory"] == original
        assert json.loads(final["metadata"])["conflict_retries"] == 4
        assert not primary.exists() and not sibling.exists()


@pytest.mark.parametrize("replay", ["same-repository", "replacement", "legacy-empty", "legacy-add", "legacy-add-replaced"])
def test_empty_conflict_journal_pins_original_repository(initialized_db, git_repo, monkeypatch, replay):
    from dispatcher.worktree import _active_review_journal_source

    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    task_id = "vacant-conflict"
    pr_url = "https://github.com/org/repo/pull/1"
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, metadata, created_at, updated_at) "
                "VALUES (?, 'Feature', 'blocked', 'human', ?, '{\"conflict_retries\": 3}', 1, 1)",
                (task_id, pr_url),
            )
            conn.execute(
                "CREATE TRIGGER reject_conflict BEFORE INSERT ON task_activity "
                "WHEN NEW.action = 'pr_conflict_failed' "
                "BEGIN SELECT RAISE(ABORT, 'cannot route conflict'); END"
            )

        def route(expected_source=None):
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, row["title"], None, git_repo, None, initialized_db, None, 2,
                expected_task=row, expected_repository=("", None, None), expected_checkout=None,
                expected_source=expected_source,
                pr_url=pr_url, pr_head="observed-head", pr_id="PR_conflict",
            )

        with patch("dispatcher.stop_task_worker", return_value=True) as stop:
            with pytest.raises(sqlite3.IntegrityError, match="cannot route conflict"):
                route({"workspace": None, "inventory": {}})
            parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            meta = json.loads(parked["metadata"])
            source = _active_review_journal_source(conn.cursor(), parked, meta, git_repo, fix=False)
            assert source is not None and source["workspace"] is None and source["inventory"] == {}
            common = git_repo / ".git"
            info = common.stat()
            assert source["repository"] == {
                "common_dir": str(common.resolve()), "common_dir_inode": f"{info.st_dev}:{info.st_ino}",
            }
            with conn:
                conn.execute("DROP TRIGGER reject_conflict")
                if replay.startswith("legacy-"):
                    source.pop("repository")
                    if replay.startswith("legacy-add"):
                        if not worktree_provision.supports_durable_checkout_add(git_repo):
                            pytest.skip("test requires durable Git checkout add support")
                        checkout = git_repo.with_name(f"{git_repo.name}-worktrees") / task_id / git_repo.name
                        checkout.parent.mkdir(parents=True)
                        plan = worktree_provision.plan_checkout_add(
                            git_repo, checkout, f"refs/heads/task/{task_id}", "legacy-add",
                        )
                        source["checkout_add"] = {"plan": asdict(plan)}
                    conn.execute("UPDATE task_activity SET details = ? WHERE id = ?", (
                        json.dumps(source), meta["pr_conflict_checkout_journal"]["id"],
                    ))
            if replay in {"replacement", "legacy-add-replaced"}:
                original = git_repo.rename(git_repo.with_name("original-repo"))
                subprocess.run(
                    ["git", "clone", str(original), str(git_repo)],
                    check=True, capture_output=True,
                )
            stop.reset_mock()
            route()
        final = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if replay in {"same-repository", "legacy-add"}:
            stop.assert_called_once()
            assert (final["status"], final["assignee"]) == ("todo", "zf-orchestrator")
            assert json.loads(final["metadata"])["conflict_retries"] == 4
        else:
            stop.assert_not_called()
            assert final == parked


def test_conflict_refuses_to_save_add_plan_for_replaced_repository(initialized_db, git_repo, monkeypatch):
    from dispatcher import worktree

    if not worktree_provision.supports_durable_checkout_add(git_repo):
        pytest.skip("test requires durable Git checkout add support")
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    task_id, pr_url = "replace-before-plan", "https://github.com/org/repo/pull/1"
    subprocess.run(
        ["git", "remote", "add", "origin", str(git_repo)], cwd=git_repo, check=True, capture_output=True,
    )
    make_plan = worktree.plan_checkout_add

    def replace_repo_then_plan(*args, **kwargs):
        original = git_repo.rename(git_repo.with_name("original-repo"))
        subprocess.run(["git", "clone", str(original), str(git_repo)], check=True, capture_output=True)
        return make_plan(*args, **kwargs)

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, pr_url, created_at, updated_at) "
                "VALUES (?, 'Feature', 'blocked', 'human', ?, 1, 1)", (task_id, pr_url),
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        with (
            patch("dispatcher.stop_task_worker", return_value=True),
            patch.object(worktree, "plan_checkout_add", side_effect=replace_repo_then_plan) as plan,
        ):
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, row["title"], None, git_repo, None, initialized_db, None, 2,
                expected_task=row, expected_repository=("", None, None), expected_checkout=None,
                expected_source={"workspace": None, "inventory": {}},
                pr_url=pr_url, pr_head="observed-head", pr_id="PR_conflict",
            )
        plan.assert_called_once()
        final = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert (final["status"], final["assignee"], final["workspace_path"]) == ("blocked", "human", None)
        journal_id = json.loads(final["metadata"])["pr_conflict_checkout_journal"]["id"]
        source = json.loads(conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()[0])
        assert "checkout_add" not in source
        assert not Path(plan.call_args.args[1]).exists()


@pytest.mark.parametrize("retry", [
    "conflict", "conflict-lost", "merged", "merged-lost", "merged-vacant", "merged-vacant-alias",
    "retired-feedback", "retired-merged",
])
def test_exhausted_github_conflict_retries_only_the_original_checkout_inventory(
    initialized_db, git_repo, monkeypatch, retry,
):
    from dashboard.db import prune_old_activity
    from dispatcher.scheduler import _poll_pr_and_route_review

    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    task_id = "conflict-cap"
    pr_url = "https://github.com/org/repo/pull/12"
    pr_state = "OPEN"
    mergeable = "CONFLICTING"
    review_decision = None
    review_comments = []
    root = git_repo.with_name(f"{git_repo.name}-worktrees") / task_id
    root.mkdir(parents=True)
    primary, sibling, other = (root / name for name in ("primary", "sibling", "other"))
    actual_run = subprocess.run

    def git(*args):
        actual_run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    git("worktree", "add", "-b", f"task/{task_id}", str(primary))
    for checkout in (sibling, other):
        git("worktree", "add", "--detach", str(checkout))
    inventory = {str(path): _terminal_worktree_identity(str(path)) for path in (primary, sibling, other)}
    removals = []
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=primary, text=True).strip()

    def observe_pr_and_lock_second_removal(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "url": pr_url, "id": "PR_conflict", "headRefOid": head,
                "state": pr_state, "mergeable": mergeable, "reviewDecision": review_decision,
            }))
        if cmd[:3] == ["git", "worktree", "remove"]:
            assert cmd[4:] == []
            if not removals:
                with closing(sqlite3.connect(initialized_db, timeout=0)) as observer:
                    ref = json.loads(observer.execute(
                        "SELECT metadata FROM tasks WHERE id = ?", (task_id,),
                    ).fetchone()[0])["pr_conflict_checkout_journal"]
                    details = observer.execute(
                        "SELECT details FROM task_activity WHERE id = ? AND task_id = ?",
                        (ref["id"], task_id),
                    ).fetchone()[0]
                    assert json.loads(details)["inventory"] == inventory
            removals.append(Path(cmd[3]))
            if len(removals) == 2:
                git("worktree", "lock", cmd[3])
        return actual_run(cmd, *args, **kwargs)

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, workspace_path, pr_url, tenant, "
                "metadata, created_at, updated_at) VALUES (?, 'Feature', 'blocked', 'human', ?, ?, ?, "
                "'{\"conflict_retries\": 3}', 1, 1)",
                (
                    task_id, f"{primary.parent}/./{primary.name}" if retry.endswith("-alias") else str(primary),
                    pr_url, str(git_repo),
                ),
            )

        def task_row():
            return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        def poll(now, *, expect_handled=True):
            row = task_row()
            handled = _poll_pr_and_route_review(
                conn, conn.cursor(), row, json.loads(row["metadata"]),
                str(primary), git_repo, board_slug=None, tenant=row["tenant"],
                db_path=initialized_db, now=now,
            )
            if expect_handled:
                assert handled
            return task_row()

        with (
            patch("dispatcher.stop_task_worker", return_value=True),
            patch("dispatcher.worktree.subprocess.run", side_effect=observe_pr_and_lock_second_removal),
            patch("dispatcher.fetch_pr_review_comments", side_effect=lambda **_: review_comments),
        ):
            parked = poll(2)
            vacated, locked = removals
            assert {vacated, locked} == {sibling, other}
            assert not vacated.exists() and locked.exists() and primary.exists()
            accepted = json.loads(parked["metadata"])["pr_conflict_checkout_journal"]
            assert accepted["pr_url"] == pr_url and accepted["pr_id"] == "PR_conflict"
            journal_id = accepted["id"]
            with conn:
                conn.execute("UPDATE task_activity SET created_at = 0 WHERE id = ?", (journal_id,))
                prune_old_activity(conn, retention_days=1, vacuum=False)
                journal = conn.execute("SELECT details FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                assert json.loads(journal[0])["inventory"] == inventory
                if retry.endswith("-lost"):
                    conn.execute("DELETE FROM task_activity WHERE id = ?", (journal_id,))

            if retry.startswith("merged-vacant"):
                git("worktree", "unlock", str(locked))
                pr_state = "MERGED"
                completed = poll(3)
                assert completed["status"] == "done" and completed["workspace_path"] is None
                assert set(removals[2:]) == {locked, primary} and len(removals) == 4
                assert not primary.exists() and not locked.exists()
                return
            git("worktree", "add", "--detach", str(vacated))
            git("worktree", "unlock", str(locked))
            replacement = _terminal_worktree_identity(str(vacated))
            assert replacement is not None and replacement != inventory[str(vacated)]
            if retry.startswith("retired-"):
                # Recover has retired this activity, not authorized a new
                # inventory from standing GitHub state.
                with conn:
                    conn.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?",
                        (json.dumps({
                            "terminal_pr_cleanup": False, "review_checkout_journal_retired_at": 100,
                        }), task_id),
                    )
                    prune_old_activity(conn, retention_days=1, vacuum=False)
                assert not conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                recovered = task_row()
                review_decision = "CHANGES_REQUESTED"
                review_comments.append({
                    "comment_id": "old-review", "author": "reviewer", "body": "Please fix this",
                    "state": "CHANGES_REQUESTED", "created_at": "1970-01-01T00:01:39Z",
                })
                assert poll(101, expect_handled=False) == recovered
                mergeable = "MERGEABLE"
                assert poll(102, expect_handled=False) == recovered
                if retry == "retired-merged":
                    pr_state = "MERGED"
                    completed = poll(103)
                    assert completed["status"] == "done"
                    assert json.loads(completed["metadata"])["terminal_pr_cleanup"] is False
                else:
                    mergeable = "UNKNOWN"
                    review_comments.append(dict(
                        review_comments[0], comment_id="new-review", created_at="1970-01-01T00:01:42Z",
                    ))
                    pending_meta = json.loads(poll(103)["metadata"])
                    new_ref = pending_meta["pending_review_builder_route"]["checkout_journal_id"]
                    details = conn.execute(
                        "SELECT details FROM task_activity WHERE id = ? AND task_id = ?", (new_ref, task_id),
                    ).fetchone()[0]
                    assert json.loads(details)["inventory"][str(vacated)] == replacement
                    assert pending_meta["processed_review_comment_ids"] == ["new-review"]
                assert removals == [vacated, locked]
                assert _terminal_worktree_identity(str(vacated)) == replacement
                return
            if retry.startswith("merged"):
                pr_state = "MERGED"
                completed = poll(3)
                assert completed["status"] == "done"
                assert completed["workspace_path"] == str(primary)
                completed_meta = json.loads(completed["metadata"])
                assert "pr_conflict_checkout_journal" not in completed_meta
                cleanup = completed_meta["terminal_pr_cleanup"]
                if retry == "merged":
                    assert cleanup["worktree_inventory"] == inventory
                else:
                    assert cleanup is False
                assert removals == [vacated, locked]
                assert _terminal_worktree_identity(str(vacated)) == replacement
                return
            assert poll(3) == parked
            assert removals == [vacated, locked]
            assert _terminal_worktree_identity(str(vacated)) == replacement
            if retry == "conflict-lost":
                assert not conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()
                return

            git("worktree", "remove", str(vacated))
            routed = poll(4)
            assert removals == [vacated, locked, locked, primary]
            assert (routed["status"], routed["assignee"]) == ("todo", "zf-orchestrator")
            assert json.loads(routed["metadata"])["conflict_retries"] == 4
            assert "pr_conflict_checkout_journal" not in json.loads(routed["metadata"])
            with conn:
                prune_old_activity(conn, retention_days=1, vacuum=False)
            assert not conn.execute("SELECT 1 FROM task_activity WHERE id = ?", (journal_id,)).fetchone()


@pytest.mark.parametrize("path", ["done", "merged", "conflict", "changes-requested"])
def test_parent_review_cap_fact_does_not_authorize_replacement_checkout(
    initialized_db, git_repo, path,
):
    from dispatcher import worktree
    from dispatcher.scheduler import _checkout_revision, _finalize_terminal_done, _poll_pr_and_route_review

    task_id, pr_url = "cap-cutover", "https://github.com/org/repo/pull/13"
    branch = f"task/{task_id}"
    checkout = git_repo.with_name(f"{git_repo.name}-worktrees") / task_id / "primary"
    checkout.parent.mkdir(parents=True)
    run = subprocess.run

    def git(*args):
        return run(["git", *args], cwd=git_repo, check=True, capture_output=True, text=True).stdout.strip()

    git("worktree", "add", "-b", branch, str(checkout))
    original_revision = _checkout_revision(str(checkout))
    git("worktree", "remove", str(checkout))
    git("worktree", "add", str(checkout), branch)
    replacement = _terminal_worktree_identity(str(checkout))
    assert replacement is not None
    assert original_revision is not None and _checkout_revision(str(checkout)) != original_revision

    fact = {"path": str(checkout), "pr_url": pr_url, "revision": list(original_revision)}
    status = "done" if path == "done" else "blocked"
    meta = {"review_cap_checkout": fact}
    response = {
        "id": "PR_cutover", "url": pr_url, "headRefOid": git("rev-parse", branch),
        "state": "MERGED" if path == "merged" else "OPEN",
        "mergeable": "CONFLICTING" if path == "conflict" else "MERGEABLE",
        "reviewDecision": "CHANGES_REQUESTED" if path == "changes-requested" else None,
    }

    def observe(cmd, *args, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(response))
        return run(cmd, *args, **kwargs)

    with (
        closing(sqlite3.connect(initialized_db)) as conn,
        patch("dispatcher.scheduler.subprocess.run", side_effect=observe),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch.object(worktree, "_terminal_worktree_inventory", wraps=worktree._terminal_worktree_inventory) as capture,
    ):
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, workspace_path, pr_url, metadata, "
                "created_at, updated_at) VALUES (?, 'Cutover', ?, 'human', ?, ?, ?, 1, 1)",
                (task_id, status, str(checkout), pr_url, json.dumps(meta)),
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if path == "done":
            _finalize_terminal_done(conn.cursor(), row, meta, None, 2)
        else:
            assert _poll_pr_and_route_review(
                conn, conn.cursor(), row, meta, str(checkout), git_repo, None, None, initialized_db, 2,
            )
        if path == "conflict":  # Direct ingress cannot bypass the same ownership denial.
            _handle_pr_conflict_from_github(
                conn.cursor(), task_id, "Cutover", str(checkout), git_repo, None, initialized_db, None, 2,
                pr_url=pr_url, pr_head=response["headRefOid"], pr_id=response["id"],
                expected_source={"workspace": str(checkout), "inventory": {str(checkout): replacement}},
            )
        final = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        capture.assert_not_called()
        assert final["status"] == ("done" if path == "merged" else status)
        assert final["workspace_path"] == str(checkout)
        final_meta = json.loads(final["metadata"])
        assert final_meta["review_cap_checkout"] == fact
        if path == "merged":
            assert final_meta["terminal_pr_cleanup"] is False
        assert not conn.execute(
            "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'review_refresh_checkout_captured'",
            (task_id,),
        ).fetchone()
    assert _terminal_worktree_identity(str(checkout)) == replacement
