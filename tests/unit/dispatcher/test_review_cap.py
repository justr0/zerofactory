"""Unit tests for Review Cap (2 rounds per commit) and Review Comment Filtering.

Tests:
1. is_reviewer_approval_comment:
   - Approval verdicts with non-blocking phrases like "no test changes needed"
   - Explicit approval phrases (APPROVED for human review, verdict: approve, etc.)
   - Rejection when changes are requested ("please fix", "changes requested", etc.)
2. is_actionable_review_comment:
   - Filters out builder verification notes ([AI:zf-builder] Builder verification...)
   - Filters out builder resolution summaries and dedup notes
   - Filters out approval comments
   - Preserves actionable reviewer feedback and change requests
3. Dispatch cycle 2-round review cap per commit:
   - Round 1 critique on commit -> routes to builder (commit_review_count = 1)
   - Round 2 critique on commit -> routes to builder (commit_review_count = 2)
   - Round 3 critique on same commit -> hits 2-round cap -> escalates to human review (assignee='human', status='blocked')
   - New commit SHA from builder -> resets commit_review_count to 0
   - Builder status comments do not bounce the task back to builder
"""

import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import dispatcher
from dispatcher import (
    is_actionable_review_comment,
    is_reviewer_approval_comment,
    process_manager,
    run_dispatch_cycle,
    scheduler,
    worktree_provision,
)
from dispatcher.github_pr import _AUTOMERGE_QUEUED, is_reviewer_pass_verdict
from dispatcher.scheduler import _poll_pr_and_route_review
from dispatcher.worktree import _remove_terminal_task_checkout, _terminal_worktree_identity
from migrations import run_migrations


class TestReviewerApprovalComment:
    def test_approval_with_no_test_changes_needed(self):
        body = (
            "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Correctness & Tests — APPROVED for human review\n\n"
            "- npm test: 224 passed / 0 failed. No test changes needed, exactly as the task predicted.\n"
            "Good fix."
        )
        assert is_reviewer_approval_comment(body) is True

    def test_approval_verdict_approve(self):
        body = "[AI:zf-reviewer] Verdict: Approve\n\nLooks clean and well structured."
        assert is_reviewer_approval_comment(body) is True

    def test_approval_state(self):
        assert is_reviewer_approval_comment("", state="APPROVED") is True

    def test_approval_for_human_review(self):
        body = "[AI:zf-reviewer] [Reviewer Feedback] Approved for human review."
        assert is_reviewer_approval_comment(body) is True

    def test_approval_lgtm(self):
        body = "Looks good to me! Ready for human review."
        assert is_reviewer_approval_comment(body) is True

    def test_rejection_changes_requested(self):
        body = (
            "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Correctness & Tests\n\n"
            "Changes requested:\n"
            "1. Please fix null pointer exception on line 42.\n"
            "2. Add test coverage for missing parameter."
        )
        assert is_reviewer_approval_comment(body) is False

    def test_rejection_needs_work(self):
        body = "[AI:zf-reviewer] Needs work: please handle edge case where input is empty list."
        assert is_reviewer_approval_comment(body) is False

    def test_not_approval_just_round_header(self):
        body = "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Checking edge cases in validation."
        assert is_reviewer_approval_comment(body) is False


class TestActionableReviewComment:
    def test_filters_approval_comment(self):
        comment = {
            "author": "zf-reviewer",
            "body": "[AI:zf-reviewer] [Reviewer Feedback] Approved for human review.",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder")
            is False
        )

    def test_filters_builder_verification_note(self):
        comment = {
            "author": "ntsd",
            "body": "[AI:zf-builder] Builder verification (Round 2): the alias-only refactor from commit 503fffb verified cleanly.",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder")
            is False
        )

    def test_filters_builder_resolution_summary(self):
        comment = {
            "author": "zf-builder",
            "body": "[AI:zf-builder] Resolution summary: fixed the comments from Round 1.",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder")
            is False
        )

    def test_filters_dedup_note(self):
        comment = {
            "author": "zf-orchestrator",
            "body": "[AI:zf-builder] Dedup note: skipped duplicate task.",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder")
            is False
        )

    def test_filters_builder_assignee_author(self):
        comment = {
            "author": "my-builder-bot",
            "body": "I have updated the implementation.",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="my-builder-bot")
            is False
        )

    def test_allows_actionable_reviewer_critique(self):
        comment = {
            "author": "zf-reviewer",
            "body": "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Please fix the error handling in sync().",
            "state": "COMMENTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )

    def test_allows_inline_review_comment(self):
        comment = {
            "author": "human-reviewer",
            "body": "Use Path.read_text() instead of open().",
            "state": "COMMENTED",
            "path": "src/utils.py",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )

    def test_allows_changes_requested_state(self):
        comment = {
            "author": "reviewer1",
            "body": "See inline comments.",
            "state": "CHANGES_REQUESTED",
        }
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )


def _init_test_db(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        run_migrations(conn)
        # Keep the unboarded worktree layout while satisfying the task foreign key.
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('', 0, 0)"
        )


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    _init_test_db(path)
    return path


def _managed_workspace(repo_path: Path, task_id: str) -> Path:
    workspace = repo_path.parent / f"{repo_path.name}-worktrees" / task_id
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _mock_review_checkout(root, *, setup_worktree=None):
    def setup(cursor, task_id, *_args, persist=True, **_kwargs):
        workspace = str(_managed_workspace(root, task_id))
        if persist:
            with cursor.connection:
                cursor.execute(
                    "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, "
                    "branch_name = ? WHERE id = ?",
                    (workspace, f"task/{task_id}", task_id),
                )
        return workspace

    return patch.object(dispatcher, "setup_worktree", side_effect=setup_worktree or setup)


def _setup_task_worktree(conn, db_path, task_id, repo):
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return dispatcher.setup_worktree(
        cursor, task_id, row["title"], "zf-builder", row["tenant"], db_path,
        board_slug=row["board_slug"], repo_path=repo,
        repo_alias=row["repo_alias"].strip() or None, expected_task=row,
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def review_repo(git_repo: Path) -> Path:
    _git(git_repo, "remote", "add", "origin", str(git_repo))
    return git_repo


def _seed_blocked_pr(
    conn, task_id, title, pr_url, meta, workspace, *,
    assignee="zf-reviewer", reason=None, automerge=False,
):
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO tasks (
            id, title, status, assignee, pr_url, metadata, workspace_kind,
            workspace_path, branch_name, blocked_reason, tags, created_at, updated_at
        )
        VALUES (?, ?, 'blocked', ?, ?, ?, 'dir', ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id, title, assignee, pr_url, json.dumps(meta),
            str(workspace) if workspace is not None else None, f"task/{task_id}",
            reason, '["automerge"]' if automerge else '[]', now, now,
        ),
    )


def _seed_blocked_reviewer(conn, task_id, title, pr_url, meta, workspace, *, automerge=False):
    reason = meta["blocked_reason"]
    _seed_blocked_pr(conn, task_id, title, pr_url, meta, workspace, reason=reason, automerge=automerge)
    conn.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, 'zf-reviewer', 'blocked', ?, 123)",
        (task_id, reason),
    )


def _blocked_history(conn, task_id):
    return conn.execute(
        "SELECT actor, details, created_at FROM task_activity "
        "WHERE task_id = ? AND action = 'blocked' ORDER BY id",
        (task_id,),
    ).fetchall()


def _activity_actions(conn, task_id):
    return [action for (action,) in conn.execute(
        "SELECT action FROM task_activity WHERE task_id = ? ORDER BY id", (task_id,),
    )]


def _reject_activity(conn, action):
    conn.execute(
        "CREATE TRIGGER reject_park BEFORE INSERT ON task_activity "
        f"WHEN NEW.action = '{action}' "
        "BEGIN SELECT RAISE(ABORT, 'park history rejected'); END"
    )


def _assert_feedback(conn, task_id, comment, header):
    author, body = comment["author"], comment["body"]
    cursor = conn.cursor()
    cursor.row_factory = None
    assert cursor.execute(
        "SELECT author, body FROM task_comments WHERE task_id = ?", (task_id,)
    ).fetchall() == [(author, f"{header}\n{body}")]
    assert cursor.execute(
        "SELECT actor, details FROM task_activity WHERE task_id = ? AND action = 'review_comment'",
        (task_id,),
    ).fetchall() == [(author, f"PR review comment on PR: {body}")]


@contextmanager
def _mock_pr_poll(
    db_path, repo_path, pr_url, head_sha, *,
    comments=None, decision="", state="OPEN", env=None, before_fetch=None, git_dir=None,
    real_stop=False, real_git=False, run_git=None, before_view=None,
    close_prs=None, head_branch=None, terminal_readback=None, view_pr=None, pr_id=None,
    queue_status="unknown",
):
    pr_data = dict(state=state, reviewDecision=decision, url=pr_url,
                   mergeable="MERGEABLE", headRefOid=head_sha)
    if pr_id is not None:
        pr_data["id"] = pr_id
    if head_branch is not None:
        pr_data.update(headRefName=head_branch, isCrossRepository=False)
        pr_data["headRepository"] = {"id": "R_original"}
        pr_data.setdefault("id", "PR_original")
    git_run = subprocess.run
    manual_url = None

    def run_command(cmd, *args, **kwargs):
        nonlocal manual_url
        if cmd[:3] == ["gh", "api", "graphql"]:
            fields = dict(arg.split("=", 1) for arg in cmd if "=" in arg)
            if "mergeQueueEntry" in fields.get("query", ""):
                assert fields["id"] == pr_data["id"]
                node = {
                    **pr_data,
                    "autoMergeRequest": {"enabledAt": "2026-01-01T00:00:00Z"} if queue_status == "auto" else None,
                    "mergeQueueEntry": {"id": "queue-entry"} if queue_status == "entry" else None,
                }
                if queue_status == "unknown":
                    node.pop("mergeQueueEntry")
                return MagicMock(returncode=0, stdout=json.dumps({"data": {"node": node}}))
            if "closePullRequest(" in fields.get("query", ""):
                assert close_prs is not None and manual_url is not None
                close_prs.append(manual_url)
                return MagicMock(returncode=0, stdout=json.dumps({"data": {
                    "closePullRequest": {"pullRequest": {"id": fields["id"], "state": "CLOSED"}},
                }}))
            return MagicMock(returncode=0, stdout=json.dumps({"data": {"repository": {
                "id": "R_original",
                "nameWithOwner": f"{fields['owner']}/{fields['repo']}",
                "ref": {
                    "name": fields["ref"].removeprefix("refs/heads/"), "prefix": "refs/heads/",
                    "target": {"oid": head_sha},
                    "associatedPullRequests": {"totalCount": 0, "pageInfo": {"hasNextPage": False}},
                },
            }}}))
        if "view" in cmd:
            if before_view is not None:
                before_view(cmd[3])
            if close_prs is not None and cmd[-1].startswith("url,state,"):
                manual_url = cmd[3]
                return MagicMock(returncode=0, stdout=json.dumps(
                    dict(pr_data, id=pr_id or "PR_original", state="OPEN", url=manual_url),
                ))
            if terminal_readback is not None and cmd[-1].startswith("url,state,"):
                return MagicMock(
                    returncode=0, stdout=json.dumps(dict(pr_data, state=terminal_readback)),
                )
            if view_pr is not None:
                return view_pr(cmd[3])
            return MagicMock(returncode=0, stdout=json.dumps(pr_data))
        if real_git and cmd[0] == "git":
            return git_run(cmd, *args, **kwargs)
        if git_dir is not None and cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout=str(git_dir))
        if run_git is not None and cmd[0] == "git":
            return run_git(cmd, *args, **kwargs)
        return MagicMock(returncode=1 if cmd[0] == "git" else 0, stdout="")

    def fetch_comments(**_kwargs):
        if before_fetch is not None:
            before_fetch()
        return comments if comments is not None else []

    with (
        patch.object(dispatcher, "get_dispatcher_lock_path", return_value=db_path.parent / "dispatcher.lock"),
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "", **(env or {})}),
        patch.object(dispatcher, "resolve_task_repo_path", return_value=repo_path),
        patch("dispatcher.scheduler.subprocess.run", side_effect=run_command),
        patch.object(dispatcher, "fetch_pr_review_comments", side_effect=fetch_comments),
        (
            patch.object(process_manager, "terminate_worker_process", return_value=False)
            if real_stop
            else patch.object(dispatcher, "stop_task_worker")
        ) as mock_stop,
    ):
        yield mock_stop


def _checkout_inode_identity(path):
    entry = Path(path).lstat()
    return {"workspace": str(Path(path).resolve()), "workspace_inode": f"{entry.st_dev}:{entry.st_ino}"}


@contextmanager
def _mock_terminal_inventory(identity=None):
    identity = identity or _checkout_inode_identity

    def inventory(path, *_args, expected_candidates=None):
        if not Path(path).is_dir():
            return None
        current = {str(Path(path).resolve()): identity(path)}
        return current if expected_candidates is None or current == expected_candidates else None

    with (
        patch("dispatcher.worktree._terminal_worktree_identity", side_effect=lambda path, **_: identity(path)),
        patch("dispatcher.worktree._terminal_worktree_inventory", side_effect=inventory),
    ):
        yield


PARK_PR_URL = "https://github.com/acme/repo/pull/7"
PARK_PR_URL_VARIANT = "https://GitHub.com/ACME/Repo/pull/7/files?diff=split#review"


def _fresh_scheduler():
    # Load a new scheduler module, without the first dispatcher's globals.
    spec = spec_from_file_location("dispatcher._restarted_scheduler", scheduler.__file__)
    assert spec is not None and spec.loader is not None
    restarted = module_from_spec(spec)
    spec.loader.exec_module(restarted)
    return restarted


def _seed_approval_task(
    db_path, task_id, meta, assignee, *, reason=None, automerge=False, workspace=None,
):
    with sqlite3.connect(db_path) as conn:
        _seed_blocked_pr(
            conn, task_id, "feat: approved once", PARK_PR_URL, meta, workspace,
            assignee=assignee, reason=reason, automerge=automerge,
        )


def _run_approval_polls(
    db_path, *, n=1, comments=None, decision="", before_fetch=None, state="OPEN",
    automerge_succeeds=False, remove_worktree=None,
    terminal_remove=None, head_branch=None, pr_id=None, repo_path=None, head_sha="a" * 40,
    direct_task_id=None, pr_url=PARK_PR_URL,
    before_view=None, terminal_identity=None, use_real_inventory=False,
):
    with (
        _mock_pr_poll(
            db_path, repo_path if repo_path is not None else db_path,
            pr_url, head_sha, comments=comments, decision=decision,
            state=state, env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"}, head_branch=head_branch,
            before_fetch=before_fetch, before_view=before_view, git_dir=db_path / ".git", pr_id=pr_id,
            real_git=repo_path is not None,
            terminal_readback="MERGED" if automerge_succeeds else None,
        ) as mock_stop,
        patch.object(dispatcher, "_remove_worktree", side_effect=remove_worktree) as mock_remove,
        _mock_review_checkout(repo_path if repo_path is not None else db_path),
        nullcontext() if use_real_inventory else _mock_terminal_inventory(terminal_identity),
        patch(
            "dispatcher.worktree._remove_terminal_task_checkout", side_effect=terminal_remove,
        ) as mock_terminal_remove,
        patch.object(
            dispatcher, "attempt_pr_automerge",
            return_value=(automerge_succeeds, "Merged." if automerge_succeeds else "Checks pending."),
        ),
    ):
        for _ in range(n):
            if direct_task_id is None:
                assert run_dispatch_cycle(db_path)["ok"] is True
            else:
                # Exercise the poller's legacy absolute-checkout path; full
                # dispatch validates candidates against a managed task root.
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()
                    row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (direct_task_id,)).fetchone()
                    assert _poll_pr_and_route_review(
                        conn, cursor, row, json.loads(row["metadata"]), row["workspace_path"],
                        repo_path, row["board_slug"], row["tenant"], db_path, 123,
                    ) is True
    return mock_stop, mock_terminal_remove if terminal_remove is not None else mock_remove


def _builder_verification_comment(comment_id):
    return {
        "comment_id": comment_id,
        "type": "pr_comment",
        "author": "zf-builder",
        "body": "[AI:zf-builder] Tests verified cleanly.",
        "state": "COMMENTED",
    }


