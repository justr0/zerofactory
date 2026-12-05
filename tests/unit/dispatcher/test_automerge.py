"""Unit tests for Auto-Merge / YOLO mode functionality.

Tests tag/label resolution, prompt injection, and dispatcher auto-merge execution.
"""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.github_pr import attempt_pr_automerge, is_task_automerge_enabled
from dispatcher.worker_spawner import spawn_agent_worker
from tests.unit.dispatcher.test_reviewer_prompt import (
    mock_native_worker,
    prompt_from_native_worker,
)


def test_is_task_automerge_enabled_board_default():
    """Board default automerge=True enables auto-merge when no task tags or labels override it."""
    task = {"tags": [], "metadata": {}}
    board_off = {"automerge": False}
    board_on = {"automerge": True}

    assert is_task_automerge_enabled(task, board_off) is False
    assert is_task_automerge_enabled(task, board_on) is True
    assert is_task_automerge_enabled(task, None) is False


def test_is_task_automerge_enabled_task_tags_override():
    """Task tags 'automerge' or 'yolo' enable auto-merge even if board default is False."""
    board_off = {"automerge": False}

    assert is_task_automerge_enabled({"tags": ["automerge"]}, board_off) is True
    assert is_task_automerge_enabled({"tags": ["yolo"]}, board_off) is True
    assert is_task_automerge_enabled({"tags": "tag:automerge"}, board_off) is True
    assert is_task_automerge_enabled({"tags": json.dumps(["yolo"])}, board_off) is True


def test_is_task_automerge_enabled_hitl_override_wins():
    """Opt-out tags 'hitl' or 'manual-review' force HITL even if board default is True."""
    board_on = {"automerge": True}

    assert is_task_automerge_enabled({"tags": ["hitl"]}, board_on) is False
    assert is_task_automerge_enabled({"tags": ["manual-review"]}, board_on) is False
    assert is_task_automerge_enabled({"tags": ["yolo", "hitl"]}, board_on) is False


def test_is_task_automerge_enabled_jira_labels():
    """External issue automerge labels are ignored; hitl/manual-review still opt out."""
    board_off = {"automerge": False}
    board_on = {"automerge": True}

    task_yolo = {
        "tags": [],
        "metadata": {"external_issue": {"labels": ["automerge", "backend"]}},
    }
    assert is_task_automerge_enabled(task_yolo, board_off) is False

    task_hitl = {
        "tags": [],
        "metadata": {"external_issue": {"labels": ["hitl", "security"]}},
    }
    assert is_task_automerge_enabled(task_hitl, board_on) is False


def test_attempt_pr_automerge_skip_git(monkeypatch):
    """When ZEROFACTORY_SKIP_GIT is set, attempt_pr_automerge succeeds immediately."""
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    ok, msg = attempt_pr_automerge("https://github.com/org/repo/pull/1", Path("/tmp"))
    assert ok is True
    assert "skip-git" in msg


def test_attempt_pr_automerge_empty_url(monkeypatch):
    """Empty PR URL returns False."""
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    ok, msg = attempt_pr_automerge("", Path("/tmp"))
    assert ok is False
    assert "No PR URL" in msg


@patch("subprocess.run")
@pytest.mark.parametrize("state", ["MERGED", "OPEN"])
def test_attempt_pr_automerge_success(mock_run, monkeypatch, state):
    """The merge command may succeed before a merge queue completes."""
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    mock_run.side_effect = [
        MagicMock(returncode=0, stdout="", stderr=""),
        MagicMock(returncode=0, stdout=json.dumps({"state": state})),
    ]
    url = "https://github.com/org/repo/pull/10"
    ok, msg = attempt_pr_automerge(url, Path("/tmp"))
    assert ok is True
    assert msg == (
        "Squash merged successfully" if state == "MERGED" else "Auto-merge enabled for GitHub CI completion"
    )
    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["gh", "pr", "merge", url, "--squash"],
        ["gh", "pr", "view", url, "--json", "state"],
    ]


