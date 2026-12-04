"""Unit tests for threaded reply support on GitHub PR review comments.

Covers:
- `in_reply_to` (GitHub `in_reply_to_id`) captured when fetching inline review
  comments from the REST API.
- `format_task_comment_body` rendering a "[Reply to review comment #N]" header
  for threaded comments and a numeric "GitHub review comment id" footer for
  inline reviews (the anchor a later worker uses to post a threaded reply via
  the GitHub replies endpoint).
- Builder worker prompts instructing the agent it may reply to each addressed
  review comment on GitHub.
"""

import json
import os
import subprocess
from unittest.mock import patch

import pytest

from dispatcher import fetch_pr_review_comments, format_task_comment_body
from dispatcher.github_pr import IncompleteReviewFeedbackError
from tests.unit.dispatcher.test_reviewer_prompt import (
    mock_native_worker,
    prompt_from_native_worker,
)


_PR_URL = "https://github.com/acme/widget/pull/7"
_BODY = "Fix the race."


def _rest_item(item_id, **fields):
    return {
        "id": item_id,
        "user": {"login": "human1"},
        "author_association": "OWNER",
        "body": _BODY,
        **fields,
    }


def _metadata_item(node_id, **fields):
    return {
        "id": node_id,
        "author": {"login": "human1"},
        "authorAssociation": "OWNER",
        "body": _BODY,
        **fields,
    }


def _fetch_comments(
    repo_path,
    *,
    inline=(),
    reviews=(),
    issues=(),
    pr_data=None,
    graphql=None,
    skip_api=False,
):
    def fake_run(cmd, *args, **kwargs):
        assert cmd[:2] == ["gh", "api"]
        endpoint = cmd[2]
        if endpoint == "graphql":
            assert graphql is not None, "Unexpected GraphQL node resolution"
            payload = graphql(cmd)
        elif endpoint == "repos/acme/widget/pulls/7/comments":
            payload = inline
        elif endpoint == "repos/acme/widget/pulls/7/reviews":
            if reviews is None:
                return subprocess.CompletedProcess(cmd, 1, "", "rate limited")
            payload = reviews
        else:
            assert endpoint == "repos/acme/widget/issues/7/comments?per_page=100&page=1"
            payload = issues
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    with (
        patch("dispatcher.github_pr.subprocess.run", side_effect=fake_run) as run,
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_SKIP_GIT": "",
                "ZEROFACTORY_SKIP_GH_API": "1" if skip_api else "",
            },
        ),
    ):
        items = fetch_pr_review_comments(
            repo_path=repo_path, pr_url=_PR_URL, pr_data=pr_data
        )
    if skip_api:
        run.assert_not_called()
    return items


class TestFetchPrReviewCommentsReplySupport:
    def test_inline_comment_captures_in_reply_to(self, tmp_path):
        items = [
            {
                "id": 111,
                "user": {"login": "human1"},
                "author_association": "OWNER",
                "body": "Original review note",
                "path": "src/app.py",
                "line": 10,
                "start_line": 10,
                "in_reply_to_id": 100,
                "created_at": "2026-09-29T00:00:00Z",
            }
        ]
        comments = _fetch_comments(tmp_path, inline=items)
        assert len(comments) == 1
        assert comments[0]["comment_id"] == "inline_111"
        assert comments[0]["in_reply_to"] == 100

    def test_inline_comment_without_reply_has_null_in_reply_to(self, tmp_path):
        items = [
            {
                "id": 222,
                "user": {"login": "human1"},
                "author_association": "OWNER",
                "body": "Top-level note",
                "path": "src/app.py",
                "line": 5,
                "in_reply_to_id": None,
                "created_at": "2026-09-29T00:00:00Z",
            }
        ]
        comments = _fetch_comments(tmp_path, inline=items)
        assert comments[0]["in_reply_to"] is None


