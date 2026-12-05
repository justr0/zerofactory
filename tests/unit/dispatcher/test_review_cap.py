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
import time
from contextlib import closing, contextmanager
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
from dispatcher.github_pr import is_reviewer_pass_verdict
from dispatcher.scheduler import _poll_pr_and_route_review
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


def _mock_review_checkout(root):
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

    return patch.object(dispatcher, "setup_worktree", side_effect=setup)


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
    comments=None, decision="", state="OPEN", mergeable="MERGEABLE", env=None, before_fetch=None, git_dir=None,
    real_stop=False, before_view=None, view_pr=None, close_pr=None,
):
    pr_data = dict(state=state, reviewDecision=decision, url=pr_url,
                   mergeable=mergeable, headRefOid=head_sha)

    def run_command(cmd, *args, **kwargs):
        if close_pr is not None and cmd[:3] == ["gh", "pr", "close"]:
            return close_pr(cmd, **kwargs)
        if "view" in cmd:
            if before_view is not None:
                before_view(cmd[3])
            if view_pr is not None:
                return view_pr(cmd[3])
            return MagicMock(returncode=0, stdout=json.dumps(pr_data))
        if git_dir is not None and cmd[:2] == ["git", "rev-parse"]:
            return MagicMock(returncode=0, stdout=str(git_dir))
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


PARK_PR_URL = "https://github.com/acme/repo/pull/7"


def _seed_reviewer_checkout(db_path, task_id, reason="Awaiting review", *, automerge=False):
    workspace = _managed_workspace(db_path, task_id)
    with sqlite3.connect(db_path) as conn:
        _seed_blocked_reviewer(
            conn, task_id, task_id, PARK_PR_URL, {"blocked_reason": reason}, workspace,
            automerge=automerge,
        )
    return workspace


def _replace_checkout(workspace):
    # Keep the original inode alive to guarantee a different identity at this path.
    workspace.rename(workspace.with_name("original"))
    workspace.mkdir()


def _assert_removal(remove, workspace, db_path, expected):
    if expected:
        remove.assert_called_once_with(str(workspace), db_path)
    else:
        remove.assert_not_called()


def _fresh_dispatch_cycle():
    # Load a new scheduler module, without the first dispatcher's globals.
    spec = spec_from_file_location("dispatcher._restarted_scheduler", scheduler.__file__)
    assert spec is not None and spec.loader is not None
    restarted = module_from_spec(spec)
    spec.loader.exec_module(restarted)
    return restarted.run_dispatch_cycle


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
    automerge_succeeds=False, remove_worktree=None, pr_url=PARK_PR_URL, before_view=None, view_pr=None,
    run_cycle=run_dispatch_cycle,
):
    with (
        _mock_pr_poll(
            db_path, db_path, pr_url, "sha_park", comments=comments, decision=decision,
            state=state, env={"ZEROFACTORY_MAX_REVIEW_ROUNDS": "2"},
            before_fetch=before_fetch, git_dir=db_path / ".git", before_view=before_view, view_pr=view_pr,
        ) as mock_stop,
        patch.object(dispatcher, "_remove_worktree", side_effect=remove_worktree) as mock_remove,
        _mock_review_checkout(db_path),
        patch.object(
            dispatcher, "attempt_pr_automerge",
            return_value=(automerge_succeeds, "Merged." if automerge_succeeds else "Checks pending."),
        ),
    ):
        for _ in range(n):
            assert run_cycle(db_path)["ok"] is True
    return mock_stop, mock_remove


def _builder_verification_comment(comment_id):
    return {
        "comment_id": comment_id,
        "type": "pr_comment",
        "author": "zf-builder",
        "body": "[AI:zf-builder] Tests verified cleanly.",
        "state": "COMMENTED",
    }


