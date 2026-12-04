"""GitHub Pull Request and review comments integration for Zero Factory."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .config import _d, _log


def extract_gh_repo_info(pr_url: str) -> tuple[str, str, int] | None:
    """Parse owner, repo, and pull number from a GitHub PR URL."""
    if not pr_url:
        return None
    match = re.match(r"https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)", pr_url)
    if not match:
        return None
    return match.group(1), match.group(2), int(match.group(3))


_COMMENT_PAGE_SIZE = 100
# Bounds a pathological thread; also ends the loop if a stub keeps returning
# full pages.
_MAX_COMMENT_PAGES = 20


def fetch_pr_conversation_comments(
    repo_path: Path, pr_url: str | None = None
) -> list[dict[str, Any]] | None:
    """Every PR conversation (issue) comment, oldest first, across all pages.

    Returns the raw GitHub REST items (``id``, ``body``, ``user.login``,
    ``created_at``, ``author_association``), or None when GitHub could not be
    queried - callers such as the review-cap arbitration poller fail closed
    on that. No trust filtering happens here; each caller applies its own
    identity rules.
    """
    info = extract_gh_repo_info(pr_url or "")
    if not info or os.environ.get("ZEROFACTORY_SKIP_GIT"):
        return None
    owner, repo, pr_num = info
    items: list[dict[str, Any]] = []
    for page in range(1, _MAX_COMMENT_PAGES + 1):
        try:
            res = subprocess.run(
                [
                    "gh",
                    "api",
                    (
                        f"repos/{owner}/{repo}/issues/{pr_num}/comments"
                        f"?per_page={_COMMENT_PAGE_SIZE}&page={page}"
                    ),
                ],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode != 0:
                raise RuntimeError((res.stderr or "").strip()[:200])
            batch = json.loads(res.stdout)
        except Exception as e:
            _log.debug(
                "Failed to fetch conversation comments for %s/%s#%s (page %s): %s",
                owner,
                repo,
                pr_num,
                page,
                e,
            )
            return None
        if not isinstance(batch, list) or not batch:
            break
        items.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < _COMMENT_PAGE_SIZE:
            break
    return items


def _numeric_github_id(value: Any) -> str:
    if not isinstance(value, (int, str)):
        return ""
    text = str(value)
    return text.lstrip("0") if text.isascii() and text.isdecimal() else ""


_REVIEW_NODE_TYPES = {"PullRequestReview": "review", "IssueComment": "issue"}


def _resolve_review_node_ids(
    repo_path: Path, node_ids: set[str]
) -> dict[tuple[str, str], str]:
    # Each field resolves a specific node ID, even if GitHub returns its ID in
    # a newer global ID format. fullDatabaseId supports 64-bit REST IDs.
    node_ids_in_order = sorted(node_ids)
    fields = " ".join(
        f"n{i}: node(id: {json.dumps(node_id)}) {{ __typename "
        "... on PullRequestReview { fullDatabaseId } "
        "... on IssueComment { fullDatabaseId } }"
        for i, node_id in enumerate(node_ids_in_order)
    )
    try:
        res = subprocess.run(
            ["gh", "api", "graphql", "-f", f"query={{ {fields} }}"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        # GraphQL can return data for some nodes alongside errors for others.
        data = json.loads(res.stdout).get("data") or {}
        resolved = {}
        for i, node_id in enumerate(node_ids_in_order):
            node = data.get(f"n{i}")
            if isinstance(node, dict):
                namespace = _REVIEW_NODE_TYPES.get(node.get("__typename"))
                numeric_id = _numeric_github_id(node.get("fullDatabaseId"))
                if namespace and numeric_id:
                    resolved[(namespace, node_id)] = numeric_id
        return resolved
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError) as e:
        _log.debug("Failed to resolve GitHub review node IDs: %s", e)
        return {}


class IncompleteReviewFeedbackError(RuntimeError):
    """Trusted GitHub feedback was fetched but cannot be identified canonically."""


def fetch_pr_review_comments(
    repo_path: Path,
    pr_url: str | None = None,
    task_id: str | None = None,
    pr_data: dict[str, Any] | None = None,
    exclude_authors: set[str] | None = None,
    additional_reviewer_usernames: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch all types of review comments for a GitHub PR:
    1. Inline diff review comments (/pulls/{pr}/comments)
    2. Review summaries and states (/pulls/{pr}/reviews)
    3. PR issue/conversation comments (/issues/{pr}/comments)
    4. Code suggestions inside comments

    Only feedback from repository owners, members, collaborators, or the
    board's explicit additional-reviewer allowlist is returned. This prevents
    unrelated PR participants from changing an automation task's disposition.

    Returns standardized comment dicts keyed by namespaced numeric GitHub IDs.
    An item's optional legacy_comment_ids holds exact pre-normalization aliases.
    Raises IncompleteReviewFeedbackError if fetched feedback cannot be identified
    canonically. The caller must defer routing rather than use an incomplete batch.
    """
    if os.environ.get("ZEROFACTORY_SKIP_GIT"):
        return []

    if exclude_authors is None:
        exclude_authors = {"github-actions[bot]", "web-flow"}
    trusted_associations = {"OWNER", "MEMBER", "COLLABORATOR"}
    additional_reviewers = {
        username.strip().lstrip("@").lower()
        for username in (additional_reviewer_usernames or set())
        if username and username.strip()
    }

    def is_excluded_author(author: str) -> bool:
        """Exclude automation from actionable review feedback.

        Deployment/status bots post ordinary PR conversation comments.  Those
        comments must not undo an explicit reviewer approval and send the task
        back to the builder.
        """
        normalized = (author or "").lower()
        return (
            not normalized
            or normalized in exclude_authors
            or normalized.endswith("[bot]")
        )

    def is_trusted_reviewer(author: str, association: str = "") -> bool:
        """Return whether a non-bot PR participant may control task routing."""
        normalized = (author or "").lower()
        return not is_excluded_author(normalized) and (
            normalized in additional_reviewers
            or (association or "").upper() in trusted_associations
        )

    # If pr_url is not provided, try to get from pr_data or gh pr view
    if not pr_url and pr_data:
        pr_url = pr_data.get("url")

    info = _d().extract_gh_repo_info(pr_url or "")
    if not info and repo_path and task_id:
        try:
            res = subprocess.run(
                ["gh", "pr", "view", f"task/{task_id}", "--json", "url"],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode == 0:
                pr_url = json.loads(res.stdout).get("url") or ""
                info = _d().extract_gh_repo_info(pr_url)
        except Exception:
            pass

    raw_inline: list[dict[str, Any]] = []
    raw_reviews: list[dict[str, Any]] = []
    raw_issues: list[dict[str, Any]] = []
    use_api = bool(info) and not os.environ.get("ZEROFACTORY_SKIP_GH_API")
    if info and use_api:
        owner, repo, pr_num = info

        def fetch_pull_items(endpoint: str) -> list[dict[str, Any]]:
            try:
                res = subprocess.run(
                    ["gh", "api", f"repos/{owner}/{repo}/pulls/{pr_num}/{endpoint}"],
                    cwd=str(repo_path),
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    items = json.loads(res.stdout)
                    if isinstance(items, list):
                        return [item for item in items if isinstance(item, dict)]
            except Exception as e:
                _log.debug(
                    "Failed to fetch PR %s for %s/%s#%s: %s",
                    endpoint,
                    owner,
                    repo,
                    pr_num,
                    e,
                )
            return []

        raw_inline = fetch_pull_items("comments")
        raw_reviews = fetch_pull_items("reviews")
        raw_issues = (
            fetch_pr_conversation_comments(repo_path=repo_path, pr_url=pr_url) or []
        )

    comments: dict[str, dict[str, Any]] = {}

    def add_comment(
        namespace: str, numeric_id: str, comment: dict[str, Any], node_id: str
    ) -> None:
        if not numeric_id:
            raise IncompleteReviewFeedbackError(
                f"Missing canonical GitHub ID for {namespace} feedback"
            )
        cid = f"{namespace}_{numeric_id}"
        previous = comments.get(cid)
        if previous and "legacy_comment_ids" in previous:
            comment["legacy_comment_ids"] = previous["legacy_comment_ids"]
        comment["comment_id"] = cid
        comments[cid] = comment
        if node_id:
            legacy_id = f"{namespace}_{node_id}"
            if legacy_id != cid:
                aliases = comment.setdefault("legacy_comment_ids", [])
                if legacy_id not in aliases:
                    aliases.append(legacy_id)

    def summaries(
        items: list[dict[str, Any]], namespace: str, *, metadata: bool = False
    ) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
        is_review = namespace == "review"
        for item in items:
            author = (
                ((item.get("author") or {}).get("login") if metadata else None)
                or (item.get("user") or {}).get("login")
                or ""
            )
            association = (
                (item.get("authorAssociation") if metadata else None)
                or item.get("author_association")
                or ""
            )
            if not is_trusted_reviewer(author, association):
                continue
            body = (item.get("body") or "").strip()
            state = (item.get("state") or "") if is_review else "COMMENTED"
            if is_review:
                if not body and state != "CHANGES_REQUESTED":
                    continue
                timestamp = item.get("submittedAt") or item.get("submitted_at")
            else:
                if not body or "Automated PR for task" in body:
                    continue
                timestamp = item.get("createdAt") or item.get("created_at")
            yield item, {
                "type": "review_summary" if is_review else "pr_comment",
                "author": author,
                "state": state,
                "body": body or f"Review submitted with state: {state}",
                "path": None,
                "line": None,
                "diff_hunk": None,
                "suggestion": None,
                "created_at": timestamp or "",
            }

    rest_groups = (("review", raw_reviews), ("issue", raw_issues))
    rest_ids = {
        (namespace, item["node_id"]): numeric_id
        for namespace, items in rest_groups
        for item in items
        if item.get("node_id") and (numeric_id := _numeric_github_id(item.get("id")))
    }
    metadata_comments = []
    missing_node_ids = set()
    if pr_data:
        for namespace, field in (("review", "reviews"), ("issue", "comments")):
            for item, comment in summaries(
                pr_data.get(field, []), namespace, metadata=True
            ):
                raw_id = str(item.get("id") or "")
                raw_numeric_id = _numeric_github_id(raw_id)
                node_id = item.get("node_id") or ("" if raw_numeric_id else raw_id)
                numeric_id = (
                    rest_ids.get((namespace, node_id))
                    or _numeric_github_id(item.get("fullDatabaseId"))
                    or _numeric_github_id(item.get("databaseId"))
                    or raw_numeric_id
                )
                if not numeric_id and node_id:
                    missing_node_ids.add(node_id)
                metadata_comments.append((namespace, node_id, numeric_id, comment))

    resolved = (
        _resolve_review_node_ids(repo_path, missing_node_ids)
        if use_api and missing_node_ids
        else {}
    )
    for namespace, node_id, numeric_id, comment in metadata_comments:
        # Never emit a competing opaque key or route with missing feedback.
        numeric_id = numeric_id or resolved.get((namespace, node_id), "")
        add_comment(namespace, numeric_id, comment, node_id)

    for item in raw_inline:
        author = (item.get("user") or {}).get("login") or ""
        if not is_trusted_reviewer(author, item.get("author_association") or ""):
            continue
        body = (item.get("body") or "").strip()
        if not body:
            continue
        sugg_match = re.search(r"```suggestion\r?\n(.*?)\r?\n```", body, re.DOTALL)
        add_comment(
            "inline",
            _numeric_github_id(item.get("id")),
            {
                "type": "inline_review",
                "author": author,
                "state": "COMMENTED",
                "body": body,
                "path": item.get("path"),
                "line": item.get("line") or item.get("original_line"),
                "start_line": item.get("start_line") or item.get("original_start_line"),
                "diff_hunk": item.get("diff_hunk"),
                "suggestion": sugg_match.group(1) if sugg_match else None,
                "in_reply_to": item.get("in_reply_to_id") or None,
                "created_at": item.get("created_at") or "",
            },
            "",
        )

    for namespace, items in rest_groups:
        for item, comment in summaries(items, namespace):
            numeric_id = _numeric_github_id(item.get("id"))
            add_comment(namespace, numeric_id, comment, item.get("node_id") or "")
    return list(comments.values())


AI_PREFIX_RE = re.compile(r"^\[AI:[a-zA-Z0-9_-]+\]")


def ai_prefix(text: str, role: str = "zf-builder") -> str:
    """Prefix agent-authored GitHub text (PR titles/bodies, review comments) with `[AI:<role>]`.

    Idempotent: text that already starts with a canonical `[AI:<role>]`
    attribution marker is returned unchanged so re-writes (e.g. re-opening a PR)
    never produce a doubled prefix.
    """
    stripped = (text or "").lstrip()
    if not stripped or AI_PREFIX_RE.match(stripped):
        return text or ""
    return f"[AI:{role or 'zf-builder'}] {stripped}"


def format_task_comment_body(comment: dict[str, Any]) -> str:
    """Format a GitHub PR comment into a descriptive task comment."""
    ctype = comment.get("type", "")
    body = comment.get("body", "")
    path = comment.get("path")
    line = comment.get("line")
    start_line = comment.get("start_line")
    suggestion = comment.get("suggestion")
    in_reply_to = comment.get("in_reply_to")

    parts = []
    if in_reply_to:
        parts.append(f"**[Reply to review comment #{in_reply_to}]**")
    if ctype == "inline_review" and path:
        # GitHub leaves `line` null (keeping only `start_line`/`start_side`) for
        # comments anchored to lines no longer present in the diff. Guard both
        # sides so a None value is never interpolated into the anchor.
        line_str = (
            f":L{start_line}-{line}"
            if (start_line and line and start_line != line)
            else (f":L{line}" if line else (f":L{start_line}" if start_line else ""))
        )
        parts.append(f"**[GitHub Review Comment on `{path}{line_str}`]**")
    elif ctype == "review_summary":
        state = comment.get("state", "COMMENTED")
        parts.append(f"**[GitHub PR Review ({state})]**")
    else:
        parts.append("**[GitHub PR Comment]**")

    parts.append(body)
    if suggestion:
        parts.append(f"\n```suggestion\n{suggestion}\n```")

    # Inline review comments support in-thread replies on GitHub; surface the
    # numeric comment id so a later worker can target a reply
    # (`gh api repos/<owner>/<repo>/pulls/<n>/comments/replies`).
    if ctype == "inline_review":
        comment_id = str(comment.get("comment_id") or "")
        if comment_id:
            parts.append(
                f"_(GitHub review comment id: {comment_id.split('_', 1)[-1]})_"
            )

    return "\n".join(parts)


_CHANGE_REQUEST_PHRASES = (
    "changes requested",
    "changes needed",
    "requires changes",
    "please fix",
    "must be fixed",
    "needs work",
    "action required",
    "unresolved conflict",
)

_NON_BLOCKING_NEGATIONS = (
    "no test changes needed",
    "no code changes needed",
    "no changes needed",
    "no changes requested",
    "without changes requested",
    "zero changes requested",
)


def _has_change_request(lower_body: str) -> bool:
    """True when lower-cased text asks for changes. Non-blocking negations are removed
    first ("no test changes needed", "no code changes requested", ...) so they never read
    as a request."""
    cleaned = re.sub(
        r"\b(no|without|zero)\s+[\w\s]{0,25}?\s*(changes\s+requested|changes\s+needed|action\s+required)",
        "",
        lower_body,
    )
    for negation in _NON_BLOCKING_NEGATIONS:
        cleaned = cleaned.replace(negation, "")
    return any(phrase in cleaned for phrase in _CHANGE_REQUEST_PHRASES)


def is_reviewer_approval_comment(comment_body: str, state: str | None = None) -> bool:
    """Return True if a PR review comment or review summary represents an approval verdict.

    Handles cases where GitHub prevents self-approval (PR author matches reviewer CLI identity)
    and the reviewer submits their approval verdict as a review comment.
    """
    if state == "APPROVED":
        return True
    body = (comment_body or "").strip()
    if not body:
        return False
    lower = body.lower()

    if _has_change_request(lower):
        return False

    # Positive approval indicators
    approval_phrases = [
        "verdict: approve",
        "verdict: approved",
        "verdict: **approve**",
        "verdict: **approved**",
        "status: approved",
        "status: approve",
        "approved for human review",
        "approved — no changes requested",
        "approved - no changes requested",
        "approved — no changes needed",
        "approved - no changes needed",
        "approved for human merge",
        "approving for human review",
        "approving for human merge",
        "ready for human review",
        "ready for human merge",
        "ready to merge",
        "no changes requested",
        "looks good to me",
        "lgtm",
    ]
    if any(phrase in lower for phrase in approval_phrases):
        return True

    # Check for approval prefix / headline: e.g.
    # "[AI:zf-reviewer] [Reviewer Feedback] Round 1: Correctness & Tests — APPROVED for human review"
    # or "Approved for human review." or "Approved."
    clean_prefix = re.sub(
        r"^(\[ai:[a-zA-Z0-9_-]+\]|\s|\[reviewer feedback\]|[#*`~✅🎉\-\:—]|\bround\s+\d+:?)*",
        "",
        lower,
    ).strip()
    if clean_prefix.startswith("approved") or clean_prefix.startswith("approve"):
        return True

    # Check for explicit approved marker anywhere in verdict/header lines
    if re.search(
        r"(\bverdict\b|\bstatus\b|\bround\s+\d+\b).*?(\bapproved\b|\bapprove\b)",
        lower,
    ):
        return True

    return False


# The reviewer tags its verdicts; a severity-tagged finding ("P1 — ...") marks a critique.
_REVIEWER_TAG_RE = re.compile(r"^\s*\[ai:zf-reviewer\]", re.IGNORECASE)
_NEGATED_CHANGE_REQUEST_RE = re.compile(
    r"\b(?:no|without|zero)\s+(?:\w+\s+){0,3}?changes\s+(?:requested|needed)\b",
    re.IGNORECASE,
)
_SEVERITY_TAG_RE = re.compile(
    r"\bp[0-3]\b|\b(?:priority|severity)\s*[:#]?\s*[0-3]\b", re.IGNORECASE
)


def is_reviewer_pass_verdict(comment_body: str, state: str | None = None) -> bool:
    """Return True for a reviewer verdict that passes the code and asks the builder for nothing.

    This is the review that withholds only the merge decision ("Code checks passed; merge
    authorization required. No code changes requested."): it carries the reviewer tag, states
    a negated change request, raises no un-negated one and no severity-tagged finding. Routing
    it to a builder spends a run on rework nobody asked for.

    It is deliberately not an approval: whether the PR counts as approved stays with the
    reviewer's ``blocked_reason_type`` / GitHub ``reviewDecision``, so a withheld merge
    decision is never promoted by comment text.
    """
    body = (comment_body or "").strip()
    if not body or not _REVIEWER_TAG_RE.match(body):
        return False
    if state not in (None, "COMMENTED"):
        return False
    if not _NEGATED_CHANGE_REQUEST_RE.search(body):
        return False
    if _SEVERITY_TAG_RE.search(body):
        return False
    return not _has_change_request(body.lower())


def is_actionable_review_comment(
    comment: dict[str, Any],
    builder_assignee: str | None = None,
) -> bool:
    """Return True if a comment is an actionable review critique requiring builder action.

    Filters out:
    - Reviewer approval verdicts (they approve, not critique)
    - Reviewer pass verdicts that withhold only the merge decision (no rework requested)
    - Builder-authored comments, verification notes, and resolution summaries
    - Automated PR notifications, dedup notes, and status updates
    - Empty or whitespace-only comments
    """
    body = (comment.get("body") or "").strip()
    if not body:
        return False

    state = comment.get("state")
    if state == "APPROVED":
        return False

    # If the comment is an approval verdict, it is not an actionable critique
    if is_reviewer_approval_comment(body, state):
        return False

    # A reviewer pass verdict withholds only the merge decision; it requests no rework
    if is_reviewer_pass_verdict(body, state):
        return False

    author = (comment.get("author") or "").strip().lower()
    norm_builder = (builder_assignee or "").strip().lower()
    if norm_builder and norm_builder not in ("zf-reviewer", "human"):
        if author == norm_builder:
            return False

    if author in ("zf-builder", "github-actions[bot]", "web-flow"):
        return False

    lower_body = body.lower()

    # Informational or builder-authored notes
    builder_markers = [
        "[ai:zf-builder]",
        "builder verification",
        "resolution summary:",
        "dedup note:",
        "automated pr for task",
    ]
    if any(marker in lower_body for marker in builder_markers):
        return False

    # Explicit change requests from GitHub PR review state
    if state == "CHANGES_REQUESTED":
        return True

    # Inline diff review comments or PR comments from reviewer/human with substance
    return True


def is_task_automerge_enabled(
    task: dict[str, Any],
    board: dict[str, Any] | None = None,
) -> bool:
    """Resolve whether auto-merge applies to the given task.

    Precedence:
    1. Task tags or Jira labels containing 'hitl' or 'manual-review' -> False (opt-out wins for safety)
    2. Task tags or Jira labels containing 'automerge' or 'yolo' -> True (opt-in override)
    3. Board default: board.get('automerge', False) -> bool
    """
    raw_tags = task.get("tags") or []
    if isinstance(raw_tags, str):
        try:
            parsed = json.loads(raw_tags)
            tags = (
                [str(t).strip().lower() for t in parsed]
                if isinstance(parsed, list)
                else []
            )
        except Exception:
            tags = [t.strip().lower() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip().lower() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    # Check opt-out tags
    opt_out_indicators = {"hitl", "manual-review", "tag:hitl", "tag:manual-review"}
    if any(t in opt_out_indicators for t in tags):
        return False

    # Check opt-in tags
    opt_in_indicators = {"automerge", "yolo", "tag:automerge", "tag:yolo"}
    if any(t in opt_in_indicators for t in tags):
        return True

    # Check external issue labels if present in metadata
    meta = task.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    ext_issue = meta.get("external_issue") or {}
    issue_labels = [
        str(l).strip().lower() for l in ext_issue.get("labels", []) if str(l).strip()
    ]
    if any(l in ("hitl", "manual-review") for l in issue_labels):
        return False

    # Fall back to board-level setting
    if board:
        return bool(board.get("automerge", False))
    return False


def attempt_pr_automerge(
    pr_url: str,
    repo_path: Path,
) -> tuple[bool, str]:
    """Execute GitHub auto-merge using the GitHub CLI (gh).

    Attempts squash merge with delete-branch. If status checks or reviews are required/pending,
    attempts `--auto --squash` so GitHub handles merging when CI passes.

    Returns (success: bool, message: str).
    """
    if os.environ.get("ZEROFACTORY_SKIP_GIT"):
        return True, "Simulated merge in skip-git mode"

    if not pr_url:
        return False, "No PR URL available to merge"

    # 1. Attempt immediate squash merge
    res = subprocess.run(
        ["gh", "pr", "merge", pr_url, "--squash", "--delete-branch"],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode == 0:
        return True, "Squash merged successfully"

    err = (res.stderr or "").strip()

    # 2. If status checks / branch protections are required, try --auto
    err_lower = err.lower()
    if any(
        kw in err_lower
        for kw in ("status check", "required", "behind", "in progress", "pending")
    ):
        res_auto = subprocess.run(
            ["gh", "pr", "merge", pr_url, "--auto", "--squash", "--delete-branch"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_auto.returncode == 0:
            return True, "Auto-merge enabled for GitHub CI completion"
        err = (res_auto.stderr or "").strip() or err

    return False, err or "gh pr merge returned non-zero exit code"