class TestCanonicalReviewCommentIDs:
    def test_later_rest_review_replaces_metadata_payload_without_losing_alias(
        self, tmp_path
    ):
        comments = _fetch_comments(
            tmp_path,
            pr_data={
                "reviews": [
                    _metadata_item(
                        "PRR_review", body="Looks good to me", state="COMMENTED"
                    )
                ],
            },
            reviews=[
                _rest_item(
                    41,
                    node_id="PRR_review",
                    body="Fix the race before merging.",
                    state="COMMENTED",
                ),
                _rest_item(42, body="Looks good to me", state="COMMENTED"),
            ],
        )
        assert [comment["comment_id"] for comment in comments] == [
            "review_41",
            "review_42",
        ]
        assert comments[0]["legacy_comment_ids"] == ["review_PRR_review"]
        assert comments[0]["body"] == "Fix the race before merging."
        assert comments[1]["body"] == "Looks good to me"

    def test_equal_body_and_numeric_ids_do_not_merge_kinds_or_thread_items(
        self, tmp_path
    ):
        comments = _fetch_comments(
            tmp_path,
            inline=[_rest_item(41), _rest_item(42, in_reply_to_id=41)],
            reviews=[_rest_item(41)],
            issues=[_rest_item(41, node_id="IC_conversation")],
            pr_data={"comments": [_metadata_item("IC_conversation")]},
        )
        by_id = {comment["comment_id"]: comment for comment in comments}
        assert len(comments) == 4
        assert {key: item["type"] for key, item in by_id.items()} == {
            "inline_41": "inline_review",
            "inline_42": "inline_review",
            "review_41": "review_summary",
            "issue_41": "pr_comment",
        }
        assert by_id["inline_42"]["in_reply_to"] == 41
        assert by_id["issue_41"]["legacy_comment_ids"] == ["issue_IC_conversation"]
        assert {comment["body"] for comment in comments} == {_BODY}

    def test_metadata_database_id_works_without_api(self, tmp_path):
        comments = _fetch_comments(
            tmp_path,
            pr_data={
                "reviews": [
                    _metadata_item(
                        "PRR_review", databaseId=41, state="CHANGES_REQUESTED", body=""
                    ),
                ],
            },
            skip_api=True,
        )
        assert [comment["comment_id"] for comment in comments] == ["review_41"]
        assert comments[0]["legacy_comment_ids"] == ["review_PRR_review"]
        assert comments[0]["body"] == "Review submitted with state: CHANGES_REQUESTED"

    @pytest.mark.parametrize("skip_api", [False, True])
    def test_no_feedback_is_empty(self, tmp_path, skip_api):
        assert _fetch_comments(tmp_path, skip_api=skip_api) == []

    def test_unresolved_fetched_review_defers_when_rest_fetch_fails(self, tmp_path):
        with pytest.raises(IncompleteReviewFeedbackError, match="review feedback"):
            _fetch_comments(
                tmp_path,
                pr_data={
                    "reviewDecision": "CHANGES_REQUESTED",
                    "reviews": [_metadata_item("PRR_unknown", state="CHANGES_REQUESTED")],
                },
                reviews=None,
                graphql=lambda _: {"data": {"n0": None}},
            )

    @pytest.mark.parametrize(
        ("source", "namespace"),
        [("inline", "inline"), ("reviews", "review"), ("issues", "issue")],
    )
    def test_trusted_rest_feedback_with_missing_id_is_incomplete(
        self, tmp_path, source, namespace
    ):
        with pytest.raises(IncompleteReviewFeedbackError, match=f"{namespace} feedback"):
            _fetch_comments(tmp_path, **{source: [_rest_item(None)]})

    def test_unresolved_fetched_review_is_incomplete_even_when_api_is_disabled(
        self, tmp_path
    ):
        with pytest.raises(IncompleteReviewFeedbackError, match="review feedback"):
            _fetch_comments(
                tmp_path,
                pr_data={"reviews": [_metadata_item("PRR_unknown")]},
                skip_api=True,
            )

    def test_exact_node_fallback_matches_later_rest_poll(self, tmp_path):
        def graphql(cmd):
            assert cmd[3] == "-f"
            assert 'n0: node(id: "IC_conversation")' in cmd[4]
            assert 'n1: node(id: "PRR_review")' in cmd[4]
            assert "fullDatabaseId" in cmd[4]
            return {
                "data": {
                    "n0": {"__typename": "IssueComment", "fullDatabaseId": "5678901234"},
                    "n1": {
                        "__typename": "PullRequestReview",
                        "fullDatabaseId": "6789012345",
                    },
                },
            }

        fallback = _fetch_comments(
            tmp_path,
            pr_data={
                "reviews": [_metadata_item("PRR_review")],
                "comments": [_metadata_item("IC_conversation")],
            },
            graphql=graphql,
        )
        rest = _fetch_comments(
            tmp_path,
            reviews=[_rest_item(6789012345, node_id="PRR_review")],
            issues=[_rest_item(5678901234, node_id="IC_conversation")],
        )
        assert fallback == rest
        assert [comment["comment_id"] for comment in fallback] == [
            "review_6789012345",
            "issue_5678901234",
        ]

        mixed_id_formats = _fetch_comments(
            tmp_path,
            pr_data={
                "reviews": [_metadata_item("PRR_review")],
                "comments": [_metadata_item("IC_conversation")],
            },
            reviews=[_rest_item(6789012345, node_id="PRR_other_encoding")],
            graphql=graphql,
        )
        assert [item["comment_id"] for item in mixed_id_formats] == [
            "review_6789012345",
            "issue_5678901234",
        ]
        assert mixed_id_formats[0]["legacy_comment_ids"] == [
            "review_PRR_review",
            "review_PRR_other_encoding",
        ]

    @pytest.mark.parametrize(
        "resolved_node",
        [None, {"__typename": "IssueComment", "fullDatabaseId": "41"}],
    )
    def test_unresolved_metadata_does_not_match_rest_by_body(
        self, tmp_path, resolved_node
    ):
        def graphql(cmd):
            assert 'n0: node(id: "PRR_unknown")' in cmd[4]
            return {"data": {"n0": resolved_node}}

        with pytest.raises(IncompleteReviewFeedbackError, match="review feedback"):
            _fetch_comments(
                tmp_path,
                pr_data={"reviews": [_metadata_item("PRR_unknown")]},
                reviews=[_rest_item(41)],
                graphql=graphql,
            )