@pytest.mark.parametrize("blocked_immediately", [False, True])
def test_attempt_pr_automerge_never_merges_a_replaced_approved_head(monkeypatch, blocked_immediately):
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    url = "https://github.com/org/repo/pull/10"
    approved = "a" * 40
    current = "b" * 40 if blocked_immediately else approved
    attempted = []

    def gh_merge(cmd, **_kwargs):
        nonlocal current
        assert cmd[:4] == ["gh", "pr", "merge", url]
        expected = cmd[cmd.index("--match-head-commit") + 1]
        assert expected == approved
        attempted.append("--auto" in cmd)
        if current != expected:
            return MagicMock(returncode=1, stderr="Head SHA does not match")
        current = "b" * 40  # The branch advances before the fallback command.
        return MagicMock(returncode=1, stderr="required status checks are in progress")

    with patch("dispatcher.github_pr.subprocess.run", side_effect=gh_merge):
        ok, msg = attempt_pr_automerge(url, Path("/tmp"), expected_head=approved)
    assert not ok and msg == "Head SHA does not match"
    assert attempted == ([False] if blocked_immediately else [False, True])


@patch("subprocess.run")
def test_attempt_pr_automerge_fallback_to_auto(mock_run, monkeypatch):
    """When status checks are required, falls back to gh pr merge --auto."""
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    # First call fails because checks are required; second call with --auto succeeds
    mock_run.side_effect = [
        MagicMock(
            returncode=1, stdout="", stderr="required status checks are in progress"
        ),
        MagicMock(returncode=0, stdout="Auto-merge enabled\n", stderr=""),
    ]

    ok, msg = attempt_pr_automerge("https://github.com/org/repo/pull/10", Path("/tmp"))
    assert ok is True
    assert "Auto-merge enabled" in msg
    assert mock_run.call_count == 2
    assert mock_run.call_args.args[0] == [
        "gh", "pr", "merge", "https://github.com/org/repo/pull/10", "--auto", "--squash",
    ]


