"""Review routing regressions runnable without third-party dependencies."""

import sys
import unittest
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from dispatcher.github_pr import (  # noqa: E402
    is_actionable_review_comment,
    is_reviewer_approval_comment,
    is_reviewer_pass_verdict,
)

_CODE_PASS = "[AI:zf-reviewer] Code checks passed. No code changes requested."
_APPROVAL = "[AI:zf-reviewer] [Reviewer Feedback] Round 2: Approved for human review."
_CITATION = "PR #219 (head `2b8d109e`, changes requested in review 6419647685)"
_PREDECESSOR = f"This replaces {_CITATION}"


def _actionable(body, state="COMMENTED", author="reviewer"):
    return is_actionable_review_comment(
        {"body": body, "state": state, "author": author},
        builder_assignee="build-agent",
    )


class ReviewClassifierTests(unittest.TestCase):
    def test_explicit_approval_with_historical_citation_does_not_request_rework(self):
        for headline in (
            _APPROVAL,
            "[AI:zf-reviewer] Approved for human review.",
            "Approved.",
            "[AI:zf-reviewer] Verdict: **Approve**.",
            "**Status:** Approved.",
        ):
            with self.subTest(headline=headline):
                body = f"{headline} {_PREDECESSOR}."
                self.assertTrue(is_reviewer_approval_comment(body, "COMMENTED"))
                self.assertFalse(_actionable(body))

    def test_historical_citation_needs_an_explicit_current_approval_headline(self):
        for body in (
            f"No changes requested. {_PREDECESSOR}.",
            f"Approve. {_PREDECESSOR}.",
            f"{_PREDECESSOR}.\nVerdict: Approve",
            f"> Verdict: Approve\n\n{_PREDECESSOR}.",
            f"`Approved for human review.` {_PREDECESSOR}.",
            f"Earlier reviewer wrote: Approved for human review. {_PREDECESSOR}.",
            f"{_CODE_PASS} Verdict: Approve. {_PREDECESSOR}.",
            "[AI:zf-reviewer] [Reviewer Feedback] Round 2: Code checks passed; "
            "merge authorization required. No changes requested.\n"
            f"{_PREDECESSOR}.\nVerdict: Approve",
        ):
            with self.subTest(body=body):
                self.assertFalse(is_reviewer_approval_comment(body, "COMMENTED"))

    def test_historical_citation_does_not_request_rework(self):
        body = f"{_CODE_PASS}\n\n{_PREDECESSOR}."
        self.assertTrue(is_reviewer_pass_verdict(body, "COMMENTED"))
        self.assertFalse(_actionable(body))
        self.assertFalse(is_reviewer_approval_comment(body, "COMMENTED"))
        self.assertFalse(
            is_reviewer_approval_comment(f"{body}\nVerdict: Approve", "COMMENTED")
        )

    def test_historical_citation_cannot_hide_current_findings(self):
        for finding in (
            f"Changes requested. {_PREDECESSOR}.",
            f"Please fix the lookup. {_PREDECESSOR}.",
            f"{_PREDECESSOR}; the lookup must be fixed.",
            f"{_PREDECESSOR}.\nChanges needed: cover missing parameters.",
            f"{_PREDECESSOR}. P1 — stale lookup.",
            f"Severity: 3 — stale lookup.\n{_PREDECESSOR}.",
        ):
            with self.subTest(finding=finding):
                for headline in (_CODE_PASS, _APPROVAL):
                    body = f"{headline} {finding}"
                    self.assertFalse(is_reviewer_approval_comment(body, "COMMENTED"))
                    self.assertFalse(is_reviewer_pass_verdict(body, "COMMENTED"))
                    self.assertTrue(_actionable(body))

    def test_unscoped_change_requests_remain_actionable(self):
        for finding in (
            "Changes requested in review 6419647685.",
            f"Current review: {_CITATION}.",
            "This replaces PR (head `2b8d109e`, changes requested in review 6419647685).",
            "This replaces PR #219 (head unknown, changes requested in review 6419647685).",
            "This replaces PR #219 (head `2b8d109e`, changes requested in review notes).",
        ):
            with self.subTest(finding=finding):
                for headline in (_CODE_PASS, _APPROVAL):
                    body = f"{headline}\n{finding}"
                    self.assertFalse(is_reviewer_approval_comment(body, "COMMENTED"))
                    self.assertFalse(is_reviewer_pass_verdict(body, "COMMENTED"))
                    self.assertTrue(_actionable(body))

    def test_github_state_overrides_historical_citation_and_headline(self):
        approval = f"{_APPROVAL} {_PREDECESSOR}."
        self.assertFalse(is_reviewer_approval_comment(approval, "CHANGES_REQUESTED"))
        self.assertTrue(_actionable(approval, "CHANGES_REQUESTED"))
        critique = f"Please fix the lookup. {_PREDECESSOR}."
        self.assertTrue(is_reviewer_approval_comment(critique, "APPROVED"))
        self.assertFalse(_actionable(critique, "APPROVED"))

    def test_github_change_request_overrides_approval_text_but_not_filters(self):
        body = f"{_CODE_PASS} Verdict: Approve."
        state = "CHANGES_REQUESTED"
        self.assertTrue(is_reviewer_approval_comment(body, "COMMENTED"))
        self.assertFalse(is_reviewer_approval_comment(body, state))
        self.assertFalse(is_reviewer_pass_verdict(body, state))
        self.assertTrue(_actionable(body, state))
        for author in ("build-agent", "zf-builder", "github-actions[bot]"):
            with self.subTest(author=author):
                self.assertFalse(_actionable(body, state, author))
        self.assertFalse(_actionable(f"[AI:zf-builder] {body}", state))


if __name__ == "__main__":
    unittest.main()