class TestFormatTaskCommentBodyReplySupport:
    def test_reply_header_rendered_for_threaded_comment(self):
        body = format_task_comment_body(
            {
                "comment_id": "inline_111",
                "type": "inline_review",
                "path": "src/app.py",
                "line": 10,
                "start_line": 10,
                "body": "This fixes the race.",
                "in_reply_to": 100,
            }
        )
        assert body.startswith("**[Reply to review comment #100]**")
        assert "**[GitHub Review Comment on `src/app.py:L10`]**" in body
        # Footer exposes the numeric id the agent needs for the replies endpoint.
        assert "_(GitHub review comment id: 111)_" in body

    def test_no_reply_header_for_top_level_comment(self):
        body = format_task_comment_body(
            {
                "comment_id": "inline_222",
                "type": "inline_review",
                "path": "src/app.py",
                "line": 5,
                "body": "Original note",
                "in_reply_to": None,
            }
        )
        assert "Reply to review comment" not in body
        assert "_(GitHub review comment id: 222)_" in body

    def test_footer_only_for_inline_reviews(self):
        body = format_task_comment_body(
            {"comment_id": "issue_333", "type": "pr_comment", "body": "hi"}
        )
        assert "GitHub review comment id" not in body


class TestBuilderPromptInstructsCommentReplies:
    def test_fix_review_comments_prompt_mentions_gh_replies(self, tmp_path):
        """The builder prompt (review-comments branch) must tell the agent it
        can reply to each addressed review comment on GitHub."""
        import dispatcher
        from dispatcher.worker_spawner import spawn_agent_worker

        # Minimal DB with a review comment so the branch triggers.
        db = tmp_path / "zf.db"
        import sqlite3

        with sqlite3.connect(str(db)) as c:
            c.execute(
                "CREATE TABLE task_comments (task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
            )
            c.execute(
                "INSERT INTO task_comments VALUES ('t1', 'zf-reviewer', "
                "'**[GitHub Review Comment on `src/app.py:L10`]** Fix bug', 0)"
            )

        with (
            mock_native_worker(db, pid=42) as mock_popen,
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
        ):
            pid, _ = spawn_agent_worker(
                task_id="t1",
                title="My Task",
                assignee="zf-builder",
                priority="P1",
                description="",
                workspace_path=str(tmp_path),
                branch_name="task/t1",
            )
            assert pid == 42
            prompt = prompt_from_native_worker(mock_popen)
            assert "REPLY" in prompt.upper() or "reply to" in prompt.lower()
            assert "comments/<comment_id>/replies" in prompt
            # AI attribution line must survive the prompt.
            assert "[AI:zf-builder]" in prompt