@pytest.mark.parametrize(
    ("assignee", "automerge", "directive"),
    [
        ("zf-builder", True, "This task is operating in Auto-Merge mode"),
        (
            "zf-reviewer",
            True,
            "This PR will be automatically merged into the target branch",
        ),
        ("zf-builder", False, None),
    ],
)
def test_worker_prompt_automerge_injection(
    tmp_path, monkeypatch, assignee, automerge, directive
):
    """Enabled builders and reviewers receive their auto-merge directive."""
    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE boards (slug TEXT PRIMARY KEY, automerge INTEGER)")
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, tags TEXT, metadata TEXT, repo_alias TEXT)"
    )
    conn.execute("INSERT INTO boards VALUES ('test-board', ?)", (automerge,))
    conn.execute("INSERT INTO tasks VALUES ('t1', '[]', '{}', 'main-repo')")
    conn.commit()
    conn.close()

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")

    with (
        mock_native_worker(db_file) as mock_popen,
        patch(
            "dispatcher.check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
    ):
        spawn_agent_worker(
            task_id="t1",
            title="Fix bug",
            description="Fixing something",
            priority="P1",
            assignee=assignee,
            workspace_path=str(tmp_path),
            branch_name="task/t1",
            board_slug="test-board",
        )
    prompt = prompt_from_native_worker(mock_popen)
    assert ("🚨 CRITICAL: AUTO-MERGE ACTIVE" in prompt) is automerge
    if directive is not None:
        assert directive in prompt


def _init_automerge_poll_task(tmp_path, starting_status, *, board_automerge=1, tags=()):
    db_file = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE boards (slug TEXT PRIMARY KEY, automerge INTEGER)")
    conn.execute(
        """CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT,
            assignee TEXT,
            status TEXT,
            board_slug TEXT,
            repo_alias TEXT,
            pr_url TEXT,
            tags TEXT,
            workspace_path TEXT,
            metadata TEXT,
            updated_at INTEGER,
            blocked_reason TEXT
        )"""
    )
    conn.execute(
        "CREATE TABLE board_repositories (board_slug TEXT, repo_alias TEXT, additional_reviewer_usernames TEXT)"
    )
    conn.execute(
        "CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE task_activity (id INTEGER PRIMARY KEY, task_id TEXT, actor TEXT, action TEXT, details TEXT, created_at INTEGER)"
    )

    conn.execute("INSERT INTO boards VALUES ('test-board', ?)", (board_automerge,))
    conn.execute("INSERT INTO board_repositories VALUES ('test-board', 'repo-1', '[]')")
    metadata = {
        "blocked_reason": "Approved for merge",
        "blocked_reason_type": "approved",
    }
    if starting_status == "todo":
        metadata["reviewer_orphan_recovered"] = True
    conn.execute(
        """INSERT INTO tasks VALUES (
            'task-100', 'Auto-merge feature', 'zf-reviewer', ?, 'test-board',
            'repo-1', 'https://github.com/org/repo/pull/100', ?, '/tmp/ws/100',
            ?, 1000, 'Approved for merge'
        )""",
        (starting_status, json.dumps(tags), json.dumps(metadata)),
    )
    conn.commit()
    return conn, db_file


@pytest.mark.parametrize("starting_status", ["blocked", "todo"])
def test_scheduler_automerge_on_approval(tmp_path, starting_status):
    """When zf-reviewer approves and automerge is enabled, scheduler auto-merges and moves task to done."""
    from dispatcher.scheduler import _poll_pr_and_route_review

    conn, db_file = _init_automerge_poll_task(tmp_path, starting_status)

    cursor = conn.cursor()
    cursor.execute("SELECT * FROM tasks WHERE id = 'task-100'")
    row = cursor.fetchone()

    # Mock gh pr view returning APPROVED reviewDecision and open state
    fake_pr_view = {
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "url": "https://github.com/org/repo/pull/100",
        "mergeable": "MERGEABLE",
        "headRefOid": "abc1234",
    }

    def fake_subprocess_run(cmd, *args, **kwargs):
        if "view" in cmd:
            return MagicMock(returncode=0, stdout=json.dumps(fake_pr_view), stderr="")
        if "merge" in cmd:
            return MagicMock(returncode=0, stdout="Merged\n", stderr="")
        if "api" in cmd:
            return MagicMock(returncode=0, stdout="[]", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("subprocess.run", side_effect=fake_subprocess_run),
        patch("dispatcher._remove_worktree"),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch("dispatcher._delete_remote_branch"),
    ):
        result = _poll_pr_and_route_review(
            conn=conn,
            cursor=cursor,
            row=row,
            meta=json.loads(row["metadata"]),
            workspace_path="/tmp/ws/100",
            repo_path=tmp_path,
            board_slug="test-board",
            tenant=None,
            db_path=db_file,
            now=2000,
        )

        assert result is True

        # Task should now be in 'done' status
        cursor.execute("SELECT status, blocked_reason, metadata FROM tasks WHERE id = 'task-100'")
        updated_task = cursor.fetchone()
        assert updated_task["status"] == "done"
        assert updated_task["blocked_reason"] is None
        assert "blocked_reason" not in json.loads(updated_task["metadata"])
        assert "blocked_reason_type" not in json.loads(updated_task["metadata"])

        # Activity row should record 'automerged'
        cursor.execute(
            "SELECT action, details FROM task_activity WHERE task_id = 'task-100'"
        )
        act = cursor.fetchone()
        assert act is not None
        assert act["action"] == "automerged"
        assert "Auto-Merge mode" in act["details"]

    conn.close()


@pytest.mark.parametrize(
    ("pr_state", "resolution", "expected_status", "action", "branch_disagrees"),
    [
        ("MERGED", "verified", "done", "merged", False),
        ("CLOSED", "verified", "done", "closed", False),
        ("MERGED", "different-node", "blocked", None, False),
        ("MERGED", "auth-failure", "blocked", None, False),
        ("MERGED", "missing-url", "blocked", None, False),
        ("MERGED", "empty-response", "blocked", None, False),
        ("MERGED", "verified", "done", "merged", True),
    ],
)
def test_scheduler_verifies_renamed_saved_pr_fallback(
    tmp_path, pr_state, resolution, expected_status, action, branch_disagrees
):
    from dispatcher.scheduler import _finalize_terminal_done, _poll_pr_and_route_review

    conn, db_file = _init_automerge_poll_task(tmp_path, "blocked")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS task_activity "
        "(id INTEGER PRIMARY KEY, task_id TEXT, actor TEXT, action TEXT, details TEXT, created_at INTEGER)"
    )
    workspace = tmp_path / "retained-checkout"
    workspace.mkdir()
    marker = workspace / "unpublished.txt"
    marker.write_text("work not owned by the terminal PR", encoding="utf-8")
    with conn:
        conn.execute("UPDATE tasks SET workspace_path = ?", (str(workspace),))
    row = conn.execute("SELECT * FROM tasks").fetchone()
    renamed_url = "https://github.com/org/renamed/pull/100"
    pr_data = {
        "state": pr_state,
        "url": renamed_url,
        "id": "PR_original",
        "headRefName": "task/task-100",
        "headRefOid": "a" * 40,
        "isCrossRepository": False,
    }
    if resolution == "missing-url":
        del pr_data["url"]

    commands = []

    def fake_run(cmd, **_kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            commands.append(cmd[3])
            if cmd[3] == "task/task-100":
                if branch_disagrees:
                    discovered = {"state": "OPEN", "url": "https://github.com/elsewhere/repo/pull/100"}
                    return MagicMock(returncode=0, stdout=json.dumps(discovered))
                return MagicMock(returncode=1, stdout="", stderr="no pull requests found")
            assert cmd[3] == row["pr_url"]
            stdout = "" if resolution == "empty-response" else json.dumps(pr_data)
            return MagicMock(returncode=0, stdout=stdout)
        assert cmd[:3] == ["gh", "api", "graphql"]
        commands.append("verify-rename")
        assert "followRenames: true" in cmd[6]
        assert cmd[7:] == ["-f", "owner=org", "-f", "repo=repo", "-F", "number=100"]
        original = {
            "id": "PR_other" if resolution == "different-node" else "PR_original",
            "url": renamed_url,
        }
        return MagicMock(
            returncode=int(resolution == "auth-failure"),
            stdout=json.dumps({"data": {"repository": {"pullRequest": original}}}),
        )

    with (
        patch("dispatcher.scheduler.subprocess.run", side_effect=fake_run),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch("dispatcher._delete_remote_branch") as delete_branch,
        patch(
            "dispatcher.scheduler._capture_terminal_worktrees",
            return_value={"worktree_inventory": {str(workspace): {"path": str(workspace)}}},
        ) as inventory,
        patch("dispatcher.scheduler._cleanup_terminal_pr_checkout") as cleanup,
    ):
        assert _poll_pr_and_route_review(
            conn, conn.cursor(), row, json.loads(row["metadata"]), str(workspace),
            tmp_path, "test-board", None, db_file, 2000,
        )
        if expected_status == "done":
            for now in (2001, 2002):
                done = conn.execute("SELECT * FROM tasks").fetchone()
                assert done["workspace_path"] == str(workspace)
                done_meta = json.loads(done["metadata"])
                assert done_meta["terminal_pr_cleanup"] is False
                _finalize_terminal_done(conn.cursor(), done, done_meta, done["repo_alias"], now)
        inventory.assert_called_once()
        cleanup.assert_not_called()
        delete_branch.assert_not_called()

    expected_commands = ["task/task-100", row["pr_url"]]
    if resolution not in {"missing-url", "empty-response"}:
        expected_commands.append("verify-rename")
    assert commands == expected_commands
    updated = conn.execute("SELECT status, metadata, workspace_path FROM tasks").fetchone()
    assert updated["status"] == expected_status
    metadata = json.loads(updated["metadata"])
    if expected_status == "done":
        assert metadata["terminal_pr_cleanup"] is False
    else:
        assert "terminal_pr_cleanup" not in metadata
    assert updated["workspace_path"] == str(workspace)
    assert marker.read_text(encoding="utf-8") == "work not owned by the terminal PR"
    assert [event["action"] for event in conn.execute("SELECT action FROM task_activity")] == (
        [action] if action else []
    )
    conn.close()


@pytest.mark.parametrize("ordinary_park_first", [False, True])
def test_scheduler_approval_park_history_survives_merge(tmp_path, ordinary_park_first):
    from dispatcher.scheduler import _poll_pr_and_route_review

    conn, db_file = _init_automerge_poll_task(tmp_path, "blocked")
    task_id = "task-100"
    pr_data = {
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "url": "https://github.com/org/repo/pull/100",
        "mergeable": "MERGEABLE",
    }

    def poll(now):
        # The dispatch cycle commits prior writes before each GitHub poll.
        conn.commit()
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert _poll_pr_and_route_review(
            conn,
            cursor,
            row,
            json.loads(row["metadata"]),
            row["workspace_path"],
            tmp_path,
            "test-board",
            None,
            db_file,
            now,
        )
        return cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    def blocked_history():
        return [
            tuple(row)
            for row in conn.execute(
                "SELECT actor, details, created_at FROM task_activity "
                "WHERE task_id = ? AND action = 'blocked' ORDER BY id",
                (task_id,),
            )
        ]

    with (
        patch(
            "subprocess.run",
            return_value=MagicMock(returncode=0, stdout=json.dumps(pr_data)),
        ),
        patch("dispatcher.fetch_pr_review_comments", return_value=[]),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch("dispatcher._remove_worktree"),
        patch("dispatcher._delete_remote_branch"),
        patch("dispatcher.attempt_pr_automerge") as attempt,
    ):
        expected = []
        if ordinary_park_first:
            conn.execute("UPDATE boards SET automerge = 0")
            reason = "Reviewer approved; awaiting human merge"
            first = poll(2000)
            assert (first["status"], first["assignee"], first["blocked_reason"]) == (
                "blocked",
                "human",
                reason,
            )
            assert json.loads(first["metadata"])["blocked_reason"] == reason
            poll(2100)
            attempt.assert_not_called()
            expected.append(("dispatcher", reason, 2000))
            assert blocked_history() == expected
            conn.execute("UPDATE boards SET automerge = 1")
        else:
            # The park's SQL wrote no row, so no status history may be emitted.
            conn.execute(
                "CREATE TRIGGER ignore_park BEFORE UPDATE ON tasks "
                "WHEN NEW.assignee = 'human' BEGIN SELECT RAISE(IGNORE); END"
            )
            attempt.return_value = (False, "Failure on a superseded park.")
            unchanged = poll(2100)
            assert unchanged["assignee"] == "zf-reviewer"
            assert unchanged["blocked_reason"] == "Approved for merge"
            assert not blocked_history()
            conn.execute("DROP TRIGGER ignore_park")

        error = f"Merge failed: {'x' * 110}\nAdditional diagnostic detail."
        for step, detail in [(2200, error), (2400, "A different merge failure.")]:
            attempt.return_value = (False, detail)
            reason = f"Reviewer approved; auto-merge failed ({detail[:80]}); awaiting human merge"
            for now in (step, step + 100):
                parked = poll(now)
                assert (parked["status"], parked["assignee"], parked["blocked_reason"]) == (
                    "blocked",
                    "human",
                    reason,
                )
                assert json.loads(parked["metadata"])["blocked_reason"] == reason
            expected.append(("dispatcher", reason, step))
            assert blocked_history() == expected

        attempt.return_value = (True, "Squash merged successfully")
        merged = poll(2600)
        assert (merged["status"], merged["blocked_reason"]) == ("done", None)
        assert "blocked_reason" not in json.loads(merged["metadata"])
        assert blocked_history() == expected
        assert conn.execute(
            "SELECT count(*) FROM task_activity WHERE task_id = ? AND action = 'approved'",
            (task_id,),
        ).fetchone()[0] == len(expected)

    conn.close()


def test_scheduler_automerge_on_approval_with_task_tags_override(tmp_path):
    """When board automerge is disabled (0), task tag 'automerge' still triggers auto-merge on approval."""
    from dispatcher.scheduler import _poll_pr_and_route_review

    conn, db_file = _init_automerge_poll_task(
        tmp_path, "blocked", board_automerge=0, tags=["automerge", "cat:documentation"]
    )
    cursor = conn.cursor()
    row = cursor.execute("SELECT * FROM tasks WHERE id = 'task-100'").fetchone()

    fake_pr_view = {
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "url": row["pr_url"],
        "mergeable": "MERGEABLE",
        "headRefOid": "def5678",
    }

    def fake_subprocess_run(cmd, *args, **kwargs):
        if "view" in cmd:
            return MagicMock(returncode=0, stdout=json.dumps(fake_pr_view), stderr="")
        if "merge" in cmd:
            return MagicMock(returncode=0, stdout="Merged\n", stderr="")
        if "api" in cmd:
            return MagicMock(returncode=0, stdout="[]", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("subprocess.run", side_effect=fake_subprocess_run),
        patch("dispatcher._remove_worktree"),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch("dispatcher._delete_remote_branch"),
    ):
        result = _poll_pr_and_route_review(
            conn=conn,
            cursor=cursor,
            row=row,
            meta=json.loads(row["metadata"]),
            workspace_path=row["workspace_path"],
            repo_path=tmp_path,
            board_slug="test-board",
            tenant=None,
            db_path=db_file,
            now=2000,
        )

        assert result is True

        cursor.execute("SELECT status FROM tasks WHERE id = 'task-100'")
        updated_task = cursor.fetchone()
        assert updated_task["status"] == "done"

        cursor.execute(
            "SELECT action, details FROM task_activity WHERE task_id = 'task-100'"
        )
        act = cursor.fetchone()
        assert act is not None
        assert act["action"] == "automerged"

    conn.close()


def test_scheduler_automerge_on_approval_fallback_tags_query(tmp_path):
    """If row is missing tags column, scheduler falls back to querying tags from tasks table."""
    from dispatcher.scheduler import _poll_pr_and_route_review

    conn, db_file = _init_automerge_poll_task(
        tmp_path, "blocked", board_automerge=0, tags=["automerge"]
    )
    cursor = conn.cursor()
    # Explicitly omit tags column from row to test the fallback query
    cursor.execute(
        "SELECT id, title, assignee, status, board_slug, repo_alias, pr_url, workspace_path, metadata FROM tasks WHERE id = 'task-100'"
    )
    row = cursor.fetchone()
    assert "tags" not in row.keys()

    fake_pr_view = {
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "url": row["pr_url"],
        "mergeable": "MERGEABLE",
        "headRefOid": "ghi9012",
    }

    def fake_subprocess_run(cmd, *args, **kwargs):
        if "view" in cmd:
            return MagicMock(returncode=0, stdout=json.dumps(fake_pr_view), stderr="")
        if "merge" in cmd:
            return MagicMock(returncode=0, stdout="Merged\n", stderr="")
        if "api" in cmd:
            return MagicMock(returncode=0, stdout="[]", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("subprocess.run", side_effect=fake_subprocess_run),
        patch("dispatcher._remove_worktree"),
        patch("dispatcher.stop_task_worker", return_value=True),
        patch("dispatcher._delete_remote_branch"),
    ):
        result = _poll_pr_and_route_review(
            conn=conn,
            cursor=cursor,
            row=row,
            meta=json.loads(row["metadata"]),
            workspace_path=row["workspace_path"],
            repo_path=tmp_path,
            board_slug="test-board",
            tenant=None,
            db_path=db_file,
            now=2000,
        )

        assert result is True

        cursor.execute("SELECT status FROM tasks WHERE id = 'task-100'")
        assert cursor.fetchone()["status"] == "done"

    conn.close()