class TestReviewCapPerCommit:
    @pytest.mark.parametrize(
        ("wrong_pr", "branch_state", "saved_state", "saved_reply_matches"),
        [
            ("https://github.com/other/repo/pull/7", "OPEN", "OPEN", True),
            ("https://github.com/other/repo/pull/7", "OPEN", "MERGED", True),
            ("https://github.com/other/repo/pull/7", "CLOSED", "CLOSED", True),
            ("https://github.com/other/repo/pull/7", "MERGED", "MERGED", False),
            ("https://github.com/acme/repo/pull/8", "OPEN", "OPEN", True),
        ],
    )
    def test_unbound_branch_cannot_route_or_authorize_cleanup(
        self, db_path, wrong_pr, branch_state, saved_state, saved_reply_matches,
    ):
        task_id = "t-unbound-pr-poll"
        branch = f"task/{task_id}"
        saved_pr = PARK_PR_URL_VARIANT
        workspace = _managed_workspace(db_path, task_id)
        head = "a" * 40
        meta = {"last_reviewed_commit": head, "commit_review_count": 1, "review_round": 1}
        task_query = "SELECT status, assignee, workspace_path, pr_url, metadata FROM tasks WHERE id = ?"
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "Private task title", saved_pr, meta, workspace)
            original = conn.execute(task_query, (task_id,)).fetchone()

        def view_pr(ref):
            if ref == branch:
                state, url = branch_state, wrong_pr
            else:
                assert ref == PARK_PR_URL
                state, url = saved_state, PARK_PR_URL if saved_reply_matches else wrong_pr + "2"
            return subprocess.CompletedProcess([], 0, json.dumps({
                "id": "PR_polled", "state": state, "url": url,
                "reviewDecision": "CHANGES_REQUESTED", "mergeable": "MERGEABLE",
                "headRefName": branch, "headRefOid": head, "isCrossRepository": False,
                "headRepository": {"id": "R_polled"},
            }), "")

        views = []
        with (
            _mock_pr_poll(
                db_path, db_path, PARK_PR_URL, head, view_pr=view_pr, before_view=views.append,
                env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2", "ZEROFACTORY_REVIEW_CAP_ARBITRATION": "1"},
            ) as stop,
            patch("dispatcher.review_cap_arbitration.arbiter_profile_available", return_value=True),
            patch("dispatcher.review_cap_arbitration.post_arbitration_request") as publish,
            patch.object(dispatcher, "fetch_pr_review_comments") as fetch,
            patch.object(dispatcher, "_remove_worktree") as remove,
            patch("dispatcher.worktree._remove_terminal_task_checkout") as terminal_remove,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert views == [branch, PARK_PR_URL]
        fetch.assert_not_called()
        publish.assert_not_called()
        remove.assert_not_called()
        terminal_remove.assert_not_called()
        delete.assert_not_called()
        assert workspace.is_dir()
        with sqlite3.connect(db_path) as conn:
            task = conn.execute(task_query, (task_id,)).fetchone()
            if saved_state == "OPEN" or not saved_reply_matches:
                stop.assert_not_called()
                assert task == original
                assert _activity_actions(conn, task_id) == []
            else:
                stop.assert_called_once()
                assert task[:4] == ("done", "zf-reviewer", str(workspace), saved_pr)
                assert json.loads(task[4])["terminal_pr_cleanup"] is False
                assert _activity_actions(conn, task_id) == [saved_state.lower()]

    def test_structured_changes_requested_routes_without_comments(self, db_path: Path, review_repo: Path):
        """Signal-first routing: the reviewer's `block --reason changes-requested`
        verdict routes to the builder even when no comments are parseable."""
        task_id = "t-structured-verdict"
        workspace = _managed_workspace(review_repo, task_id) / review_repo.name
        _git(review_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
        head = _git(workspace, "rev-parse", "HEAD")
        pr_url = PARK_PR_URL
        initial_meta = {
            "processed_review_comment_ids": [],
            "blocked_reason": "Add regression coverage for worker recovery.",
            "blocked_reason_type": "changes-requested",
            "packaged_by": "zf-builder",
        }

        with sqlite3.connect(str(db_path)) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: structured verdict", PARK_PR_URL_VARIANT, initial_meta, workspace
            )

        # No comments at all — only the structured verdict can route this.
        with _mock_pr_poll(db_path, review_repo, pr_url, head, real_git=True):
            assert run_dispatch_cycle(db_path)["ok"] is True

        with sqlite3.connect(db_path) as conn:
            status, assignee, raw_meta, reason, checkout = conn.execute(
                "SELECT status, assignee, metadata, blocked_reason, workspace_path FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            assert (status, assignee, reason, checkout) == ("todo", "zf-builder", None, str(workspace))
            meta = json.loads(raw_meta)
            assert meta["commit_review_count"] == 1
            assert "blocked_reason" not in meta
            assert _blocked_history(conn, task_id) == [
                ("zf-reviewer", initial_meta["blocked_reason"], 123)
            ]
        assert _git(workspace, "rev-parse", "HEAD") == head
        assert _git(workspace, "status", "--porcelain") == ""

    @pytest.mark.parametrize(("state", "head_changes"), [("CLOSED", False), ("MERGED", False), ("CLOSED", True)])
    def test_terminal_poll_does_not_recapture_a_retired_refresh_source(
        self, db_path, review_repo, state, head_changes,
    ):
        task_id = "t-terminal-after-refresh"
        workspace = _managed_workspace(review_repo, task_id) / review_repo.name
        branch = f"task/{task_id}"
        _git(review_repo, "worktree", "add", "-b", branch, str(workspace))
        head = _git(workspace, "rev-parse", "HEAD")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: refresh source retirement", PARK_PR_URL,
                {"blocked_reason": "Please fix", "blocked_reason_type": "changes-requested"},
                workspace,
            )

        with (
            _mock_pr_poll(db_path, review_repo, PARK_PR_URL, head, real_git=True),
            patch.object(dispatcher, "setup_worktree", return_value=None) as deferred_setup,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
        deferred_setup.assert_called_once()
        assert not workspace.exists()
        _git(review_repo, "worktree", "add", str(workspace), branch)
        if head_changes:
            head = "b" * 40
            with _mock_pr_poll(db_path, review_repo, PARK_PR_URL, head, real_git=True):
                assert run_dispatch_cycle(db_path)["ok"] is True

        with _mock_pr_poll(db_path, review_repo, PARK_PR_URL, head, state=state, real_git=True):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert _git(workspace, "branch", "--show-current") == branch
        with sqlite3.connect(db_path) as conn:
            status, path, raw_meta = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, path) == ("done", str(workspace))
            meta = json.loads(raw_meta)
            assert meta["terminal_pr_cleanup"] is False
            assert "pending_review_builder_route" not in meta

    @pytest.mark.parametrize("later_work", ["comment", "structured", "other-pr", "other-head"])
    def test_interrupted_refresh_imports_later_feedback_without_rebinding_merge(
        self, db_path, review_repo, later_work,
    ):
        task_id = "t-resume-review"
        workspace = _managed_workspace(review_repo, task_id) / review_repo.name
        _git(review_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
        (workspace / "README.md").write_text("task edit\n")
        _git(workspace, "commit", "-am", "Task edit")
        head = _git(workspace, "rev-parse", "HEAD")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: resume review", PARK_PR_URL,
                {"blocked_reason": "Please fix", "blocked_reason_type": "changes-requested"},
                workspace,
            )

        pr = {
            "state": "OPEN", "url": PARK_PR_URL, "mergeable": "MERGEABLE",
            "reviewDecision": "REVIEW_REQUIRED", "headRefOid": head,
            "updatedAt": "2026-12-03T10:00:00Z",
        }
        comments = []
        setup_worktree = dispatcher.setup_worktree
        attempts = []
        views = []

        def view_pr(ref):
            if ref == PARK_PR_URL:
                return subprocess.CompletedProcess([], 0, json.dumps(dict(pr, url=PARK_PR_URL)), "")
            assert ref == f"task/{task_id}"
            return subprocess.CompletedProcess([], 0, json.dumps(pr), "")

        def read_state():
            with closing(sqlite3.connect(db_path)) as conn:
                status, assignee, metadata = conn.execute(
                    "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                return status, assignee, json.loads(metadata)

        def setup(*args, **kwargs):
            attempts.append(read_state()[2]["pending_review_builder_route"])
            if len(attempts) == 1:
                # Main advances after GitHub said the accepted head was mergeable.
                (review_repo / "README.md").write_text("base edit\n")
                _git(review_repo, "commit", "-am", "Base edit")
            result = setup_worktree(*args, **kwargs)
            assert result == str(workspace)
            if len(attempts) == 1:
                raise KeyboardInterrupt
            return result

        with (
            _mock_pr_poll(
                db_path, review_repo, PARK_PR_URL, head, real_git=True, comments=comments,
                view_pr=view_pr, before_view=views.append,
                env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"},
            ),
            patch.object(dispatcher, "setup_worktree", side_effect=setup),
        ):
            with pytest.raises(KeyboardInterrupt):
                run_dispatch_cycle(db_path)
            merge_head = _git(workspace, "rev-parse", "MERGE_HEAD")
            (workspace / "README.md").write_text("builder's partial resolution\n")
            pr["updatedAt"] = "2026-12-03T10:01:00Z"
            if later_work != "comment":
                pr["reviewDecision"] = "CHANGES_REQUESTED"
            if later_work == "other-pr":
                pr["url"] = "https://github.com/acme/repo/pull/8"
            elif later_work == "other-head":
                pr["headRefOid"] = "b" * 40
            if later_work != "structured":
                comments.append({
                    "comment_id": "later-critique", "type": "pr_comment",
                    "author": "human-reviewer", "state": "CHANGES_REQUESTED",
                    "body": "Please also fix the timeout handling.",
                })
            assert run_dispatch_cycle(db_path)["ok"] is True

        status, assignee, meta = read_state()
        if later_work in ("comment", "structured"):
            assert (status, assignee) == ("todo", "zf-builder")
            assert len(attempts) == 2
            assert attempts[1]["verdict"] == attempts[0]["verdict"]
            assert attempts[1]["feedback_verdict"]["decision"] == pr["reviewDecision"]
            assert meta["review_round"] == 1
            assert "pending_review_builder_route" not in meta
        else:
            assert (status, assignee) == ("blocked", "zf-reviewer")
            assert len(attempts) == 1
            pending = meta["pending_review_builder_route"]
            if later_work == "other-pr":
                assert views[-2:] == [f"task/{task_id}", PARK_PR_URL]
                assert pending == attempts[0]
            else:
                assert (pending["verdict"]["pr_url"], pending["head"]) == (pr["url"], pr["headRefOid"])
            assert "review_round" not in meta
        assert _git(workspace, "rev-parse", "MERGE_HEAD") == merge_head
        assert (workspace / "README.md").read_text() == "builder's partial resolution\n"
        expected_comments = [] if later_work == "other-pr" else comments
        with closing(sqlite3.connect(db_path)) as conn:
            assert _activity_actions(conn, task_id).count("review_comment") == len(expected_comments)
            imported = conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ?", (task_id,),
            ).fetchall()
            assert len(imported) == len(expected_comments)
            if expected_comments:
                assert expected_comments[0]["body"] in imported[0][0]

    @pytest.mark.parametrize(
        ("reject_activity", "concurrent_change", "new_commit", "retry_removal"),
        [
            pytest.param(None, None, False, False, id="same-commit"),
            pytest.param(None, None, True, False, id="new-commit-and-recover"),
            pytest.param(None, None, True, True, id="retry-checkout-removal"),
            ("blocked", None, False, False),
            ("review_cap_reached", None, False, False),
            ("review_comment", None, False, False),
            (None, "pr_url", False, False),
            (None, "metadata", False, False),
            (None, "blocked_reason", False, False),
            (None, "checkout", False, False),
        ],
    )
    def test_review_cap_escalation_after_two_rounds(
        self,
        db_path: Path,
        reject_activity: str | None,
        concurrent_change: str | None,
        new_commit: bool,
        retry_removal: bool,
    ):
        """Round 2 reaches the cumulative cap even after a push; recover clears it."""
        task_id = "t-cap-test"
        workspace = _managed_workspace(db_path.parent, task_id)
        pr_url = "https://github.com/acme/repo/pull/1"
        head_sha = "new_commit_222" if new_commit else "a" * 40
        task_query = "SELECT * FROM tasks WHERE id = ?"
        cap_reason = f"Review cap reached (2 rounds on commit {head_sha[:7]}); escalating to human review."
        initial_meta = {
            "last_reviewed_commit": "old_commit_111" if new_commit else head_sha,
            "review_round": 1,
            "commit_review_count": 1,
            "processed_review_comment_ids": [],
            "blocked_reason_type": "changes-requested",
        }
        if not new_commit:
            initial_meta["blocked_reason"] = "The second round still needs regression coverage."
        concurrent_value = {
            "pr_url": "https://github.com/acme/repo/pull/2",
            "metadata": json.dumps(dict(initial_meta, processed_review_comment_ids=["cmt_concurrent"])),
            "blocked_reason": "Operator placed the task on hold.",
        }.get(concurrent_change)

        with sqlite3.connect(str(db_path)) as conn:
            assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            conn.row_factory = sqlite3.Row
            conn.execute(
                "INSERT INTO tasks (id, title, status, created_at, updated_at) "
                "VALUES ('unrelated', 'Unrelated task', 'done', 0, 0)"
            )
            if new_commit:
                _seed_blocked_pr(conn, task_id, "feat: test review cap", pr_url, initial_meta, workspace)
            else:
                _seed_blocked_reviewer(
                    conn, task_id, "feat: test review cap", pr_url, initial_meta, workspace
                )
                conn.execute(
                    "UPDATE tasks SET blocked_reason = 'Worker exited unexpectedly.' WHERE id = ?",
                    (task_id,),
                )
            if reject_activity:
                _reject_activity(conn, reject_activity)
            expected = dict(conn.execute(task_query, (task_id,)).fetchone())
            seeded_history = list(map(tuple, _blocked_history(conn, task_id)))
        if concurrent_change and concurrent_change != "checkout":
            expected[concurrent_change] = concurrent_value

        review = {
            "comment_id": "cmt_888" if new_commit else "cmt_999",
            "type": "pr_comment",
            "author": "zf-reviewer",
            "state": "COMMENTED",
            "body": (
                "[AI:zf-reviewer] [Reviewer Feedback] Round 2 on new commit: Still broken."
                if new_commit
                else "[AI:zf-reviewer] [Reviewer Feedback] Round 2: Still seeing issues on commit."
            ),
        }

        # Duplicate API records for one GitHub comment must only be mirrored once.
        comments = [review, dict(review)]
        removal_observations = []
        checkout_file = workspace / "original"
        checkout_file.write_text("unpublished work")
        retired_workspace = workspace.with_name("original-checkout")

        def stop_worker(*_args, **_kwargs):
            if concurrent_change == "checkout":
                workspace.rename(retired_workspace)
                workspace.mkdir()
                (workspace / "replacement").touch()
            elif concurrent_change:
                with sqlite3.connect(db_path, timeout=0) as other:
                    other.execute(f"UPDATE tasks SET {concurrent_change} = ? WHERE id = ?",
                                  (concurrent_value, task_id))
            return True

        def remove_worktree(path, repo_path, *, park_fence_fd):
            assert (path, repo_path) == (str(workspace), db_path.parent)
            assert isinstance(park_fence_fd, int)
            with closing(sqlite3.connect(db_path, timeout=0)) as writer, writer:
                writer.row_factory = sqlite3.Row
                task = writer.execute(task_query, (task_id,)).fetchone()
                assert (task["status"], task["assignee"], task["workspace_path"], task["blocked_reason"]) == (
                    "blocked", "human", str(workspace), cap_reason,
                )
                intent = json.loads(task["metadata"])["review_park_cleanup"]
                assert intent["pr_url"] == pr_url and intent["checkout_revision"]
                history = list(map(tuple, _blocked_history(writer, task_id)))
                assert history == [*seeded_history, ("dispatcher", cap_reason, task["updated_at"])]
                assert _activity_actions(writer, task_id).count("review_cap_reached") == 1
                with pytest.raises(sqlite3.IntegrityError, match="task checkout refresh in progress"):
                    writer.execute("UPDATE tasks SET blocked_reason = 'Superseded' WHERE id = ?", (task_id,))
                assert writer.execute(
                    "UPDATE tasks SET updated_at = updated_at + 1 WHERE id = 'unrelated'",
                ).rowcount == 1
            assert checkout_file.read_text() == "unpublished work"
            removal_observations.append(dict(task))
            if retry_removal and len(removal_observations) == 1:
                raise OSError("transient checkout removal failure")
            checkout_file.unlink()
            workspace.rmdir()
            return True

        with (
            _mock_pr_poll(
                db_path, db_path.parent, pr_url, head_sha,
                comments=comments, decision="" if new_commit else "CHANGES_REQUESTED",
                env={
                    "ZEROFACTORY_MAX_REVIEW_ROUNDS": "2",
                    "ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0" if new_commit else "1",
                },
            ) as mock_stop,
            patch("dispatcher.review_cap_arbitration.arbiter_profile_available", return_value=False),
            patch("dispatcher.review_cap_arbitration.post_arbitration_request") as publish,
            patch.object(dispatcher, "_remove_worktree", side_effect=remove_worktree) as mock_remove,
        ):
            mock_stop.side_effect = stop_worker
            assert run_dispatch_cycle(db_path)["ok"] is True
            if retry_removal:
                assert checkout_file.read_text() == "unpublished work"
                with sqlite3.connect(db_path) as reader:
                    reader.row_factory = sqlite3.Row
                    assert dict(reader.execute(task_query, (task_id,)).fetchone()) == removal_observations[0]
                    assert _activity_actions(reader, task_id) == ["blocked", "review_cap_reached", "review_comment"]
                    assert list(map(tuple, _blocked_history(reader, task_id))) == [
                        *seeded_history, ("dispatcher", cap_reason, removal_observations[0]["updated_at"]),
                    ]
                comments.clear()  # Retry the persisted park without another review comment.
                assert run_dispatch_cycle(db_path)["ok"] is True  # Still OPEN and quiet: retry.
                assert run_dispatch_cycle(db_path)["ok"] is True  # No repeated park.
            elif not (reject_activity or concurrent_change):
                assert run_dispatch_cycle(db_path)["ok"] is True
        publish.assert_not_called()
        if reject_activity or concurrent_change:
            mock_remove.assert_not_called()
            if concurrent_change == "checkout":
                assert (retired_workspace / checkout_file.name).read_text() == "unpublished work"
                assert list(workspace.iterdir()) == [workspace / "replacement"]
        else:
            assert mock_remove.call_count == (2 if retry_removal else 1)
        assert len(removal_observations) == mock_remove.call_count
        if retry_removal:
            assert removal_observations[0] == removal_observations[1]

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(task_query, (task_id,)).fetchone()
            history = list(map(tuple, _blocked_history(conn, task_id)))
            assert conn.execute(
                "SELECT updated_at FROM tasks WHERE id = 'unrelated'",
            ).fetchone()[0] == mock_remove.call_count
            if reject_activity or concurrent_change:
                assert dict(row) == expected
                assert history == seeded_history == [("zf-reviewer", initial_meta["blocked_reason"], 123)]
                assert _activity_actions(conn, task_id) == ["blocked"]
                assert not conn.execute("SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)).fetchone()
                return
            assert (row["status"], row["assignee"]) == ("blocked", "human")
            assert "[Human Review]" not in row["title"]

            meta = json.loads(row["metadata"])
            assert row["workspace_path"] is None and not workspace.exists()
            assert meta["review_park_cleanup"]["checkout_anchor"] == str(workspace)
            assert meta["review_park_cleanup"]["owner"]["workspace_path"] is None
            assert row["blocked_reason"] == meta["blocked_reason"] == cap_reason
            assert meta["review_cap_reached"] is True
            assert meta["review_round"] == 2
            assert meta["last_reviewed_commit"] == head_sha
            assert meta["commit_review_count"] == 2
            (mirrored_count,) = conn.execute(
                "SELECT COUNT(*) FROM task_comments WHERE task_id = ? AND author = 'zf-reviewer'",
                (task_id,),
            ).fetchone()
            assert mirrored_count == 1
            assert history == [*seeded_history, ("dispatcher", cap_reason, removal_observations[0]["updated_at"])]
            if retry_removal:
                assert _activity_actions(conn, task_id) == ["blocked", "review_cap_reached", "review_comment"]
                assert meta["processed_review_comment_ids"] == [review["comment_id"]]

            (activity,) = conn.execute(
                "SELECT details FROM task_activity WHERE task_id = ? AND action = 'review_cap_reached'",
                (task_id,),
            )
            assert "Review cap reached (2 review rounds on PR)" in activity["details"]

        if not new_commit:
            return
        # Recovering the task clears review_cap_reached and review_round
        from dashboard.models import TaskRecoverRequest
        from dashboard.routes.tasks import recover_task

        with patch.dict(
            os.environ,
            {"ZEROFACTORY_DB": str(db_path), "ZEROFACTORY_SKIP_DISPATCHER": "1"},
        ):
            rec_res = recover_task(
                task_id, TaskRecoverRequest(guidance="Fix edge case", actor="user")
            )
            assert rec_res["ok"] is True

        with sqlite3.connect(db_path) as conn:
            status, assignee, reason, raw_meta = conn.execute(
                "SELECT status, assignee, blocked_reason, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
        assert (status, assignee, reason) == ("todo", "zf-builder", None)
        assert {"blocked_reason", "review_cap_reached", "review_round", "commit_review_count"}.isdisjoint(
            json.loads(raw_meta)
        )

    def test_capped_done_honors_explicit_pr_close_without_adopting_checkout(self, db_path):
        task_id, pr_url = "t-capped-manual-done", "https://github.com/acme/repo/pull/9"
        workspace = _managed_workspace(db_path.parent, task_id)
        meta = {
            "close_pr": {"pr_url": pr_url, "manual_pr_id": "PR_original"},
            "review_cap_checkout": {"path": str(workspace), "pr_url": pr_url, "revision": None},
        }
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, task_id, pr_url, meta, workspace, assignee="human")
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
        marker = workspace / "replacement"
        marker.touch()

        attempts = []

        def close_pr(closed_task, node, repo, fd):
            assert (closed_task, node, repo) == (task_id, "PR_original", db_path.parent)
            assert isinstance(fd, int)
            with closing(sqlite3.connect(db_path, timeout=0)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                raw = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
                assert json.loads(raw)["close_pr"] == meta["close_pr"]
                with pytest.raises(sqlite3.IntegrityError, match="task checkout refresh in progress"):
                    conn.execute("UPDATE tasks SET workspace_path = NULL WHERE id = ?", (task_id,))
            attempts.append(node)
            return len(attempts) != 1

        with (
            _mock_pr_poll(db_path, db_path.parent, pr_url, "sha", pr_id="PR_original") as stop,
            patch("dispatcher.scheduler._close_terminal_pr", side_effect=close_pr),
            patch.object(dispatcher, "_remove_worktree") as remove,
            patch.object(dispatcher, "_delete_remote_branch") as delete,
        ):
            for _ in range(3):
                assert run_dispatch_cycle(db_path)["ok"] is True
        assert attempts == ["PR_original", "PR_original"] and stop.call_count == 2
        remove.assert_not_called()
        delete.assert_not_called()
        assert marker.is_file()
        with sqlite3.connect(db_path) as conn:
            status, path, raw = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, path) == ("done", str(workspace))
            assert json.loads(raw) == {
                "review_cap_checkout": meta["review_cap_checkout"], "terminal_pr_cleanup": False,
            }
            assert _activity_actions(conn, task_id) == ["manual_done"]

    def test_recovered_cap_proof_retires_only_after_fresh_worktree_add(self, db_path, git_repo):
        task_id, pr_url = "t-cap-fresh", "https://github.com/acme/repo/pull/11"
        workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        workspace.mkdir()
        (workspace / "replacement").touch()
        fact = {"path": str(workspace), "pr_url": pr_url, "revision": None, "recovery": True}
        with (
            sqlite3.connect(db_path) as conn,
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
            patch.object(dispatcher, "sync_repo_main", return_value="main"),
            patch.object(dispatcher, "pull_and_merge_main"),
        ):
            conn.row_factory = sqlite3.Row
            _seed_blocked_pr(conn, task_id, task_id, pr_url, {"review_cap_checkout": fact}, workspace)
            conn.execute("UPDATE tasks SET assignee = 'zf-builder', status = 'todo' WHERE id = ?", (task_id,))
            conn.commit()  # Provisioning owns its idle, committed snapshot.
            query = "SELECT workspace_path, metadata FROM tasks WHERE id = ?"
            assert _setup_task_worktree(conn, db_path, task_id, git_repo) is None
            assert (workspace / "replacement").is_file()
            assert json.loads(conn.execute(query, (task_id,)).fetchone()[1]) == {"review_cap_checkout": fact}

            workspace.rename(db_path.parent / "retired")
            if not worktree_provision.supports_durable_checkout_add(git_repo):
                assert _setup_task_worktree(conn, db_path, task_id, git_repo) is None
                assert not workspace.exists()
                assert json.loads(conn.execute(query, (task_id,)).fetchone()[1]) == {
                    "review_cap_checkout": fact,
                }
                return
            assert _setup_task_worktree(conn, db_path, task_id, git_repo) == str(workspace)
            assert (workspace / ".git").is_file()
            assert tuple(conn.execute(query, (task_id,)).fetchone()) == (str(workspace), "{}")

    def test_fresh_feedback_reuses_recovered_checkout_without_teardown(self, db_path, review_repo):
        task_id = "t-legacy-feedback"
        branch = f"task/{task_id}"
        workspace = _managed_workspace(review_repo, task_id)
        _git(review_repo, "worktree", "add", "-b", branch, str(workspace))
        head = _git(workspace, "rev-parse", "HEAD")
        local_work = workspace / "unpublished.txt"
        local_work.write_text("retain the builder's work")
        legacy = {
            "review_checkout_journal_retired_at": {"legacy": True, "at": 150},
            "terminal_pr_cleanup": False,
        }
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "Review a recovered checkout", PARK_PR_URL, legacy, workspace)
        comments = [{
            "comment_id": "stale-feedback",
            "type": "pr_comment",
            "author": "zf-reviewer",
            "body": "[AI:zf-reviewer] Please expand coverage.",
            "state": "COMMENTED",
            "created_at": "1970-01-01T00:02:30Z",
        }]
        query = "SELECT status, assignee, workspace_path, metadata FROM tasks WHERE id = ?"
        with (
            _mock_pr_poll(
                db_path, review_repo, PARK_PR_URL, head, comments=comments,
                decision="CHANGES_REQUESTED", real_git=True, pr_id="PR_original",
                env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"},
            ) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove,
            patch.object(dispatcher, "setup_worktree") as setup,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            stop.assert_not_called()
            comments.append(dict(
                comments[0], comment_id="fresh-feedback", created_at="1970-01-01T00:02:31Z",
            ))
            stop.return_value = False
            assert run_dispatch_cycle(db_path)["ok"] is True
            stop.assert_called_once()
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(query, (task_id,)).fetchone()[:3] == ("blocked", "zf-reviewer", str(workspace))
                assert not _activity_actions(conn, task_id)
            stop.return_value = True
            assert run_dispatch_cycle(db_path)["ok"] is True
            remove.assert_not_called()
            setup.assert_not_called()
        assert local_work.read_text() == "retain the builder's work"
        assert _git(workspace, "rev-parse", "HEAD") == head
        with sqlite3.connect(db_path) as conn:
            status, assignee, path, raw = conn.execute(query, (task_id,)).fetchone()
            assert (status, assignee, path) == ("todo", "zf-builder", str(workspace))
            metadata = json.loads(raw)
            assert metadata["processed_review_comment_ids"] == ["fresh-feedback"]
            assert metadata["review_round"] == 1
            assert metadata["terminal_pr_cleanup"] is False
            assert "pending_review_builder_route" not in metadata
            assert _activity_actions(conn, task_id) == ["review_comment", "changes_requested"]

    def test_builder_verification_note_does_not_bounce_task(self, db_path: Path):
        """Builder verification notes are recorded in comments but do not route task back to builder."""
        task_id, pr_url = "t-builder-note", "https://github.com/acme/repo/pull/3"
        workspace = _managed_workspace(db_path.parent, task_id)
        note = _builder_verification_comment("cmt_builder_note")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: test builder note", pr_url, {}, workspace)
        with (
            _mock_pr_poll(db_path, db_path.parent, pr_url, "commit_111", comments=[note]) as mock_stop,
            patch.object(dispatcher, "setup_worktree") as mock_setup,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            mock_stop.assert_not_called()
            mock_setup.assert_not_called()

        with sqlite3.connect(db_path) as conn:
            status, assignee, raw_meta = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert (status, assignee) == ("blocked", "zf-reviewer")
            assert json.loads(raw_meta)["processed_review_comment_ids"] == [note["comment_id"]]
            author, body = conn.execute(
                "SELECT author, body FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchone()
            assert author == note["author"] and note["body"] in body


class TestApprovedParkIdempotent:
    """Regression: a task already parked for human merge must not re-run the
    park side effects every dispatch cycle (zf-hdz-4dc03cee: 450 duplicate
    `approved` activity rows from the non-idempotent branch)."""

    @pytest.mark.parametrize(
        ("automerge", "reject_activity", "with_feedback", "cleanup_failure"),
        [
            (False, None, False, "raise"),
            (False, None, False, "removed-before-error"),
            (True, None, False, "removed-before-error"),
            (False, None, False, "legacy"),
            (False, None, True, "return-false"),
            (False, None, False, "replace-pr"),
            (False, None, False, "replace-remote-pr"),
            (False, None, False, "replace-checkout"),
        ] + [
            (automerge, action, True, None)
            for automerge in (False, True)
            for action in (None, "blocked", "approved", "review_comment")
        ],
    )
    def test_fresh_approval_parks_exactly_once(
        self, db_path: Path, request: pytest.FixtureRequest, automerge: bool, reject_activity: str | None,
        with_feedback: bool, cleanup_failure: str | None,
    ):
        """Publish approval once and retry only its original checkout."""
        task_id = "t-fresh-approved"
        initial_meta = {"packaged_by": "zf-builder", "processed_review_comment_ids": []}
        previous_reason = (
            "Worker process failed 3 times (limit 3)" if cleanup_failure in ("raise", "replace-checkout") else None
        )
        if previous_reason is not None:
            initial_meta["blocked_reason"] = previous_reason
        task_query = "SELECT * FROM tasks WHERE id = ?"
        repo_path = db_path
        git_poll = {}
        real_remove_worktree = dispatcher._remove_worktree
        if cleanup_failure == "legacy":
            workspace = db_path.parent / "legacy-checkout"
            repo_path = request.getfixturevalue("git_repo")
            branch = f"task/{task_id}"
            _git(repo_path, "worktree", "add", "-b", branch, str(workspace))
            git_poll = {
                "repo_path": repo_path, "head_sha": _git(workspace, "rev-parse", "HEAD"),
                "direct_task_id": task_id,
            }
        else:
            workspace = _managed_workspace(db_path, task_id)
        checkout_file = workspace / "original"
        checkout_file.write_text("unpublished work")
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            _seed_blocked_pr(
                conn, task_id, "feat: approved once", PARK_PR_URL, initial_meta,
                workspace, automerge=automerge, reason=previous_reason,
            )
            if previous_reason is not None:
                conn.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'zf-reviewer', 'blocked', ?, 123)", (task_id, previous_reason),
                )
            conn.execute(
                "INSERT INTO tasks (id, title, status, created_at, updated_at) "
                "VALUES ('unrelated', 'Unrelated task', 'done', 0, 0)"
            )
            original = conn.execute(task_query, (task_id,)).fetchone()
            if reject_activity:
                _reject_activity(conn, reject_activity)
        review = {
            "comment_id": "review_42",
            "type": "review_summary",
            "author": "reviewer1",
            "body": "The regression tests cover the failure case.",
            "state": "APPROVED",
        }
        poll = {"comments": [review] if with_feedback else [], "decision": "APPROVED", "pr_id": "PR_original"}
        poll.update(git_poll)

        removal_observations = []

        approval_reason = (
            "Reviewer approved; auto-merge failed (Checks pending.); awaiting human merge"
            if automerge else "Reviewer approved; awaiting human merge"
        )

        def assert_published(conn, workspace_path):
            conn.row_factory = sqlite3.Row
            task = conn.execute(task_query, (task_id,)).fetchone()
            assert (task["status"], task["assignee"], task["workspace_path"]) == (
                "blocked", "human", workspace_path,
            )
            metadata = json.loads(task["metadata"])
            assert task["blocked_reason"] == metadata["blocked_reason"] == approval_reason
            assert metadata["blocked_reason_type"] == "approved"
            assert _activity_actions(conn, task_id).count("approved") == 1
            history = [row[1] for row in _blocked_history(conn, task_id)]
            assert history == ([previous_reason, approval_reason] if previous_reason else [approval_reason])
            assert metadata["processed_review_comment_ids"] == (["review_42"] if with_feedback else [])
            if with_feedback:
                _assert_feedback(conn, task_id, review, "**[GitHub PR Review (APPROVED)]**")
            else:
                assert not conn.execute("SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)).fetchone()
            return dict(task)

        def remove_checkout(path, removal_repo, *, park_fence_fd):
            assert (path, removal_repo) == (str(workspace), repo_path)
            assert isinstance(park_fence_fd, int)
            with closing(sqlite3.connect(db_path, timeout=0)) as writer, writer:
                task = assert_published(writer, str(workspace))
                intent = json.loads(task["metadata"])["review_park_cleanup"]
                assert intent["pr_url"] == PARK_PR_URL and intent["checkout_revision"]
                assert intent["pr_id"] == "PR_original"
                with pytest.raises(sqlite3.IntegrityError, match="task checkout refresh in progress"):
                    writer.execute("UPDATE tasks SET blocked_reason = 'Superseded' WHERE id = ?", (task_id,))
                assert writer.execute(
                    "UPDATE tasks SET updated_at = updated_at + 1 WHERE id = 'unrelated'",
                ).rowcount == 1
            assert checkout_file.read_text() == "unpublished work"
            removal_observations.append(task)
            if cleanup_failure and len(removal_observations) == 1:
                if cleanup_failure == "return-false":
                    return False
                if cleanup_failure == "removed-before-error":
                    checkout_file.unlink()
                    workspace.rmdir()
                raise OSError("transient checkout removal failure")
            if cleanup_failure == "legacy":
                return real_remove_worktree(path, removal_repo, park_fence_fd=park_fence_fd)
            checkout_file.unlink()
            workspace.rmdir()
            return True

        if reject_activity or cleanup_failure:
            initial_stop, failed_remove = _run_approval_polls(db_path, **poll, remove_worktree=remove_checkout)
            removed_before_error = cleanup_failure == "removed-before-error"
            assert workspace.exists() is not removed_before_error
            if not removed_before_error:
                assert checkout_file.read_text() == "unpublished work"
            with sqlite3.connect(db_path) as conn:
                if reject_activity:
                    failed_remove.assert_not_called()
                    assert conn.execute(task_query, (task_id,)).fetchone() == original
                    assert not _activity_actions(conn, task_id)
                    assert not conn.execute("SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)).fetchone()
                    conn.execute("DROP TRIGGER reject_park")
                else:
                    failed_remove.assert_called_once()
                    assert assert_published(conn, str(workspace)) == removal_observations[0]
                    initial_stop.assert_called_once()
                    poll.update(comments=[], decision="")  # Cleanup no longer depends on a new verdict.

        if cleanup_failure in {"replace-pr", "replace-remote-pr", "replace-checkout"}:
            expected = removal_observations[0].copy()
            if cleanup_failure == "replace-pr":
                expected["pr_url"] = PARK_PR_URL + "2"
                with sqlite3.connect(db_path) as conn:
                    conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (expected["pr_url"], task_id))
            elif cleanup_failure == "replace-remote-pr":
                poll["pr_id"] = "PR_replacement"
            else:
                retired = workspace.with_name("retired")
                workspace.rename(retired)
                workspace.mkdir()
                checkout_file.write_text("replacement work")
            _, mock_remove = _run_approval_polls(db_path, n=2, **poll, remove_worktree=remove_checkout)
            mock_remove.assert_not_called()
            with sqlite3.connect(db_path) as conn:
                assert assert_published(conn, str(workspace)) == expected
                assert conn.execute(
                    "SELECT updated_at FROM tasks WHERE id = 'unrelated'",
                ).fetchone()[0] == 1
            if cleanup_failure == "replace-checkout":
                assert (retired / checkout_file.name).read_text() == "unpublished work"
                assert checkout_file.read_text() == "replacement work"
            else:
                assert checkout_file.read_text() == "unpublished work"
            return

        mock_stop, mock_remove = _run_approval_polls(db_path, n=2, **poll, remove_worktree=remove_checkout)

        # Check persisted audit and ownership below, not the later poll's teardown probe.
        if not automerge:
            assert mock_stop.call_count == (0 if cleanup_failure else 1)
        removed_before_error = cleanup_failure == "removed-before-error"
        assert mock_remove.call_count == int(not removed_before_error)
        assert len(removal_observations) == 1 + int(bool(cleanup_failure) and not removed_before_error)
        if cleanup_failure and not removed_before_error:
            assert removal_observations[0] == removal_observations[1]
        assert not workspace.exists()
        if cleanup_failure == "legacy":
            assert f"worktree {workspace}" not in _git(repo_path, "worktree", "list", "--porcelain").splitlines()
            assert _git(repo_path, "rev-parse", branch) == git_poll["head_sha"]
        with sqlite3.connect(db_path) as conn:
            task = assert_published(conn, None)
            assert conn.execute(
                "SELECT updated_at FROM tasks WHERE id = 'unrelated'",
            ).fetchone()[0] == len(removal_observations)
            metadata = json.loads(task["metadata"])
            assert metadata["review_park_cleanup"]["checkout_anchor"] == str(workspace)
            expected = removal_observations[-1].copy()
            expected_metadata = json.loads(expected["metadata"])
            expected_metadata["review_park_cleanup"]["checkout_anchor"] = str(workspace)
            expected_metadata["review_park_cleanup"]["owner"]["workspace_path"] = None
            assert metadata == expected_metadata
            assert task["updated_at"] >= expected["updated_at"]
            expected.update(metadata=task["metadata"], workspace_path=None, updated_at=task["updated_at"])
            assert task == expected

    @pytest.fixture
    def deferred_approval_checkout(self, db_path):
        def seed(repo_path=None, *, saved_pr=PARK_PR_URL, leftovers=()):
            task_id = "t-approval-cleanup"
            workspace = _managed_workspace(repo_path or db_path, task_id)
            poll = {"terminal_identity": _checkout_inode_identity}
            remove = OSError("checkout busy")
            if repo_path is not None:
                workspace /= repo_path.name
                branch = f"task/{task_id}"
                _git(repo_path, "worktree", "add", "-b", branch, str(workspace))
                _git(repo_path, "worktree", "lock", str(workspace))
                poll = {
                    "repo_path": repo_path, "head_sha": _git(workspace, "rev-parse", "HEAD"),
                    "use_real_inventory": True,
                }
                remove = dispatcher._remove_worktree
            for name in leftovers:
                (workspace / name).write_text(name)
            with sqlite3.connect(db_path) as conn:
                _seed_blocked_pr(conn, task_id, "feat: approval cleanup", PARK_PR_URL, {}, workspace)
            _, initial = _run_approval_polls(
                db_path, decision="APPROVED", pr_id="original", remove_worktree=remove, **poll,
            )
            initial.assert_called_once()
            if saved_pr != PARK_PR_URL:
                # Model an existing park that bound a PR before branch
                # discovery was required to match the saved row URL.
                with sqlite3.connect(db_path) as conn:
                    conn.execute(
                        "UPDATE tasks SET pr_url = ?, "
                        "metadata = json_set(metadata, '$.review_park_cleanup.owner.pr_url', ?) WHERE id = ?",
                        (saved_pr, saved_pr, task_id),
                    )
            assert workspace.is_dir()
            return task_id, workspace, poll

        return seed

    @pytest.mark.parametrize("replacement", ["checkout", "workspace-path", "saved-pr", "live-pr", "worker"])
    def test_pending_approval_cleanup_does_not_adopt_replacement(self, db_path, deferred_approval_checkout, replacement):
        task_id, workspace, poll = deferred_approval_checkout()
        live_pr = PARK_PR_URL + "2" if replacement == "live-pr" else PARK_PR_URL
        current_workspace = workspace / "replacement" if replacement == "workspace-path" else workspace
        if replacement == "workspace-path":
            current_workspace.mkdir()
        elif replacement == "checkout":
            original = workspace.with_name("original-checkout")
            workspace.rename(original)
            workspace.mkdir()
        with sqlite3.connect(db_path) as conn:
            if replacement == "workspace-path":
                conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(current_workspace), task_id))
            elif replacement == "saved-pr":
                conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (PARK_PR_URL + "2", task_id))
            elif replacement == "worker":
                conn.execute(
                    "UPDATE tasks SET metadata = json_set(metadata, '$.worker_execution_id', 'replacement') "
                    "WHERE id = ?", (task_id,),
                )
            expected = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        stop, retry = _run_approval_polls(db_path, n=2, pr_url=live_pr, pr_id="original", **poll)
        stop.assert_not_called()
        retry.assert_not_called()
        assert workspace.is_dir()
        assert current_workspace.is_dir()
        if replacement == "checkout":
            assert original.is_dir()
        with sqlite3.connect(db_path) as conn:
            assert _activity_actions(conn, task_id) == ["blocked", "approved"]
            assert conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone() == expected

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    @pytest.mark.parametrize("mode", [
        "retry", "locked", "locked-replacement", "git-noop", "changed-checkout", "replacement-pr",
        "replacement-checkout", "discovered-pr", "replacement-saved-pr",
        "removed", "replacement-during-remove", "replacement-during-error", "replacement-workspace", "operator-hold",
    ])
    def test_terminal_poll_with_pending_approval_cleanup(
        self, db_path, deferred_approval_checkout, state, mode, request,
    ):
        locked = mode in ("locked", "locked-replacement")
        repo = request.getfixturevalue("review_repo") if locked or mode in ("git-noop", "changed-checkout") else None
        other_pr = PARK_PR_URL + "2"
        saved_pr = other_pr if mode in ("discovered-pr", "replacement-saved-pr", "operator-hold") else PARK_PR_URL
        task_id, workspace, poll = deferred_approval_checkout(repo, saved_pr=saved_pr)
        if mode in ("git-noop", "changed-checkout"):
            _git(repo, "worktree", "unlock", str(workspace))
        replacement_pr = mode == "replacement-pr"
        retires_park = replacement_pr or mode in ("replacement-workspace", "operator-hold")
        pr_url = other_pr if replacement_pr or mode == "operator-hold" else PARK_PR_URL
        branch = f"task/{task_id}"
        task_query = "SELECT status, blocked_reason, workspace_path, pr_url, metadata FROM tasks WHERE id = ?"
        expected_actions = ["blocked", "approved"]
        if retires_park:
            expected_actions.append("review_park_cleanup_retired")
        expected_actions.append(state.lower())
        with sqlite3.connect(db_path) as conn:
            park = json.loads(conn.execute(task_query, (task_id,)).fetchone()[-1])["review_park_cleanup"]
            assert (park["pr_url"], park["owner"]["pr_url"]) == (PARK_PR_URL, saved_pr)
            identity = _terminal_worktree_identity if repo is not None else _checkout_inode_identity
            inventory = {str(workspace): identity(str(workspace))}
            assert inventory[str(workspace)] is not None
            assert park["worktree_inventory"] == inventory
            history = _blocked_history(conn, task_id)
            assert len(history) == 1
            if mode == "replacement-pr":
                saved_pr = pr_url
                conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (pr_url, task_id))
            elif mode == "replacement-workspace":
                original = workspace
                workspace = workspace / "replacement"
                workspace.mkdir()
                conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(workspace), task_id))
            elif mode == "operator-hold":
                conn.execute(
                    "UPDATE tasks SET metadata = json_set(metadata, '$.operator_pr_hold', json('true')) WHERE id = ?",
                    (task_id,),
                )

        def assert_done(expected_path):
            with closing(sqlite3.connect(db_path, timeout=0)) as witness:
                status, reason, path, row_pr, raw_meta = witness.execute(task_query, (task_id,)).fetchone()
                assert (status, reason, path, row_pr) == ("done", None, expected_path, saved_pr)
                meta = json.loads(raw_meta)
                assert {
                    "review_park_cleanup", "pending_review_park_cleanup", "blocked_reason", "blocked_reason_type",
                }.isdisjoint(meta)
                assert _blocked_history(witness, task_id) == history
                assert _activity_actions(witness, task_id) == expected_actions
                return meta

        attempts = 0

        def replace_checkout():
            retired = workspace.with_name("original-checkout")
            workspace.rename(retired)
            workspace.mkdir()
            assert _checkout_inode_identity(workspace) != inventory[str(workspace)]

        def remove_checkout(path, removal_repo, board, owner, fd, *, expected_inventory):
            nonlocal attempts
            assert (path, owner) == (str(workspace), task_id)
            assert expected_inventory == inventory
            pending = assert_done(str(workspace))["terminal_pr_cleanup"]
            assert pending["worktree_inventory"] == inventory
            assert pending["branch_lease"] is None
            assert (pending["pr_url"], pending["owner"]["pr_url"]) == (pr_url, saved_pr)
            attempts += 1
            if repo is not None:
                if mode in ("git-noop", "changed-checkout") and attempts == 1:
                    command = ["git", "worktree", "remove", path]
                    with patch(
                        "dispatcher.worktree._run_fenced_checkout_git",
                        return_value=subprocess.CompletedProcess(command, 0),
                    ) as git_remove:
                        removed = _remove_terminal_task_checkout(
                            path, removal_repo, board, owner, fd, expected_inventory=expected_inventory,
                        )
                    git_remove.assert_called_once()
                    assert git_remove.call_args.args == (fd, command)
                    return removed
                return _remove_terminal_task_checkout(
                    path, removal_repo, board, owner, fd, expected_inventory=expected_inventory,
                )
            if mode == "removed":
                workspace.rmdir()
                return True
            if mode in ("replacement-during-remove", "replacement-during-error"):
                replace_checkout()
                if mode == "replacement-during-error":
                    raise OSError("original checkout disappeared during removal")
                return False
            if attempts == 1:
                raise OSError("checkout still busy")
            if attempts == 2:
                return False
            workspace.rmdir()
            return True

        def reject_legacy_removal(*_args, **_kwargs):
            pytest.fail("Done must not retry through the unpinned checkout remover")

        poll.update(
            terminal_remove=remove_checkout,
            remove_worktree=reject_legacy_removal, head_branch=branch, pr_url=pr_url,
            pr_id="replacement" if replacement_pr else "original",
        )
        terminal_views = []
        polled = []
        with (
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
            patch.object(dispatcher, "_delete_remote_branch") as legacy_delete,
        ):
            _, first = _run_approval_polls(db_path, state=state, before_view=terminal_views.append, **poll)
            assert terminal_views == [pr_url if mode in ("replacement-pr", "operator-hold") else PARK_PR_URL]
            assert first.call_count == int(not retires_park)
            assert workspace.is_dir() is (mode != "removed")
            terminal_meta = assert_done(None if mode == "removed" else str(workspace))
            pending = terminal_meta.get("terminal_pr_cleanup")
            if retires_park or mode in ("replacement-during-remove", "replacement-during-error"):
                assert pending is False
            elif mode == "removed":
                assert "terminal_pr_cleanup" not in terminal_meta
            else:
                assert pending["worktree_inventory"] == inventory
                assert pending["branch_lease"] is None
                assert (pending["pr_url"], pending["owner"]["pr_url"]) == (pr_url, saved_pr)
            if mode == "replacement-checkout":
                replace_checkout()
            elif mode == "replacement-saved-pr":
                saved_pr = PARK_PR_URL
                with sqlite3.connect(db_path) as conn:
                    conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (saved_pr, task_id))
            elif mode == "changed-checkout":
                leftover = workspace / "leftover"
                leftover.write_text("uncommitted work")
                assert identity(str(workspace)) == inventory[str(workspace)]
            if locked or mode in ("retry", "discovered-pr"):
                _, failed = _run_approval_polls(db_path, before_view=polled.append, **poll)
                failed.assert_called_once()
                assert workspace.is_dir()
                assert assert_done(str(workspace))["terminal_pr_cleanup"] == pending
                if locked:
                    before = workspace.stat()
                    temporary = workspace / "operator-temporary"
                    temporary.write_text("temporary")
                    temporary.unlink()
                    assert workspace.stat().st_ctime_ns != before.st_ctime_ns
                    assert identity(str(workspace)) == inventory[str(workspace)]
                    _git(repo, "worktree", "unlock", str(workspace))
                    if mode == "locked-replacement":
                        retired = workspace.with_name("original-checkout")
                        _git(repo, "worktree", "move", str(workspace), str(retired))
                        _git(repo, "-C", str(retired), "checkout", "--detach")
                        _git(repo, "worktree", "add", str(workspace), branch)
                        replacement_identity = identity(str(workspace))
                        assert replacement_identity is not None
                        assert replacement_identity != inventory[str(workspace)]
            _, quiet = _run_approval_polls(db_path, n=2, before_view=polled.append, **poll)
            assert quiet.call_count == (
                2 if mode == "changed-checkout" else int(mode in ("retry", "locked", "discovered-pr", "git-noop"))
            )
            delete.assert_not_called()
            legacy_delete.assert_not_called()
        assert not polled
        preserved = retires_park or mode in (
            "replacement-checkout", "replacement-during-remove", "replacement-during-error",
            "replacement-saved-pr", "changed-checkout", "locked-replacement",
        )
        if mode in ("locked", "git-noop"):
            assert f"worktree {workspace}" not in _git(repo, "worktree", "list", "--porcelain").splitlines()
        assert workspace.is_dir() is preserved
        if mode in ("replacement-checkout", "replacement-during-remove", "replacement-during-error", "locked-replacement"):
            assert workspace.with_name("original-checkout").is_dir()
        if mode == "locked-replacement":
            assert identity(str(workspace)) == replacement_identity
        if mode == "replacement-workspace":
            assert original.is_dir()
        final_meta = assert_done(str(workspace) if preserved else None)
        if mode == "changed-checkout":
            assert leftover.read_text() == "uncommitted work"
            assert final_meta["terminal_pr_cleanup"] == pending
        elif preserved:
            assert final_meta["terminal_pr_cleanup"] is False
        else:
            assert "terminal_pr_cleanup" not in final_meta

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    @pytest.mark.parametrize("partial_raises", [False, True], ids=["returns", "raises"])
    def test_terminal_cleanup_retries_its_own_partial_removal(
        self, db_path, review_repo, deferred_approval_checkout, state, partial_raises,
    ):
        leftovers = ("first-leftover", "second-leftover")
        task_id, workspace, poll = deferred_approval_checkout(review_repo, leftovers=leftovers)
        _git(review_repo, "worktree", "unlock", str(workspace))
        identity = _terminal_worktree_identity(str(workspace))
        assert identity is not None
        attempts = []

        def read_committed():
            with closing(sqlite3.connect(db_path, timeout=0)) as conn:
                status, path, raw_meta = conn.execute(
                    "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                assert status == "done"
                assert _activity_actions(conn, task_id) == ["blocked", "approved", state.lower()]
                return path, json.loads(raw_meta)

        def remove_checkout(path, repo, board, owner, fd, *, expected_inventory):
            assert (path, owner) == (str(workspace), task_id)
            assert expected_inventory == {path: identity}
            saved_path, metadata = read_committed()
            pending = metadata["terminal_pr_cleanup"]
            before = workspace.stat()
            assert saved_path == path
            assert pending["checkout_revision"] == [before.st_dev, before.st_ino, before.st_ctime_ns]
            assert pending["branch_lease"] is None
            if len(attempts) == len(leftovers):
                attempts.append(None)
                return _remove_terminal_task_checkout(
                    path, repo, board, owner, fd, expected_inventory=expected_inventory,
                )
            (workspace / leftovers[len(attempts)]).unlink()
            after = workspace.stat()
            assert after.st_ctime_ns != before.st_ctime_ns
            assert _terminal_worktree_identity(path) == identity
            attempts.append([after.st_dev, after.st_ino, after.st_ctime_ns])
            if partial_raises:
                raise OSError("partial removal left the original checkout registered")
            return False

        views = []
        with (
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
            patch.object(dispatcher, "_delete_remote_branch") as legacy_delete,
        ):
            for phase in (state, "OPEN"):
                _, remove = _run_approval_polls(
                    db_path, state=phase, terminal_remove=remove_checkout, pr_id="original",
                    head_branch=f"task/{task_id}", before_view=views.append, **poll,
                )
                remove.assert_called_once()
                path, metadata = read_committed()
                assert path == str(workspace)
                assert metadata["terminal_pr_cleanup"]["checkout_revision"] == attempts[-1]
                assert metadata["terminal_pr_cleanup"]["worktree_inventory"] == {path: identity}
            _, remove = _run_approval_polls(
                db_path, n=2, terminal_remove=remove_checkout, before_view=views.append, **poll,
            )
            remove.assert_called_once()
            delete.assert_not_called()
            legacy_delete.assert_not_called()
        assert len(attempts) == 3
        assert views == [PARK_PR_URL]
        assert not workspace.exists()
        path, metadata = read_committed()
        assert path is None and "terminal_pr_cleanup" not in metadata

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    def test_terminal_live_pr_mismatch_does_not_fall_back_to_branch(self, db_path, deferred_approval_checkout, state):
        task_id, workspace, poll = deferred_approval_checkout()
        task_query = "SELECT * FROM tasks WHERE id = ?"
        with sqlite3.connect(db_path) as conn:
            original = conn.execute(task_query, (task_id,)).fetchone()

        views = []
        legacy_remove = MagicMock(side_effect=OSError("unexpected checkout removal"))
        # Even a matching head cannot turn a mismatched pinned response into checkout authority.
        with (
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
            patch.object(dispatcher, "_delete_remote_branch") as legacy_delete,
        ):
            stop, terminal_remove = _run_approval_polls(
                db_path, state=state, pr_url=PARK_PR_URL + "2", pr_id="replacement",
                head_branch=f"task/{task_id}", before_view=views.append, remove_worktree=legacy_remove,
                terminal_remove=OSError("unexpected checkout removal"), **poll,
            )
        assert views == [PARK_PR_URL]
        delete.assert_not_called()
        legacy_delete.assert_not_called()
        stop.assert_not_called()
        legacy_remove.assert_not_called()
        terminal_remove.assert_not_called()
        assert workspace.is_dir()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone() == ("blocked",)
            assert conn.execute(task_query, (task_id,)).fetchone() == original
            assert _activity_actions(conn, task_id) == ["blocked", "approved"]

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    @pytest.mark.parametrize("primary_locked", [False, True])
    def test_terminal_cleanup_retires_only_original_park_siblings(self, db_path, git_repo, state, primary_locked):
        task_id = "t-park-siblings"
        root = _managed_workspace(git_repo, task_id)
        workspace, sibling, late = root / git_repo.name, root / "sibling", root / "late"
        _git(git_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
        _git(git_repo, "worktree", "add", "--detach", str(sibling))
        if primary_locked:
            _git(git_repo, "worktree", "lock", str(workspace))
        dirty = sibling / "keep-until-clean"
        dirty.write_text("uncommitted sibling work")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: park sibling ownership", PARK_PR_URL, {}, workspace)

        def saved(expected_status, expected_path, expected_actions):
            with closing(sqlite3.connect(db_path)) as conn:
                status, path, raw_meta = conn.execute(
                    "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                assert (status, path) == (expected_status, expected_path)
                assert _activity_actions(conn, task_id) == expected_actions
                return json.loads(raw_meta)

        expected_path = str(workspace) if primary_locked else None
        poll = {"pr_id": "PR_original", "real_git": True}
        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, decision="APPROVED", **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
        actions = ["blocked", "approved"]
        parked = saved("blocked", expected_path, actions)["review_park_cleanup"]
        inventory = parked["worktree_inventory"]
        assert set(inventory) == {str(workspace), str(sibling)}
        assert workspace.exists() is primary_locked
        assert dirty.read_text() == "uncommitted sibling work"
        _git(git_repo, "worktree", "add", "--detach", str(late))
        if primary_locked:
            _git(git_repo, "worktree", "unlock", str(workspace))

        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, state=state, **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
        actions += [state.lower()]
        pending = saved("done", expected_path, actions)["terminal_pr_cleanup"]
        assert pending["worktree_inventory"] == inventory
        assert dirty.read_text() == "uncommitted sibling work"
        dirty.unlink()
        views = []
        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, before_view=views.append, **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert not views
        assert "terminal_pr_cleanup" not in saved("done", None, actions)
        assert not workspace.exists() and not sibling.exists()
        assert late.is_dir()

    @pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
    def test_terminal_poll_does_not_adopt_a_replacement_after_single_checkout_park(
        self, db_path, git_repo, state,
    ):
        task_id = "t-single-checkout-park"
        workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        branch = f"task/{task_id}"
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: a single parked checkout", PARK_PR_URL, {}, workspace)

        poll = {"pr_id": "PR_original", "real_git": True}
        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, decision="APPROVED", **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert not workspace.exists()
        with sqlite3.connect(db_path) as conn:
            path, raw_meta = conn.execute(
                "SELECT workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert path is None
            pin = json.loads(raw_meta)["review_park_cleanup"]
            assert pin["checkout_anchor"] == str(workspace)
            assert set(pin["worktree_inventory"]) == {str(workspace)}
        _git(git_repo, "worktree", "add", str(workspace), branch)

        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, state=state, **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert _git(workspace, "branch", "--show-current") == branch
        with sqlite3.connect(db_path) as conn:
            status, path, raw_meta = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, path) == ("done", None)
            assert json.loads(raw_meta)["terminal_pr_cleanup"] is False

    def test_terminal_capture_retries_the_original_inconclusive_inventory(self, db_path, git_repo):
        task_id = "t-terminal-capture"
        root = _managed_workspace(git_repo, task_id)
        workspace, sibling, late = root / git_repo.name, root / "sibling", root / "late"
        _git(git_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
        _git(git_repo, "worktree", "add", "--detach", str(sibling))
        candidates = {str(path): _terminal_worktree_identity(str(path)) for path in (workspace, sibling)}
        assert all(candidates.values())
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: terminal capture retry", PARK_PR_URL, {}, workspace)

        def saved():
            with closing(sqlite3.connect(db_path)) as conn:
                status, path, raw_meta = conn.execute(
                    "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                assert status == "done"
                assert _activity_actions(conn, task_id) == ["merged"]
                return path, json.loads(raw_meta)

        real_run = subprocess.run
        unavailable = True
        views = []

        def run_git(cmd, *args, **kwargs):
            if unavailable and cmd[:2] == ["git", "rev-parse"] and kwargs.get("cwd") == sibling:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return real_run(cmd, *args, **kwargs)

        with _mock_pr_poll(
            db_path, git_repo, PARK_PR_URL, "a" * 40, state="MERGED",
            run_git=run_git, before_view=views.append,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            path, meta = saved()
            assert path == str(workspace)
            pending = meta["terminal_pr_cleanup"]
            assert not pending.get("worktree_inventory")
            assert pending["worktree_candidates"] == candidates
            assert workspace.exists() and sibling.exists()
            _git(git_repo, "worktree", "add", "--detach", str(late))
            unavailable = False
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert views == [f"task/{task_id}"]
        assert saved() == (None, {})
        assert not workspace.exists() and not sibling.exists()
        assert late.is_dir()

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    def test_terminal_on_parked_task_does_not_adopt_recreated_checkout(self, db_path, git_repo, state):
        task_id = "t-parked-recreated"
        workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        _git(git_repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
        original_identity = _terminal_worktree_identity(str(workspace))
        assert original_identity is not None
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: keep replacement checkout", PARK_PR_URL, {}, workspace)

        poll = {"pr_id": "PR_original", "real_git": True}
        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, decision="APPROVED", **poll):
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert not workspace.exists()
        task_query = "SELECT status, blocked_reason, workspace_path, metadata FROM tasks WHERE id = ?"
        with sqlite3.connect(db_path) as conn:
            status, reason, path, metadata = conn.execute(task_query, (task_id,)).fetchone()
            assert (status, path) == ("blocked", None)
            park = json.loads(metadata)["review_park_cleanup"]
            assert park["checkout_anchor"] == str(workspace)
            assert park["worktree_inventory"] == {str(workspace): original_identity}
            history = _blocked_history(conn, task_id)
            assert [entry[1] for entry in history] == [reason]

        _git(git_repo, "worktree", "add", "-b", "replacement", str(workspace))
        marker = workspace / "replacement"
        marker.write_text("keep replacement checkout")
        with (
            patch.object(dispatcher, "_remove_worktree") as park_remove,
            patch("dispatcher.worktree._remove_terminal_task_checkout") as terminal_remove,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, decision="APPROVED", **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True
            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, state=state, **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert run_dispatch_cycle(db_path)["ok"] is True
            park_remove.assert_not_called()
            terminal_remove.assert_not_called()
            delete.assert_not_called()
        assert marker.read_text() == "keep replacement checkout"
        with sqlite3.connect(db_path) as conn:
            status, reason, path, metadata = conn.execute(task_query, (task_id,)).fetchone()
            assert (status, reason, path) == ("done", None, None)
            assert json.loads(metadata)["terminal_pr_cleanup"] is False
            assert _blocked_history(conn, task_id) == history
            assert _activity_actions(conn, task_id) == ["blocked", "approved", state.lower()]

    def test_pending_cleanup_does_not_prevent_arbitration_void(self, db_path):
        task_id = "t-cap-arbitration-cleanup"
        workspace = _managed_workspace(db_path, task_id)
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: cap cleanup", PARK_PR_URL,
                {"review_round": 1, "blocked_reason_type": "changes-requested"}, workspace,
            )
        with patch(
            "dispatcher.scheduler._request_review_cap_arbitration",
            return_value=({"status": "requested", "arbiter": "zf-arbiter", "attempts": 1,
                           "max_arbitrations": 1, "request_key": "request", "comment_id": "1"}, "request"),
        ):
            _, first = _run_approval_polls(
                db_path, decision="CHANGES_REQUESTED", remove_worktree=OSError("checkout busy"),
            )
            first.assert_called_once()
        with patch.dict(os.environ, {"ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0"}):
            _, retry = _run_approval_polls(db_path, n=2, remove_worktree=OSError("checkout busy"))
        assert retry.call_count == 2
        with sqlite3.connect(db_path) as conn:
            raw_meta = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
            assert "review_park_cleanup" in json.loads(raw_meta)
            assert _activity_actions(conn, task_id).count("review_cap_arbitration_void") == 1
        assert workspace.is_dir()

    @pytest.mark.parametrize("action", ["merged", "closed", "automerged"])
    @pytest.mark.parametrize("superseded", [None, "before-remove", "during-remove"])
    def test_terminal_commits_audit_before_owned_cleanup(
        self, db_path: Path, git_repo: Path, action: str, superseded: str | None,
    ):
        task_id, reason = "t-merged", "Awaiting review"
        automerge = action == "automerged"
        workspace = _managed_workspace(git_repo, task_id)
        inventory = {str(workspace): _checkout_inode_identity(workspace)}
        replacement_pr = PARK_PR_URL + "2"
        task_query = "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?"
        full_task_query = "SELECT * FROM tasks WHERE id = ?"
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            _seed_blocked_reviewer(
                conn, task_id, "feat: merge cleanup", PARK_PR_URL,
                {"blocked_reason": reason}, workspace, automerge=automerge,
            )
            original = conn.execute(full_task_query, (task_id,)).fetchone()
            _reject_activity(conn, action)

        poll = {
            "state": "OPEN" if automerge else action.upper(),
            "decision": "APPROVED" if automerge else "",
            "automerge_succeeds": automerge,
        }
        cleanup = []

        def write_at_cleanup(boundary, *_args, expected_inventory=None):
            with closing(sqlite3.connect(db_path)) as reader:
                raw_meta, = reader.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()
            _meta_at_cleanup = json.loads(raw_meta)["terminal_pr_cleanup"]
            if boundary == "remove":
                assert expected_inventory == inventory
                assert _meta_at_cleanup["branch_lease"] == {
                    "head": "a" * 40, "remote": "https://github.com/acme/repo.git", "repo_id": "R_original",
                }
            with closing(sqlite3.connect(db_path, timeout=0)) as writer, writer:
                assert writer.execute(task_query, (task_id,)).fetchone() == (
                    "done", None, str(workspace),
                )
                assert _activity_actions(writer, task_id).count(action) == 1
                assert _blocked_history(writer, task_id) == [("zf-reviewer", reason, 123)]
                if superseded == "during-remove" and boundary == "remove":
                    for change, value in (
                        ("status", "todo"),
                        ("workspace_path", str(workspace / "replacement")),
                        ("pr_url", replacement_pr),
                    ):
                        with pytest.raises(sqlite3.IntegrityError, match="checkout refresh in progress"):
                            writer.execute(
                                f"UPDATE tasks SET {change} = ? WHERE id = ?", (value, task_id),
                            )
                writer.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, 0)", (boundary, "observed"),
                )
            if boundary == "remove":
                workspace.rmdir()
            cleanup.append(boundary)
            return True

        with (
            patch(
                "dispatcher.scheduler._delete_terminal_pr_branch", side_effect=partial(write_at_cleanup, "delete"),
            ) as delete,
            patch.object(dispatcher, "_delete_remote_branch") as legacy_delete,
        ):
            def run_poll():
                return _run_approval_polls(
                    db_path, terminal_remove=partial(write_at_cleanup, "remove"),
                    head_branch=f"task/{task_id}", pr_id="PR_original", repo_path=git_repo, **poll,
                )[1]

            remove = run_poll()
            remove.assert_not_called()
            delete.assert_not_called()
            assert workspace.is_dir()
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(full_task_query, (task_id,)).fetchone() == original
                assert _activity_actions(conn, task_id) == ["blocked"]
                assert _blocked_history(conn, task_id) == [("zf-reviewer", reason, 123)]
                conn.execute("DROP TRIGGER reject_park")

                if superseded == "before-remove":
                    conn.execute(
                        "CREATE TRIGGER replace_pr AFTER INSERT ON task_activity "
                        f"WHEN NEW.task_id = '{task_id}' AND NEW.action = '{action}' "
                        f"BEGIN UPDATE tasks SET pr_url = '{replacement_pr}' WHERE id = NEW.task_id; END"
                    )

            remove = run_poll()
            if superseded == "before-remove":
                remove.assert_not_called()
            else:
                remove.assert_called_once()
                assert remove.call_args.args[:4] == (str(workspace), git_repo, "", task_id)
            if superseded != "before-remove":
                delete.assert_called_once()
                assert delete.call_args.args[:4] == (
                    task_id, PARK_PR_URL,
                    {"head": "a" * 40, "remote": "https://github.com/acme/repo.git", "repo_id": "R_original"},
                    git_repo,
                )
            else:
                # A fresh cycle must not treat the old intent as cleanup authority.
                run_poll().assert_not_called()
                delete.assert_not_called()
            legacy_delete.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(task_query, (task_id,)).fetchone() == (
                "done", None, str(workspace) if superseded == "before-remove" else None,
            )
            assert _activity_actions(conn, task_id) == ["blocked", action]
            assert _blocked_history(conn, task_id) == [("zf-reviewer", reason, 123)]
            assert cleanup == {
                None: ["remove", "delete"],
                "before-remove": [],
                "during-remove": ["remove", "delete"],
            }[superseded]
            if superseded == "before-remove":
                assert conn.execute(
                    "SELECT pr_url FROM tasks WHERE id = ?", (task_id,)
                ).fetchone() == (replacement_pr,)

    @pytest.mark.parametrize("action", ["merged", "closed", "automerged"])
    @pytest.mark.parametrize(
        "change", ["unchanged", "title", "pr", "checkout", "dirty", "same-path", "same-branch", "migrated"],
    )
    def test_terminal_poll_retries_real_worktree_removal(
        self, db_path: Path, action: str, change: str
    ):
        task_id = "t-terminal-retry"
        reason = "Awaiting review"
        repo = db_path.parent / "repo"
        repo.mkdir()
        workspace = _managed_workspace(repo, task_id)
        replacement_workspace = workspace / "replacement"
        parked_workspace = workspace.with_name("operator-parked")
        replacement_pr = PARK_PR_URL + "2"
        replacement_title = "feat: renamed while cleanup is pending"
        git = subprocess.run

        def git_setup(*args):
            return git(["git", *args], cwd=repo, capture_output=True, text=True, check=True)

        git_setup("init")
        git_setup(
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "--no-gpg-sign", "-m", "seed",
        )
        git_setup("worktree", "add", "-b", f"task/{task_id}", str(workspace))
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: merge cleanup", PARK_PR_URL,
                {"blocked_reason": reason}, workspace, automerge=action == "automerged",
            )

        removals = []
        views = []

        def fail_first_remove(cmd, *args, **kwargs):
            if cmd[:3] == ["git", "worktree", "remove"]:
                removals.append(cmd[3])
                if len(removals) == 1:
                    raise OSError("transient git worktree removal failure")
            return git(cmd, *args, **kwargs)

        def task_state(*, title_updated=False):
            with sqlite3.connect(db_path) as conn:
                task = conn.execute(
                    "SELECT status, blocked_reason, workspace_path, metadata, title, pr_url "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                audit = conn.execute(
                    "SELECT action FROM task_activity WHERE task_id = ? ORDER BY id", (task_id,),
                ).fetchall()
            expected_audit = [("blocked",), (action,)]
            if title_updated:
                expected_audit.append(("update",))
            assert audit == expected_audit
            return task

        if change == "same-path":
            (workspace / "untracked.txt").write_text("keep my changes")

        with (
            _mock_pr_poll(
                db_path, repo, PARK_PR_URL, "a" * 40,
                head_branch=f"task/{task_id}",
                decision="APPROVED" if action == "automerged" else "",
                state={"merged": "MERGED", "closed": "CLOSED", "automerged": "OPEN"}[action],
                terminal_readback="MERGED" if action == "automerged" else None,
                run_git=fail_first_remove, before_view=views.append,
            ),
            patch.object(dispatcher, "attempt_pr_automerge", return_value=(True, "Merged.")) as merge,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert task_state()[:3] == ("done", None, str(workspace))
            assert workspace.is_dir()
            delete.assert_not_called()
            inventory = json.loads(task_state()[3])["terminal_pr_cleanup"]["worktree_inventory"]
            assert set(inventory) == {str(workspace)}

            if change == "checkout":
                git_setup("worktree", "add", "-b", "replacement", str(replacement_workspace))
            if change == "same-path":
                git_setup("worktree", "move", str(workspace), str(parked_workspace))
                git_setup("worktree", "add", "-b", "replacement", str(workspace))
            if change == "same-branch":
                git_setup("worktree", "remove", str(workspace))
                git_setup("worktree", "add", str(workspace), f"task/{task_id}")
            if change == "dirty":
                (workspace / "untracked.txt").write_text("keep my changes")
            with sqlite3.connect(db_path) as conn:
                if change == "title":
                    # Match a title-only dashboard PATCH: bump updated_at and log the edit.
                    conn.execute(
                        "UPDATE tasks SET title = ?, updated_at = updated_at + 1 WHERE id = ?",
                        (replacement_title, task_id),
                    )
                    conn.execute(
                        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                        "SELECT id, 'user', 'update', 'title updated', updated_at FROM tasks WHERE id = ?",
                        (task_id,),
                    )
                elif change == "pr":
                    conn.execute(
                        "UPDATE tasks SET pr_url = ? WHERE id = ?", (replacement_pr, task_id)
                    )
                elif change == "checkout":
                    conn.execute(
                        "UPDATE tasks SET workspace_path = ? WHERE id = ?",
                        (str(replacement_workspace), task_id),
                    )
                elif change == "migrated":
                    meta = json.loads(task_state()[3])
                    cleanup = meta["terminal_pr_cleanup"]
                    cleanup["worktree_identity"] = cleanup.pop("worktree_inventory")[str(workspace)]
                    conn.execute(
                        "UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id)
                    )

            initial_views = views.copy()
            assert initial_views
            restarted = _fresh_scheduler()
            with patch.object(restarted, "_delete_terminal_pr_branch", delete):
                assert restarted.run_dispatch_cycle(db_path)["ok"] is True
                assert restarted.run_dispatch_cycle(db_path)["ok"] is True
            assert views == initial_views

        status, blocked_reason, workspace_path, metadata, title, pr_url = task_state(
            title_updated=change == "title"
        )
        assert (status, blocked_reason) == ("done", None)
        assert title == (replacement_title if change == "title" else "feat: merge cleanup")
        assert pr_url == (replacement_pr if change == "pr" else PARK_PR_URL)
        assert "blocked_reason" not in json.loads(metadata)
        worktrees = git_setup("worktree", "list", "--porcelain").stdout.splitlines()
        if change in ("pr", "checkout", "dirty", "same-path", "same-branch", "migrated"):
            owned_workspace = replacement_workspace if change == "checkout" else workspace
            assert workspace_path == str(owned_workspace)
            assert removals == ([] if change == "same-path" else [str(workspace)])
            assert workspace.is_dir()
            assert owned_workspace.is_dir()
            assert f"worktree {owned_workspace}" in worktrees
            delete.assert_not_called()
            if change == "same-path":
                assert (parked_workspace / "untracked.txt").read_text() == "keep my changes"
                assert _git(workspace, "branch", "--show-current") == "replacement"
            if change == "same-branch":
                assert _git(workspace, "branch", "--show-current") == f"task/{task_id}"
            if change == "dirty":
                assert (workspace / "untracked.txt").read_text() == "keep my changes"
                assert isinstance(json.loads(metadata)["terminal_pr_cleanup"], dict)
            else:
                assert json.loads(metadata)["terminal_pr_cleanup"] is False
        else:
            assert workspace_path is None
            assert removals == [str(workspace), str(workspace)]
            assert not workspace.exists()
            assert f"worktree {workspace}" not in worktrees
            assert "terminal_pr_cleanup" not in json.loads(metadata)
            delete.assert_called_once()
            assert delete.call_args.args[:4] == (
                task_id, PARK_PR_URL,
                {"head": "a" * 40, "remote": "https://github.com/acme/repo.git", "repo_id": "R_original"},
                repo,
            )
        assert merge.call_count == (1 if action == "automerged" else 0)

    def test_polled_terminal_retry_does_not_adopt_a_replaced_sibling(self, db_path, git_repo):
        task_id = "t-terminal-sibling"
        branch = f"task/{task_id}"
        root = _managed_workspace(git_repo, task_id)
        workspace, sibling = root / git_repo.name, root / "sibling"
        parked = root.parent / "operator-parked"
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        _git(git_repo, "worktree", "add", "--detach", str(sibling))
        dirty = workspace / "untracked.txt"
        dirty.write_text("keep until explicitly cleaned")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: retain replaced sibling", PARK_PR_URL,
                {"blocked_reason": "Awaiting review"}, workspace,
            )

        with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, state="MERGED", real_git=True):
            assert run_dispatch_cycle(db_path)["ok"] is True
            with sqlite3.connect(db_path) as conn:
                status, path, meta = conn.execute(
                    "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            assert (status, path) == ("done", str(workspace))
            inventory = json.loads(meta)["terminal_pr_cleanup"]["worktree_inventory"]
            assert set(inventory) == {str(workspace), str(sibling)}

            _git(git_repo, "worktree", "move", str(sibling), str(parked))
            _git(git_repo, "worktree", "add", "-b", "operator-replacement", str(sibling))
            dirty.unlink()
            for _ in range(2):
                assert run_dispatch_cycle(db_path)["ok"] is True

        assert _git(sibling, "branch", "--show-current") == "operator-replacement"
        assert parked.is_dir()

    @pytest.mark.parametrize("replace_checkout", [False, True])
    @pytest.mark.parametrize("close_first", [False, True])
    def test_manual_done_dirty_retry_only_removes_original_checkout(
        self, db_path, git_repo, replace_checkout, close_first,
    ):
        task_id = "t-manual-dirty"
        branch = f"task/{task_id}"
        workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        parked = workspace.parent.with_name("operator-parked")
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        dirty = workspace / "untracked.txt"
        dirty.write_text("operator changes")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: manually done", PARK_PR_URL,
                {"close_pr": {"pr_url": PARK_PR_URL, "manual_pr_id": "PR_original"}},
                workspace, assignee="human",
            )
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))

        def state():
            with sqlite3.connect(db_path) as conn:
                path, meta = conn.execute(
                    "SELECT workspace_path, metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                actions = conn.execute(
                    "SELECT action FROM task_activity WHERE task_id = ?", (task_id,)
                ).fetchall()
            return path, json.loads(meta), actions

        with (
            _mock_pr_poll(db_path, git_repo, PARK_PR_URL, "a" * 40, real_git=True, pr_id="PR_original"),
            patch("dispatcher.scheduler._close_terminal_pr", side_effect=[close_first, True]) as close,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            path, meta, actions = state()
            assert path == str(workspace)
            assert bool(meta.get("close_pr")) is not close_first
            assert set(meta["terminal_pr_cleanup"]["worktree_inventory"]) == {str(workspace)}
            assert actions == ([("manual_done",)] if close_first else [])

            if replace_checkout:
                _git(git_repo, "worktree", "move", str(workspace), str(parked))
                _git(git_repo, "worktree", "add", "-b", "operator-replacement", str(workspace))
            else:
                dirty.unlink()
            for _ in range(2):
                assert run_dispatch_cycle(db_path)["ok"] is True

        assert [call.args[:3] for call in close.call_args_list] == [
            (task_id, "PR_original", git_repo)
        ] * (1 if close_first else 2)
        path, meta, actions = state()
        assert "close_pr" not in meta
        assert actions == [("manual_done",)]
        if replace_checkout:
            assert path == str(workspace)
            assert meta["terminal_pr_cleanup"] is False
            assert (parked / dirty.name).read_text() == "operator changes"
            assert _git(workspace, "branch", "--show-current") == "operator-replacement"
        else:
            assert path is None
            assert "terminal_pr_cleanup" not in meta
            assert not workspace.exists()

    @pytest.mark.parametrize("with_checkout", [False, True])
    def test_deferred_manual_close_never_closes_replacement_pr(self, db_path, git_repo, with_checkout):
        task_id = "t-manual-replaced-pr"
        branch = f"task/{task_id}"
        workspace = None
        if with_checkout:
            workspace = _managed_workspace(git_repo, task_id) / git_repo.name
            _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
            dirty = workspace / "untracked.txt"
            dirty.write_text("retain this checkout")
        head = _git(git_repo, "rev-parse", "HEAD")
        replacement = "https://github.com/acme/repo/pull/8"
        authorization = {"pr_url": PARK_PR_URL, "manual_pr_id": "PR_original"}
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: manually done", PARK_PR_URL, {"close_pr": authorization},
                workspace, assignee="human",
            )
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))

        real_run = subprocess.run
        github = []

        def run(cmd, *args, **kwargs):
            if cmd[0] != "gh":
                return real_run(cmd, *args, **kwargs)
            github.append(cmd[:3])
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "id": "PR_original", "url": cmd[3], "state": "OPEN", "headRefOid": head,
                    "headRefName": branch, "isCrossRepository": False,
                    "headRepository": {"id": "R_original"},
                }), "")
            assert cmd[:3] == ["gh", "api", "graphql"]
            assert "id=PR_original" in cmd
            return subprocess.CompletedProcess(cmd, 1, "", "retry A")

        with (
            _mock_pr_poll(db_path, git_repo, PARK_PR_URL, head, real_git=True),
            patch("dispatcher.scheduler.subprocess.run", side_effect=run),
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete_branch,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            with sqlite3.connect(db_path) as conn:
                metadata = json.loads(conn.execute(
                    "SELECT metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()[0])
                assert metadata["close_pr"] == authorization
                if with_checkout:
                    # Exact pre-upgrade representation: the manual terminal
                    # owner is the only durable PR pin for the bare flag.
                    metadata["close_pr"] = True
                conn.execute(
                    "UPDATE tasks SET pr_url = ?, metadata = ? WHERE id = ?",
                    (replacement, json.dumps(metadata), task_id),
                )
            if with_checkout:
                dirty.unlink()
            for _ in range(2):
                assert run_dispatch_cycle(db_path)["ok"] is True

        assert github == [["gh", "pr", "view"], ["gh", "api", "graphql"]]
        delete_branch.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            status, url, path, metadata = conn.execute(
                "SELECT status, pr_url, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            actions = _activity_actions(conn, task_id)
            assert actions.count("manual_close_retired") == 1
            assert "manual_done" not in actions
        assert (status, url, path) == ("done", replacement, str(workspace) if with_checkout else None)
        assert json.loads(metadata) == {"terminal_pr_cleanup": False}
        if with_checkout:
            assert f"worktree {workspace}" in _git(git_repo, "worktree", "list", "--porcelain").splitlines()

    def test_manual_close_retries_the_original_node_and_branch_lease(self, db_path, git_repo):
        task_id = "t-manual-pinned-archive"
        branch = f"task/{task_id}"
        lease = {"remote": "https://github.com/acme/repo.git", "head": "a" * 40, "repo_id": "R_original"}
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: manually done", PARK_PR_URL,
                {"close_pr": {"pr_url": PARK_PR_URL, "manual_pr_id": "PR_original", "branch_lease": lease}},
                None,
                assignee="human",
            )
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))

        def saved():
            with closing(sqlite3.connect(db_path)) as conn:
                raw_meta, = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return json.loads(raw_meta), _activity_actions(conn, task_id)

        original = {
            "id": "PR_original", "url": PARK_PR_URL, "state": "OPEN",
            "headRefOid": lease["head"], "headRefName": branch, "isCrossRepository": False,
            "headRepository": {"id": lease["repo_id"]},
        }
        replacement = dict(original, id="PR_replacement", headRefOid="b" * 40)

        def close_node(_task_id, node, _repo, _fd):
            assert node == "PR_original"
            meta, actions = saved()
            pending = meta["terminal_pr_cleanup"]
            assert pending["manual_pr_id"] == node and pending["branch_lease"] == lease
            assert not actions
            return close.call_count == 2

        def delete_branch(_task_id, _url, original_lease, _repo, _fd):
            assert original_lease == lease
            assert saved()[1] == ["manual_done"]
            return delete.call_count == 2

        with (
            _mock_pr_poll(db_path, git_repo, PARK_PR_URL, lease["head"], real_git=True),
            patch("dispatcher.scheduler._read_pr_for_branch_cleanup", side_effect=[
                original, replacement, dict(
                    original, headRefOid=replacement["headRefOid"], headRepository={"id": "R_different"},
                ),
            ]) as read_pr,
            patch("dispatcher.scheduler._close_terminal_pr", side_effect=close_node) as close,
            patch("dispatcher.scheduler._delete_terminal_pr_branch", side_effect=delete_branch) as delete,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            close.assert_called_once()
            pending = saved()
            assert run_dispatch_cycle(db_path)["ok"] is True
            close.assert_called_once()
            assert saved() == pending
            delete.assert_not_called()
            assert run_dispatch_cycle(db_path)["ok"] is True
            meta, actions = saved()
            assert "close_pr" not in meta and actions == ["manual_done"]
            assert meta["terminal_pr_cleanup"]["branch_lease"] == lease
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert run_dispatch_cycle(db_path)["ok"] is True
        assert close.call_count == delete.call_count == 2
        assert read_pr.call_count == 3
        assert saved() == ({}, ["manual_done"])

    @pytest.mark.parametrize("checkout", ["retired", "external", "provisioned", "substituted"])
    def test_manual_done_reopen_only_renews_a_provisioned_checkout(
        self, db_path, review_repo, checkout,
    ):
        from dashboard.models import TaskMove
        from dashboard.routes.tasks import move_task

        task_id = "t-renew-done"
        branch = f"task/{task_id}"
        workspace = _managed_workspace(review_repo, task_id) / review_repo.name
        parked = workspace.parent.with_name("parked-original")
        _git(review_repo, "worktree", "add", "-b", branch, str(workspace))
        dirty = workspace / "untracked.txt"
        dirty.write_text("keep original work")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: reopen done", PARK_PR_URL, {}, workspace, assignee="human",
            )

        def state():
            with closing(sqlite3.connect(db_path)) as conn:
                status, path, metadata = conn.execute(
                    "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                return status, path, json.loads(metadata)

        with (
            _mock_pr_poll(
                db_path, review_repo, PARK_PR_URL, "a" * 40, real_git=True,
                pr_id="PR_original", env={"ZEROFACTORY_DB": str(db_path), "ZEROFACTORY_SKIP_DISPATCHER": "1"},
            ),
            patch("dispatcher.scheduler._close_terminal_pr", return_value=True),
        ):
            assert move_task(task_id, TaskMove(status="done", actor="user"))["status"] == "done"
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert state()[2]["terminal_pr_cleanup"]["worktree_inventory"]
            assert move_task(task_id, TaskMove(status="todo", actor="user"))["status"] == "todo"
            assert state()[2]["terminal_pr_cleanup"] is False

            if checkout == "retired":
                dirty.unlink()
            else:
                _git(review_repo, "worktree", "move", str(workspace), str(parked))
                _git(parked, "switch", "-c", "parked-original")
                if checkout in ("provisioned", "substituted"):
                    with sqlite3.connect(db_path) as conn:
                        assert _setup_task_worktree(conn, db_path, task_id, review_repo) == str(workspace)
                if checkout == "substituted":
                    _git(review_repo, "worktree", "remove", str(workspace))
                if checkout in ("external", "substituted"):
                    # Even the correct repository, path and task branch do not
                    # prove this is the checkout that the dispatcher added.
                    _git(review_repo, "worktree", "add", str(workspace), branch)
                assert (parked / dirty.name).read_text() == "keep original work"

            assert move_task(task_id, TaskMove(status="done", actor="user"))["status"] == "done"
            assert run_dispatch_cycle(db_path)["ok"] is True

        status, path, meta = state()
        assert status == "done"
        if checkout == "provisioned":
            assert path is None
            assert "terminal_pr_cleanup" not in meta
            assert not workspace.exists()
        else:
            assert path == str(workspace)
            assert meta["terminal_pr_cleanup"] is False
            assert _git(workspace, "branch", "--show-current") == branch

    @pytest.mark.parametrize(
        ("checkout", "terminal"),
        [
            (checkout, terminal)
            for checkout in ("none", "present")
            for terminal in ("matching", "replaced-pr", "changed-head", "relocated-clone",
                             "relocated-before-terminal", "unknown")
        ] + [("missing", "matching")],
    )
    def test_queued_automerge_uses_only_the_original_terminal_branch_lease(
        self, db_path: Path, git_repo: Path, checkout: str, terminal: str,
    ):
        task_id = "t-queued-automerge"
        branch = f"task/{task_id}"
        workspace = None
        if checkout != "none":
            workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        if checkout == "present":
            _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        head = _git(git_repo, "rev-parse", "HEAD")
        lease = {"remote": "https://github.com/acme/repo.git", "repo_id": "R_original", "head": head}
        _seed_approval_task(db_path, task_id, {}, "zf-reviewer", automerge=True, workspace=workspace)

        def saved():
            with closing(sqlite3.connect(db_path)) as conn:
                status, assignee, reason, metadata = conn.execute(
                    "SELECT status, assignee, blocked_reason, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                return (status, assignee, reason), json.loads(metadata)

        poll = dict(real_git=True, head_branch=branch, pr_id="PR_original")
        with (
            patch.object(
                dispatcher, "attempt_pr_automerge", return_value=(True, _AUTOMERGE_QUEUED),
            ) as merge,
            patch(
                "dispatcher.scheduler._delete_terminal_pr_branch",
                side_effect=[False, True] if terminal == "relocated-clone" else [True],
            ) as delete,
        ):
            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, head, decision="APPROVED",
                queue_status="unknown" if terminal == "unknown" else "entry", **poll,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
            parked, meta = saved()
            assert parked == ("blocked", "human", "Reviewer approved; waiting for GitHub auto-merge")
            assert meta["review_queued_approval"] == {"pr_url": PARK_PR_URL, "pr_id": "PR_original", "head": head}
            if checkout == "none" and terminal == "unknown":
                assert "review_park_cleanup" not in meta
            else:
                assert meta["review_park_cleanup"].get("branch_lease") == (None if terminal == "unknown" else lease)
                assert meta["review_park_cleanup"]["pr_id"] == "PR_original"
            if checkout == "missing":
                park = meta["review_park_cleanup"]
                assert park["owner"]["workspace_path"] is None
                assert park["checkout_revision"] is None
                assert park["worktree_inventory"] is None
                assert "checkout_anchor" not in park
                # The missing primary granted no authority over a later occupant.
                _git(git_repo, "worktree", "add", "--detach", str(workspace))
            other_head = "b" * 40
            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, other_head, decision="APPROVED", queue_status="auto", **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True
            assert saved() == (parked, meta)
            delete.assert_not_called()
            merge.assert_called_once()

            if terminal == "replaced-pr":
                poll["pr_id"] = "PR_replacement"
            if terminal == "relocated-before-terminal":
                git_repo = git_repo.rename(git_repo.with_name("relocated-before-terminal"))
            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, other_head if terminal == "changed-head" else head,
                state="MERGED", **poll,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
            done, meta = saved()
            assert done == ("done", "human", None)
            assert "review_park_cleanup" not in meta
            assert "review_queued_approval" not in meta
            if terminal in ("matching", "relocated-clone") or (
                terminal == "relocated-before-terminal" and checkout == "none"
            ):
                delete.assert_called_once()
                assert delete.call_args.args[:4] == (task_id, PARK_PR_URL, lease, git_repo)
            else:
                delete.assert_not_called()
            if checkout == "missing":
                assert _git(workspace, "rev-parse", "HEAD") == head
                assert "terminal_pr_cleanup" not in meta
            if terminal == "relocated-clone":
                assert meta["terminal_pr_cleanup"]["branch_lease"] == lease
                new_repo = git_repo.rename(git_repo.with_name("relocated-repo"))
                with _mock_pr_poll(
                    db_path, new_repo, PARK_PR_URL, other_head,
                    before_view=lambda _ref: pytest.fail("Branch-only retry must not poll a different PR"),
                ):
                    assert run_dispatch_cycle(db_path)["ok"] is True
                assert delete.call_count == 2
                assert delete.call_args.args[:4] == (task_id, PARK_PR_URL, lease, new_repo)
                assert "terminal_pr_cleanup" not in saved()[1]

    @pytest.mark.parametrize("advance_head", [False, True], ids=["same-head", "new-head"])
    def test_canceled_automerge_retires_lease_and_processes_new_feedback(self, db_path, git_repo, advance_head):
        task_id = "t-canceled-automerge"
        head = _git(git_repo, "rev-parse", "HEAD")
        observed_head = "b" * 40 if advance_head else head
        _seed_approval_task(db_path, task_id, {}, "zf-reviewer", automerge=True)
        poll = dict(real_git=True, head_branch=f"task/{task_id}", pr_id="PR_original")
        with (
            patch.object(dispatcher, "attempt_pr_automerge", return_value=(True, _AUTOMERGE_QUEUED)) as merge,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, head, decision="APPROVED", queue_status="auto", **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True
            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, observed_head, decision="APPROVED", queue_status="none", **poll,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert run_dispatch_cycle(db_path)["ok"] is True
            with sqlite3.connect(db_path) as conn:
                reason, raw_meta = conn.execute(
                    "SELECT blocked_reason, metadata FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
            assert "auto-merge canceled" in reason
            meta = json.loads(raw_meta)
            assert meta["review_queued_approval"] == {
                "pr_url": PARK_PR_URL, "pr_id": "PR_original", "head": head, "canceled": True,
            }
            assert "branch_lease" not in meta["review_park_cleanup"]
            comment = {
                "comment_id": "new-feedback", "type": "pr_comment", "author": "zf-reviewer", "state": "COMMENTED",
                "body": "[AI:zf-reviewer] [Reviewer Feedback] Please add regression coverage.",
            }
            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, observed_head, decision="CHANGES_REQUESTED",
                comments=[comment], env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "1"}, **poll,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
            with sqlite3.connect(db_path) as conn:
                assert "review_comment" in _activity_actions(conn, task_id)
            merge.assert_called_once()
            delete.assert_not_called()

    @pytest.mark.parametrize("terminal", ["MERGED", "CLOSED"])
    def test_queued_approval_survives_retired_checkout_authority(self, db_path, git_repo, terminal):
        task_id = "t-queued-retired-checkout"
        branch = f"task/{task_id}"
        workspace = _managed_workspace(git_repo, task_id) / git_repo.name
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        head = _git(workspace, "rev-parse", "HEAD")
        _seed_approval_task(
            db_path, task_id, {"terminal_pr_cleanup": False}, "zf-reviewer", automerge=True, workspace=workspace,
        )

        def saved():
            with closing(sqlite3.connect(db_path)) as conn:
                status, reason, path, metadata = conn.execute(
                    "SELECT status, blocked_reason, workspace_path, metadata FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            return status, reason, path, json.loads(metadata)

        poll = dict(real_git=True, head_branch=branch, pr_id="PR_original")
        queued = {"pr_url": PARK_PR_URL, "pr_id": "PR_original", "head": head}
        with (
            patch.object(dispatcher, "attempt_pr_automerge", return_value=(True, _AUTOMERGE_QUEUED)) as merge,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
            patch("dispatcher.worktree._remove_terminal_task_checkout") as remove,
        ):
            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, head, decision="APPROVED", queue_status="auto", **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True
            parked = saved()
            assert parked[:3] == ("blocked", "Reviewer approved; waiting for GitHub auto-merge", str(workspace))
            assert parked[3]["review_queued_approval"] == queued
            assert parked[3]["terminal_pr_cleanup"] is False
            assert "review_park_cleanup" not in parked[3]

            for observed_head, observed_id, queue_status in [
                (head, "PR_original", "unknown"),
                (head, "PR_original", "entry"),
                ("b" * 40, "PR_original", "entry"),
                (head, "PR_replacement", "none"),
            ]:
                with _mock_pr_poll(
                    db_path, git_repo, PARK_PR_URL, observed_head, decision="APPROVED", queue_status=queue_status,
                    **dict(poll, pr_id=observed_id),
                ):
                    assert run_dispatch_cycle(db_path)["ok"] is True
                assert saved() == parked

            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, "b" * 40, decision="APPROVED", queue_status="none", **poll,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
                retired = saved()
                assert retired[:3] == (
                    "blocked", "Reviewer approved; GitHub auto-merge canceled; awaiting human merge", str(workspace),
                )
                assert retired[3]["review_queued_approval"] == dict(queued, canceled=True)
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert saved() == retired

            with _mock_pr_poll(db_path, git_repo, PARK_PR_URL, head, state=terminal, **poll):
                assert run_dispatch_cycle(db_path)["ok"] is True

            done = saved()
            assert done[:3] == ("done", None, str(workspace))
            assert done[3]["terminal_pr_cleanup"] is False
            assert "review_queued_approval" not in done[3]
            assert "review_park_cleanup" not in done[3]
            assert _git(workspace, "rev-parse", "HEAD") == head
            merge.assert_called_once()
            delete.assert_not_called()
            remove.assert_not_called()

    @pytest.mark.parametrize("advance_head", [False, True])
    def test_deferred_terminal_cleanup_leases_original_remote_head(
        self, db_path: Path, git_repo: Path, advance_head: bool,
    ):
        task_id = "t-leased-terminal"
        branch = f"task/{task_id}"
        ref = f"refs/heads/{branch}"
        workspace = _managed_workspace(git_repo, task_id)
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        original_head = _git(workspace, "rev-parse", "HEAD")
        remote = db_path.parent / "original.git"
        relinked_repo = db_path.parent / "wrong.git"
        _git(git_repo, "init", "--bare", str(remote))
        _git(git_repo, "init", "--bare", str(relinked_repo))
        for target in (remote, relinked_repo):
            _git(git_repo, "push", str(target), f"{original_head}:{ref}")
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: terminal branch lease", PARK_PR_URL,
                {"blocked_reason": "Awaiting review"}, workspace,
            )

        git_run = subprocess.run
        removals = 0
        pushes = []

        def local_git(cmd, *args, **kwargs):
            nonlocal removals
            if cmd[:3] == ["git", "worktree", "remove"]:
                removals += 1
                if removals == 1:
                    raise OSError("transient removal failure")
                with sqlite3.connect(db_path, timeout=0) as conn:
                    for update in (
                        "status = 'todo'",
                        "workspace_path = '/replacement'",
                    ):
                        with pytest.raises(sqlite3.IntegrityError, match="checkout refresh in progress"):
                            conn.execute(f"UPDATE tasks SET {update} WHERE id = ?", (task_id,))
            if cmd[0] == "git" and "push" in cmd:
                target = cmd[-2]
                assert f"url.https://github.com/acme/repo.git.pushInsteadOf={target}" in cmd
                assert cmd[-3:] == [f"--force-with-lease={ref}:{original_head}", target, f":{ref}"]
                assert kwargs["cwd"] == git_repo.resolve()
                cmd = ["git", "push", cmd[-3], str(remote), cmd[-1]]
                result = git_run(cmd, *args, **kwargs)
                pushes.append(result.returncode)
                return result
            return git_run(cmd, *args, **kwargs)

        with _mock_pr_poll(
            db_path, git_repo, PARK_PR_URL, original_head, state="CLOSED",
            head_branch=branch, run_git=local_git,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert workspace.is_dir()
            assert pushes == []
            new_head = original_head
            if advance_head:
                new_head = git_run(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                     "commit-tree", "HEAD^{tree}", "-p", original_head, "-m", "replacement"],
                    cwd=git_repo, check=True, capture_output=True, text=True,
                ).stdout.strip()
                git_run(
                    ["git", "push", str(remote), f"{new_head}:{ref}"],
                    cwd=git_repo, check=True, capture_output=True,
                )
            with patch.object(dispatcher, "resolve_task_repo_path", return_value=relinked_repo):
                assert run_dispatch_cycle(db_path)["ok"] is True

        assert removals == 2
        assert len(pushes) == 1 and bool(pushes[0]) is advance_head
        assert _git(git_repo, "ls-remote", str(remote), ref) == (
            f"{new_head}\t{ref}" if advance_head else ""
        )
        assert _git(git_repo, "ls-remote", str(relinked_repo), ref) == f"{original_head}\t{ref}"
        assert not workspace.exists()
        with sqlite3.connect(db_path) as conn:
            status, path, metadata = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
        assert (status, path) == ("done", None)
        if advance_head:
            assert json.loads(metadata)["terminal_pr_cleanup"]["branch_lease"]["head"] == original_head
            with _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, new_head, head_branch=branch,
                before_view=lambda _ref: pytest.fail("Quiet cleanup must not re-poll a PR"),
                run_git=local_git,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
            assert len(pushes) == 1
            with sqlite3.connect(db_path) as conn:
                metadata, = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert "terminal_pr_cleanup" not in json.loads(metadata)

    @pytest.mark.parametrize("replace_pr_and_checkout", [False, True])
    def test_manual_close_after_reopening_with_deferred_terminal_cleanup(
        self, db_path: Path, replace_pr_and_checkout: bool
    ):
        from dashboard.models import TaskMove, TaskUpdate
        from dashboard.routes.tasks import move_task, update_task

        task_id = "t-terminal-manual-close"
        repo = db_path.parent / "repo"
        repo.mkdir()
        workspace = _managed_workspace(repo, task_id)
        current_workspace = workspace
        relinked_repo = db_path.parent / "relinked-repo"
        relinked_repo.mkdir()
        current_pr = PARK_PR_URL
        closes = []
        pushes = []

        def record_push(cmd, **kwargs):
            if cmd[0] == "git" and "push" in cmd:
                pushes.append((cmd, kwargs["cwd"]))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with sqlite3.connect(db_path) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: deferred terminal cleanup", PARK_PR_URL,
                {"blocked_reason": "Awaiting review"}, workspace,
            )

        def read_state():
            with closing(sqlite3.connect(db_path)) as conn:
                status, pr_url, path, metadata = conn.execute(
                    "SELECT status, pr_url, workspace_path, metadata FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                return (status, pr_url, path), json.loads(metadata)

        with (
            _mock_pr_poll(
                db_path, repo, PARK_PR_URL, "a" * 40, state="MERGED", git_dir=repo / ".git",
                env={"ZEROFACTORY_DB": str(db_path), "ZEROFACTORY_SKIP_DISPATCHER": "1"},
                close_prs=closes, head_branch=f"task/{task_id}", run_git=record_push,
            ),
            _mock_terminal_inventory(),
            patch(
                "dispatcher.worktree._remove_terminal_task_checkout",
                side_effect=OSError("deferred checkout removal"),
            ) as remove,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            state, meta = read_state()
            assert state == ("done", PARK_PR_URL, str(workspace))
            assert isinstance(meta["terminal_pr_cleanup"], dict)
            assert not pushes

            assert move_task(task_id, TaskMove(status="todo", actor="user"))["status"] == "todo"
            assert read_state()[1]["terminal_pr_cleanup"] is False
            if replace_pr_and_checkout:
                current_pr = "https://github.com/another/project/pull/72"
                current_workspace = workspace / "replacement"
                current_workspace.mkdir()
                assert update_task(
                    task_id, TaskUpdate(pr_url=current_pr, workspace_path=str(current_workspace))
                )["ok"] is True
            assert move_task(task_id, TaskMove(status="done", actor="user"))["status"] == "done"
            assert read_state()[1]["close_pr"]["pr_url"] == current_pr
            assert read_state()[1]["close_pr"]["manual_pr_id"] == "PR_original"

            with patch.object(dispatcher, "resolve_task_repo_path", return_value=relinked_repo):
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert run_dispatch_cycle(db_path)["ok"] is True

            assert closes == [current_pr]
            remove.assert_called_once()
            assert remove.call_args.args[:4] == (str(workspace), repo, "", task_id)
            expected_repo = "another/project" if replace_pr_and_checkout else "acme/repo"
            ref = f"refs/heads/task/{task_id}"
            [(cmd, cwd)] = pushes
            target = cmd[-2]
            assert f"url.https://github.com/{expected_repo}.git.pushInsteadOf={target}" in cmd
            assert cmd[-3:] == [f"--force-with-lease={ref}:{'a' * 40}", target, f":{ref}"]
            assert cwd == repo

        assert current_workspace.is_dir()
        state, meta = read_state()
        assert state == ("done", current_pr, str(current_workspace))
        assert "close_pr" not in meta
        assert meta["terminal_pr_cleanup"] is False
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ? "
                "AND action IN ('merged', 'manual_done') ORDER BY id",
                (task_id,),
            ).fetchall() == [("merged",), ("manual_done",)]

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    @pytest.mark.parametrize("edit", [None, "title", "replacement-pr"])
    @pytest.mark.parametrize("operator_hold", [False, True])
    def test_terminal_pr_retries_checkout_cleanup_without_repeating_history(
        self, db_path: Path, state: str, edit: str | None, operator_hold: bool,
    ):
        task_id, reason = "t-terminal-cleanup", "Awaiting review"
        repo = db_path.parent
        workspace = _managed_workspace(repo, task_id)
        marker = workspace / "keep"
        marker.touch()
        branch = f"task/{task_id}"
        assignee = "human" if operator_hold else "zf-reviewer"
        meta = {"blocked_reason": reason}
        if operator_hold:
            meta.update(operator_pr_hold=True, close_pr=True)
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: terminal cleanup", PARK_PR_URL, meta, workspace,
                assignee=assignee, reason=reason,
            )

        removal_attempts = []
        inventory = {str(workspace): _checkout_inode_identity(workspace)}

        def remove_checkout(path, repo_path, board, owner, _fd, *, expected_inventory):
            assert expected_inventory == inventory
            assert (path, repo_path, board, owner) == (str(workspace), repo, "", task_id)
            removal_attempts.append(path)
            if len(removal_attempts) < 3:
                raise OSError("transient checkout removal failure")
            marker.unlink()
            workspace.rmdir()
            return True

        replacement = PARK_PR_URL + "2"
        replaced = edit == "replacement-pr"
        title = "feat: terminal cleanup"

        def assert_terminal_state(expected_path, expected_pr, expected_title):
            with sqlite3.connect(db_path) as conn:
                actual = conn.execute(
                    "SELECT status, blocked_reason, workspace_path, pr_url, title, metadata "
                    "FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
                assert actual[:5] == ("done", None, expected_path, expected_pr, expected_title)
                meta = json.loads(actual[5])
                assert {"blocked_reason", "close_pr", "operator_pr_hold"}.isdisjoint(meta)
                assert _activity_actions(conn, task_id) == [state.lower()]
            return meta

        closes, polled = [], []
        with (
            _mock_terminal_inventory(),
            patch("dispatcher.worktree._remove_terminal_task_checkout", side_effect=remove_checkout),
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            with _mock_pr_poll(
                db_path, repo, PARK_PR_URL, "a" * 40, state=state,
                head_branch=branch, close_prs=closes, before_view=polled.append,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
            assert removal_attempts == ([] if operator_hold else [str(workspace)])
            assert marker.exists()
            pending = assert_terminal_state(str(workspace), PARK_PR_URL, title)
            if operator_hold:
                assert pending["terminal_pr_cleanup"] is False
            else:
                assert pending["terminal_pr_cleanup"]["owner"]["pr_url"] == PARK_PR_URL
            delete.assert_not_called()

            with sqlite3.connect(db_path) as conn:
                if replaced:
                    conn.execute(
                        "UPDATE tasks SET pr_url = ?, updated_at = updated_at + 1 WHERE id = ?",
                        (replacement, task_id),
                    )
                elif edit == "title":
                    title = "renamed"
                    conn.execute(
                        "UPDATE tasks SET title = ?, updated_at = updated_at + 1 WHERE id = ?",
                        (title, task_id),
                    )

            current_pr = replacement if replaced else PARK_PR_URL
            with _mock_pr_poll(
                db_path, repo, current_pr, "a" * 40, state="OPEN" if replaced else state,
                head_branch=branch, close_prs=closes, before_view=polled.append,
            ):
                assert run_dispatch_cycle(db_path)["ok"] is True
                if operator_hold:
                    assert not removal_attempts
                else:
                    assert removal_attempts == [str(workspace)] * (1 if replaced else 2)
                assert marker.exists()
                assert_terminal_state(str(workspace), current_pr, title)
                delete.assert_not_called()
                assert run_dispatch_cycle(db_path)["ok"] is True
                assert run_dispatch_cycle(db_path)["ok"] is True

            if operator_hold:
                assert not removal_attempts
                assert marker.exists()
                assert assert_terminal_state(str(workspace), current_pr, title)["terminal_pr_cleanup"] is False
            elif replaced:
                assert removal_attempts == [str(workspace)]
                assert marker.exists()
                retired = assert_terminal_state(str(workspace), replacement, title)
                assert retired["terminal_pr_cleanup"] is False
            else:
                assert removal_attempts == [str(workspace)] * 3
                assert not workspace.exists()
                completed = assert_terminal_state(None, PARK_PR_URL, title)
                assert "terminal_pr_cleanup" not in completed
            if operator_hold or replaced:
                delete.assert_not_called()
            else:
                delete.assert_called_once()
                assert delete.call_args.args[:4] == (
                    task_id, PARK_PR_URL,
                    {"head": "a" * 40, "remote": "https://github.com/acme/repo.git", "repo_id": "R_original"},
                    repo,
                )
        assert polled == ([PARK_PR_URL] if operator_hold else [branch])
        assert not closes

    @pytest.mark.parametrize(
        ("hold", "branch_state", "saved_pr", "fallback"),
        [
            (hold, state, PARK_PR_URL, fallback)
            for hold in ("ordinary", "legacy")
            for state, fallback in (
                ("OPEN", "verified"), ("CLOSED", "verified"), (None, "verified"),
                ("CLOSED", "unverified"), ("CLOSED", "open"),
            )
        ]
        + [
            ("operator", "OPEN", PARK_PR_URL, "verified"),
            ("ordinary", "MERGED", None, None),
            ("ordinary", "MERGED", PARK_PR_URL_VARIANT, None),
            ("legacy", "MERGED", PARK_PR_URL_VARIANT, None),
        ],
    )
    def test_branch_discovery_verifies_saved_pr(self, db_path, hold, branch_state, saved_pr, fallback):
        task_id = "t-branch-pr"
        branch = f"task/{task_id}"
        current_pr = PARK_PR_URL if saved_pr == PARK_PR_URL_VARIANT else "https://github.com/acme/repo/pull/8"
        title, reason = "feat: poll current PR", "Awaiting review"
        workspace = _managed_workspace(db_path, task_id)
        branch_conflict = hold != "operator" and saved_pr == PARK_PR_URL and branch_state is not None
        meta = {"blocked_reason": reason, **{
            "legacy": {"reviewer_handoff_pending": True},
            "operator": {"operator_pr_hold": True},
        }.get(hold, {})}
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, title, saved_pr, meta, workspace,
                assignee="zf-reviewer" if hold == "ordinary" else "human",
                reason=reason,
            )

        def view_pr(ref):
            if ref == branch:
                if branch_state is None:
                    return MagicMock(returncode=1)
                state, url = branch_state, current_pr
            else:
                assert ref == PARK_PR_URL
                state = "OPEN" if fallback == "open" else "MERGED"
                url = current_pr if fallback == "unverified" else PARK_PR_URL
            return MagicMock(returncode=0, stdout=json.dumps({
                "state": state, "url": url, "headRefName": branch,
                "reviewDecision": "APPROVED" if fallback == "open" else "",
                "headRefOid": "a" * 40, "isCrossRepository": False,
                "headRepository": {"id": "R_original"},
            }))

        polled = []
        with (
            _mock_pr_poll(
                db_path, db_path, PARK_PR_URL, "sha_park", before_view=polled.append,
                view_pr=view_pr, git_dir=db_path / ".git",
            ) as stop,
            _mock_terminal_inventory(),
            # Removal of a locked checkout can fail without raising.
            patch("dispatcher.worktree._remove_terminal_task_checkout", return_value=False) as remove,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
            patch.object(dispatcher, "_delete_remote_branch") as legacy_delete,
        ):
            if saved_pr is None:
                # The dispatch loop only starts ordinary polling for rows with a saved PR.
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()
                    snapshot = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    assert _poll_pr_and_route_review(
                        conn, cursor, snapshot, meta, str(workspace), db_path,
                        snapshot["board_slug"], snapshot["tenant"], db_path, 123,
                    ) is True
            for _ in range(1 if saved_pr is None else 2):
                assert run_dispatch_cycle(db_path)["ok"] is True

        assert workspace.is_dir()
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT title, status, blocked_reason, workspace_path, pr_url, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            activity = _activity_actions(conn, task_id)
        expected_refs = [PARK_PR_URL] if hold == "operator" else [branch]
        if branch_conflict or branch_state is None:
            expected_refs.append(PARK_PR_URL)
        if fallback in ("unverified", "open"):
            assert polled == expected_refs * 2
            stop.assert_not_called()
            remove.assert_not_called()
            delete.assert_not_called()
            legacy_delete.assert_not_called()
            assert row == (title, "blocked", reason, str(workspace), saved_pr, json.dumps(meta))
            assert not activity
            return
        assert polled == expected_refs
        if hold == "operator" or branch_conflict:
            stop.assert_called_once()
            remove.assert_not_called()
        else:
            assert stop.call_count == 2
            assert [attempt.args[:4] for attempt in remove.call_args_list] == [
                (str(workspace), db_path, "", task_id),
                (str(workspace), db_path, "", task_id),
            ]
        delete.assert_not_called()
        legacy_delete.assert_not_called()
        assert row[:5] == (title, "done", None, str(workspace), saved_pr)
        terminal_meta = json.loads(row[5])
        cleanup = terminal_meta.pop("terminal_pr_cleanup")
        assert terminal_meta == ({"reviewer_handoff_pending": True} if hold == "legacy" else {})
        if hold == "operator" or branch_conflict:
            assert cleanup is False
        else:
            assert cleanup["owner"]["pr_url"] == saved_pr
            assert cleanup["owner"]["workspace_path"] == str(workspace)
            assert cleanup["pr_url"] == (PARK_PR_URL if branch_state is None else current_pr)
            assert cleanup["branch_lease"] == {
                "head": "a" * 40, "remote": "https://github.com/acme/repo.git",
                "repo_id": "R_original",
            }
        assert activity == ["merged"]

    @pytest.mark.parametrize("replace_during", ["inventory", "pr-read"])
    def test_terminal_poll_does_not_remove_recreated_checkout(self, db_path, git_repo, replace_during):
        task_id = "t-recreated"
        workspace = _managed_workspace(git_repo, task_id)
        parked_workspace = workspace.with_name("old-checkout")
        marker = workspace / "replacement"
        branch = f"task/{task_id}"
        _git(git_repo, "worktree", "add", "-b", branch, str(workspace))
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: replacement checkout", PARK_PR_URL, {}, f"{workspace}/",
            )

        def replace_checkout():
            _git(git_repo, "worktree", "move", str(workspace), str(parked_workspace))
            _git(git_repo, "worktree", "add", "-b", "replacement", str(workspace))
            marker.write_text("keep replacement checkout")

        capture = scheduler._capture_terminal_worktrees

        def capture_checkout(*args, **kwargs):
            if replace_during == "inventory":
                replace_checkout()
            return capture(*args, **kwargs)

        def read_pr(ref):
            assert ref == branch
            if replace_during == "pr-read":
                replace_checkout()

        with (
            _mock_pr_poll(
                db_path, git_repo, PARK_PR_URL, "a" * 40, state="MERGED",
                head_branch=branch, real_git=True, before_view=read_pr,
            ),
            patch("dispatcher.scheduler._capture_terminal_worktrees", side_effect=capture_checkout),
            patch("dispatcher.worktree._remove_terminal_task_checkout") as remove,
            patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            assert run_dispatch_cycle(db_path)["ok"] is True
        remove.assert_not_called()
        delete.assert_not_called()
        assert marker.read_text() == "keep replacement checkout"
        assert _git(workspace, "branch", "--show-current") == "replacement"
        assert _git(parked_workspace, "branch", "--show-current") == branch
        with sqlite3.connect(db_path) as conn:
            status, reason, path, metadata = conn.execute(
                "SELECT status, blocked_reason, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            assert (status, reason, path) == ("done", None, str(workspace))
            assert json.loads(metadata)["terminal_pr_cleanup"] is False
            assert conn.execute(
                "SELECT action FROM task_activity WHERE task_id = ?", (task_id,),
            ).fetchall() == [("merged",)]

    @pytest.mark.parametrize(
        ("state", "verdict", "operator_hold", "outcome"),
        [
            ("MERGED", "", False, "deferred"),
            ("CLOSED", "", True, "deferred"),
            ("MERGED", "", False, "superseded"),
            ("OPEN", "APPROVED", False, "deferred"),
            ("MERGED", "", False, "audit-failure"),
            ("MERGED", "", False, "caller-transaction"),
            ("OPEN", "APPROVED", False, "audit-failure"),
            ("OPEN", "APPROVED", False, "caller-transaction"),
            ("MERGED", "", False, "same-db-registry"),
            ("MERGED", "", False, "foreign-db-registry"),
        ],
    )
    def test_review_poll_teardown_precedes_write_transaction(
        self, db_path: Path, caplog, request, state: str, verdict: str, operator_hold: bool, outcome: str
    ):
        from dispatcher import worktree

        task_id, reason = "t-review-poll", "Awaiting review"
        caller_transaction = outcome.startswith("caller-")
        registry_only = outcome.endswith("-registry")
        foreign_registry = outcome == "foreign-db-registry"
        superseded_url = PARK_PR_URL + "2"
        meta = {"blocked_reason": reason}
        if operator_hold:
            meta["operator_pr_hold"] = True
        assignee = "human" if operator_hold else "zf-reviewer"
        repo, workspace, head = db_path.parent, db_path / "wt", "sha_park"
        audit_failed = outcome == "audit-failure"
        has_checkout = foreign_registry or audit_failed
        if has_checkout:
            repo = request.getfixturevalue("git_repo")
            workspace = _managed_workspace(repo, task_id)
            _git(repo, "worktree", "add", "-b", f"task/{task_id}", str(workspace))
            head = _git(workspace, "rev-parse", "HEAD")
        task_query = "SELECT * FROM tasks WHERE id = ?"
        update_unrelated = "UPDATE tasks SET updated_at = 1 WHERE id = 'unrelated'"
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            _seed_blocked_pr(
                conn, task_id, "feat: approved once", PARK_PR_URL, meta, workspace,
                assignee=assignee, reason=reason,
            )
            conn.execute(
                "INSERT INTO tasks (id, title, status, created_at, updated_at) "
                "VALUES ('unrelated', 'Unrelated task', 'done', 0, 0)"
            )
            if audit_failed:
                _reject_activity(conn, "approved" if verdict else "merged")
            conn.commit()
            if caller_transaction:
                conn.execute(update_unrelated)
            row = conn.execute(task_query, (task_id,)).fetchone()

            def stop(*_args, **_kwargs):
                if not caller_transaction:
                    with sqlite3.connect(db_path, timeout=0) as other:
                        other.execute(update_unrelated)
                        if outcome == "superseded":
                            other.execute(
                                "UPDATE tasks SET pr_url = ? WHERE id = ?",
                                (superseded_url, task_id),
                            )
                return outcome != "deferred"

            with (
                patch.dict(process_manager._active_workers),
                _mock_pr_poll(
                    db_path, repo, PARK_PR_URL, head,
                    state=state, decision=verdict, real_stop=registry_only, real_git=has_checkout,
                ) as mock_stop,
                patch.object(dispatcher, "_remove_worktree", wraps=dispatcher._remove_worktree) as remove,
                patch.object(
                    worktree, "_remove_terminal_task_checkout", wraps=worktree._remove_terminal_task_checkout,
                ) as terminal_remove,
            ):
                if registry_only:
                    owner = db_path
                    if foreign_registry:
                        owner = db_path.with_name("foreign.db")
                    proc = MagicMock(pid=4321)
                    assert process_manager._register_active_worker(task_id, proc, owner)
                else:
                    mock_stop.side_effect = stop
                cursor = conn.cursor()
                caplog.set_level("INFO")
                handled = _poll_pr_and_route_review(
                    conn, cursor, row, meta, row["workspace_path"],
                    repo, row["board_slug"], row["tenant"], db_path, 123,
                )
                assert handled is True  # Never fall through to packaging after a rejected audit.
                if foreign_registry:
                    assert process_manager._active_workers.get(task_id) is proc
                if audit_failed:
                    assert "park history rejected" in caplog.text
                    remove.assert_not_called()
                    terminal_remove.assert_not_called()
                    assert workspace.is_dir()
                    assert _git(workspace, "rev-parse", "HEAD") == head
                    assert not conn.execute(
                        "SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,),
                    ).fetchone()

            if registry_only or caller_transaction:
                mock_stop.assert_not_called()
            if foreign_registry:
                assert not conn.in_transaction
                latest = conn.execute(task_query, (task_id,)).fetchone()
                assert (latest["status"], latest["blocked_reason"], latest["workspace_path"]) == (
                    "done", None, None,
                )
                assert not workspace.exists()
                assert "blocked_reason" not in json.loads(latest["metadata"])
                assert _activity_actions(conn, task_id) == ["merged"]
                return

            if not (registry_only or caller_transaction):
                worker_snapshot = {
                    key: row[key] for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
                }
                mock_stop.assert_called_once_with(task_id, cursor, worker_teardown_snapshot=worker_snapshot)
                assert conn.execute(
                    "SELECT updated_at FROM tasks WHERE id = 'unrelated'"
                ).fetchone()[0] == 1
            if caller_transaction:
                with closing(sqlite3.connect(db_path, timeout=0)) as other:
                    assert other.execute(
                        "SELECT updated_at FROM tasks WHERE id = 'unrelated'"
                    ).fetchone() == (0,)
            assert conn.in_transaction is caller_transaction
            latest = conn.execute(task_query, (task_id,)).fetchone()
            expected = dict(row)
            if outcome == "superseded":
                expected["pr_url"] = superseded_url
            assert dict(latest) == expected
            assert not _activity_actions(conn, task_id)

    @pytest.mark.parametrize(
        ("column_reason", "with_feedback"),
        [
            pytest.param(None, False, id="already-parked-no-feedback"),
            pytest.param(None, True, id="null-reason"),
            pytest.param("Worker process failed 3 times (limit 3)", True, id="stale-reason"),
        ],
    )
    def test_parked_approval_is_not_repeated(
        self, db_path: Path, column_reason: str | None, with_feedback: bool
    ):
        """Quiet polls do not repark; late feedback is imported once without reparking."""
        task_id = "t-parked-approved"
        old_ids = ["cmt_old"] if with_feedback else []
        original_meta = {
            "blocked_reason": "Reviewer approved; awaiting human merge",
            "blocked_reason_type": "approved",
            "packaged_by": "zf-builder",
            "processed_review_comment_ids": old_ids,
        }
        _seed_approval_task(db_path, task_id, original_meta, "human", reason=column_reason)
        comment = _builder_verification_comment("cmt_late")
        mock_stop, mock_remove = _run_approval_polls(
            db_path, n=2 if with_feedback else 3, comments=[comment] if with_feedback else [],
        )
        mock_stop.assert_not_called()
        mock_remove.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            assert "approved" not in _activity_actions(conn, task_id)
            status, assignee, reason, raw_meta = conn.execute(
                "SELECT status, assignee, blocked_reason, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            assert (status, assignee, reason) == ("blocked", "human", column_reason)
            metadata = json.loads(raw_meta)
            assert metadata["blocked_reason"] == original_meta["blocked_reason"]
            assert metadata["blocked_reason_type"] == "approved"
            assert sorted(metadata["processed_review_comment_ids"]) == (
                ["cmt_late", *old_ids] if with_feedback else old_ids
            )
            if with_feedback:
                _assert_feedback(conn, task_id, comment, "**[GitHub PR Comment]**")

    @pytest.mark.parametrize(
        "decision", ["", "CHANGES_REQUESTED"], ids=["feedback-only", "below-cap"]
    )
    def test_in_flight_poll_preserves_new_operator_hold(self, db_path: Path, decision: str):
        task_id, original_reason = "t-concurrent-operator-hold", "Old reviewer wait"
        initial_meta = {"blocked_reason": original_reason, "packaged_by": "zf-builder"}
        workspace = _managed_workspace(db_path, task_id)
        _seed_approval_task(
            db_path, task_id, initial_meta, "zf-reviewer",
            reason=original_reason, workspace=workspace,
        )
        hold_reason = "Operator pause"
        raw_hold_meta = json.dumps(dict(
            initial_meta, blocked_reason=hold_reason, blocked_reason_type="human-gate", operator_pr_hold=True,
        ))

        def park_during_fetch():
            with sqlite3.connect(db_path, timeout=0) as other:
                other.execute(
                    "UPDATE tasks SET assignee = 'human', blocked_reason = ?, metadata = ? "
                    "WHERE id = ?",
                    (hold_reason, raw_hold_meta, task_id),
                )

        mock_stop, mock_remove = _run_approval_polls(
            db_path, comments=[_builder_verification_comment("cmt_during_hold")],
            decision=decision, before_fetch=park_during_fetch,
        )
        mock_stop.assert_not_called()
        mock_remove.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT status, assignee, blocked_reason, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone() == ("blocked", "human", hold_reason, str(workspace), raw_hold_meta)
            assert not conn.execute(
                "SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchone()

    @pytest.mark.parametrize(
        ("author", "body"),
        [
            ("human-reviewer", "All origins should be able to call to check the status. Please fix CORS."),
            ("reviewer1", "One more nit on naming."),
        ],
    )
    def test_actionable_comment_on_parked_approved_task_unparks_to_builder(
        self, db_path: Path, review_repo: Path, author: str, body: str
    ):
        """When an actionable comment arrives on a parked approved task, it unparks and routes to builder."""
        task_id = "t-parked-actionable-comment"
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: approved once", PARK_PR_URL,
                {
                    "blocked_reason": "Reviewer approved; awaiting human merge",
                    "blocked_reason_type": "approved",
                    "packaged_by": "zf-builder",
                    "processed_review_comment_ids": ["cmt_old"],
                },
                workspace=None, assignee="human",
            )
        comment = dict(comment_id="cmt_human_feedback", author=author, body=body, state="COMMENTED")
        head = _git(review_repo, "rev-parse", "HEAD")
        with _mock_pr_poll(
            db_path, review_repo, PARK_PR_URL, head, comments=[comment],
            env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"}, real_git=True,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True

        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status, assignee, metadata, workspace_path FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert row["status"] == "todo"
            assert row["assignee"] == "zf-builder"
            meta = json.loads(row["metadata"])
            assert "blocked_reason" not in meta
            assert "blocked_reason_type" not in meta
            assert sorted(meta["processed_review_comment_ids"]) == ["cmt_human_feedback", "cmt_old"]
            _assert_feedback(conn, task_id, comment, "**[GitHub PR Comment]**")
        workspace = Path(row["workspace_path"])
        assert _git(workspace, "rev-parse", "HEAD") == head
        assert _git(workspace, "status", "--porcelain") == ""

    def test_historical_approval_citation_does_not_bounce_until_current_critique(
        self, db_path: Path, review_repo: Path
    ):
        task_id = "t-historical-approval"
        _seed_approval_task(
            db_path,
            task_id,
            {
                "blocked_reason_type": "approved",
                "blocked_reason": "Reviewer approved; awaiting human merge",
                "packaged_by": "zf-builder",
            },
            assignee="human",
        )
        body = (
            "[AI:zf-reviewer] Approved for human review. This replaces PR #219 "
            "(head `2b8d109e`, changes requested in review 6419647685)."
        )
        comments = [
            dict(
                comment_id="review_221",
                type="review_summary",
                author="reviewer1",
                body=body,
                state="COMMENTED",
            )
        ]
        head = _git(review_repo, "rev-parse", "HEAD")
        query = "SELECT status, assignee, metadata FROM tasks WHERE id = ?"
        with (
            _mock_pr_poll(
                db_path, review_repo, PARK_PR_URL, head, comments=comments,
                env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"}, real_git=True,
            ),
            closing(sqlite3.connect(db_path)) as conn,
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True
            status, assignee, raw_meta = conn.execute(query, (task_id,)).fetchone()
            assert (status, assignee) == ("blocked", "human")
            assert json.loads(raw_meta)["processed_review_comment_ids"] == ["review_221"]

            comments.append(
                dict(
                    comments[0],
                    comment_id="review_222",
                    body=body + "\nP1 — the lookup must be fixed.",
                )
            )
            assert run_dispatch_cycle(db_path)["ok"] is True
            status, assignee, raw_meta = conn.execute(query, (task_id,)).fetchone()
            assert (status, assignee) == ("todo", "zf-builder")
            assert sorted(json.loads(raw_meta)["processed_review_comment_ids"]) == [
                "review_221", "review_222",
            ]


# Verbatim review of aesop-engine PR #23 (2026-11-25). The reviewer passed the code and
# withheld only the merge decision; the dispatcher read it as an actionable critique and
# spent a builder run on rework nobody requested.
WITHHELD_MERGE_REVIEW = (
    "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Code checks passed; merge authorization required.\n\nNo "
    "code changes requested. The conditional SQLite UPDATE is the first write after model completion, so "
    "a committed rejection or promotion cannot be overwritten by scoring. The status, score, and success "
    "event are committed together. The offline tests use a second SQLite connection for both "
    "interleavings and cover normal rescoring and rollback on event failure. The diff stays in scope with "
    "no new dependencies or workflow abstractions (Ponytail Rungs 1, 3, 5, 6, 7).\n\nVerification: 321 "
    "tests passed; Ruff lint and format checks passed; GitHub reports no merge conflicts with "
    "main.\n\nMerge gate (blocking, AGENTS.md:8): The task brief says the approval disposition triggers "
    "automatic merge. Rohan must explicitly authorize merge of PR #23, or dispatcher auto-merge must be "
    "disabled for this handoff so Rohan can decide. I am withholding the approval disposition, not "
    "requesting code rework.\n\nCONVENTION: Test stale scoring at the model callback using a second SQLite "
    "connection, and assert that neither a score nor a success event is appended."
)


class TestWithheldMergeVerdictStaysAtGate:
    """Regression: a review that passes the code and withholds only the merge decision is
    neither a critique nor an approval. The task stays parked at the human gate."""

    @staticmethod
    def _review(body: str, state: str = "COMMENTED") -> dict:
        return {
            "comment_id": "review_6062336544",
            "author": "justr0",
            "body": body,
            "state": state,
        }

    def test_withheld_merge_review_is_not_a_critique(self):
        assert is_reviewer_pass_verdict(WITHHELD_MERGE_REVIEW, "COMMENTED") is True
        comment = self._review(WITHHELD_MERGE_REVIEW)
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder")
            is False
        )

    def test_withheld_merge_review_is_not_an_approval(self):
        # Comment text must never promote a merge decision the reviewer withheld.
        assert is_reviewer_approval_comment(WITHHELD_MERGE_REVIEW, "COMMENTED") is False

    def test_changes_requested_state_is_still_a_critique(self):
        comment = self._review(WITHHELD_MERGE_REVIEW, "CHANGES_REQUESTED")
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )

    @pytest.mark.parametrize(
        "body",
        [
            "[AI:zf-reviewer] [Reviewer Feedback] Round 2: Changes requested. The lookup still "
            "falls back to a sibling migrations/ directory. No test changes needed.",
            "[AI:zf-reviewer] [Reviewer Feedback] Round 2: P1 — the lookup still falls back to a "
            "sibling migrations/ directory. No test changes needed.",
            "[AI:zf-reviewer] [Reviewer Feedback] Round 2: the lookup must be fixed before merge. "
            "No test changes needed.",
        ],
    )
    def test_critique_that_also_contains_a_negation_stays_a_critique(self, body: str):
        assert is_reviewer_pass_verdict(body, "COMMENTED") is False
        comment = self._review(body)
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )

    def test_comment_without_reviewer_tag_stays_actionable(self):
        body = "Code checks passed on my side. No code changes needed from me, but add a changelog entry."
        comment = self._review(body)
        assert (
            is_actionable_review_comment(comment, builder_assignee="zf-builder") is True
        )

    @pytest.mark.parametrize(
        "body",
        [
            WITHHELD_MERGE_REVIEW,
            WITHHELD_MERGE_REVIEW
            + "\n\nThis replaces PR #219 (head `2b8d109e`, changes requested in review 6419647685).",
        ],
        ids=["original", "historical-review-citation"],
    )
    def test_parked_task_is_not_sent_back_to_builder(self, db_path: Path, body: str):
        task_id = "t-withheld-merge"
        _seed_approval_task(
            db_path,
            task_id,
            {
                "blocked_reason": (
                    "Awaiting explicit merge authorization for PR #23 (AGENTS.md:8); "
                    "code review passed, no code changes requested"
                ),
                "blocked_reason_type": "human-gate",
                "packaged_by": "zf-builder",
                "last_reviewed_commit": "sha_park",
                "processed_review_comment_ids": [],
            },
            assignee="human",
        )

        mock_stop, mock_remove = _run_approval_polls(
            db_path, n=2, comments=[self._review(body)]
        )

        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            routed = conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'changes_requested'",
                (task_id,),
            ).fetchone()[0]
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        meta = json.loads(row["metadata"])
        assert meta["blocked_reason_type"] == "human-gate"
        assert meta["processed_review_comment_ids"] == ["review_6062336544"]
        assert "review_round" not in meta
        assert routed == 0
        mock_stop.assert_not_called()
        mock_remove.assert_not_called()
