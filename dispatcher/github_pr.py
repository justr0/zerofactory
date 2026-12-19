"""GitHub Pull Request and review comments integration for Zero Factory."""

from __future__ import annotations

import hmac
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .config import _d, _log


NATIVE_REVIEW_VERDICTS = ("changes-requested", "human-gate")


def native_review_marker(execution_id: str, head: str, verdict: str) -> str:
    # Never put the actual board handoff token in a public review.
    digest = hmac.digest(execution_id.encode(), f"{head}:{verdict}".encode(), "sha256")
    return f"<!-- zerofactory-review: {digest.hex()} -->"


def verify_native_review(
    publication, review_id: int, execution_id: str, verdict: str
) -> bool:
    host, owner, repo = publication.repository
    pull = f"repos/{owner}/{repo}/pulls/{publication.pull_number}"
    try:
        result = subprocess.run(
            ["gh", "api", "--hostname", host, f"{pull}/reviews/{review_id}"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode:
            return False
        review = json.loads(result.stdout)
        marker = native_review_marker(execution_id, publication.head, verdict)
        body = review["body"]
        return (
            review["id"] == review_id
            and review["state"] == "COMMENTED"
            and review["commit_id"] == publication.head
            and review["pull_request_url"].lower() == f"https://api.github.com/{pull}"
            and body.startswith("[AI:zf-reviewer]")
            and body.rstrip().endswith(f"\n{marker}")
        )
    except (
        OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, AttributeError
    ):
        return False


def extract_gh_repo_info(pr_url: str) -> tuple[str, str, int] | None:
    """Parse owner, repo, and pull number from a GitHub PR URL."""
    if not pr_url:
        return None
    match = re.match(r"https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)", pr_url)
    if not match:
        return None
    return match.group(1), match.group(2), int(match.group(3))


def _terminal_branch_unused(
    owner: str, repo: str, repo_id: str, ref: str, head: str, repo_path: Path,
) -> bool | None:
    """True if unused at the leased OID, False if retired, None if inconclusive."""
    # Scope to the head ref: a replacement PR can use the very same head SHA.
    query = """
        query($owner: String!, $repo: String!, $ref: String!) {
          repository(owner: $owner, name: $repo, followRenames: false) {
            id
            nameWithOwner
            ref(qualifiedName: $ref) {
              name
              prefix
              target { oid }
              associatedPullRequests(first: 1, states: [OPEN]) {
                totalCount
                pageInfo { hasNextPage }
              }
            }
          }
        }
    """
    try:
        result = subprocess.run(
            ["gh", "api", "graphql", "--hostname", "github.com", "-f", f"query={query}",
             "-f", f"owner={owner}", "-f", f"repo={repo}", "-f", f"ref={ref}"],
            cwd=repo_path, capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        response = json.loads(result.stdout)
        if "errors" in response:
            return None
        repository = response["data"]["repository"]
        name = repository["nameWithOwner"]
        if not isinstance(name, str) or name.lower() != f"{owner}/{repo}":
            return None
        observed_id = repository["id"]
        if not isinstance(observed_id, str) or not observed_id.strip():
            return None
        if observed_id != repo_id:
            return False
        branch = repository["ref"]
        if branch is None:
            return False
        if branch["prefix"] != "refs/heads/" or branch["name"] != ref.removeprefix("refs/heads/"):
            return None
        oid = branch["target"]["oid"]
        if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
            return None
        if oid != head:
            return False
        prs = branch["associatedPullRequests"]
        count = prs["totalCount"]
        has_next = prs["pageInfo"]["hasNextPage"]
        if type(count) is not int or count < 0 or type(has_next) is not bool:
            return None
        if count > 0:
            return False
        return None if has_next else True
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return None


_COMMENT_PAGE_SIZE = 100
# Bounds a pathological thread; also ends the loop if a stub keeps returning
# full pages.
_MAX_COMMENT_PAGES = 20


def fetch_pr_conversation_comments(
    repo_path: Path, pr_url: str | None = None, *, require_complete: bool = True
) -> list[dict[str, Any]] | None:
    """Read raw PR conversation (issue) comments, oldest first.

    Verdict callers require a complete read (None on an incomplete read).
    Feedback mirroring can opt in to retaining any successfully fetched pages.
    No trust filtering happens here; each caller applies its own identity rules.
    """
    info = extract_gh_repo_info(pr_url or "")
    if not info or os.environ.get("ZEROFACTORY_SKIP_GIT"):
        return None
    owner, repo, pr_num = info
    return _fetch_comment_pages(
        repo_path,
        f"repos/{owner}/{repo}/issues/{pr_num}/comments",
        require_complete=require_complete,
    )


def _fetch_comment_pages(
    repo_path: Path, endpoint: str, *, require_complete: bool
) -> list[dict[str, Any]] | None:
    items: list[dict[str, Any]] = []
    for page in range(1, _MAX_COMMENT_PAGES + 1):
        try:
            res = subprocess.run(
                [
                    "gh",
                    "api",
                    f"{endpoint}?per_page={_COMMENT_PAGE_SIZE}&page={page}",
                ],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode != 0:
                raise RuntimeError((res.stderr or "").strip()[:200])
            batch = json.loads(res.stdout)
            if not isinstance(batch, list) or any(
                not isinstance(item, dict) for item in batch
            ):
                raise ValueError("Expected a list of GitHub records")
        except Exception as e:
            _log.debug(
                "Failed to fetch comment records at %s (page %s): %s",
                endpoint,
                page,
                e,
            )
            break
        items.extend(batch)
        if len(batch) < _COMMENT_PAGE_SIZE:
            return items
    # A failed page or an exhausted page budget cannot establish completeness.
    return None if require_complete else items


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

    Returns a standardized list of comment dicts.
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

    comments: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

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

    owner, repo, pr_num = info or ("", "", 0)
    raw_inline: list[dict[str, Any]] = []
    raw_reviews: list[dict[str, Any]] = []
    raw_issues: list[dict[str, Any]] = []
    rest_ids_by_node: dict[tuple[str, str], str] = {}
    if info and not os.environ.get("ZEROFACTORY_SKIP_GH_API"):

        def fetch_items(endpoint: str, label: str) -> list[dict[str, Any]]:
            try:
                res = subprocess.run(
                    ["gh", "api", f"repos/{owner}/{repo}/{endpoint}"],
                    cwd=str(repo_path),
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode != 0:
                    raise RuntimeError((res.stderr or "").strip()[:200])
                payload = json.loads(res.stdout)
                if not isinstance(payload, list):
                    return []
                return [item for item in payload if isinstance(item, dict)]
            except Exception as e:
                _log.debug(
                    "Failed to fetch %s for %s/%s#%s: %s",
                    label,
                    owner,
                    repo,
                    pr_num,
                    e,
                )
                return []

        raw_inline = fetch_items(f"pulls/{pr_num}/comments", "inline review comments")
        raw_reviews = (
            _fetch_comment_pages(
                repo_path,
                f"repos/{owner}/{repo}/pulls/{pr_num}/reviews",
                require_complete=False,
            )
            or []
        )
        raw_issues = (
            fetch_pr_conversation_comments(
                repo_path=repo_path, pr_url=pr_url, require_complete=False
            )
            or []
        )
        for prefix, items in (("review", raw_reviews), ("issue", raw_issues)):
            for item in items:
                item_id = item.get("id")
                node_id = item.get("node_id")
                if item_id is not None and node_id:
                    rest_ids_by_node[(prefix, str(node_id))] = str(item_id)

    def source_identity(item: dict[str, Any], prefix: str) -> tuple[str, set[str]]:
        """Normalize GraphQL node IDs and REST numeric IDs to one source ID."""
        raw_id = str(item.get("id") or "None")
        node_id = str(item.get("node_id") or "")
        source_node_id = node_id or (raw_id if not raw_id.isdecimal() else "")
        numeric_id = (
            raw_id
            if raw_id.isdecimal()
            else rest_ids_by_node.get((prefix, source_node_id), "")
        )
        canonical_id = numeric_id or raw_id
        canonical = f"{prefix}_{canonical_id}"
        aliases = {canonical}
        if source_node_id:
            aliases.add(f"{prefix}_{source_node_id}")
        return canonical, aliases

    def add_source_comment(comment: dict[str, Any], ids: set[str]) -> None:
        comment_id = comment["comment_id"]
        comments.append(
            {
                **comment,
                "legacy_comment_ids": sorted(ids - {comment_id}),
                "unresolved_comment_identity": not comment_id.split("_", 1)[
                    1
                ].isdecimal(),
            }
        )
        seen_ids.update(ids)

    # 1. Check pr_data if provided (e.g. from gh pr view --json reviews,comments)
    if pr_data:
        for rev in pr_data.get("reviews", []):
            author = (
                (rev.get("author") or {}).get("login")
                or rev.get("user", {}).get("login")
                or ""
            )
            association = (
                rev.get("authorAssociation") or rev.get("author_association") or ""
            )
            body = (rev.get("body") or "").strip()
            state = rev.get("state") or ""
            cid, identity_ids = source_identity(rev, "review")
            if seen_ids.isdisjoint(identity_ids) and is_trusted_reviewer(
                author, association
            ):
                if body or state == "CHANGES_REQUESTED":
                    add_source_comment(
                        {
                            "comment_id": cid,
                            "type": "review_summary",
                            "author": author,
                            "state": state,
                            "body": body or f"Review submitted with state: {state}",
                            "path": None,
                            "line": None,
                            "diff_hunk": None,
                            "suggestion": None,
                            "created_at": rev.get("submittedAt")
                            or rev.get("submitted_at")
                            or "",
                        },
                        identity_ids,
                    )

        for com in pr_data.get("comments", []):
            author = (
                (com.get("author") or {}).get("login")
                or com.get("user", {}).get("login")
                or ""
            )
            association = (
                com.get("authorAssociation") or com.get("author_association") or ""
            )
            body = (com.get("body") or "").strip()
            cid, identity_ids = source_identity(com, "issue")
            if seen_ids.isdisjoint(identity_ids) and is_trusted_reviewer(
                author, association
            ):
                if body and "Automated PR for task" not in body:
                    add_source_comment(
                        {
                            "comment_id": cid,
                            "type": "pr_comment",
                            "author": author,
                            "state": "COMMENTED",
                            "body": body,
                            "path": None,
                            "line": None,
                            "diff_hunk": None,
                            "suggestion": None,
                            "created_at": com.get("createdAt")
                            or com.get("created_at")
                            or "",
                        },
                        identity_ids,
                    )

    if not info or os.environ.get("ZEROFACTORY_SKIP_GH_API"):
        return comments

    # 2. Fetch inline diff review comments via GitHub REST API
    try:
        for item in raw_inline:
            cid = f"inline_{item.get('id')}"
            if cid in seen_ids:
                continue
            author = item.get("user", {}).get("login") or ""
            if not is_trusted_reviewer(author, item.get("author_association") or ""):
                continue
            body = (item.get("body") or "").strip()
            if not body:
                continue

            suggestion = None
            sugg_match = re.search(r"```suggestion\r?\n(.*?)\r?\n```", body, re.DOTALL)
            if sugg_match:
                suggestion = sugg_match.group(1)

            seen_ids.add(cid)
            comments.append(
                {
                    "comment_id": cid,
                    "type": "inline_review",
                    "author": author,
                    "state": "COMMENTED",
                    "body": body,
                    "path": item.get("path"),
                    "line": item.get("line") or item.get("original_line"),
                    "start_line": item.get("start_line")
                    or item.get("original_start_line"),
                    "diff_hunk": item.get("diff_hunk"),
                    "suggestion": suggestion,
                    "in_reply_to": (item.get("in_reply_to_id") or None),
                    "created_at": item.get("created_at") or "",
                }
            )
    except Exception as e:
        _log.debug(
            "Failed to fetch inline review comments for %s/%s#%s: %s",
            owner,
            repo,
            pr_num,
            e,
        )

    # 3. Merge PR reviews from REST; source IDs reconcile GraphQL/REST duplicates.
    try:
        for item in raw_reviews:
            cid, identity_ids = source_identity(item, "review")
            if seen_ids.isdisjoint(identity_ids):
                author = item.get("user", {}).get("login") or ""
                if not is_trusted_reviewer(
                    author, item.get("author_association") or ""
                ):
                    continue
                body = (item.get("body") or "").strip()
                state = item.get("state") or ""
                if body or state == "CHANGES_REQUESTED":
                    add_source_comment(
                        {
                            "comment_id": cid,
                            "type": "review_summary",
                            "author": author,
                            "state": state,
                            "body": body or f"Review submitted with state: {state}",
                            "path": None,
                            "line": None,
                            "diff_hunk": None,
                            "suggestion": None,
                            "created_at": item.get("submitted_at") or "",
                        },
                        identity_ids,
                    )
    except Exception as e:
        _log.debug("Failed to fetch reviews for %s/%s#%s: %s", owner, repo, pr_num, e)

    # 4. Merge PR conversation comments (all pages), normalizing shared IDs.
    try:
        for item in raw_issues:
            cid, identity_ids = source_identity(item, "issue")
            if seen_ids.isdisjoint(identity_ids):
                author = item.get("user", {}).get("login") or ""
                if not is_trusted_reviewer(
                    author, item.get("author_association") or ""
                ):
                    continue
                body = (item.get("body") or "").strip()
                if body and "Automated PR for task" not in body:
                    add_source_comment(
                        {
                            "comment_id": cid,
                            "type": "pr_comment",
                            "author": author,
                            "state": "COMMENTED",
                            "body": body,
                            "path": None,
                            "line": None,
                            "diff_hunk": None,
                            "suggestion": None,
                            "created_at": item.get("created_at") or "",
                        },
                        identity_ids,
                    )
    except Exception as e:
        _log.debug(
            "Failed to fetch issue comments for %s/%s#%s: %s", owner, repo, pr_num, e
        )

    return comments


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


_SEVERITY_TAG_RE = re.compile(
    r"\bp[0-3]\b|\b(?:priority|severity)\s*[:#]?\s*[0-3]\b", re.IGNORECASE
)
_HISTORICAL_CHANGE_REQUEST_RE = re.compile(
    r"(\breplaces pr #[0-9]+ \(head `[0-9a-f]{7,40}`, )changes requested"
    r"(?= in review [0-9]+\))"
)
_EXPLICIT_APPROVAL_HEADLINE_RE = re.compile(
    r"^(?:\[ai:[a-z0-9_-]+\][ \t]*)?(?:#{1,6}[ \t]+)?"
    r"(?:\[reviewer feedback\][ \t]*)?(?:round [0-9]+:[ \t]*)?"
    r"(?:\*\*)?(?:(?:verdict|status)(?:\*\*)?:[ \t]*(?:\*\*[ \t]*)?"
    r"approve(?:d)?|approved)(?: for human (?:review|merge))?(?:\*\*)?"
    r"(?: [—-] no changes (?:requested|needed))?(?=[ \t]*(?:[.!;]|\r?\n|$))"
)


def is_reviewer_approval_comment(comment_body: str, state: str | None = None) -> bool:
    """Return True if a PR review comment or review summary represents an approval verdict.

    Handles cases where GitHub prevents self-approval (PR author matches reviewer CLI identity)
    and the reviewer submits their approval verdict as a review comment.
    """
    if state == "APPROVED":
        return True
    if state == "CHANGES_REQUESTED":
        return False
    body = (comment_body or "").strip()
    if not body:
        return False
    lower = body.lower()

    if _has_change_request(lower):
        # An exact predecessor citation can explain a change request, but it
        # cannot turn incidental approval language into a current verdict.
        if (
            not _EXPLICIT_APPROVAL_HEADLINE_RE.match(lower)
            or _SEVERITY_TAG_RE.search(lower)
        ):
            return False
        current = _HISTORICAL_CHANGE_REQUEST_RE.sub(r"\1", lower)
        return not _has_change_request(current)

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
    # The quoted disposition belongs to the cited head, not this verdict.
    current = _HISTORICAL_CHANGE_REQUEST_RE.sub(r"\1", body.lower())
    return not _has_change_request(current)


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

    # GitHub change requests and other substantive reviewer/human comments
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

_AUTOMERGE_QUEUED = "Auto-merge enabled for GitHub CI completion"


def attempt_pr_automerge(
    pr_url: str,
    repo_path: Path,
    *,
    expected_head: str | None = None,
) -> tuple[bool, str]:
    """Execute GitHub auto-merge using the GitHub CLI (gh).

    Attempts a squash merge. If status checks or reviews are pending, asks
    GitHub to merge when ready. The terminal scheduler handles branch cleanup.

    Returns (success: bool, message: str).
    """
    if os.environ.get("ZEROFACTORY_SKIP_GIT"):
        return True, "Simulated merge in skip-git mode"

    if not pr_url:
        return False, "No PR URL available to merge"
    if expected_head is not None and not re.fullmatch(r"[0-9a-f]{40}", expected_head):
        return False, "Invalid approved PR head"
    head_match = ["--match-head-commit", expected_head] if expected_head is not None else []

    # 1. Attempt immediate squash merge
    res = subprocess.run(
        ["gh", "pr", "merge", pr_url, "--squash", *head_match],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode == 0:
        # Merge-queue repositories can accept an immediate command without
        # actually merging. The task and its branch must stay live until then.
        try:
            view = subprocess.run(
                ["gh", "pr", "view", pr_url, "--json", "state"],
                cwd=str(repo_path), capture_output=True, text=True, timeout=10,
            )
            if view.returncode == 0 and json.loads(view.stdout).get("state") == "MERGED":
                return True, "Squash merged successfully"
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return True, _AUTOMERGE_QUEUED

    err = (res.stderr or "").strip()

    # 2. If status checks / branch protections are required, try --auto
    err_lower = err.lower()
    if any(
        kw in err_lower
        for kw in ("status check", "required", "behind", "in progress", "pending")
    ):
        res_auto = subprocess.run(
            ["gh", "pr", "merge", pr_url, "--auto", "--squash", *head_match],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_auto.returncode == 0:
            return True, _AUTOMERGE_QUEUED
        err = (res_auto.stderr or "").strip() or err

    return False, err or "gh pr merge returned non-zero exit code"