class TestReviewCapPerCommit:
    def test_structured_changes_requested_routes_without_comments(self, db_path: Path):
        """Signal-first routing: the reviewer's `block --reason changes-requested`
        verdict routes to the builder even when no comments are parseable."""
        task_id = "t-structured-verdict"
        workspace = _managed_workspace(db_path.parent, task_id)
        pr_url = "https://github.com/acme/repo/pull/2"
        initial_meta = {
            "processed_review_comment_ids": [],
            "blocked_reason": "Add regression coverage for worker recovery.",
            "blocked_reason_type": "changes-requested",
            "packaged_by": "zf-builder",
        }

        with sqlite3.connect(str(db_path)) as conn:
            _seed_blocked_reviewer(
                conn, task_id, "feat: structured verdict", pr_url, initial_meta, workspace
            )

        with (
            # No comments at all — only the structured verdict can route this.
            _mock_pr_poll(db_path, db_path.parent, pr_url, "commit_sha_abc"),
            patch.object(dispatcher, "_remove_worktree", side_effect=lambda *_, **__: workspace.rmdir()),
            _mock_review_checkout(db_path.parent),
        ):
            assert run_dispatch_cycle(db_path)["ok"] is True

        with sqlite3.connect(db_path) as conn:
            status, assignee, raw_meta, reason = conn.execute(
                "SELECT status, assignee, metadata, blocked_reason FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, assignee, reason) == ("todo", "zf-builder", None)
            meta = json.loads(raw_meta)
            assert meta["commit_review_count"] == 1
            assert "blocked_reason" not in meta
            assert _blocked_history(conn, task_id) == [
                ("zf-reviewer", initial_meta["blocked_reason"], 123)
            ]

    @pytest.mark.parametrize(
        ("reject_activity", "concurrent_change", "new_commit", "cleanup_outcome"),
        [
            pytest.param(None, None, False, None, id="same-commit"),
            pytest.param(None, None, True, None, id="new-commit-and-recover"),
            pytest.param(None, None, False, "original", id="partial-cleanup-error"),
            pytest.param(None, None, False, "conflict", id="partial-conflict-cleanup"),
            pytest.param(None, None, False, "replacement", id="replacement-before-restart"),
            pytest.param(None, None, False, "during-remove", id="replacement-during-cleanup"),
            pytest.param(None, None, False, "edited", id="unproven-checkout-retained"),
            ("blocked", None, False, None),
            ("review_cap_reached", None, False, None),
            ("review_comment", None, False, None),
            (None, "pr_url", False, None),
            (None, "metadata", False, None),
            (None, "blocked_reason", False, None),
            (None, "checkout", False, None),
        ],
    )
    def test_review_cap_escalation_after_two_rounds(
        self, db_path: Path, reject_activity: str | None, concurrent_change: str | None,
        new_commit: bool, cleanup_outcome: str | None,
    ):
        """Round 2 reaches the cumulative cap even after a push; recover clears it."""
        task_id = "t-cap-test"
        workspace = _managed_workspace(db_path.parent, task_id)
        partial = workspace / "partial"
        if cleanup_outcome:
            partial.touch()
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

        def stop_worker(*_args, **_kwargs):
            if concurrent_change == "checkout":
                _replace_checkout(workspace)
            elif concurrent_change:
                with sqlite3.connect(db_path, timeout=0) as other:
                    other.execute(f"UPDATE tasks SET {concurrent_change} = ? WHERE id = ?",
                                  (concurrent_value, task_id))
            return True

        def remove_worktree(*_args):
            with sqlite3.connect(db_path, timeout=0) as other:
                assert other.execute(
                    "SELECT status, assignee, blocked_reason, workspace_path FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone() == (
                    "blocked", "human", cap_reason, str(workspace),
                )
                assert _activity_actions(other, task_id).count("review_cap_reached") == 1
                other.execute("UPDATE tasks SET updated_at = updated_at + 1 WHERE id = 'unrelated'")
            if cleanup_outcome == "during-remove":
                _replace_checkout(workspace)
                partial.touch()
                return
            if cleanup_outcome:
                if cleanup_outcome != "conflict":
                    partial.unlink()
                raise OSError("checkout busy")
            workspace.rmdir()

        with (
            _mock_pr_poll(
                db_path, db_path.parent, pr_url, head_sha,
                git_dir=db_path.parent / ".git",
                comments=[review], decision="" if new_commit else "CHANGES_REQUESTED",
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
            if not (reject_activity or concurrent_change or cleanup_outcome):
                assert run_dispatch_cycle(db_path)["ok"] is True
        publish.assert_not_called()
        _assert_removal(mock_remove, workspace, db_path.parent, not (reject_activity or concurrent_change))
        if cleanup_outcome:
            assert workspace.is_dir() and partial.exists() is (cleanup_outcome in ("during-remove", "conflict"))

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(task_query, (task_id,)).fetchone()
            history = list(map(tuple, _blocked_history(conn, task_id)))
            if reject_activity or concurrent_change:
                assert dict(row) == expected
                assert history == seeded_history == [("zf-reviewer", initial_meta["blocked_reason"], 123)]
                assert _activity_actions(conn, task_id) == ["blocked"]
                assert not conn.execute("SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)).fetchone()
                return
            assert (row["status"], row["assignee"]) == ("blocked", "human")
            assert "[Human Review]" not in row["title"]

            meta = json.loads(row["metadata"])
            assert conn.execute("SELECT updated_at FROM tasks WHERE id = 'unrelated'").fetchone()[0] == 1
            retains_path = cleanup_outcome not in (None, "during-remove")
            assert row["workspace_path"] == (str(workspace) if retains_path else None)
            assert workspace.exists() is bool(cleanup_outcome)
            assert row["blocked_reason"] == meta["blocked_reason"] == cap_reason
            assert meta["review_cap_reached"] is True
            assert meta["review_round"] == 2
            assert meta["last_reviewed_commit"] == head_sha
            assert meta["commit_review_count"] == 2
            assert history == [*seeded_history, ("dispatcher", cap_reason, row["updated_at"])]

            (activity,) = conn.execute(
                "SELECT details FROM task_activity WHERE task_id = ? AND action = 'review_cap_reached'",
                (task_id,),
            )
            assert "Review cap reached (2 review rounds on PR)" in activity["details"]

        if cleanup_outcome:
            if cleanup_outcome == "replacement":
                _replace_checkout(workspace)
                partial.touch()
            if cleanup_outcome in ("replacement", "conflict"):
                def remove_conflict(*_):
                    partial.unlink()
                    raise OSError("checkout busy")

                with (
                    _mock_pr_poll(
                        db_path, db_path.parent, pr_url, head_sha,
                        comments=[dict(review, comment_id="new_conflict_feedback")],
                        decision="CHANGES_REQUESTED", mergeable="CONFLICTING",
                    ),
                    patch.object(dispatcher, "_remove_worktree", side_effect=remove_conflict) as conflict_remove,
                    patch.object(dispatcher, "setup_worktree") as conflict_setup,
                    # The synthetic repository exercises cleanup, not Git provisioning.
                    patch("dispatcher.worktree.supports_durable_checkout_add", return_value=True),
                ):
                    assert _fresh_dispatch_cycle()(db_path)["ok"] is True
                _assert_removal(conflict_remove, workspace, db_path.parent, cleanup_outcome == "conflict")
                conflict_setup.assert_not_called()
            if cleanup_outcome == "replacement":
                # A later explicit approval must not grant ownership of the
                # checkout replaced at the still-recorded path.
                with sqlite3.connect(db_path) as conn:
                    meta["blocked_reason_type"] = "approved"
                    conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id))
            elif cleanup_outcome == "edited":
                # Identity is now uncertain, not proof that the path names a
                # different inode. Preserve the pointer without touching it.
                os.chmod(workspace, 0o700)
                partial.touch()
            original = cleanup_outcome in ("original", "conflict")
            retry_original = original and hasattr(os, "O_PATH")
            retained = cleanup_outcome == "edited" or (original and not retry_original)
            with (
                _mock_pr_poll(
                    db_path, db_path.parent, pr_url, head_sha, state="MERGED",
                    git_dir=db_path.parent / ".git",
                ),
                patch.object(
                    dispatcher, "_remove_worktree",
                    side_effect=lambda path, _: Path(path).rmdir() if path else None,
                ) as terminal_remove,
            ):
                restarted = _fresh_dispatch_cycle()
                for _ in range(2):
                    assert restarted(db_path)["ok"] is True
            if cleanup_outcome == "during-remove":
                terminal_remove.assert_called_once_with(None, db_path.parent)
            else:
                _assert_removal(terminal_remove, workspace, db_path.parent, retry_original)
            assert workspace.exists() is not retry_original
            assert partial.exists() is not original
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(
                    "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?", (task_id,),
                ).fetchone() == ("done", None, str(workspace) if retained else None)
                assert _activity_actions(conn, task_id).count("review_cap_reached") == 1
                assert _activity_actions(conn, task_id).count("merged") == 1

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
            "close_pr": True,
            "review_cap_checkout": {"path": str(workspace), "pr_url": pr_url, "revision": None},
        }
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, task_id, pr_url, meta, workspace, assignee="human")
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
        marker = workspace / "replacement"
        marker.touch()

        attempts = []

        def close_pr(cmd, *, cwd, **_):
            assert cmd[3] == pr_url and cwd == str(db_path.parent)
            with closing(sqlite3.connect(db_path, timeout=0)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                raw = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
                assert json.loads(raw)["close_pr"] is True
            attempts.append(pr_url)
            return MagicMock(returncode=int(len(attempts) == 1))

        with (
            _mock_pr_poll(db_path, db_path.parent, pr_url, "sha", close_pr=close_pr) as stop,
            patch.object(dispatcher, "_remove_worktree") as remove,
            patch.object(dispatcher, "_delete_remote_branch") as delete,
        ):
            for _ in range(3):
                assert run_dispatch_cycle(db_path)["ok"] is True
        assert attempts == [pr_url, pr_url] and stop.call_count == 2
        remove.assert_not_called()
        delete.assert_not_called()
        assert marker.is_file()
        with sqlite3.connect(db_path) as conn:
            status, path, raw = conn.execute(
                "SELECT status, workspace_path, metadata FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, path) == ("done", str(workspace))
            assert json.loads(raw) == {"review_cap_checkout": meta["review_cap_checkout"]}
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
            conn.commit()
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            args = (cursor, task_id, task_id, "zf-builder", row["tenant"], db_path)
            binding = {
                "board_slug": row["board_slug"],
                "repo_path": git_repo,
                "repo_alias": row["repo_alias"].strip() or None,
                "expected_task": row,
            }
            query = "SELECT workspace_path, metadata FROM tasks WHERE id = ?"
            assert dispatcher.setup_worktree(*args, **binding) is None
            assert (workspace / "replacement").is_file()
            assert json.loads(conn.execute(query, (task_id,)).fetchone()[1]) == {"review_cap_checkout": fact}

            workspace.rename(db_path.parent / "retired")
            if not worktree_provision.supports_durable_checkout_add(git_repo):
                assert dispatcher.setup_worktree(*args, **binding) is None
                assert not workspace.exists()
                assert json.loads(conn.execute(query, (task_id,)).fetchone()[1]) == {
                    "review_cap_checkout": fact,
                }
                return
            assert dispatcher.setup_worktree(*args, **binding) == str(workspace)
            assert (workspace / ".git").is_file()
            assert tuple(conn.execute(query, (task_id,)).fetchone()) == (str(workspace), "{}")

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

    @pytest.mark.parametrize("automerge", [False, True])
    @pytest.mark.parametrize("reject_activity", [None, "blocked", "approved", "review_comment"])
    def test_fresh_approval_parks_exactly_once(self, db_path, automerge, reject_activity):
        """Rollback discards approval feedback; a successful retry imports it once."""
        task_id = "t-fresh-approved"
        initial_meta = {"packaged_by": "zf-builder", "processed_review_comment_ids": []}
        task_query = "SELECT status, assignee, metadata, workspace_path, blocked_reason FROM tasks WHERE id = ?"
        workspace = _managed_workspace(db_path, task_id)
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: approved once", PARK_PR_URL, initial_meta,
                workspace, automerge=automerge,
            )
            conn.execute(
                "INSERT INTO tasks (id, title, status, created_at, updated_at) "
                "VALUES ('unrelated', 'Unrelated task', 'done', 0, 0)"
            )
        review = dict(
            comment_id="review_42", type="review_summary", author="reviewer1", state="APPROVED",
            body="The regression tests cover the failure case.",
        )
        poll = {"comments": [review], "decision": "APPROVED"}

        def remove_checkout(path, _repo):
            with sqlite3.connect(db_path, timeout=0) as other:
                status, assignee, _meta, checkout, reason = other.execute(
                    task_query, (task_id,)
                ).fetchone()
                assert (status, assignee, checkout, reason) == (
                    "blocked", "zf-reviewer", str(workspace), None,
                )
                assert not _activity_actions(other, task_id)
                other.execute("UPDATE tasks SET updated_at = updated_at + 1 WHERE id = 'unrelated'")
            Path(path).rmdir()

        if reject_activity:
            with sqlite3.connect(db_path) as conn:
                original = conn.execute(task_query, (task_id,)).fetchone()
                _reject_activity(conn, reject_activity)
            _, rejected_remove = _run_approval_polls(
                db_path, **poll, remove_worktree=remove_checkout,
            )
            rejected_remove.assert_called_once_with(str(workspace), db_path)
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(task_query, (task_id,)).fetchone() == original
                assert not _activity_actions(conn, task_id)
                assert not conn.execute("SELECT 1 FROM task_comments WHERE task_id = ?", (task_id,)).fetchone()
                conn.execute("DROP TRIGGER reject_park")
        mock_stop, mock_remove = _run_approval_polls(
            db_path, n=2, **poll, remove_worktree=remove_checkout,
        )
        if not automerge:
            mock_stop.assert_called_once()
        _assert_removal(mock_remove, workspace, db_path, not reject_activity)
        with sqlite3.connect(db_path) as conn:
            assert _activity_actions(conn, task_id).count("approved") == 1
            status, assignee, raw_meta, checkout, reason = conn.execute(task_query, (task_id,)).fetchone()
            assert (status, assignee, checkout) == ("blocked", "human", None)
            metadata = json.loads(raw_meta)
            assert conn.execute("SELECT updated_at FROM tasks WHERE id = 'unrelated'").fetchone()[0] == 1
            assert metadata["blocked_reason_type"] == "approved"
            assert reason == metadata["blocked_reason"] == (
                "Reviewer approved; auto-merge failed (Checks pending.); awaiting human merge"
                if automerge
                else "Reviewer approved; awaiting human merge"
            )
            assert [row[1] for row in _blocked_history(conn, task_id)] == [reason]
            assert metadata["processed_review_comment_ids"] == ["review_42"]
            _assert_feedback(conn, task_id, review, "**[GitHub PR Review (APPROVED)]**")

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    def test_terminal_on_manually_approved_task_retires_recorded_checkout(self, db_path, state):
        task_id = "t-manually-approved"
        workspace = _managed_workspace(db_path, task_id)
        reason = "Operator approved"
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, task_id, PARK_PR_URL,
                {"blocked_reason": reason, "blocked_reason_type": "approved"},
                workspace, assignee="human", reason=reason,
            )
        _run_approval_polls(db_path, decision="APPROVED")[1].assert_not_called()
        assert workspace.is_dir()

        _, remove = _run_approval_polls(
            db_path, state=state, remove_worktree=lambda path, _: Path(path).rmdir(),
        )
        remove.assert_called_once_with(str(workspace), db_path)
        assert not workspace.exists()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?", (task_id,),
            ).fetchone() == ("done", None, None)
            assert _activity_actions(conn, task_id) == [state.lower()]

    def test_terminal_on_parked_task_does_not_adopt_another_checkout(self, db_path):
        task_id = "t-approval-cleanup"
        workspace = _managed_workspace(db_path, task_id)
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(conn, task_id, "feat: approval cleanup", PARK_PR_URL, {}, workspace)
        _run_approval_polls(
            db_path, decision="APPROVED", remove_worktree=lambda path, _: Path(path).rmdir(),
        )[1].assert_called_once()

        workspace.mkdir()
        (workspace / ".git").touch()
        _, quiet_remove = _run_approval_polls(db_path, decision="APPROVED")
        _, terminal_remove = _run_approval_polls(db_path, state="MERGED")
        # A null path may reach the no-op removal boundary, but never the
        # recreated checkout found under this task's managed directory.
        quiet_remove.assert_not_called()
        terminal_remove.assert_called_once_with(None, db_path)
        assert workspace.is_dir()
        with sqlite3.connect(db_path) as conn:
            status, reason, checkout = conn.execute(
                "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            assert (status, reason, checkout) == ("done", None, None)
            assert _activity_actions(conn, task_id) == ["blocked", "approved", "merged"]

    @pytest.mark.parametrize("action", ["merged", "closed", "automerged"])
    def test_terminal_audit_is_atomic_after_cleanup(self, db_path, action):
        task_id, reason = "t-terminal-cleanup", "Awaiting review"
        automerge = action == "automerged"
        workspace = _seed_reviewer_checkout(db_path, task_id, reason, automerge=automerge)
        task_query = "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?"
        pending = ("blocked", reason, str(workspace))
        with sqlite3.connect(db_path) as conn:
            _reject_activity(conn, action)

        def remove_checkout(path, _repo):
            with sqlite3.connect(db_path, timeout=0) as reader:
                assert reader.execute(task_query, (task_id,)).fetchone() == pending
                assert action not in _activity_actions(reader, task_id)
                reader.execute("BEGIN IMMEDIATE")
            Path(path).rmdir()

        retry_state = "MERGED" if automerge else action.upper()

        with patch.object(dispatcher, "_delete_remote_branch") as delete:
            _run_approval_polls(
                db_path, state="OPEN" if automerge else retry_state,
                decision="APPROVED" if automerge else "",
                automerge_succeeds=automerge, remove_worktree=remove_checkout,
            )[1].assert_called_once_with(str(workspace), db_path)
            delete.assert_not_called()
            assert not workspace.exists()
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(task_query, (task_id,)).fetchone() == pending
                assert action not in _activity_actions(conn, task_id)
                conn.execute("DROP TRIGGER reject_park")
            _run_approval_polls(db_path, state=retry_state)[1].assert_not_called()
            _run_approval_polls(db_path, n=2)[1].assert_not_called()
            delete.assert_called_once_with(task_id, db_path)

        with sqlite3.connect(db_path) as conn:
            assert conn.execute(task_query, (task_id,)).fetchone() == ("done", None, None)
            assert _activity_actions(conn, task_id) == ["blocked", retry_state.lower()]
            assert _blocked_history(conn, task_id) == [("zf-reviewer", reason, 123)]
        assert not workspace.exists()

    @pytest.mark.parametrize("state", ["APPROVED", "MERGED", "CLOSED", "AUTOMERGED"])
    def test_restart_repolls_pr_after_partial_cleanup(self, db_path, state):
        task_id = "t-partial-cleanup"
        approval = state == "APPROVED"
        automerge = state == "AUTOMERGED"
        reason = "Worker process failed 3 times (limit 3)" if approval else "Awaiting review"
        workspace = _seed_reviewer_checkout(db_path, task_id, reason, automerge=automerge)
        partial = workspace / "partial"
        partial.touch()
        query = "SELECT status, assignee, blocked_reason, workspace_path FROM tasks WHERE id = ?"
        pending = ("blocked", "zf-reviewer", reason, str(workspace))
        terminal_state = "MERGED" if automerge else state

        def remove_part(*_):
            partial.unlink()
            raise OSError("checkout busy")

        def assert_pending(conn):
            assert conn.execute(query, (task_id,)).fetchone() == pending
            assert _activity_actions(conn, task_id) == ["blocked"]
            assert _blocked_history(conn, task_id) == [("zf-reviewer", reason, 123)]

        def remove_rest(path, _):
            with closing(sqlite3.connect(db_path, timeout=0)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                assert_pending(conn)
            Path(path).rmdir()

        with patch.object(dispatcher, "_delete_remote_branch") as delete:
            _, initial = _run_approval_polls(
                db_path, state="OPEN" if approval or automerge else state,
                decision="APPROVED" if approval or automerge else "",
                automerge_succeeds=automerge, remove_worktree=remove_part,
            )
            initial.assert_called_once_with(str(workspace), db_path)
            delete.assert_not_called()
            assert workspace.is_dir() and not partial.exists()
            with sqlite3.connect(db_path) as conn:
                assert_pending(conn)

            views = []
            stop, retry = _run_approval_polls(
                db_path, n=2, state="OPEN" if approval else terminal_state,
                decision="APPROVED" if approval else "", before_view=views.append,
                remove_worktree=remove_rest, run_cycle=_fresh_dispatch_cycle(),
            )
            retry.assert_called_once_with(str(workspace), db_path)
            if approval:
                stop.assert_called_once()
                delete.assert_not_called()
            else:
                assert views == [f"task/{task_id}"]
                delete.assert_called_once_with(task_id, db_path)

        assert not workspace.exists()
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(query, (task_id,)).fetchone()
            if approval:
                approved = "Reviewer approved; awaiting human merge"
                assert row == ("blocked", "human", approved, None)
                assert [entry[1] for entry in _blocked_history(conn, task_id)] == [reason, approved]
                assert _activity_actions(conn, task_id) == ["blocked", "blocked", "approved"]
            else:
                assert (row[0], *row[2:]) == ("done", None, None)
                assert _activity_actions(conn, task_id) == ["blocked", terminal_state.lower()]

    def test_normal_cleanup_return_does_not_authorize_removing_later_replacement(self, db_path):
        task_id = "t-terminal-best-effort"
        workspace = _seed_reviewer_checkout(db_path, task_id)
        # A best-effort remover can return normally without removing anything.
        with patch.object(dispatcher, "_delete_remote_branch") as delete:
            _, initial = _run_approval_polls(db_path, state="MERGED")
            initial.assert_called_once_with(str(workspace), db_path)
            delete.assert_called_once_with(task_id, db_path)
        assert workspace.is_dir()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT status, blocked_reason, workspace_path FROM tasks WHERE id = ?", (task_id,),
            ).fetchone() == ("done", None, None)
            assert _activity_actions(conn, task_id) == ["blocked", "merged"]

        _replace_checkout(workspace)
        marker = workspace / ".git"
        marker.touch()
        _, retry = _run_approval_polls(db_path, state="MERGED", run_cycle=_fresh_dispatch_cycle())
        retry.assert_not_called()
        assert marker.is_file()

    @pytest.mark.parametrize(
        ("hold", "discovery"),
        [
            (hold, discovery)
            for hold in ("ordinary", "legacy")
            for discovery in ("equivalent", "different", "unverified", "missing")
        ]
        + [("operator", "direct"), ("ordinary", "different-open")],
    )
    def test_branch_discovery_verifies_saved_pr(self, db_path, hold, discovery):
        task_id = "t-branch-pr"
        branch = f"task/{task_id}"
        saved_ref = f"{PARK_PR_URL}/"
        other_pr = "https://github.com/acme/repo/pull/8"
        title, reason = "feat: poll current PR", "Awaiting review"
        workspace = _managed_workspace(db_path, task_id)
        saved_workspace = f"{workspace}/"
        meta = {
            "blocked_reason": reason,
            **{
                "legacy": {"reviewer_handoff_pending": True},
                "operator": {"operator_pr_hold": True},
            }.get(hold, {}),
        }
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, title, saved_ref, meta, saved_workspace,
                assignee="zf-reviewer" if hold == "ordinary" else "human",
                reason=reason,
            )

        def view_pr(ref):
            if ref == branch:
                if discovery == "missing":
                    return MagicMock(returncode=1)
                if discovery == "equivalent":
                    state, url = "MERGED", PARK_PR_URL
                else:
                    state, url = "CLOSED", other_pr
            else:
                assert ref == saved_ref
                state = "OPEN" if discovery == "different-open" else "MERGED"
                url = other_pr if discovery == "unverified" else PARK_PR_URL
            return MagicMock(
                returncode=0,
                stdout=json.dumps({"state": state, "url": url, "reviewDecision": "APPROVED"}),
            )

        polled = []
        with patch.object(dispatcher, "_delete_remote_branch") as delete:
            stop, remove = _run_approval_polls(
                db_path, n=2, before_view=polled.append, view_pr=view_pr,
                remove_worktree=lambda path, _: Path(path).rmdir(),
            )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT title, status, blocked_reason, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            activity = _activity_actions(conn, task_id)

        terminal = discovery not in ("unverified", "different-open")
        refs = {"direct": [saved_ref], "equivalent": [branch]}.get(discovery, [branch, saved_ref])
        assert polled == refs * (1 if terminal else 2)
        assert stop.call_count == int(terminal)
        owned = terminal and discovery != "different"
        _assert_removal(remove, workspace, db_path, owned)
        assert not workspace.exists() if owned else workspace.is_dir()
        if discovery == "equivalent":
            delete.assert_called_once_with(task_id, db_path)
        else:
            delete.assert_not_called()
        if terminal:
            terminal_meta = {"reviewer_handoff_pending": True} if hold == "legacy" else {}
            assert row == (title, "done", None, None, json.dumps(terminal_meta))
            assert activity == ["merged"]
        else:
            assert row == (title, "blocked", reason, saved_workspace, json.dumps(meta))
            assert activity == []

    @pytest.mark.parametrize("replacement", ["during-poll", "during-remove"])
    def test_terminal_poll_does_not_adopt_recreated_checkout(self, db_path, replacement):
        task_id = "t-recreated"
        workspace = _managed_workspace(db_path, task_id)
        marker = workspace / "replacement"
        with sqlite3.connect(db_path) as conn:
            _seed_blocked_pr(
                conn, task_id, "feat: replacement checkout", PARK_PR_URL, {}, f"{workspace}/",
            )

        def replace_checkout(*_args):
            _replace_checkout(workspace)
            marker.touch()

        with patch.object(dispatcher, "_delete_remote_branch") as delete:
            _, remove = _run_approval_polls(
                db_path, state="MERGED",
                before_view=replace_checkout if replacement == "during-poll" else None,
                remove_worktree=replace_checkout if replacement == "during-remove" else None,
            )
            _assert_removal(remove, workspace, db_path, replacement == "during-remove")
            delete.assert_not_called()
        assert marker.exists()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(
                "SELECT status, workspace_path FROM tasks WHERE id = ?", (task_id,),
            ).fetchone() == ("done", None)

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
        self, db_path: Path, caplog, state: str, verdict: str, operator_hold: bool, outcome: str
    ):
        task_id, reason = "t-review-poll", "Awaiting review"
        caller_transaction = outcome.startswith("caller-")
        registry_only = outcome.endswith("-registry")
        superseded_url = PARK_PR_URL + "2"
        meta = {"blocked_reason": reason}
        if operator_hold:
            meta["operator_pr_hold"] = True
        assignee = "human" if operator_hold else "zf-reviewer"
        _seed_approval_task(db_path, task_id, meta, assignee, reason=reason)
        task_query = "SELECT * FROM tasks WHERE id = ?"
        update_unrelated = "UPDATE tasks SET updated_at = 1 WHERE id = 'unrelated'"
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                "INSERT INTO tasks (id, title, status, created_at, updated_at) "
                "VALUES ('unrelated', 'Unrelated task', 'done', 0, 0)"
            )
            if outcome == "audit-failure":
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

            with patch.dict(process_manager._active_workers), _mock_pr_poll(
                db_path, db_path.parent, PARK_PR_URL, "sha_park",
                state=state, decision=verdict, real_stop=registry_only,
            ) as mock_stop:
                if registry_only:
                    owner = db_path.with_name("foreign.db") if outcome == "foreign-db-registry" else db_path
                    proc = MagicMock(pid=4321)
                    assert process_manager._register_active_worker(task_id, proc, owner)
                else:
                    mock_stop.side_effect = stop
                cursor = conn.cursor()
                caplog.set_level("INFO")
                handled = _poll_pr_and_route_review(
                    conn, cursor, row, meta, row["workspace_path"],
                    db_path.parent, None, None, db_path, 123,
                )
                assert handled is (not verdict or outcome != "audit-failure")
                if outcome == "audit-failure":
                    assert "park history rejected" in caplog.text

            if registry_only or caller_transaction:
                mock_stop.assert_not_called()
            if outcome == "foreign-db-registry":
                assert not conn.in_transaction
                latest = conn.execute(task_query, (task_id,)).fetchone()
                assert (latest["status"], latest["blocked_reason"], latest["workspace_path"]) == (
                    "done", None, None,
                )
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
        self, db_path: Path, author: str, body: str
    ):
        """When an actionable comment arrives on a parked approved task, it unparks and routes to builder."""
        task_id = "t-parked-actionable-comment"
        _seed_approval_task(
            db_path,
            task_id,
            {
                "blocked_reason": "Reviewer approved; awaiting human merge",
                "blocked_reason_type": "approved",
                "packaged_by": "zf-builder",
                "processed_review_comment_ids": ["cmt_old"],
            },
            assignee="human",
        )
        comment = dict(comment_id="cmt_human_feedback", author=author, body=body, state="COMMENTED")
        _run_approval_polls(db_path, comments=[comment])

        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert row["status"] == "todo"
            assert row["assignee"] == "zf-builder"
            meta = json.loads(row["metadata"])
            assert "blocked_reason" not in meta
            assert "blocked_reason_type" not in meta
            assert sorted(meta["processed_review_comment_ids"]) == ["cmt_human_feedback", "cmt_old"]
            _assert_feedback(conn, task_id, comment, "**[GitHub PR Comment]**")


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

    def test_parked_task_is_not_sent_back_to_builder(self, db_path: Path):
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
            db_path, n=2, comments=[self._review(WITHHELD_MERGE_REVIEW)]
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
