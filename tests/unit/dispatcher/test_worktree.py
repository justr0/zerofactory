"""Unit tests for dispatcher/worktree.py: worktree provisioning, cleanup, timeouts, and conflict routing."""

import json
import os
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import pull_and_merge_main, worktree_provision
from dispatcher.process_manager import StopMarkerError
from dispatcher.scheduler import _checkout_revision, _safe_task_workspace_path
from dispatcher.worktree import (
    _delete_remote_branch,
    _handle_local_merge_conflict,
    _handle_pr_conflict_from_github,
    _handle_precommit_failure,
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
    repo_path: Path,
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


def _add_repo_rows(conn: sqlite3.Connection, rows: list[tuple[str, str, str]]) -> None:
    conn.execute(
        "CREATE TABLE board_repositories (id INTEGER PRIMARY KEY, board_slug TEXT, repo_alias TEXT, git_url TEXT, target_branch TEXT)"
    )
    conn.executemany(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch) "
        "VALUES (?, ?, ?, 'main')", rows,
    )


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
        "INSERT INTO tasks (id, title, status, assignee, updated_at, board_slug, repo_alias) "
        "VALUES ('t-101', 'Multi Repo Task', 'todo', 'zf-builder', 1000, 'test-board', 'prim')"
    )
    conn.commit()

    cur = conn.cursor()
    # Intercept home directory to isolate worktrees under tmp_path / "home"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    real_run = subprocess.run

    def interrupt_sibling(command, **kwargs):
        if command[:4] == ["git", "worktree", "add", "--detach"]:
            raise _CheckoutSetupInterrupted
        return real_run(command, **kwargs)

    with (
        patch("dispatcher.worktree.Path.home", return_value=fake_home),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
    ):
        def setup():
            return setup_worktree(
                cur, "t-101", "Multi Repo Task", "zf-builder", None, db_path,
                board_slug="test-board", repo_alias="prim",
            )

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
    _add_repo_rows(conn, [("test-board", "different_alias", "unused")])
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, board_slug, repo_alias) "
        "VALUES ('t-exist', 'Existing WT Task', 'zf-builder', 'test-board', 'different_alias')"
    )
    conn.commit()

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
        patch("dispatcher.stop_task_worker", return_value=True) as stop,
        patch("dispatcher.worktree.subprocess.run", side_effect=advance_upstream_and_interrupt),
        pytest.raises(_CheckoutSetupInterrupted),
    ):
        route()
    stop.assert_called_once()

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
        "superseded-during-setup",
        "retry",
        "recovery",
        "recovery-dot",
        "recovery-unowned",
        "recovery-unsafe",
        "park",
        "history-rejected",
    ],
)
def test_github_pr_conflict_checkout_and_reason_outcomes(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3")
    rejection = {
        "marker-error": StopMarkerError,
        "foreign-marker-error": ForeignStopMarkerError,
        "unrelated-error": RuntimeError,
    }.get(outcome)
    recovery = outcome.startswith("recovery")
    cap = recovery or outcome in {"park", "history-rejected"}
    provision = outcome in {"retry", "superseded-during-setup"}
    stop_fails = rejection is not None or outcome == "unconfirmed"
    db_path, repo = tmp_path / "board.db", tmp_path / "repo"
    checkout = tmp_path / "repo-worktrees" / "conflict" / "checkout"
    checkout.mkdir(parents=True)
    persisted = str(checkout)
    if outcome in {"recovery-dot", "superseded-checkout-spelling"}:
        persisted += "/."
    other = checkout.with_name("other")
    validated = str(other) if outcome == "recovery-unowned" else persisted
    if outcome == "recovery-unsafe":
        validated = persisted = str(tmp_path / "outside")
    workspace = _safe_task_workspace_path(validated, None, "conflict", repo, "test")
    assert workspace == (
        None if outcome == "recovery-unsafe" else str(Path(validated).resolve())
    )

    def supersede(column, value):
        with closing(sqlite3.connect(db_path, timeout=0)) as writer, writer:
            writer.execute(f"UPDATE tasks SET {column} = ?", (value,))
        initial[column] = value

    def stop(task_id, cursor, *, worker_teardown_snapshot):
        assert not cursor.connection.in_transaction
        assert worker_teardown_snapshot == {
            key: initial[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }
        if rejection:
            raise rejection("stop failed")
        if outcome == "superseded":
            supersede("blocked_reason", "Operator pause")
        if outcome == "superseded-checkout-spelling":
            supersede("workspace_path", str(checkout))
        return not stop_fails

    def setup_checkout(cursor, task_id, *_args, expected_task, **_kwargs):
        assert not cursor.connection.in_transaction
        assert dict(expected_task) == initial
        if outcome == "superseded-during-setup":
            supersede("blocked_reason", "Operator pause")
        cursor.execute(
            "UPDATE tasks SET workspace_path = ?, branch_name = ? WHERE id = ?",
            (str(other), f"task/{task_id}", task_id),
        )
        return str(other)

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        _init_tasks_db(conn)
        if outcome in {"park", "history-rejected"}:
            persisted = workspace = None
        status, assignee = (
            ("running", "zf-reviewer") if stop_fails else ("blocked", "human")
        )
        reason = None if stop_fails else "Reviewer park"
        meta = {}
        if cap:
            meta.update(
                conflict_retries=3, orchestrator_recovery_count=int(not recovery)
            )
            meta["blocked_reason"] = reason
        conn.execute(
            "INSERT INTO tasks (id, status, assignee, blocked_reason, metadata, workspace_path) "
            "VALUES ('conflict', ?, ?, ?, ?, ?)",
            (status, assignee, reason, json.dumps(meta), persisted),
        )
        expected = nullcontext()
        if outcome == "history-rejected":
            conn.execute(
                "CREATE TRIGGER reject_activity BEFORE INSERT ON task_activity "
                "WHEN NEW.action = 'pr_conflict_failed' "
                "BEGIN SELECT RAISE(ABORT, 'conflict audit rejected'); END"
            )
            expected = pytest.raises(sqlite3.IntegrityError, match="conflict audit rejected")
        elif outcome == "unrelated-error":
            expected = pytest.raises(RuntimeError, match="stop failed")
        conn.commit()
        expected_task = conn.execute("SELECT * FROM tasks").fetchone()
        initial = dict(expected_task)
        with (
            patch("dispatcher.stop_task_worker", side_effect=stop) as stopped,
            patch("dispatcher._remove_worktree") as remove,
            patch("dispatcher.setup_worktree", side_effect=setup_checkout) as setup,
            expected,
        ):
            _handle_pr_conflict_from_github(
                conn.cursor(), "conflict", "Feature", workspace, repo, None, db_path, None, 1001,
                expected_task=expected_task,
            )
        assert not conn.in_transaction
        final = dict(conn.execute("SELECT * FROM tasks").fetchone())
        audit = [tuple(row) for row in conn.execute(
            "SELECT action, actor, details FROM task_activity ORDER BY id"
        )]
        comments = [row[0] for row in conn.execute("SELECT body FROM task_comments")]

    recovers = recovery and outcome != "recovery-unowned"
    assert stopped.call_count == int(outcome != "recovery-unowned")
    assert setup.call_count == int(provision)
    if provision or (recovers and workspace is not None):
        remove.assert_called_once_with(workspace, repo)
    else:
        remove.assert_not_called()
    if not recovers and outcome not in {"retry", "park"}:
        assert final == initial and not audit and not comments
        return

    meta = json.loads(final["metadata"])
    state = (final["status"], final["assignee"], final["blocked_reason"])
    history = [("status_change", "dispatcher", f"blocked -> {state[0]}")]
    if outcome == "retry":
        assert state == ("todo", "zf-builder", None)
        assert final["workspace_path"] == str(other) and meta["conflict_retries"] == 1
        assert audit == history + [(
            "pr_conflict", "dispatcher",
            "GitHub PR is conflicting with main branch. Routed to zf-builder to resolve conflicts.",
        )]
        assert len(comments) == 1
        return

    diagnosis = "GitHub PR conflict resolution exceeded 3 attempts"
    assert meta["conflict_retries"] == 4
    if outcome == "park":
        assert state == ("blocked", "human", diagnosis)
        assert (meta["blocked_reason_type"], meta["blocked_reason"]) == ("stuck", diagnosis)
        history.append(("blocked", "dispatcher", diagnosis))
        destination = "blocked for manual review and resolution"
    else:
        assert state == ("todo", "zf-orchestrator", None)
        assert meta["failure_summary"] == diagnosis and "blocked_reason" not in meta
        destination = "todo for zf-orchestrator recovery"
    assert audit == history + [
        ("pr_conflict_failed", "dispatcher", f"{diagnosis}. Moved to {destination}.")
    ]
    assert f"**{state[0]}** {destination.split(' ', 1)[1]}." in comments[0]


def test_github_pr_conflict_rejects_repository_retarget_during_worker_stop(tmp_path):
    db_path = tmp_path / "tasks.db"
    repo = tmp_path / "repo"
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


@pytest.mark.parametrize("contender", ["retarget", "reservation", "already-reserved"])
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
        if contender == "already-reserved":
            assert conn.execute("SELECT * FROM tasks").fetchone() == initial

    stopped.assert_called_once()
    if contender == "already-reserved":
        removed.assert_not_called()
        provisioned.assert_not_called()
        assert _checkout_revision(str(checkout)) == revision
    else:
        removed.assert_called_once_with(str(checkout), git_repo)
        provisioned.assert_called_once()
        assert not checkout.exists()
