"""Review-cap arbitration (Option A): at the review cap the dispatcher hands the
decision to an arbiter profile instead of parking the task for a human.

Unit level: the request/verdict wire format and its strict first-line parser
(bound to the request key, the head, an authorized GitHub author and the
request window), request posting and adoption, the per-task budget, staleness,
opt-outs and the FIX-round brief.

Cycle level (``run_dispatch_cycle`` against a real SQLite board; only the
GitHub boundary is stubbed): the request is posted exactly once at the cap, a
failed post leaves no live request and a lost local state adopts the existing
comment; only a verdict bound to the active request and head routes the task
(FIX re-opens a bounded round and re-review, MERGE waits for the arbiter's
merge, ESCALATE and timeouts leave it parked for the human); a parked task is
never rerouted by conflicts or ordinary comments; disabling arbitration,
opting out or a late reply voids or expires the request.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import review_cap_arbitration as arb
from dispatcher import worktree_provision
from dispatcher.github_pr import (
    fetch_pr_conversation_comments,
    fetch_pr_review_comments,
)
from dispatcher.scheduler import run_dispatch_cycle
from tests.unit.dispatcher.test_egm_triage import reap_mock_worker
from tests.unit.dispatcher.test_review_cap import _init_test_db as _init_db
from tests.unit.dispatcher.test_review_cap import (
    _git,
    _managed_workspace,
    _mock_review_checkout,
    _seed_blocked_pr,
)
from tests.unit.dispatcher.test_reviewer_prompt import mock_native_worker

PR = "https://github.com/acme/repo/pull/9"
HEAD = "ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12"
HEAD_2 = "ff00ff00ff00ff00ff00ff00ff00ff00ff00ff00"
HEAD_3 = "0123456789abcdef0123456789abcdef01234567"
ARBITER = "zf-gatekeeper"
ALLOWED = "justr0"
ALLOWED_ENV = {"ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": ALLOWED}

# Fixed clock for the parser tests: request opened 10 minutes before "now".
_NOW = 1_800_000_000
_STARTED = _NOW - 600


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key(task_id: str, head: str = HEAD, attempt: int = 1) -> str:
    return arb.request_key(task_id, head, attempt)


def _verdict_body(
    verdict: str,
    task_id: str,
    *,
    head: str = HEAD,
    key: str | None = None,
    role: str = ARBITER,
    detail: str = "1. race in refresh() - repro: run two cycles",
) -> str:
    line = arb.verdict_line(role, verdict, key or _key(task_id, head), head)
    return f"{line}\n\n{detail}"


def _convo(
    cid: int, body: str, *, author: str = ALLOWED, created_at: str | None = None
) -> dict:
    """A raw GitHub issue-comment item, as ``gh api .../issues/N/comments`` returns it.

    Defaults to the parser tests' fixed clock: ten minutes before ``_NOW``.
    """
    return {
        "id": cid,
        "body": body,
        "user": {"login": author},
        "created_at": created_at if created_at is not None else _iso(_NOW - 60),
        "author_association": "OWNER",
    }


def _std(
    cid: int,
    body: str,
    *,
    author: str = ALLOWED,
    type_: str = "pr_comment",
    created_at: str | None = None,
) -> dict:
    """The standardized shape ``fetch_pr_review_comments`` hands the scheduler."""
    return {
        "comment_id": f"issue_{cid}",
        "type": type_,
        "author": author,
        "state": "COMMENTED",
        "body": body,
        "path": None,
        "line": None,
        "diff_hunk": None,
        "suggestion": None,
        "created_at": created_at
        if created_at is not None
        else _iso(int(time.time()) - 60),
    }


def _request_body(key: str, head: str = HEAD) -> str:
    return (
        f"{arb.REQUEST_PREFIX}\nREQUEST: {key}\nHEAD: {head}\n\n"
        "Arbitration attempt 1/2.\n\n@zf-gatekeeper: decide this PR."
    )


@pytest.fixture
def db_path(tmp_path):
    db_path = tmp_path / "test.db"
    _init_db(db_path)
    return db_path


@pytest.fixture
def fix_db(git_repo):
    """A poll fixture whose successful FIX can publish a real checkout receipt."""
    if not worktree_provision.supports_durable_checkout_add(git_repo):
        pytest.skip("needs durable Git checkout provisioning")
    _git(git_repo, "remote", "add", "origin", str(git_repo))
    db_path = git_repo / "test.db"
    _init_db(db_path)
    return db_path, _git(git_repo, "rev-parse", "HEAD")


@contextmanager
def _reject_activity(db_path: Path, action: str):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TRIGGER reject_activity BEFORE INSERT ON task_activity "
            f"WHEN NEW.action = '{action}' "
            "BEGIN SELECT RAISE(ABORT, 'arbitration activity rejected'); END"
        )
    try:
        yield
    finally:
        with sqlite3.connect(db_path) as conn:
            conn.execute("DROP TRIGGER reject_activity")


_STALE_WORKER_FAILURE = {"blocked_reason": "Worker process failed 3 times (limit 3)"}


def _seed(db_path: Path, task_id: str, meta: dict, *, assignee="human", workspace=None):
    with sqlite3.connect(db_path) as conn:
        _seed_blocked_pr(
            conn, task_id, "feat: arbitrated", PR, meta, workspace,
            assignee=assignee, reason=meta.get("blocked_reason"),
        )


def _row(db_path: Path, task_id: str):
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT status, assignee, metadata, workspace_path, blocked_reason, title, pr_url FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()


def _meta(db_path: Path, task_id: str) -> dict:
    return json.loads(_row(db_path, task_id)["metadata"])


def _activities(db_path: Path, task_id: str, action: str):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            "SELECT details FROM task_activity WHERE task_id = ? AND action = ? ORDER BY id",
            (task_id, action),
        ).fetchall()


def _dispatcher_comments(db_path: Path, task_id: str):
    return _task_comments(db_path, task_id, author="zf-dispatcher")


def _task_comments(db_path: Path, task_id: str, *, author=None):
    query = "SELECT body FROM task_comments WHERE task_id = ?"
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(query, (task_id,)) if author is None else conn.execute(
            query + " AND author = ?", (task_id, author),
        )
        return [body for (body,) in rows]


def _update_task(
    db_path: Path,
    task_id: str,
    *,
    status: str,
    assignee: str,
    meta: dict,
    workspace: str | None = None,
):
    if status != "running":
        meta = {
            key: value
            for key, value in meta.items()
            if key
            not in (
                "worker_pid",
                "started_at",
                "worker_execution_id",
                "worker_process_identity",
            )
        }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, assignee = ?, metadata = ?, workspace_path = ?, "
            "blocked_reason = ?, worker_pid = ?, started_at = ? WHERE id = ?",
            (
                status,
                assignee,
                json.dumps(meta),
                workspace,
                meta.get("blocked_reason"),
                meta.get("worker_pid"),
                meta.get("started_at"),
                task_id,
            ),
        )
        conn.commit()


# --------------------------------------------------------------------------------------
# Unit: wire format, parser, posting, brief
# --------------------------------------------------------------------------------------


class TestWireFormat:
    def test_request_carries_key_full_head_and_paste_ready_verdict_lines(self):
        key = _key("t1")
        body = arb.format_arbitration_request(
            task_id="t1",
            title="feat: x",
            head_sha=HEAD,
            rounds=2,
            arbiter=ARBITER,
            attempt=1,
            max_arbitrations=2,
        )
        lines = body.splitlines()
        assert (
            lines[0] == arb.REQUEST_PREFIX == "[AI:zf-dispatcher] ARBITRATION REQUEST"
        )
        assert f"REQUEST: {key}" in lines
        assert f"HEAD: {HEAD}" in lines
        assert "Arbitration attempt 1/2." in lines
        for verdict in arb.VERDICTS:
            assert f"`{arb.verdict_line(ARBITER, verdict, key, HEAD)}`" in lines
        assert "Task: t1 - feat: x" in lines

    def test_request_needs_a_full_head_and_one_live_request_per_task(self):
        assert (
            arb.build_arbitration_request(
                {},
                task_id="t1",
                head_sha="short",
                arbiter=ARBITER,
                now=100,
                rounds=2,
                max_arbitrations=2,
            )
            is None
        )
        state = arb.build_arbitration_request(
            {},
            task_id="t1",
            head_sha=HEAD.upper(),
            arbiter=ARBITER,
            now=100,
            rounds=2,
            max_arbitrations=2,
        )
        assert state["status"] == arb.STATUS_REQUESTED
        assert state["request_head"] == HEAD
        assert state["request_key"] == _key("t1")  # task + head + attempt
        # A task never has two live requests.
        assert (
            arb.build_arbitration_request(
                {arb.STATE_KEY: state},
                task_id="t1",
                head_sha=HEAD_2,
                arbiter=ARBITER,
                now=100,
                rounds=2,
                max_arbitrations=2,
            )
            is None
        )

    def test_budget_is_bounded_per_task(self):
        def build(meta: dict, now: int, head: str):
            return arb.build_arbitration_request(
                meta,
                task_id="t1",
                arbiter=ARBITER,
                now=now,
                head_sha=head,
                rounds=2,
                max_arbitrations=2,
            )

        first = build({}, 100, HEAD)
        assert first["attempts"] == 1
        # A settled request (e.g. ESCALATE) counts against the budget.
        settled = {**first, "status": arb.STATUS_ESCALATED}
        second = build({arb.STATE_KEY: settled}, 200, HEAD_2)
        assert second["attempts"] == 2
        assert second["request_key"] == _key("t1", HEAD_2, attempt=2)
        assert second["request_key"] != first["request_key"]
        assert build({arb.STATE_KEY: second}, 300, HEAD_3) is None

    def test_settings_come_from_env_like_max_review_rounds(self):
        with patch.dict(os.environ, {"ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0"}):
            assert arb.arbitration_settings()["enabled"] is False
        with patch.dict(os.environ, {"ZEROFACTORY_REVIEW_CAP_ARBITRATION": ""}):
            assert arb.arbitration_settings()["enabled"] is False
        with patch.dict(
            os.environ,
            {
                "ZEROFACTORY_REVIEW_CAP_ARBITER": "zf-other",
                "ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS": "3",
                "ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS": "4",
            },
        ):
            settings = arb.arbitration_settings()
        assert settings["arbiter"] == "zf-other"
        assert settings["max_arbitrations"] == 3
        assert settings["timeout_hours"] == 4

    def test_default_deadline_is_24_hours(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS", None)
            os.environ.pop("ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS", None)
            settings = arb.arbitration_settings()
        assert settings["timeout_hours"] == 24
        assert settings["max_arbitrations"] == 2
        assert settings["arbiter"] == "zf-gatekeeper"
        # Garbage falls back to the default rather than to zero.
        with patch.dict(
            os.environ, {"ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS": "soon"}
        ):
            assert arb.arbitration_settings()["timeout_hours"] == 24

    def test_human_review_tasks_opt_out(self):
        assert arb.is_human_review_task({"permanently_blocked": True}) is True
        assert arb.is_human_review_task({}, ["hitl"]) is True
        assert arb.is_human_review_task({}, "manual-review") is True
        assert arb.is_human_review_task({}, json.dumps(["HITL"])) is True
        assert (
            arb.is_human_review_task({"external_issue": {"labels": ["HITL"]}}) is True
        )
        assert arb.is_human_review_task({}, ["refactor"]) is False
        assert arb.is_human_review_task(None, None) is False

    def test_only_open_requests_go_stale(self):
        now = 10_000_000
        # An open request without a request time has no deadline: unusable.
        assert (
            arb.arbitration_is_stale(
                {"status": "requested", "requested_at": 0}, now, 24
            )
            is True
        )
        assert arb.arbitration_is_stale({"status": "requested"}, now, 24) is True
        for settled in (
            "fix-requested",
            "merge-approved",
            "escalated",
            "expired",
            "void",
        ):
            assert (
                arb.arbitration_is_stale(
                    {"status": settled, "requested_at": now - 25 * 3600}, now, 24
                )
                is False
            )
        assert (
            arb.arbitration_is_stale(
                {"status": "requested", "requested_at": now - 25 * 3600}, now, 24
            )
            is True
        )
        assert (
            arb.arbitration_is_stale(
                {"status": "requested", "requested_at": now - 23 * 3600}, now, 24
            )
            is False
        )
        for settled in (
            "fix-requested",
            "merge-approved",
            "escalated",
            "expired",
            "void",
        ):
            assert (
                arb.arbitration_is_stale(
                    {"status": settled, "requested_at": now - 99 * 3600}, now, 24
                )
                is False
            )

    def test_park_covers_every_outcome_except_an_open_fix_round(self):
        for status in arb.PARKED_STATUSES:
            meta = {"review_cap_reached": True, arb.STATE_KEY: {"status": status}}
            assert arb.is_arbitration_park(meta, status="blocked", assignee="human")
            assert not arb.is_arbitration_park(meta, status="todo", assignee="human")
            assert not arb.is_arbitration_park(
                meta, status="blocked", assignee="zf-builder"
            )
        assert not arb.is_arbitration_park(
            {"review_cap_reached": True, arb.STATE_KEY: {"status": "fix-requested"}},
            status="blocked",
            assignee="human",
        )
        assert not arb.is_arbitration_park(
            {arb.STATE_KEY: {"status": "requested"}}, status="blocked", assignee="human"
        )
        void = arb.voided({"status": "requested", "request_key": "k"}, "pr-closed", 5)
        assert (void["status"], void["void_reason"], void["request_key"]) == (
            "void",
            "pr-closed",
            "k",
        )


def _builder_exits(db_path: Path, task_id: str) -> None:
    """Reap the dispatched builder so the next cycle packages its fix."""
    row = _row(db_path, task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-builder")
    reap_mock_worker(db_path, task_id, int(time.time()))
    assert _meta(db_path, task_id)["awaiting_pr"] is True


def _packaged_fix() -> tuple[list[str], MagicMock]:
    """``_package_and_open_pr``'s tail - PR synced, task routed to the reviewer
    (commit/push/gh are outside the tests' GitHub boundary) - and the list of
    task ids it packaged."""
    calls: list[str] = []
    package = MagicMock()

    def _tail(conn, cursor, row, meta, workspace_path, *args, **kwargs):
        calls.append(row["id"])
        for key in ("awaiting_pr", "worker_pid", "session_id", "started_at"):
            meta.pop(key, None)
        meta["packaged_by"] = "zf-builder"
        cursor.execute(
            "UPDATE tasks SET assignee = 'zf-reviewer', pr_url = ?, status = 'todo', metadata = ? WHERE id = ?",
            (PR, json.dumps(meta), row["id"]),
        )
        conn.commit()
        return True

    package.side_effect = _tail
    return calls, package


def _find(
    comments,
    *,
    task_id="t1",
    key=None,
    request_head=HEAD,
    live_head=HEAD,
    allowed=None,
    requested_at=_STARTED,
    now=_NOW,
    timeout_hours=24,
):
    return arb.find_arbitration_verdict(
        comments,
        arbiter=ARBITER,
        key=key or _key(task_id, request_head),
        request_head=request_head,
        requested_at=requested_at,
        live_head=live_head,
        allowed_logins={ALLOWED} if allowed is None else allowed,
        now=now,
        timeout_hours=timeout_hours,
    )


class TestVerdictParser:
    def _reason(self, comment, **overrides) -> str:
        poll = _find([comment], **overrides)
        assert poll["decision"] is None, poll
        assert len(poll["rejected"]) == 1, poll
        return poll["rejected"][0]["reason"]

    def test_valid_verdict_is_accepted_with_its_identity(self):
        poll = _find(
            [_convo(501, _verdict_body("FIX", "t1"), created_at=_iso(_NOW - 60))]
        )
        decision = poll["decision"]
        assert decision["verdict"] == "FIX"
        assert decision["comment_id"] == "issue_501"
        assert decision["author"] == ALLOWED
        assert decision["first_line"].startswith(
            "[AI:zf-gatekeeper] ARBITRATION VERDICT: FIX"
        )
        assert decision["rationale"].startswith("1. race in refresh()")
        assert decision["created_at"] == _NOW - 60
        assert poll["rejected"] == []
        # Raw GitHub shape and the scheduler's standardized shape agree.
        standardized = _std(501, _verdict_body("FIX", "t1"), created_at=_iso(_NOW - 60))
        assert _find([standardized])["decision"]["comment_id"] == "issue_501"

    def test_verdict_on_a_later_line_is_rejected(self):
        quoted = "Looking at this PR now.\n" + _verdict_body("MERGE", "t1")
        assert self._reason(_convo(1, quoted)) == "not-a-first-line-verdict"
        # So is one hidden behind markdown or a quote marker on the first line.
        assert self._reason(_convo(2, "> " + _verdict_body("MERGE", "t1"))) == (
            "not-a-first-line-verdict"
        )

    def test_malformed_first_line_is_rejected(self):
        key = _key("t1")
        for first in (
            f"[AI:{ARBITER}] ARBITRATION VERDICT: MERGE",  # no request / head
            f"[AI:{ARBITER}] ARBITRATION VERDICT: MERGE | REQUEST: {key} | HEAD: ab12",
            f"[AI:{ARBITER}] ARBITRATION VERDICT: SHIP | REQUEST: {key} | HEAD: {HEAD}",
            f"[AI:{ARBITER}] ARBITRATION VERDICT: MERGE REQUEST: {key} HEAD: {HEAD}",
            f"[AI:{ARBITER}] ARBITRATION VERDICT: FIX | REQUEST: | HEAD: {HEAD}",
            f"{key} [AI:{ARBITER}] ARBITRATION VERDICT: FIX | REQUEST: {key} | HEAD: {HEAD}",
        ):
            assert self._reason(_convo(1, first)) == "not-a-first-line-verdict", first

    def test_wrong_role_tag_is_rejected(self):
        body = _verdict_body("MERGE", "t1", role="zf-reviewer")
        assert self._reason(_convo(1, body)) == "wrong-role-tag"

    def test_wrong_author_is_rejected_even_with_the_right_role_tag(self):
        body = _verdict_body("MERGE", "t1")
        assert self._reason(_convo(1, body, author="someone-else")) == "wrong-author"
        assert self._reason(_convo(1, body), allowed=set()) == "wrong-author"
        # Author matching is on the GitHub login, not on anything in the body.
        assert self._reason(_convo(1, body + "\n(authorized: justr0)", author="x")) == (
            "wrong-author"
        )

    def test_one_wrapping_code_span_on_the_first_line_is_tolerated(self):
        # The request shows each verdict line as an inline code span and asks
        # for a verbatim copy, so a literal copy arrives wrapped in backticks.
        line = arb.verdict_line(ARBITER, "MERGE", _key("t1"), HEAD)
        for body in (
            f"`{line}`\n\n1. minor only",
            f"  `{line}`  \nMerging under my sweep rules.",
        ):
            poll = _find([_convo(1, body)])
            assert poll["rejected"] == [], poll
            assert poll["decision"]["verdict"] == "MERGE", poll
            assert poll["decision"]["first_line"] == line, poll
        # Only the wrapping span is unwrapped; anything else still fails.
        for body in (
            f"copy: `{line}`",
            f"`{line}` ok",
            f"``{line}``",
            f"`{line}",
            f"{line}`",
        ):
            assert self._reason(_convo(2, body)) == "not-a-first-line-verdict", body

    def test_verdict_for_another_request_or_head_is_rejected(self):
        earlier = _verdict_body("FIX", "t1", key=_key("t1", HEAD_2))
        assert self._reason(_convo(1, earlier)) == "request-mismatch"
        other_head = arb.verdict_line(ARBITER, "FIX", _key("t1"), HEAD_2)
        assert self._reason(_convo(2, other_head)) == "head-mismatch"

    def test_verdict_needs_a_creation_time_inside_the_request_window(self):
        body = _verdict_body("FIX", "t1")
        assert self._reason(_convo(1, body, created_at="")) == "missing-timestamp"
        assert (
            self._reason(_convo(1, body, created_at="yesterday")) == "missing-timestamp"
        )
        assert (
            self._reason(_convo(1, body, created_at=_iso(_STARTED - 3600)))
            == "predates-request"
        )
        # Deadline = request + 24h; anything created at or after it is late.
        deadline = _STARTED + 24 * 3600
        assert (
            self._reason(_convo(1, body, created_at=_iso(deadline)))
            == "posted-after-deadline"
        )
        assert (
            self._reason(_convo(1, body, created_at=_iso(_NOW + 3600)))
            == "future-dated"
        )
        # A request whose deadline is just ahead of "now": a reply posted half
        # a minute before the deadline still counts, one exactly at it does not.
        requested = _NOW + 60 - 24 * 3600  # deadline = _NOW + 60
        edge = _find(
            [_convo(2, body, created_at=_iso(_NOW + 30))], requested_at=requested
        )
        assert edge["decision"]["verdict"] == "FIX"
        assert (
            self._reason(
                _convo(3, body, created_at=_iso(_NOW + 60)), requested_at=requested
            )
            == "posted-after-deadline"
        )

    def test_verdict_is_not_applied_when_the_live_head_moved(self):
        body = _verdict_body("FIX", "t1")
        assert self._reason(_convo(1, body), live_head=HEAD_2) == "live-head-changed"
        assert self._reason(_convo(1, body), live_head="") == "live-head-unknown"

    def test_only_conversation_comments_carry_a_verdict(self):
        body = _verdict_body("FIX", "t1")
        inline = _std(1, body, type_="inline_review")
        summary = _std(2, body, type_="review_summary")
        assert _find([inline, summary]) == {"decision": None, "rejected": []}

    def test_latest_valid_verdict_wins_and_an_invalid_one_does_not_override(self):
        comments = [
            _convo(1, _verdict_body("MERGE", "t1"), created_at=_iso(_NOW - 300)),
            _convo(
                2,
                _verdict_body("ESCALATE", "t1"),
                author="stranger",
                created_at=_iso(_NOW - 200),
            ),
            _convo(3, _verdict_body("FIX", "t1"), created_at=_iso(_NOW - 100)),
            _convo(
                4,
                _verdict_body("MERGE", "t1", key=_key("t1", HEAD_2)),
                created_at=_iso(_NOW - 50),
            ),
        ]
        poll = _find(comments)
        assert poll["decision"]["comment_id"] == "issue_3"
        assert [r["reason"] for r in poll["rejected"]] == [
            "wrong-author",
            "request-mismatch",
        ]

    def test_nothing_is_consumed_without_a_request_time_or_with_junk(self):
        poll = _find([_convo(1, _verdict_body("FIX", "t1"))], requested_at=0)
        assert poll == {"decision": None, "rejected": []}
        assert _find(None) == {"decision": None, "rejected": []}
        assert _find([None, "junk", {}]) == {"decision": None, "rejected": []}

    def test_rejections_are_remembered_once_per_comment(self):
        state: dict = {}
        rejected = [{"comment_id": "issue_1", "author": "x", "reason": "wrong-author"}]
        assert len(arb.record_rejections(state, rejected, 1)) == 1
        assert len(arb.record_rejections(state, rejected, 2)) == 0
        assert state["ignored_verdicts"]["issue_1"]["reason"] == "wrong-author"


class TestArbiterIdentity:
    def test_allowlist_comes_from_env_or_the_factory_identities(self):
        with patch.dict(
            os.environ,
            {"ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": " Alice , @BOB,,"},
        ):
            assert arb.arbiter_github_logins(PR) == {"alice", "bob"}
        with (
            patch.dict(
                os.environ, {"ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": ""}
            ),
            patch.object(arb, "gh_authenticated_login", return_value="Robot"),
        ):
            # Default: the gh account plus the repository owner.
            assert arb.arbiter_github_logins(PR) == {"robot", "acme"}
            assert arb.arbiter_github_logins(None) == {"robot"}
        # Skip modes never ask gh; only the owner remains.
        with (
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": "",
                    "ZEROFACTORY_SKIP_GH_API": "1",
                },
            ),
            patch.object(arb.subprocess, "run") as run,
        ):
            assert arb.arbiter_github_logins(PR) == {"acme"}
            run.assert_not_called()

    def test_gh_authenticated_login_reads_gh_api_user_once(self):
        reply = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Justr0\n", stderr=""
        )
        with (
            patch.dict(
                os.environ, {"ZEROFACTORY_SKIP_GIT": "", "ZEROFACTORY_SKIP_GH_API": ""}
            ),
            patch.object(arb, "_gh_login_cache", {"login": None, "checked_at": 0.0}),
            patch.object(arb.subprocess, "run", return_value=reply) as run,
        ):
            assert arb.gh_authenticated_login(Path(".")) == "justr0"
            assert arb.gh_authenticated_login(Path(".")) == "justr0"
        assert run.call_count == 1
        with (
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
            patch.object(arb, "_gh_login_cache", {"login": None, "checked_at": 0.0}),
            patch.object(arb.subprocess, "run") as run,
        ):
            assert arb.gh_authenticated_login(Path(".")) is None
        run.assert_not_called()


class TestRequestPosting:
    def _post(self, **overrides):
        kwargs = dict(
            pr_url=PR, repo_path=Path("."), body="body", key=_key("t1"), head_sha=HEAD
        )
        kwargs.update(overrides)
        return arb.post_arbitration_request(**kwargs)

    def _env(self):
        return patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "", **ALLOWED_ENV})

    def test_find_request_comment_matches_key_head_and_first_line(self):
        key = _key("t1")
        mine = _convo(10, _request_body(key))
        found = arb.find_request_comment([mine], key=key, head_sha=HEAD)
        assert found["comment_id"] == "issue_10"
        assert (
            arb.find_request_comment([mine], key=key, head_sha=HEAD, authors={ALLOWED})[
                "comment_id"
            ]
            == "issue_10"
        )
        assert (
            arb.find_request_comment([mine], key=_key("t1", HEAD_2), head_sha=HEAD)
            is None
        )
        assert arb.find_request_comment([mine], key=key, head_sha=HEAD_2) is None
        quoted = _convo(11, "FYI:\n" + _request_body(key))
        assert arb.find_request_comment([quoted], key=key, head_sha=HEAD) is None
        # The request may sit on any page of a long thread.
        thread = [_convo(i, "noise") for i in range(150)] + [mine]
        assert arb.find_request_comment(thread, key=key, head_sha=HEAD)[
            "comment_id"
        ] == ("issue_10")

    def test_find_request_comment_honours_the_author_allowlist(self):
        key = _key("t1")
        foreign = _convo(12, _request_body(key), author="stranger")
        assert (
            arb.find_request_comment(
                [foreign], key=key, head_sha=HEAD, authors={ALLOWED}
            )
            is None
        )
        assert (
            arb.find_request_comment(
                [foreign], key=key, head_sha=HEAD, authors={ALLOWED, "stranger"}
            )["comment_id"]
            == "issue_12"
        )

    def test_post_adopts_an_existing_request_comment_instead_of_posting(self):
        key, posted_at = _key("t1"), _NOW - 7200
        existing = _convo(777, _request_body(key), created_at=_iso(posted_at))
        with (
            self._env(),
            patch.object(
                arb, "fetch_pr_conversation_comments", return_value=[existing]
            ) as fetch,
            patch.object(arb, "gh_authenticated_login", return_value=ALLOWED),
            patch.object(arb.subprocess, "run") as run,
        ):
            result = self._post()
        assert result == {
            "comment_id": "issue_777",
            "author": ALLOWED,
            "created_at": posted_at,
            "adopted": True,
        }
        fetch.assert_called_once()
        run.assert_not_called()

    def test_post_adopts_the_dispatchers_own_comment_whatever_the_arbiter_allowlist(
        self,
    ):
        """The request is owned by the account gh posts as. A retry after a
        lost local update must find that comment even when the arbiter
        allowlist names somebody else; a look-alike by a stranger is ignored."""
        key = _key("t1")
        mine = _convo(
            778, _request_body(key), author="dispatcher-bot", created_at=_iso(_NOW - 60)
        )
        foreign = _convo(779, _request_body(key), author=ALLOWED)
        with (
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_SKIP_GIT": "",
                    "ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": ALLOWED,
                },
            ),
            patch.object(arb, "gh_authenticated_login", return_value="Dispatcher-Bot"),
            patch.object(
                arb, "fetch_pr_conversation_comments", return_value=[foreign, mine]
            ) as fetch,
            patch.object(arb.subprocess, "run") as run,
        ):
            result = self._post()
        assert result == {
            "comment_id": "issue_778",
            "author": "dispatcher-bot",
            "created_at": _NOW - 60,
            "adopted": True,
        }
        fetch.assert_called_once()
        run.assert_not_called()

    def test_post_publishes_once_and_returns_the_comment_id(self):
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=f"{PR}#issuecomment-555\n", stderr=""
            )

        with (
            self._env(),
            patch.object(
                arb, "fetch_pr_conversation_comments", return_value=[]
            ) as fetch,
            patch.object(arb.subprocess, "run", side_effect=fake_run) as run,
            patch.object(arb, "gh_authenticated_login", return_value=ALLOWED),
        ):
            result = self._post(body="please decide")
        assert result == {
            "comment_id": "issue_555",
            "author": ALLOWED,
            "created_at": None,
            "adopted": False,
            "timestamp_pending": True,
        }
        # The POST, then the by-id lookup for the comment's own timestamp.
        assert run.call_count == 2
        assert calls[0][:4] == ["gh", "pr", "comment", PR]
        # Reconciled against GitHub before and after the POST.
        # The thread is read before the POST only: a successful POST names
        # its own comment (the cycle tests follow that id).
        assert fetch.call_count == 1
        sent = Path(calls[0][calls[0].index("--body-file") + 1])
        assert not sent.exists()  # temp body file cleaned up

    def test_post_failure_without_a_reconcilable_comment_is_no_live_request(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="gh: network down"
            )

        with (
            self._env(),
            patch.object(arb, "fetch_pr_conversation_comments", return_value=[]),
            patch.object(arb.subprocess, "run", side_effect=fake_run),
            patch.object(arb, "gh_authenticated_login", return_value=ALLOWED),
        ):
            assert self._post() is None

    @pytest.mark.parametrize(
        "outcome",
        [
            subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="timeout"
            ),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            TimeoutError("gh pr comment timed out"),
        ],
    )
    def test_post_that_landed_but_reported_failure_is_reconciled(self, outcome):
        """A POST GitHub accepted followed by a gh error must not become a duplicate."""
        key = _key("t1")
        existing = _convo(900, _request_body(key), created_at=_iso(_NOW - 60))
        if isinstance(outcome, Exception):
            run_patch = patch.object(arb.subprocess, "run", side_effect=outcome)
        else:
            run_patch = patch.object(arb.subprocess, "run", return_value=outcome)
        with (
            self._env(),
            patch.object(
                arb, "fetch_pr_conversation_comments", side_effect=[[], [existing]]
            ),
            run_patch as run,
            patch.object(arb, "gh_authenticated_login", return_value=ALLOWED),
        ):
            result = self._post()
        assert result == {
            "comment_id": "issue_900",
            "author": ALLOWED,
            "created_at": _NOW - 60,
            # Read back after this call's own POST: a first post, not an adoption.
            "adopted": False,
        }
        assert run.call_count == 1

    def test_post_is_skipped_in_skip_mode_without_a_pr_or_without_an_identity(self):
        with patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1", **ALLOWED_ENV}):
            assert self._post() is None
        with self._env():
            assert self._post(pr_url=None) is None
        # The dispatcher's own GitHub account is unknown (gh unavailable, no
        # authenticated login) -> nobody could author or own the comment -> do not post.
        with (
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_SKIP_GIT": "",
                    "ZEROFACTORY_SKIP_GH_API": "1",
                    "ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS": ALLOWED,
                },
            ),
            patch.object(arb, "fetch_pr_conversation_comments") as fetch,
            patch.object(arb.subprocess, "run") as run,
        ):
            assert self._post(pr_url="not-a-pr-url") is None
        fetch.assert_not_called()
        run.assert_not_called()


class TestFixRoundBrief:
    def test_brief_is_the_verdict_body_only_while_the_fix_round_is_open(self):
        verdict = _verdict_body("FIX", "t1", detail="1. fix the race in refresh()")
        state = {"status": arb.STATUS_FIX_REQUESTED, "decision_body": verdict}
        assert arb.fix_round_brief({arb.STATE_KEY: state}) == verdict
        # Once the reviewer answered the fix commit, ordinary routing owns the prompt.
        assert arb.fix_round_brief({arb.STATE_KEY: state, "review_round": 1}) is None
        assert (
            arb.fix_round_brief({arb.STATE_KEY: state, "commit_review_count": 1})
            is None
        )
        assert (
            arb.fix_round_brief({arb.STATE_KEY: {**state, "status": "merge-approved"}})
            is None
        )

    def test_a_recorded_review_round_closes_the_fix_round_for_good(self):
        verdict = _verdict_body("FIX", "t1", detail="1. fix the race in refresh()")
        state = {"status": arb.STATUS_FIX_REQUESTED, "decision_body": verdict}
        meta = {arb.STATE_KEY: dict(state)}

        assert arb.close_fix_round(meta, 1234) is True
        assert meta[arb.STATE_KEY]["fix_round_closed_at"] == 1234
        assert arb.fix_round_brief(meta) is None
        # Already closed, or never a fix round: nothing changes.
        assert arb.close_fix_round(meta, 9999) is False
        assert meta[arb.STATE_KEY]["fix_round_closed_at"] == 1234
        assert arb.close_fix_round({arb.STATE_KEY: {"status": "requested"}}, 1) is False
        assert arb.close_fix_round({}, 1) is False
        # Only a reviewer round ends it: an operator reset of review_round on a
        # round that was never reviewed leaves the brief live (it is still the
        # builder's open pass), but never resurrects a closed one.
        unreviewed = {arb.STATE_KEY: dict(state), "review_round": 1}
        unreviewed.pop("review_round")
        assert arb.fix_round_brief(unreviewed) == verdict
        arb.close_fix_round(unreviewed, 5)
        unreviewed.pop("review_round", None)
        assert arb.fix_round_brief(unreviewed) is None
        assert arb.fix_round_brief({arb.STATE_KEY: {"status": "fix-requested"}}) is None
        assert arb.fix_round_brief({}) is None
        assert arb.fix_round_brief(None) is None

    def test_an_approval_counts_only_from_the_current_head(self):
        """The latest approving review's commit, as ``gh pr view`` reports it
        (an ``oid`` object, or a bare SHA), decides; nothing else is one."""
        on_head = arb.approval_on_head
        late = {"state": "APPROVED", "commit": {"oid": HEAD}}
        assert on_head([{"state": "COMMENTED", "commit": {"oid": HEAD_2}}, late], HEAD)
        assert on_head([{"state": "APPROVED", "commit": HEAD_2}], HEAD_2)
        assert not on_head([late], HEAD_2)
        assert not on_head(
            [late, {"state": "CHANGES_REQUESTED", "commit": HEAD_2}], HEAD_2
        )
        assert not on_head([{"state": "APPROVED"}], HEAD)
        assert not on_head(None, HEAD) and not on_head([], HEAD)


class TestConversationPagination:
    def test_fetch_pr_conversation_comments_walks_every_page(self, tmp_path):
        pages = {
            1: [_convo(i, f"c{i}") for i in range(100)],
            2: [_convo(100 + i, f"c{i}") for i in range(3)],
        }
        seen_pages: list[int] = []

        def fake_run(cmd, **kwargs):
            page = int(cmd[2].rsplit("page=", 1)[1])
            seen_pages.append(page)
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(pages[page]), stderr=""
            )

        with (
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
            patch("dispatcher.github_pr.subprocess.run", side_effect=fake_run),
        ):
            items = fetch_pr_conversation_comments(repo_path=tmp_path, pr_url=PR)
        assert seen_pages == [1, 2]
        assert len(items) == 103
        assert items[-1]["id"] == 102

    def test_fetch_pr_conversation_comments_fails_closed(self, tmp_path):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="rate limited"
            )

        with (
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
            patch("dispatcher.github_pr.subprocess.run", side_effect=fake_run),
        ):
            assert fetch_pr_conversation_comments(repo_path=tmp_path, pr_url=PR) is None
        with patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}):
            assert fetch_pr_conversation_comments(repo_path=tmp_path, pr_url=PR) is None
        with patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}):
            assert (
                fetch_pr_conversation_comments(repo_path=tmp_path, pr_url="not-a-url")
                is None
            )

    @pytest.mark.parametrize("failure", ["timeout", "invalid", "page-limit"])
    def test_incomplete_conversation_is_only_usable_for_mirroring(
        self, tmp_path, failure
    ):
        first_page = [_convo(i, f"c{i}") for i in range(100)]

        def fake_run(cmd, **kwargs):
            if cmd[2].endswith("&page=1"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(first_page), "")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        with (
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
            patch("dispatcher.github_pr._MAX_COMMENT_PAGES", 1 if failure == "page-limit" else 2),
            patch("dispatcher.github_pr.subprocess.run", side_effect=fake_run),
        ):
            assert fetch_pr_conversation_comments(repo_path=tmp_path, pr_url=PR) is None
            assert fetch_pr_conversation_comments(
                repo_path=tmp_path, pr_url=PR, require_complete=False
            ) == first_page

    def test_review_fetch_sees_conversation_comments_beyond_the_first_page(
        self, tmp_path
    ):
        page1 = [_convo(i, "noise", author="zf-reviewer") for i in range(100)]
        page2 = [
            _convo(
                500,
                "[AI:zf-reviewer] [Reviewer Feedback] Round 2: a late comment",
                author="zf-reviewer",
            )
        ]

        def fake_run(cmd, *args, **kwargs):
            if "pulls/" in cmd[2]:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="[]", stderr=""
                )
            page = int(cmd[2].rsplit("page=", 1)[1])
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(page1 if page == 1 else page2),
                stderr="",
            )

        with (
            patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}),
            patch("dispatcher.github_pr.subprocess.run", side_effect=fake_run),
        ):
            comments = fetch_pr_review_comments(repo_path=tmp_path, pr_url=PR)
        assert "issue_500" in {c["comment_id"] for c in comments}


# --------------------------------------------------------------------------------------
# Cycle: real run_dispatch_cycle against SQLite, GitHub boundary stubbed
# --------------------------------------------------------------------------------------

_POST_DEFAULT = object()
_ROUND_2 = _std(
    999,
    "[AI:zf-reviewer] [Reviewer Feedback] Round 2: Still seeing issues on commit.",
    author="zf-reviewer",
)


def _parked_state(task_id: str, **overrides) -> dict:
    """A live request on ``task_id``'s current head, posted ten minutes ago."""
    now = int(time.time())
    state = {
        "status": arb.STATUS_REQUESTED,
        "arbiter": ARBITER,
        "attempts": 1,
        "max_arbitrations": 2,
        "requested_at": now - 600,
        "request_head": HEAD,
        "request_pr_url": PR,
        "request_row_pr_url": PR,
        "request_key": _key(task_id),
        "rounds": 2,
        "comment_id": "issue_1",
    }
    state.update(overrides)
    return state


class TestArbitrationCycle:
    POSTED = {
        "comment_id": "issue_1",
        "author": ALLOWED,
        "created_at": None,
        "adopted": False,
    }

    def _run(
        self,
        db_path: Path,
        comments: list[dict],
        *,
        conversation=None,
        pr_state="OPEN",
        pr_url=PR,
        cycles=1,
        post=_POST_DEFAULT,
        real_post=False,
        login=ALLOWED,
        comment_rc=0,
        git_head=None,
        real_git=False,
        head=HEAD,
        mergeable="MERGEABLE",
        env=None,
        unset=(),
        package=None,
        stop_worker=None,
        remove_worktree=None,
        setup_worktree=None,
        real_checkout=False,
        arbiter_available=True,
        review_decision="CHANGES_REQUESTED",
        reviews=None,
        thread_unknown=False,
        issue_comment_api: list | None = None,
        thread_calls: list | None = None,
        real_review_fetch=False,
        graphql_data: dict | None = None,
        review_api: dict[str, list | None] | None = None,
        review_timeout_page: int | None = None,
        before_view=None,
        before_conversation=None,
        rename_proof: subprocess.CompletedProcess | None = None,
        branch_lookup_fails=False,
    ) -> SimpleNamespace:
        """Drive ``run_dispatch_cycle`` with gh, the GitHub comment fetch and the
        worktree helpers stubbed. ``conversation`` is what the paginated
        conversation fetch returns (default: the raw form of ``comments``);
        ``thread_unknown`` makes that fetch fail (None) instead;
        ``issue_comment_api`` is the sequence of ``(returncode, stdout)`` answers
        the by-id comment lookup (``gh api .../issues/comments/<id>``) gives, one
        per call, the last one repeating; default: the API is unavailable;
        ``thread_calls`` is what the thread reads inside ``post_arbitration_request``
        itself return, in call order (the last repeating; None = unreadable);
        ``git_head`` is the SHA returned by the remote task branch lookup;
        ``reviews`` is the PR's review list as ``gh pr view`` reports it (default:
        one approving review on ``head`` when the decision reads APPROVED, none
        otherwise); ``package`` replaces ``_package_and_open_pr`` (the
        commit/push/reviewer handoff boundary). ``real_checkout`` preserves
        real Git in checkout helpers and defaults setup to the durable add."""
        lock_file = db_path.parent / "dispatcher.lock"
        fake_pr_data = {
            "id": "PR_original",
            "state": pr_state,
            "reviewDecision": review_decision,
            "url": pr_url,
            "mergeable": mergeable,
            "reviews": reviews
            if reviews is not None
            else [{"state": "APPROVED", "commit": {"oid": head}}]
            * (review_decision == "APPROVED"),
        }
        if head is not None:
            fake_pr_data["headRefOid"] = head
        fake_pr_data.update(graphql_data or {})
        review_api = review_api or {"inline": [], "reviews": [], "issues": []}
        gh_calls: list[list[str]] = []
        issue_api = list(issue_comment_api or [])
        arb_reads = list(thread_calls or [])

        def arb_thread(*_args, **_kwargs):
            return arb_reads[0] if len(arb_reads) < 2 else arb_reads.pop(0)

        git_run = subprocess.run

        def fake_subprocess_run(cmd, *args, **kwargs):
            if real_git and cmd[0] == "git":
                return git_run(cmd, *args, **kwargs)
            if "view" in cmd:
                if branch_lookup_fails and cmd[3].startswith("task/"):
                    return subprocess.CompletedProcess(cmd, 1, "", "no pull requests found")
                if before_view is not None:
                    before_view(cmd[3], fake_pr_data)
                return MagicMock(returncode=0, stdout=json.dumps(fake_pr_data))
            gh_calls.append(list(cmd))
            if cmd[:3] == ["gh", "api", "graphql"] and rename_proof is not None:
                return rename_proof
            if cmd[:3] == ["gh", "pr", "merge"] and "--auto" not in cmd:
                fake_pr_data["state"] = "MERGED"
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if real_review_fetch and len(cmd) > 2 and cmd[1] == "api":
                endpoint = str(cmd[2])
                if "/pulls/9/comments" in endpoint:
                    payload = review_api["inline"]
                elif "/pulls/9/reviews" in endpoint:
                    payload = review_api["reviews"]
                    if payload is not None:
                        page = int(endpoint.rsplit("&page=", 1)[1])
                        payload = None if page == review_timeout_page else payload[
                            (page - 1) * 100 : page * 100
                        ]
                elif "/issues/9/comments" in endpoint:
                    payload = review_api["issues"]
                else:
                    payload = []
                if "/pulls/9/" in endpoint or "/issues/9/comments" in endpoint:
                    if payload is None:
                        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                    return MagicMock(returncode=0, stdout=json.dumps(payload))
            if any("issues/comments/" in str(part) for part in cmd):
                rc, out = issue_api.pop(0) if issue_api else (1, "")
                return MagicMock(returncode=rc, stdout=out)
            if git_head is not None and cmd[:2] == ["git", "rev-parse"]:
                if len(cmd) == 3 and cmd[2].startswith("origin/task/"):
                    return MagicMock(returncode=0, stdout=f"{git_head}\n")
            if "comment" in cmd:
                if comment_rc:
                    return subprocess.CompletedProcess(cmd, comment_rc, "", "gh: timeout")
                # `gh pr comment` prints the new comment's URL.
                return MagicMock(returncode=0, stdout=f"{PR}#issuecomment-9001\n")
            # git lookups run against a plain temp dir: not a repository.
            return MagicMock(returncode=1 if cmd and cmd[0] == "git" else 0, stdout="")

        if conversation is None:
            conversation = []
            for c in comments:
                try:
                    cid = int(str(c["comment_id"]).split("_", 1)[1])
                except (KeyError, ValueError, IndexError):
                    cid = len(conversation) + 1
                conversation.append(
                    _convo(
                        cid,
                        c["body"],
                        author=c.get("author") or ALLOWED,
                        created_at=(
                            c["created_at"]
                            if "created_at" in c
                            else _iso(int(time.time()) - 60)
                        ),
                    )
                )

        import dispatcher

        environ = {
            "ZEROFACTORY_SKIP_GIT": "",
            "ZEROFACTORY_MAX_REVIEW_ROUNDS": "2",
            "ZEROFACTORY_REVIEW_CAP_ARBITRATION": "1",
            "ZEROFACTORY_REVIEW_CAP_ARBITER": ARBITER,
            "ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS": "2",
            "ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS": "24",
            **ALLOWED_ENV,
            **(env or {}),
        }
        mock_post = MagicMock(return_value=self.POSTED if post is _POST_DEFAULT else post)

        managed_root = db_path.parent.with_name(f"{db_path.parent.name}-worktrees")

        def fake_remove(workspace_path, _repo_path, **_kwargs):
            if workspace_path and Path(workspace_path).parent == managed_root:
                with suppress(FileNotFoundError):
                    Path(workspace_path).rmdir()
                return True

        thread = None if thread_unknown else list(conversation)

        def read_conversation(**kwargs):
            if before_conversation is not None:
                before_conversation(**kwargs)
            return thread

        post_patch = nullcontext() if real_post else patch.object(arb, "post_arbitration_request", mock_post)
        package_patch = nullcontext() if package is None else patch(
            "dispatcher.scheduler._package_and_open_pr", side_effect=package
        )
        # Synthetic checkouts stub setup and cannot be probed for a Git ref
        # backend. Real checkouts must run the durable engine's binary probes.
        if (db_path.parent / ".git").is_dir():
            scheduler_capability = worktree_capability = nullcontext()
            provision_git = patch.object(
                worktree_provision, "subprocess", SimpleNamespace(**vars(subprocess)),
            )
        else:
            scheduler_capability = patch("dispatcher.scheduler.supports_durable_checkout_add", return_value=True)
            worktree_capability = patch("dispatcher.worktree.supports_durable_checkout_add", return_value=True)
            provision_git = nullcontext()
        checkout_git = merge_git = nullcontext()
        if real_checkout:
            from dispatcher import git_ops, worktree

            real_subprocess = SimpleNamespace(**vars(subprocess))
            checkout_git = patch.object(worktree, "subprocess", real_subprocess)
            merge_git = patch.object(git_ops, "subprocess", real_subprocess)
            if setup_worktree is None:
                setup_worktree = worktree.setup_worktree
        with (
            patch.object(dispatcher, "get_dispatcher_lock_path", return_value=lock_file),
            patch.dict(os.environ, environ),
            patch.object(dispatcher, "resolve_task_repo_path", return_value=db_path.parent),
            ExitStack() as checkout_patches,
            patch("dispatcher.scheduler.subprocess.run", side_effect=fake_subprocess_run),
            (
                nullcontext() if real_review_fetch else patch.object(
                    dispatcher, "fetch_pr_review_comments", return_value=list(comments)
                )
            ),
            patch.object(dispatcher, "fetch_pr_conversation_comments", side_effect=read_conversation),
            patch.object(arb, "fetch_pr_conversation_comments", return_value=thread,
                         side_effect=arb_thread if arb_reads else None),
            patch.object(arb, "gh_authenticated_login", return_value=login if real_post else None),
            patch.object(dispatcher, "stop_task_worker", return_value=True, side_effect=stop_worker),
            patch.object(dispatcher, "_remove_worktree", side_effect=remove_worktree or fake_remove) as mock_remove,
            patch.object(dispatcher, "spawn_agent_worker", return_value=(4242, "sess")) as mock_spawn,
            _mock_review_checkout(db_path.parent, setup_worktree=setup_worktree) as mock_setup,
            patch.object(dispatcher, "_handle_pr_conflict_from_github") as mock_conflict,
            patch.object(arb, "arbiter_profile_available", return_value=arbiter_available),
            post_patch,
            package_patch as pkg,
        ):
            for context in (scheduler_capability, worktree_capability, provision_git, checkout_git, merge_git):
                checkout_patches.enter_context(context)
            for name in unset:
                os.environ.pop(name, None)
            results = [run_dispatch_cycle(db_path) for _ in range(cycles)]

        assert all(r["ok"] for r in results), results
        return SimpleNamespace(
            post=mock_post,
            setup=mock_setup,
            remove=mock_remove,
            spawn=mock_spawn,
            conflict=mock_conflict,
            gh_calls=gh_calls,
            package=pkg,
        )

    @staticmethod
    def _review_progress(rounds: int) -> dict:
        return dict(
            last_reviewed_commit=HEAD,
            review_round=rounds,
            commit_review_count=rounds,
            processed_review_comment_ids=[],
            packaged_by="zf-builder",
        )

    def _seed_reviewer_at_round_1(self, db_path: Path, task_id: str, **metadata):
        meta = self._review_progress(1)
        meta.update(blocked_reason_type="changes-requested")
        meta.update(metadata)
        workspace = str(_managed_workspace(db_path.parent, task_id))
        _seed(db_path, task_id, meta, assignee="zf-reviewer", workspace=workspace)

    def _seed_parked_with_request(
        self, db_path: Path, task_id: str, state=None, *, workspace=None
    ):
        meta = self._review_progress(2)
        meta.update(
            blocked_reason="Review cap reached (2 rounds on commit); delegated",
            blocked_reason_type="human-gate",
            review_cap_reached=True,
        )
        meta[arb.STATE_KEY] = state or _parked_state(task_id)
        _seed(db_path, task_id, meta, workspace=workspace)

    def _assert_still_parked(self, db_path: Path, task_id: str, status: str):
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        meta = json.loads(row["metadata"])
        assert meta["review_cap_arbitration"]["status"] == status
        assert meta["review_round"] == 2
        return meta

    # -- arbitration request --------------------------------------------------------

    @pytest.mark.parametrize(
        ("interruption", "head"),
        [(None, HEAD), (None, None), ("deferred", HEAD), ("superseded", HEAD)],
        ids=["github-head", "git-head-fallback", "deferred", "superseded"],
    )
    def test_cap_posts_one_request_and_parks(self, db_path, interruption, head):
        task_id = "t-cap-arb"
        self._seed_reviewer_at_round_1(db_path, task_id, **_STALE_WORKER_FAILURE)

        if interruption:
            def stop_worker(*_args, **_kwargs):
                if interruption == "deferred":
                    return False
                # An independent writer supersedes the poll during pinned teardown.
                with sqlite3.connect(db_path, timeout=0) as conn:
                    conn.execute(
                        "UPDATE tasks SET title = 'superseded' WHERE id = ?", (task_id,)
                    )
                return True

            interrupted = self._run(
                db_path, [_ROUND_2], conversation=[], stop_worker=stop_worker
            )
            interrupted.post.assert_not_called()
            if interruption == "superseded":
                assert _row(db_path, task_id)["title"] == "superseded"
            meta = _meta(db_path, task_id)
            assert meta["review_round"] == 1
            assert arb.STATE_KEY not in meta
            assert not _activities(db_path, task_id, "review_cap_arbitration_requested")

        posted_at = int(time.time()) - 120
        result = self._run(
            db_path, [_ROUND_2], conversation=[], cycles=3, head=head, git_head=HEAD,
            post={**self.POSTED, "created_at": posted_at},
        )
        fallback = ["git", "rev-parse", f"origin/task/{task_id}"]
        assert result.gh_calls.count(fallback) == (1 if head is None else 0)

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert meta["review_cap_reached"] is True
        assert "Review cap reached (2 rounds on commit" in meta["blocked_reason"]
        assert _row(db_path, task_id)["blocked_reason"] == meta["blocked_reason"]
        assert _activities(db_path, task_id, "blocked") == [(meta["blocked_reason"],)]
        assert ARBITER in meta["blocked_reason"]
        state = meta[arb.STATE_KEY]
        assert state["arbiter"] == ARBITER
        assert (state["attempts"], state["max_arbitrations"]) == (1, 2)
        assert state["request_head"] == HEAD
        assert state["request_key"] == _key(task_id)
        assert state["comment_id"] == "issue_1"
        assert state["posted_by"] == ALLOWED
        assert "adopted" not in state

        # Posted exactly once, idempotent across further cycles.
        assert result.post.call_count == 1
        kwargs = result.post.call_args.kwargs
        assert kwargs["pr_url"] == PR
        assert kwargs["key"] == _key(task_id)
        assert kwargs["head_sha"] == HEAD
        body = kwargs["body"]
        assert body.splitlines()[0] == arb.REQUEST_PREFIX
        assert "Arbitration attempt 1/2." in body
        assert f"HEAD: {HEAD}" in body
        for verdict in arb.VERDICTS:
            assert arb.verdict_line(ARBITER, verdict, _key(task_id), HEAD) in body
        requested = _activities(db_path, task_id, "review_cap_arbitration_requested")
        assert len(requested) == 1
        assert "comment issue_1" in requested[0][0]
        assert any(
            body.splitlines()[0] == arb.REQUEST_PREFIX
            for body in _dispatcher_comments(db_path, task_id)
        )
        result.conflict.assert_not_called()

        if head is None:
            # The Git fallback opens the request but cannot verify a verdict's live head.
            verdict = _std(
                501, _verdict_body("FIX", task_id), created_at=_iso(posted_at + 60)
            )
            self._run(db_path, [verdict], head=None, git_head=HEAD)
            self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
            (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
            assert "live-head-unknown" in ignored[0]

    @pytest.mark.parametrize(
        "outcome", ["no-profile", "spent-budget", "no-login", "failed-post"]
    )
    def test_unavailable_arbitration_leaves_a_plain_human_park(
        self, db_path, caplog, outcome
    ):
        task_id = "t-cap-fallback"
        prior = {}
        if outcome == "spent-budget":
            prior[arb.STATE_KEY] = _parked_state(
                task_id, status=arb.STATUS_ESCALATED, attempts=2, requested_at=int(time.time()) - 48 * 3600,
                request_head=HEAD_2,
            )
        self._seed_reviewer_at_round_1(db_path, task_id, **prior)
        no_receipt = outcome in {"no-login", "failed-post"}
        comment_rc = int(outcome == "failed-post")
        env = {"ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS": "1"} if no_receipt else None
        requested = "review_cap_arbitration_requested"
        with caplog.at_level(logging.WARNING, logger="dispatcher.scheduler"):
            result = self._run(
                db_path, [_ROUND_2], conversation=[] if no_receipt else None, real_post=no_receipt,
                arbiter_available=outcome != "no-profile",
                login=None if outcome == "no-login" else ALLOWED,
                comment_rc=comment_rc, cycles=3, env=env,
            )
        if no_receipt:
            assert any("was not posted" in msg for msg in caplog.messages)
            assert sum("comment" in cmd for cmd in result.gh_calls) == comment_rc
        else:
            result.post.assert_not_called()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        meta = json.loads(row["metadata"])
        assert meta["review_cap_reached"] is True
        assert meta.get(arb.STATE_KEY) == prior.get(arb.STATE_KEY)
        reason = "Review cap reached (2 rounds on commit ab12cd3); escalating to human review."
        assert row["blocked_reason"] == meta["blocked_reason"] == reason
        assert _activities(db_path, task_id, "blocked") == [(reason,)]
        assert not _activities(db_path, task_id, requested)
        if not no_receipt:
            return
        assert arb.STATE_KEY not in meta
        assert not _activities(db_path, task_id, "review_cap_arbitration")
        assert not any(
            arb.REQUEST_PREFIX in body for body in _dispatcher_comments(db_path, task_id)
        )

        feedback = _std(
            1000, "[AI:zf-reviewer] [Reviewer Feedback] Round 3: still open.", author="zf-reviewer",
        )
        retried = self._run(db_path, [feedback], real_post=True, cycles=2, env=env)
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        meta = json.loads(row["metadata"])
        state = meta[arb.STATE_KEY]
        assert state["status"] == arb.STATUS_REQUESTED
        assert state["request_key"] == _key(task_id)
        assert (state["comment_id"], state["attempts"]) == ("issue_9001", 1)
        assert sum("comment" in cmd for cmd in retried.gh_calls) == 1
        assert row["blocked_reason"] == meta["blocked_reason"]
        assert _activities(db_path, task_id, "blocked") == [(reason,), (meta["blocked_reason"],)]
        assert len(_activities(db_path, task_id, requested)) == 1

    def test_rejected_request_audit_rolls_back_park_and_next_cycle_adopts(self, db_path):
        task_id = "t-arb-adopt"
        self._seed_reviewer_at_round_1(db_path, task_id, **_STALE_WORKER_FAILURE)
        initial = dict(_row(db_path, task_id))
        posted_at = int(time.time()) - 120
        with _reject_activity(db_path, "review_cap_arbitration_requested"):
            posted = self._run(db_path, [_ROUND_2], conversation=[], real_post=True)
        assert sum("comment" in cmd for cmd in posted.gh_calls) == 1
        posted.remove.assert_not_called()
        assert dict(_row(db_path, task_id)) == initial
        assert not _activities(db_path, task_id, "blocked")
        assert not _activities(db_path, task_id, "review_cap_reached")
        assert not _task_comments(db_path, task_id)

        existing = _convo(9001, _request_body(_key(task_id)), created_at=_iso(posted_at))
        result = self._run(db_path, [_ROUND_2], conversation=[existing], real_post=True)

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        state = meta[arb.STATE_KEY]
        assert state["comment_id"] == "issue_9001"
        assert state["adopted"] is True
        assert state["requested_at"] == posted_at
        assert state["attempts"] == 1
        assert not any("comment" in cmd for cmd in result.gh_calls)
        assert _row(db_path, task_id)["blocked_reason"] == meta["blocked_reason"]
        assert _activities(db_path, task_id, "blocked") == [(meta["blocked_reason"],)]
        (requested,) = _activities(db_path, task_id, "review_cap_arbitration_requested")
        assert "adopted existing comment" in requested[0]

    # -- verdict routing (findings 1, 2, 6) -------------------------------------------

    @pytest.mark.parametrize(
        "outcome",
        [
            "fix", "stale-head", "empty-thread",
            "unreadable-thread", "not-found", "auth-failure", "row-changed",
        ],
    )
    def test_bound_arbitration_checks_renamed_pr_identity(self, db_path, outcome, request):
        db_path, head = request.getfixturevalue("fix_db") if outcome == "fix" else (db_path, HEAD)
        task_id = "t-arb-renamed"
        renamed_pr = "https://github.com/acme/renamed/pull/9"
        requested_at = int(time.time()) - 30 * 3600
        state = _parked_state(
            task_id, requested_at=requested_at, request_head=head, request_key=_key(task_id, head),
        )
        self._seed_parked_with_request(db_path, task_id, state)
        if outcome == "row-changed":
            with sqlite3.connect(db_path) as conn:
                conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (renamed_pr, task_id))

        def include_node_id(_ref, pr_data):
            pr_data["id"] = "PR_original"

        pr = {"id": "PR_original", "url": renamed_pr}
        repo = {"pullRequest": pr} if outcome != "not-found" else None
        proof = subprocess.CompletedProcess(
            [], int(outcome == "auth-failure"),
            json.dumps({"data": {"repository": repo}}), "",
        )
        verdict = _convo(
            561, _verdict_body("FIX", task_id, head=head), created_at=_iso(requested_at + 60),
        )
        reads = []
        result = self._run(
            db_path, [], pr_url=renamed_pr,
            head=HEAD_2 if outcome == "stale-head" else head,
            conversation=[] if outcome == "empty-thread" else [verdict],
            thread_unknown=outcome == "unreadable-thread",
            before_view=include_node_id,
            before_conversation=lambda **kwargs: reads.append(kwargs["pr_url"]),
            rename_proof=proof,
            real_checkout=outcome == "fix",
        )
        queries = [cmd for cmd in result.gh_calls if cmd[:3] == ["gh", "api", "graphql"]]
        if outcome == "row-changed":
            assert not queries
        else:
            (query,) = queries
            assert "followRenames: true" in query[6]
            assert query[7:] == ["-f", "owner=acme", "-f", "repo=repo", "-F", "number=9"]

        if outcome == "fix":
            assert reads == [renamed_pr]
            result.setup.assert_called_once()
            row = _row(db_path, task_id)
            assert (row["status"], row["assignee"], row["pr_url"]) == ("todo", "zf-builder", PR)
            routed = json.loads(row["metadata"])[arb.STATE_KEY]
            assert (routed["request_pr_url"], routed["request_row_pr_url"]) == (renamed_pr, PR)
            assert routed["decision_comment_id"] == "issue_561"
            return

        result.setup.assert_not_called()
        assert not _activities(db_path, task_id, "review_cap_arbitration")
        if outcome in {"stale-head", "empty-thread"}:
            assert reads == [renamed_pr]
            expired = self._assert_still_parked(db_path, task_id, arb.STATUS_EXPIRED)[arb.STATE_KEY]
            assert "decision" not in expired
            assert len(_activities(db_path, task_id, "review_cap_arbitration_expired")) == 1
            if outcome == "stale-head":
                (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
                assert "live-head-changed" in ignored[0]
        else:
            assert reads == ([renamed_pr] if outcome == "unreadable-thread" else [])
            assert self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)[arb.STATE_KEY] == state
            assert not _activities(db_path, task_id, "review_cap_arbitration_expired")

    @pytest.mark.parametrize("terminal_state", [None, "CLOSED", "MERGED"], ids=["resume", "closed", "merged"])
    def test_discovered_pr_fix_binds_request_head_and_saved_row_independently(self, db_path, terminal_state, request):
        db_path, head = request.getfixturevalue("fix_db") if terminal_state is None else (db_path, HEAD)
        task_id = "t-arb-discovered"
        discovered_pr = PR + "2"
        replacement_row_pr = PR + "3"
        self._seed_reviewer_at_round_1(db_path, task_id, last_reviewed_commit=head)
        def change_saved_row(pr_url):
            with sqlite3.connect(db_path, timeout=0) as conn:
                conn.execute("UPDATE tasks SET pr_url = ? WHERE id = ?", (pr_url, task_id))

        change_saved_row(discovered_pr)
        posted_at = int(time.time()) - 120
        requested = self._run(
            db_path, [_ROUND_2], pr_url=discovered_pr, head=head,
            post={**self.POSTED, "created_at": posted_at},
        )
        requested.post.assert_called_once()
        assert requested.post.call_args.kwargs["pr_url"] == discovered_pr
        parked = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        state = parked[arb.STATE_KEY]
        assert (state["request_pr_url"], state["request_row_pr_url"], state["request_head"]) == (
            discovered_pr, discovered_pr, head,
        )
        # Model an exact request and park already accepted before the branch
        # selector required the discovered PR to match the saved row URL.
        state["request_row_pr_url"] = PR
        parked["review_park_cleanup"]["owner"]["pr_url"] = PR
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET pr_url = ?, metadata = ? WHERE id = ?",
                (PR, json.dumps(parked), task_id),
            )

        verdict = _std(561, _verdict_body("FIX", task_id, head=head))
        wrong_thread = self._run(db_path, [verdict], pr_url=PR, head=head)
        wrong_thread.setup.assert_not_called()
        self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)

        def replace_row_during_thread_read(**kwargs):
            assert kwargs["pr_url"] == discovered_pr
            change_saved_row(replacement_row_pr)

        stale_row = self._run(
            db_path, [verdict], pr_url=discovered_pr, head=head,
            before_conversation=replace_row_during_thread_read,
        )
        stale_row.setup.assert_not_called()
        self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert not _activities(db_path, task_id, "review_cap_arbitration")
        change_saved_row(PR)

        viewed = []

        def advance_head_after_poll(ref, pr_data):
            viewed.append(ref)
            if len(viewed) > 1:
                pr_data["headRefOid"] = HEAD_2

        stale_head = self._run(
            db_path, [verdict], pr_url=discovered_pr, head=head, before_view=advance_head_after_poll,
        )
        assert viewed == [discovered_pr, discovered_pr]
        stale_head.remove.assert_not_called()
        stale_head.setup.assert_not_called()
        state = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)[arb.STATE_KEY]
        assert (state["decision_pr_url"], state["decision_head"]) == (discovered_pr, head)
        assert state["decision_pr_id"] == "PR_original"

        viewed.clear()

        def poll_discovered_pr(ref, pr_data):
            viewed.append(ref)
            # The saved row's PR is closed, but the accepted FIX belongs to
            # the discovered PR, whose advanced head still prevents handoff.
            if ref == discovered_pr:
                pr_data.update(url=discovered_pr, state="OPEN", headRefOid=HEAD_2)

        pending = dict(_row(db_path, task_id))
        unreachable_branch = self._run(
            db_path, [], pr_state="CLOSED", head=head, branch_lookup_fails=True,
            before_view=poll_discovered_pr,
        )
        assert viewed == [discovered_pr]
        unreachable_branch.remove.assert_not_called()
        unreachable_branch.setup.assert_not_called()
        assert dict(_row(db_path, task_id)) == pending
        assert not _activities(db_path, task_id, "closed")

        change_saved_row(replacement_row_pr)
        replaced = self._run(db_path, [], pr_url=discovered_pr, head=head)
        replaced.setup.assert_not_called()
        self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        if terminal_state is not None:
            # The owner now points the row at the accepted PR itself. Neither
            # that edit nor a terminal poll grants ownership of the checkout.
            change_saved_row(discovered_pr)
            workspace = _managed_workspace(db_path.parent, task_id)
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(workspace), task_id),
                )
            before = dict(_row(db_path, task_id))
            for state, node_id in (("OPEN", "PR_original"), (terminal_state, "PR_replacement")):
                rejected = self._run(
                    db_path, [], pr_state=state, pr_url=discovered_pr, head=head,
                    before_view=lambda _ref, data: data.update(id=node_id),
                )
                rejected.setup.assert_not_called()
                rejected.remove.assert_not_called()
                assert dict(_row(db_path, task_id)) == before

            with (
                patch("dispatcher.worktree._remove_terminal_task_checkout") as remove,
                patch("dispatcher.worktree._provisioned_terminal_inventory") as provisioned_inventory,
                patch("dispatcher.scheduler._delete_terminal_pr_branch") as delete_branch,
            ):
                terminal = self._run(
                    db_path, [], pr_state=terminal_state, pr_url=discovered_pr, head=head, cycles=2,
                    before_view=lambda _ref, data: data.update(
                        headRefName=f"task/{task_id}", isCrossRepository=False,
                    ),
                )
            terminal.setup.assert_not_called()
            terminal.remove.assert_not_called()
            remove.assert_not_called()
            provisioned_inventory.assert_not_called()
            delete_branch.assert_not_called()
            row = _row(db_path, task_id)
            assert (row["status"], row["pr_url"], row["workspace_path"], row["blocked_reason"]) == (
                "done", discovered_pr, str(workspace), None,
            )
            assert workspace.is_dir()
            meta = json.loads(row["metadata"])
            assert meta["terminal_pr_cleanup"] is False
            assert "blocked_reason" not in meta
            assert arb.fix_round_brief(meta) is None
            state = meta[arb.STATE_KEY]
            assert state["decision_comment_id"] == "issue_561"
            assert "decision_pr_url" not in state
            assert len(_activities(db_path, task_id, terminal_state.lower())) == 1
            assert len(_activities(db_path, task_id, "review_cap_arbitration")) == 1
            return

        change_saved_row(PR)

        routed = self._run(db_path, [], pr_url=discovered_pr, head=head, real_checkout=True)
        routed.setup.assert_called_once()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert len(_activities(db_path, task_id, "review_cap_arbitration")) == 1
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT pr_url FROM tasks WHERE id = ?", (task_id,)).fetchone() == (PR,)

    def test_accepted_fix_checkpoint_resumes_after_verified_rename(self, fix_db):
        db_path, head = fix_db
        task_id = "t-arb-fix-renamed"
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state)
        verdict = _std(561, _verdict_body("FIX", task_id, head=head))

        def advance_on_recheck(_ref, data):
            if _meta(db_path, task_id)[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED:
                data["headRefOid"] = HEAD_2

        failed = self._run(db_path, [verdict], head=head, before_view=advance_on_recheck)
        failed.remove.assert_not_called()
        failed.setup.assert_not_called()
        checkpoint = dict(_row(db_path, task_id))
        accepted = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        assert accepted[arb.STATE_KEY]["decision_pr_url"] == PR
        assert accepted[arb.STATE_KEY]["decision_pr_id"] == "PR_original"

        for misidentified_state in ("OPEN", "CLOSED"):
            replaced = self._run(
                db_path, [], pr_state=misidentified_state, head=head,
                before_view=lambda _ref, data: data.update(id="PR_replacement"),
            )
            replaced.remove.assert_not_called()
            replaced.setup.assert_not_called()
            assert dict(_row(db_path, task_id)) == checkpoint

        renamed_pr = "https://github.com/acme/renamed/pull/9"
        original_node = {"id": "PR_original", "url": renamed_pr}
        proof = subprocess.CompletedProcess(
            [], 0, json.dumps({"data": {"repository": {"pullRequest": original_node}}}), "",
        )

        views = []

        def wrong_node_on_recheck(ref, data):
            views.append(ref)
            if len(views) > 1:
                data["id"] = "PR_replacement"

        mismatched = self._run(
            db_path, [], pr_url=renamed_pr, head=head, before_view=wrong_node_on_recheck,
            rename_proof=proof, thread_unknown=True,
        )
        assert views == [PR, PR]
        mismatched.remove.assert_not_called()
        mismatched.setup.assert_not_called()
        assert dict(_row(db_path, task_id)) == checkpoint

        resumed = self._run(
            db_path, [], pr_url=renamed_pr, head=head, real_checkout=True,
            before_view=lambda _ref, data: data.update(id="PR_original"),
            rename_proof=proof, thread_unknown=True,
        )
        resumed.setup.assert_called_once()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"], row["pr_url"]) == ("todo", "zf-builder", PR)
        state = json.loads(row["metadata"])[arb.STATE_KEY]
        assert (state["request_pr_url"], state["request_row_pr_url"]) == (PR, PR)
        assert state["decision_comment_id"] == "issue_561"
        assert len(_activities(db_path, task_id, "review_cap_arbitration")) == 1

    @pytest.mark.parametrize("old_request_binding", [False, True])
    def test_legacy_fix_checkpoint_rebinds_only_from_the_accepted_comment(self, fix_db, old_request_binding):
        db_path, head = fix_db
        task_id = "t-arb-legacy-fix"
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state)
        timestamp = _iso(int(time.time()) - 60)
        body = _verdict_body("FIX", task_id, head=head)

        def stale_on_recheck(_ref, pr_data):
            if _meta(db_path, task_id)[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED:
                pr_data["headRefOid"] = HEAD_2

        self._run(
            db_path, [], head=head, conversation=[_convo(561, body, created_at=timestamp)],
            before_view=stale_on_recheck,
        )
        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        state = meta[arb.STATE_KEY]
        del state["decision_pr_id"]
        if old_request_binding:
            del state["request_pr_url"], state["request_row_pr_url"]
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id))
        checkpoint = dict(_row(db_path, task_id))
        audit = _activities(db_path, task_id, "review_cap_arbitration")

        copied = self._run(db_path, [], head=head, conversation=[_convo(562, body, created_at=timestamp)])
        copied.remove.assert_not_called()
        copied.setup.assert_not_called()
        assert dict(_row(db_path, task_id)) == checkpoint

        original = self._run(
            db_path, [], head=head, real_checkout=True, conversation=[_convo(561, body, created_at=timestamp)],
        )
        original.setup.assert_called_once()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"], row["pr_url"]) == ("todo", "zf-builder", PR)
        assert json.loads(row["metadata"])[arb.STATE_KEY]["decision_pr_id"] == "PR_original"
        assert _activities(db_path, task_id, "review_cap_arbitration") == audit

    def test_legacy_cleanup_retirement_keeps_live_arbitration_thread(self, db_path):
        task_id = "t-arb-legacy-cleanup"
        live_pr = PR + "2"
        state = _parked_state(task_id, request_pr_url=live_pr)
        self._seed_parked_with_request(db_path, task_id, state)
        meta = _meta(db_path, task_id)
        meta["pending_review_park_cleanup"] = {"owner": {"pr_url": live_pr, "task": {"pr_url": PR}}}
        _update_task(db_path, task_id, status="blocked", assignee="human", meta=meta)
        viewed = []

        def poll_pr(ref, data):
            viewed.append(ref)
            if ref == PR:
                data.update(url=PR, id="PR_stale", state="CLOSED")

        self._run(db_path, [], pr_url=live_pr, cycles=2, before_view=poll_pr)
        assert viewed == [live_pr, live_pr]
        parked = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert parked[arb.STATE_KEY] == state
        assert parked["terminal_pr_cleanup"] is False
        assert "pending_review_park_cleanup" not in parked
        assert not _activities(db_path, task_id, "review_cap_arbitration_void")

    @pytest.mark.parametrize("outcome", ["expiry", "closed"])
    def test_bound_request_settles_even_when_branch_lookup_would_find_a_new_pr(self, db_path, outcome):
        task_id = "t-arb-reused-branch"
        live_pr = PR + "2"
        state = _parked_state(
            task_id, request_pr_url=live_pr, requested_at=int(time.time()) - 30 * 3600,
        )
        self._seed_parked_with_request(db_path, task_id, state)
        assert "review_park_cleanup" not in _meta(db_path, task_id)
        views = []

        def poll(ref, data):
            views.append(ref)
            if ref == f"task/{task_id}":
                data.update(url=PR + "3", id="PR_new", state="OPEN")

        result = self._run(
            db_path, [], pr_url=live_pr, pr_state="CLOSED" if outcome == "closed" else "OPEN",
            before_view=poll,
        )
        assert views == [live_pr]
        result.setup.assert_not_called()
        result.remove.assert_not_called()
        if outcome == "expiry":
            self._assert_still_parked(db_path, task_id, arb.STATUS_EXPIRED)
            assert len(_activities(db_path, task_id, "review_cap_arbitration_expired")) == 1
        else:
            assert _row(db_path, task_id)["status"] == "done"
            assert len(_activities(db_path, task_id, "closed")) == 1
            assert _meta(db_path, task_id)[arb.STATE_KEY]["void_reason"] == "pr-closed"

    @pytest.mark.parametrize("terminal_state", ["CLOSED", "MERGED"])
    def test_terminal_pending_fix_retires_checkpoint_atomically(self, db_path, terminal_state):
        task_id = "t-terminal-pending-fix"
        self._seed_parked_with_request(db_path, task_id)

        def advance_after_acceptance(_ref, data):
            if _meta(db_path, task_id)[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED:
                data["headRefOid"] = HEAD_2

        self._run(
            db_path, [_std(561, _verdict_body("FIX", task_id))],
            before_view=advance_after_acceptance,
        )
        self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        checkpoint = dict(_row(db_path, task_id))
        action = terminal_state.lower()
        with _reject_activity(db_path, action):
            self._run(db_path, [], pr_state=terminal_state)
        assert dict(_row(db_path, task_id)) == checkpoint

        self._run(db_path, [], pr_state=terminal_state)
        assert _row(db_path, task_id)["status"] == "done"
        meta = _meta(db_path, task_id)
        state = meta[arb.STATE_KEY]
        assert state["fix_round_closed_by"] == f"pr-{action}"
        assert not {"decision_pr_url", "decision_builder", "decision_checkout_source"}.intersection(state)
        assert arb.fix_round_brief(meta) is None
        assert len(_activities(db_path, task_id, action)) == 1

        replacement_pr = PR + "2"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'blocked', pr_url = ? WHERE id = ?",
                (replacement_pr, task_id),
            )
        viewed = []
        self._run(
            db_path, [], pr_url=replacement_pr, branch_lookup_fails=True,
            before_view=lambda ref, _data: viewed.append(ref),
        )
        assert viewed == [replacement_pr]
        assert _row(db_path, task_id)["status"] == "blocked"

    @pytest.mark.parametrize("outcome", ["MERGE", "ESCALATE", "FIX", "expiry"])
    def test_arbitration_poll_continues_while_park_cleanup_is_deferred(self, db_path, outcome, monkeypatch):
        task_id = "t-arb-park-cleanup-deferred"
        self._seed_reviewer_at_round_1(db_path, task_id)
        head = HEAD
        remove_worktree = None
        if outcome == "FIX":
            from dispatcher import worktree

            repo = db_path.parent
            root = _managed_workspace(repo, task_id)
            workspace, sibling = root / "primary", root / "sibling"
            head = self._make_linked_checkout(repo, workspace, task_id)
            _git(repo, "remote", "add", "origin", str(repo))
            subprocess.run(
                ["git", "worktree", "add", "-b", "sibling", str(sibling)],
                cwd=repo, check=True, capture_output=True,
            )
            meta = dict(_meta(db_path, task_id), last_reviewed_commit=head)
            _update_task(
                db_path, task_id, status="blocked", assignee="zf-reviewer", meta=meta, workspace=str(workspace),
            )
            monkeypatch.setattr(worktree, "subprocess", SimpleNamespace(**vars(subprocess)))
            remove_worktree = worktree._remove_worktree
        posted_at = int(time.time()) - (30 * 3600 if outcome == "expiry" else 120)

        def busy(_workspace, _repo, *, park_fence_fd):
            os.fstat(park_fence_fd)
            return False

        parked = self._run(
            db_path, [_ROUND_2], remove_worktree=busy, head=head,
            post={**self.POSTED, "created_at": posted_at},
        )
        parked.remove.assert_called_once()
        initial = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert "review_park_cleanup" in initial

        comments = [] if outcome == "expiry" else [
            _std(561, _verdict_body(outcome, task_id, head=head)),
        ]
        result = self._run(db_path, comments, remove_worktree=busy, head=head)
        result.remove.assert_called_once()
        result.setup.assert_not_called()
        status = {
            "MERGE": arb.STATUS_MERGE_APPROVED,
            "ESCALATE": arb.STATUS_ESCALATED,
            "FIX": arb.STATUS_FIX_REQUESTED,
            "expiry": arb.STATUS_EXPIRED,
        }[outcome]
        meta = self._assert_still_parked(db_path, task_id, status)
        assert meta["review_park_cleanup"] == initial["review_park_cleanup"]
        event = "review_cap_arbitration_expired" if outcome == "expiry" else "review_cap_arbitration"
        assert len(_activities(db_path, task_id, event)) == 1

        if outcome == "FIX":
            resumed = self._run(
                db_path, [], thread_unknown=True, head=head, remove_worktree=remove_worktree,
                real_checkout=True,
            )
            resumed.remove.assert_called_once()
            resumed.setup.assert_called_once()
            row = _row(db_path, task_id)
            assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
            assert "review_park_cleanup" not in json.loads(row["metadata"])
            assert not workspace.exists() and not sibling.exists()
            assert len(_activities(db_path, task_id, event)) == 1

    def test_fix_uses_new_source_without_reviving_lost_forced_park_cleanup(self, db_path, monkeypatch):
        from dispatcher import worktree

        task_id = "t-arb-lost-park-source"
        repo = db_path.parent
        workspace = _managed_workspace(repo, task_id)
        workspace.rmdir()
        head = self._make_linked_checkout(repo, workspace, task_id)
        _git(repo, "remote", "add", "origin", str(repo))
        dirty = workspace / "unpublished"
        dirty.write_text("keep until the checkout is clean")
        self._seed_reviewer_at_round_1(db_path, task_id, last_reviewed_commit=head)
        monkeypatch.setattr(worktree, "subprocess", SimpleNamespace(**vars(subprocess)))
        original = worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id)
        with patch.object(
            worktree, "_terminal_worktree_inventory",
            side_effect=worktree._TerminalInventoryInconclusive(str(workspace), OSError("Git unavailable"), None),
        ):
            parked = self._run(
                db_path, [_ROUND_2], head=head,
                post={**self.POSTED, "created_at": int(time.time()) - 120},
            )
        parked.remove.assert_not_called()
        park = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)["review_park_cleanup"]
        assert park["worktree_capture_lost"] is True

        accepted = self._run(db_path, [_std(561, _verdict_body("FIX", task_id, head=head))], head=head)
        accepted.remove.assert_not_called()
        accepted.setup.assert_not_called()
        assert dirty.read_text() == "keep until the checkout is clean"
        checkpoint = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        assert checkpoint["review_park_cleanup"] == park
        assert checkpoint[arb.STATE_KEY]["decision_checkout_source"] == {
            "workspace": str(workspace), "inventory": original,
        }
        dirty.unlink()

        def setup(*args, **kwargs):
            assert not workspace.exists()
            return worktree.setup_worktree(*args, **kwargs)

        resumed = self._run(
            db_path, [], thread_unknown=True, head=head, setup_worktree=setup, real_checkout=True,
        )
        resumed.remove.assert_not_called()
        resumed.setup.assert_called_once()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert "review_park_cleanup" not in json.loads(row["metadata"])
        assert len(_activities(db_path, task_id, "review_cap_arbitration")) == 1

    @pytest.mark.parametrize("renamed", [False, True])
    def test_legacy_request_requires_exact_posted_comment_to_bind_discovered_pr(self, fix_db, renamed):
        db_path, head = fix_db
        task_id = "t-arb-legacy-request"
        discovered_pr = PR.replace("/repo/", "/renamed/") + "2" if renamed else PR + "2"
        state = _parked_state(
            task_id, posted_by=ALLOWED, request_head=head, request_key=_key(task_id, head),
        )
        del state["request_pr_url"], state["request_row_pr_url"]
        self._seed_parked_with_request(db_path, task_id, state)
        request = _request_body(_key(task_id, head), head)
        posted_at = _iso(state["requested_at"])
        verdict = _convo(
            561, _verdict_body("FIX", task_id, head=head), created_at=_iso(int(time.time()) - 60),
        )
        poll_args = {}
        if renamed:
            original_node = {"id": "PR_original", "url": discovered_pr}
            poll_args = {
                "before_view": lambda _ref, data: data.update(id="PR_original"),
                "rename_proof": subprocess.CompletedProcess(
                    [], 0, json.dumps({"data": {"repository": {"pullRequest": original_node}}}), "",
                ),
            }
            unverified = self._run(
                db_path, [], pr_url=discovered_pr, head=head, before_view=poll_args["before_view"],
                conversation=[_convo(1, request, created_at=posted_at), verdict],
            )
            unverified.setup.assert_not_called()
            unverified.post.assert_not_called()
            assert self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)[arb.STATE_KEY] == state

        copied = self._run(
            db_path, [], pr_url=discovered_pr, head=head,
            conversation=[_convo(2, request, created_at=posted_at), verdict],
            **poll_args,
        )
        copied.setup.assert_not_called()
        copied.post.assert_not_called()
        initial = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)[arb.STATE_KEY]
        assert initial == state

        original = self._run(
            db_path, [], pr_url=discovered_pr, head=head, real_checkout=True,
            conversation=[_convo(1, request, created_at=posted_at), verdict],
            **poll_args,
        )
        if renamed:
            (query,) = [cmd for cmd in original.gh_calls if cmd[:3] == ["gh", "api", "graphql"]]
            assert query[7:] == ["-f", "owner=acme", "-f", "repo=repo", "-F", "number=92"]
        original.setup.assert_called_once()
        original.post.assert_not_called()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        decision = json.loads(row["metadata"])[arb.STATE_KEY]
        assert (decision["request_pr_url"], decision["request_row_pr_url"]) == (discovered_pr, PR)
        assert decision["decision_comment_id"] == "issue_561"

    @pytest.mark.parametrize("past_deadline", [False, True])
    def test_legacy_request_on_advanced_head_binds_before_rejecting_verdict(
        self, db_path, past_deadline,
    ):
        task_id = "t-arb-legacy-stale-head"
        discovered_pr = PR + "2"
        requested_at = int(time.time()) - (30 * 3600 if past_deadline else 600)
        state = _parked_state(task_id, posted_by=ALLOWED, requested_at=requested_at)
        del state["request_pr_url"], state["request_row_pr_url"]
        self._seed_parked_with_request(db_path, task_id, state)
        request = _request_body(_key(task_id))
        verdict = _convo(
            561, _verdict_body("FIX", task_id), created_at=_iso(requested_at + 60),
        )

        copied = self._run(
            db_path, [], pr_url=discovered_pr, head=HEAD_2,
            conversation=[_convo(2, request, created_at=_iso(requested_at)), verdict],
        )
        copied.setup.assert_not_called()
        copied.post.assert_not_called()
        assert self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)[arb.STATE_KEY] == state
        assert not _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert not _activities(db_path, task_id, "review_cap_arbitration_expired")

        original = self._run(
            db_path, [], pr_url=discovered_pr, head=HEAD_2,
            conversation=[_convo(1, request, created_at=_iso(requested_at)), verdict],
        )
        original.setup.assert_not_called()
        original.post.assert_not_called()
        expected = arb.STATUS_EXPIRED if past_deadline else arb.STATUS_REQUESTED
        bound = self._assert_still_parked(db_path, task_id, expected)[arb.STATE_KEY]
        assert (bound["request_pr_url"], bound["request_row_pr_url"]) == (discovered_pr, PR)
        assert "decision" not in bound
        (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert "live-head-changed" in ignored[0]
        assert len(_activities(db_path, task_id, "review_cap_arbitration_expired")) == int(past_deadline)

    @pytest.mark.parametrize(
        "interruption", [None, "head-advanced-after-setup", "checkout-replaced-during-read", "final-write-rejected"],
        ids=["committed", "head-advanced-after-setup", "checkout-replaced-during-read", "final-write-rejected"],
    )
    def test_fix_handoff_only_records_provision_after_head_recheck(
        self, db_path, interruption, monkeypatch,
    ):
        from dispatcher import git_ops, worktree

        task_id = "t-arb-fix-proof"
        repo = db_path.parent
        old_workspace = _managed_workspace(repo, task_id)
        old_workspace.rmdir()
        branch = f"task/{task_id}"
        workspace = str(old_workspace / repo.name)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        head = self._make_linked_checkout(repo, old_workspace, task_id)
        git("remote", "add", "origin", str(repo))
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state, workspace=str(old_workspace))
        meta = dict(_meta(db_path, task_id), last_reviewed_commit=head, terminal_pr_cleanup=False)
        _update_task(
            db_path, task_id, status="blocked", assignee="human", meta=meta, workspace=str(old_workspace),
        )
        verdict = _std(501, _verdict_body("FIX", task_id, head=head))

        # _run stubs GitHub/scheduler subprocesses; checkout removal and setup use real Git.
        real_subprocess = SimpleNamespace(**vars(subprocess))
        monkeypatch.setattr(worktree, "subprocess", real_subprocess)
        monkeypatch.setattr(git_ops, "subprocess", real_subprocess)
        inventory = {}
        checkpoint = None
        moved_checkout = Path(workspace).with_name("moved-original")

        def setup(*args, **kwargs):
            checkout = worktree.setup_worktree(*args, **kwargs)
            assert checkout == workspace
            identity = worktree._terminal_worktree_identity(checkout)
            assert identity is not None and identity["branch"] == f"refs/heads/{branch}"
            inventory[checkout] = identity
            return checkout

        def before_view(ref, data):
            nonlocal checkpoint
            if inventory and ref == PR and checkpoint is None:
                row = _row(db_path, task_id)
                assert (row["status"], row["workspace_path"]) == ("blocked", str(old_workspace))
                assert not _activities(db_path, task_id, "worktree_provisioned")
                checkpoint = dict(row)
                if interruption == "head-advanced-after-setup":
                    data["headRefOid"] = HEAD_2
                if interruption == "checkout-replaced-during-read":
                    for args in (
                        ("worktree", "move", workspace, str(moved_checkout)),
                        ("-C", str(moved_checkout), "checkout", "--detach"),
                        ("worktree", "add", workspace, branch),
                    ):
                        real_subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
                    (Path(workspace) / "new-work").write_text("replacement checkout's unpublished work")

        reject_final_write = interruption == "final-write-rejected"
        with _reject_activity(db_path, "worktree_provisioned") if reject_final_write else nullcontext():
            result = self._run(
                db_path, [verdict], head=head, setup_worktree=setup, before_view=before_view,
            )
        result.setup.assert_called_once()
        assert checkpoint is not None

        if interruption is not None:
            state = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)[arb.STATE_KEY]
            assert state["decision_pr_url"] == PR
            assert dict(_row(db_path, task_id)) == checkpoint
            assert not _activities(db_path, task_id, "worktree_provisioned")
            result.spawn.assert_not_called()
            if interruption == "checkout-replaced-during-read":
                assert moved_checkout.is_dir()
                assert worktree._terminal_worktree_identity(workspace) != inventory[workspace]
                assert (Path(workspace) / "new-work").read_text() == "replacement checkout's unpublished work"
            if not reject_final_write:
                return

            accepted_comments = _task_comments(db_path, task_id)
            accepted_audit = _activities(db_path, task_id, "review_cap_arbitration")
            assert accepted_comments and len(accepted_audit) == 1
            first_inventory = dict(inventory)
            with patch.object(worktree, "_remove_terminal_task_checkout") as remove:
                resumed = self._run(
                    db_path, [], head=head, thread_unknown=True, setup_worktree=setup,
                )
            remove.assert_not_called()
            resumed.setup.assert_called_once()
            assert inventory == first_inventory
            assert _task_comments(db_path, task_id) == accepted_comments
            assert _activities(db_path, task_id, "review_cap_arbitration") == accepted_audit

        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"], row["workspace_path"]) == (
            "todo", "zf-builder", workspace,
        )
        assert row["blocked_reason"] is None
        assert "decision_checkout_source" not in json.loads(row["metadata"])[arb.STATE_KEY]
        proof = _activities(db_path, task_id, "worktree_provisioned")
        assert [json.loads(details) for (details,) in proof] == [inventory]

    @staticmethod
    def _make_linked_checkout(repo: Path, workspace: Path, task_id: str) -> str:
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-b", "main")
        if not worktree_provision.supports_durable_checkout_add(repo):
            pytest.skip("needs durable Git checkout provisioning")
        git(
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "--no-gpg-sign", "-m", "seed",
        )
        git("worktree", "add", "-b", f"task/{task_id}", str(workspace))
        return git("rev-parse", f"task/{task_id}")

    def test_fix_rejects_checkout_replaced_after_initial_preflight_fails(self, db_path, monkeypatch):
        from dispatcher import worktree

        task_id = "t-arb-fix-source-replaced"
        repo = db_path.parent
        workspace = _managed_workspace(repo, task_id)
        workspace.rmdir()
        head = self._make_linked_checkout(repo, workspace, task_id)
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state, workspace=str(workspace))
        monkeypatch.setattr(worktree, "subprocess", SimpleNamespace(**vars(subprocess)))
        original = worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id)
        verdict = _std(561, _verdict_body("FIX", task_id, head=head))

        def fail_preflight(_ref, data):
            accepted = _meta(db_path, task_id)[arb.STATE_KEY]
            if accepted["status"] == arb.STATUS_FIX_REQUESTED:
                assert accepted["decision_checkout_source"] == {
                    "workspace": str(workspace), "inventory": original,
                }
                data["headRefOid"] = HEAD_2

        deferred = self._run(db_path, [verdict], head=head, before_view=fail_preflight)
        deferred.setup.assert_not_called()
        checkpoint = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        subprocess.run(["git", "worktree", "remove", str(workspace)], cwd=repo, check=True)
        subprocess.run(
            ["git", "worktree", "add", str(workspace), f"task/{task_id}"], cwd=repo, check=True,
        )
        replacement = worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id)
        assert replacement and replacement != original

        refused = self._run(db_path, [], head=head, cycles=2, thread_unknown=True)
        refused.setup.assert_not_called()
        refused_meta = _meta(db_path, task_id)
        assert refused_meta.pop("review_fix_checkout_journal")["id"] > 0
        assert refused_meta == checkpoint
        assert worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id) == replacement
        assert len(_activities(db_path, task_id, "review_cap_arbitration")) == 1

        self._run(db_path, [], head=head, pr_state="CLOSED", thread_unknown=True)
        assert _row(db_path, task_id)["status"] == "done"
        assert worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id) == replacement
        assert "decision_checkout_source" not in _meta(db_path, task_id)[arb.STATE_KEY]

    def test_fix_verdict_reopens_one_bounded_round_then_re_review(self, db_path, monkeypatch):
        from dispatcher import git_ops, worktree

        task_id = "t-arb-fix"
        repo = db_path.parent
        workspace = _managed_workspace(repo, task_id) / repo.name
        head = self._make_linked_checkout(repo, workspace, task_id)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("remote", "add", "origin", str(repo))
        # Keep checkout and merge Git real while _run stubs scheduler and GitHub commands.
        real_subprocess = SimpleNamespace(**vars(subprocess))
        monkeypatch.setattr(worktree, "subprocess", real_subprocess)
        monkeypatch.setattr(git_ops, "subprocess", real_subprocess)
        inventory = worktree._terminal_worktree_inventory(str(workspace), repo, None, task_id)
        assert inventory is not None and set(inventory) == {str(workspace)}
        dirty_file = workspace / "uncommitted.txt"
        dirty_file.write_text("uncommitted changes")
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state, workspace=str(workspace))
        verdict = _std(501, _verdict_body("FIX", task_id, head=head))
        initial = dict(_row(db_path, task_id))
        with (
            _reject_activity(db_path, "review_cap_arbitration"),
            patch.object(worktree, "_remove_terminal_task_checkout") as remove,
        ):
            rejected = self._run(db_path, [verdict], head=head)
        remove.assert_not_called()
        rejected.remove.assert_not_called()
        rejected.setup.assert_not_called()
        rejected.spawn.assert_not_called()
        assert dirty_file.read_text() == "uncommitted changes"
        assert dict(_row(db_path, task_id)) == initial
        assert not _task_comments(db_path, task_id)
        assert not _activities(db_path, task_id, "review_cap_arbitration")

        real_remove = worktree._remove_terminal_task_checkout

        def remove_exact_checkout(workspace_path, repo_path, board_slug, owned_task, lock_fd, *, expected_inventory):
            assert (workspace_path, repo_path, owned_task) == (str(workspace), repo, task_id)
            assert expected_inventory == inventory
            os.fstat(lock_fd)
            with sqlite3.connect(db_path) as conn:
                assert conn.execute(
                    "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
                ).fetchone() == (1,)
            if dirty_file.is_file():
                # The checkout fence protects this task without blocking unrelated writers.
                with sqlite3.connect(db_path, timeout=0) as writer:
                    writer.execute(
                        "INSERT INTO tasks (id, title, status, created_at, updated_at) VALUES "
                        "('unrelated', 'Competing write', 'triage', 0, 0)"
                    )

            return real_remove(
                workspace_path, repo_path, board_slug, owned_task, lock_fd,
                expected_inventory=expected_inventory,
            )

        with patch.object(worktree, "_remove_terminal_task_checkout", side_effect=remove_exact_checkout) as remove:
            failed = self._run(db_path, [verdict], head=head)
        remove.assert_called_once()
        assert _row(db_path, "unrelated")["title"] == "Competing write"
        failed.remove.assert_not_called()
        failed.setup.assert_not_called()
        failed.spawn.assert_not_called()
        assert dirty_file.read_text() == "uncommitted changes"
        checkpoint = self._assert_still_parked(db_path, task_id, arb.STATUS_FIX_REQUESTED)
        failed_row = dict(_row(db_path, task_id))
        failed_row.pop("metadata")
        assert failed_row == {key: value for key, value in initial.items() if key != "metadata"}
        pending = checkpoint[arb.STATE_KEY]
        assert (pending["decision_pr_url"], pending["decision_builder"]) == (PR, "zf-builder")
        assert (pending["decision_head"], pending["decision_comment_id"]) == (head, "issue_501")
        assert pending["decision_checkout_source"] == {
            "workspace": str(workspace), "inventory": inventory,
        }
        accepted_comments = _task_comments(db_path, task_id)
        accepted_audit = _activities(db_path, task_id, "review_cap_arbitration")
        assert accepted_comments and len(accepted_audit) == 1

        # Resume the exact clean incarnation even when the verdict thread is unavailable.
        dirty_file.unlink()
        with patch.object(worktree, "_remove_terminal_task_checkout", side_effect=remove_exact_checkout) as remove:
            result = self._run(
                db_path, [], head=head, thread_unknown=True, setup_worktree=worktree.setup_worktree,
            )
        remove.assert_called_once()
        result.remove.assert_not_called()
        assert _task_comments(db_path, task_id) == accepted_comments
        assert _activities(db_path, task_id, "review_cap_arbitration") == accepted_audit
        result.setup.assert_called_once()
        setup_kwargs = result.setup.call_args.kwargs
        assert setup_kwargs["persist"] is False
        assert setup_kwargs["checkout_fence_fd"] == remove.call_args.args[4]
        assert setup_kwargs["review_refresh_owner"]
        assert workspace.is_dir()
        assert not dirty_file.exists()

        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert row["blocked_reason"] is None
        assert row["workspace_path"] == str(workspace)
        assert not _activities(db_path, task_id, "blocked")
        meta = json.loads(row["metadata"])
        # Same reset a human "recover" performs, plus a fresh review budget.
        for key in (
            "review_cap_reached",
            "review_round",
            "commit_review_count",
            "blocked_reason",
            "blocked_reason_type",
        ):
            assert key not in meta, key
        state = meta[arb.STATE_KEY]
        assert state["status"] == arb.STATUS_FIX_REQUESTED
        assert not {"decision_pr_url", "decision_builder", "decision_checkout_source"}.intersection(state)
        assert state["decision"] == "FIX"
        assert state["decision_comment_id"] == "issue_501"
        assert state["decision_head"] == head
        assert "race in refresh()" in state["decision_body"]
        assert state["attempts"] == 1
        assert "issue_501" in meta["processed_review_comment_ids"]
        bodies = _dispatcher_comments(db_path, task_id)
        assert any(
            "Arbitration fix round (1/2)" in b
            and "=== ARBITRATION VERDICT: FIX ===" in b
            and "race in refresh()" in b
            for b in bodies
        )
        (logged,) = _activities(db_path, task_id, "review_cap_arbitration")
        assert "verdict FIX (attempt 1/2)" in logged[0]
        result.post.assert_not_called()
        # The spawn pass runs before verdict polling, so the builder is
        # dispatched by the next cycle, not this one.
        result.spawn.assert_not_called()

        # Next cycle: the builder is spawned for the one bounded fix round,
        # carrying the verdict (and only the verdict) as its brief.
        spawned = self._run(db_path, [], head=head, conversation=[])

        spawned.post.assert_not_called()
        (builder_call,) = spawned.spawn.call_args_list
        assert builder_call.args[4] == "zf-builder"
        brief_meta = json.loads(builder_call.kwargs["metadata"])[arb.STATE_KEY]
        assert brief_meta["status"] == arb.STATUS_FIX_REQUESTED
        assert "race in refresh()" in brief_meta["decision_body"]
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("running", "zf-builder")

        # The builder commits the fix and its worker exits cleanly: the next
        # cycle packages the fix commit (push, PR sync, reviewer handoff) -
        # i.e. re-review is dispatched for the task.
        git(
            "-C", str(workspace), "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "--no-gpg-sign", "-m", "Fix arbitration finding",
        )
        fix_head = git("-C", str(workspace), "rev-parse", "HEAD")
        assert fix_head != head
        _builder_exits(db_path, task_id)
        assert (
            _meta(db_path, task_id)[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED
        )

        pkg_calls, package = _packaged_fix()
        second = self._run(db_path, [], head=head, conversation=[], package=package)

        assert pkg_calls == [task_id]
        second.post.assert_not_called()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-reviewer")
        # The fix commit is reviewed on a fresh budget: no round recorded
        # against it yet, and the request was not re-opened.
        meta = json.loads(row["metadata"])
        assert meta[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED
        assert "review_round" not in meta and "commit_review_count" not in meta

        # Next cycle: the reviewer is dispatched for the fix commit.
        third = self._run(db_path, [], head=fix_head, conversation=[])

        third.post.assert_not_called()
        (review_call,) = third.spawn.call_args_list
        assert review_call.args[4] == "zf-reviewer"
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("running", "zf-reviewer")

        # The reviewer requests changes on the fix commit: round 1 of the fresh
        # budget goes back to the builder the ordinary way. The verdict's round
        # is over, and no operator reset of review_round may revive its brief.
        meta = _meta(db_path, task_id)
        meta.update(blocked_reason_type="changes-requested", blocked_reason="nit")
        _update_task(
            db_path,
            task_id,
            status="blocked",
            assignee="zf-reviewer",
            meta=meta,
            workspace=str(workspace),
        )
        nit = _std(
            601,
            "[AI:zf-reviewer] [Reviewer Feedback] rename the new helper.",
            author="zf-reviewer",
        )

        fourth = self._run(db_path, [nit], head=fix_head, setup_worktree=worktree.setup_worktree)

        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert row["workspace_path"] == str(workspace)
        fourth.setup.assert_called_once()
        assert git("-C", str(workspace), "rev-parse", "HEAD") == fix_head
        meta = json.loads(row["metadata"])
        assert meta["review_round"] == 1
        assert meta[arb.STATE_KEY]["status"] == arb.STATUS_FIX_REQUESTED
        assert meta[arb.STATE_KEY]["fix_round_closed_at"]
        assert arb.fix_round_brief(meta) is None
        reset = {
            k: v
            for k, v in meta.items()
            if k not in ("review_round", "commit_review_count")
        }
        assert arb.fix_round_brief(reset) is None
        fourth.post.assert_not_called()

    @pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
    @pytest.mark.parametrize("reviewer_todo", [False, True], ids=["parked", "requeued"])
    def test_terminal_pr_clears_the_reason_and_unanswered_request(
        self, db_path, pr_state, reviewer_todo
    ):
        task_id = "t-arb-terminal"
        self._seed_parked_with_request(db_path, task_id)
        if reviewer_todo:
            meta = _meta(db_path, task_id)
            meta["reviewer_orphan_recovered"] = True
            _update_task(db_path, task_id, status="todo", assignee="zf-reviewer", meta=meta)

        self._run(db_path, [], pr_state=pr_state)

        row = _row(db_path, task_id)
        meta = json.loads(row["metadata"])
        assert (row["status"], row["blocked_reason"]) == ("done", None)
        assert "blocked_reason" not in meta
        assert len(_activities(db_path, task_id, pr_state.lower())) == 1
        if not reviewer_todo:
            state = meta[arb.STATE_KEY]
            assert state["status"] == arb.STATUS_VOID
            assert state["void_reason"] == f"pr-{pr_state.lower()}"
            assert len(_activities(db_path, task_id, "review_cap_arbitration_void")) == 1
        assert not _activities(db_path, task_id, "blocked")

    def test_escalate_verdict_leaves_task_for_human(self, db_path):
        task_id = "t-arb-escalate"
        self._seed_parked_with_request(db_path, task_id)
        verdict = _std(
            503,
            _verdict_body("ESCALATE", task_id, detail="Spec is ambiguous about auth."),
        )

        result = self._run(db_path, [verdict])

        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        meta = json.loads(row["metadata"])
        assert meta[arb.STATE_KEY]["status"] == arb.STATUS_ESCALATED
        assert "arbiter escalated to human" in meta["blocked_reason"]
        assert "Spec is ambiguous" in meta["blocked_reason"]
        assert row["blocked_reason"] == meta["blocked_reason"]
        assert _activities(db_path, task_id, "blocked") == [(row["blocked_reason"],)]
        result.setup.assert_not_called()

    def test_head_change_after_the_request_ignores_the_verdict(self, db_path):
        """A verdict for head A must not reopen work once the PR moved to head B."""
        task_id = "t-arb-headmoved"
        self._seed_parked_with_request(db_path, task_id)
        verdict = _std(504, _verdict_body("FIX", task_id))

        result = self._run(db_path, [verdict], head=HEAD_2)

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert "decision" not in meta[arb.STATE_KEY]
        result.setup.assert_not_called()
        (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert "live-head-changed" in ignored[0]
        # Logged once, not every cycle.
        self._run(db_path, [], head=HEAD_2)
        assert len(_activities(db_path, task_id, "review_cap_arbitration_ignored")) == 1

    def test_verdict_carried_over_from_an_earlier_request_is_ignored(self, db_path):
        task_id = "t-arb-oldverdict"
        self._seed_parked_with_request(db_path, task_id)
        old_key = _key(task_id, HEAD_2)
        stale = _std(505, _verdict_body("FIX", task_id, key=old_key))

        result = self._run(db_path, [stale])

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert "decision" not in meta[arb.STATE_KEY]
        result.setup.assert_not_called()
        (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert "request-mismatch" in ignored[0]
        assert (
            "issue_505" in meta["processed_review_comment_ids"]
        )  # recorded for visibility only

    @pytest.mark.parametrize(
        "label, body, convo_kwargs, expected",
        [
            (
                "later-line",
                "Verdict below.\n" + _verdict_body("FIX", "t-arb-reject"),
                {},
                "not-a-first-line-verdict",
            ),
            (
                "malformed",
                f"[AI:{ARBITER}] ARBITRATION VERDICT: FIX",
                {},
                "not-a-first-line-verdict",
            ),
            (
                "wrong-role",
                _verdict_body("FIX", "t-arb-reject", role="zf-reviewer"),
                {},
                "wrong-role-tag",
            ),
            (
                "wrong-author",
                _verdict_body("FIX", "t-arb-reject"),
                {"author": "stranger"},
                "wrong-author",
            ),
        ],
    )
    def test_polling_boundary_rejects_untrusted_verdicts(
        self, db_path, label, body, convo_kwargs, expected
    ):
        task_id = "t-arb-reject"
        self._seed_parked_with_request(db_path, task_id)
        raw = _convo(510, body, **convo_kwargs)
        standardized = _std(510, body, author=convo_kwargs.get("author", ALLOWED))

        result = self._run(db_path, [standardized], conversation=[raw])

        self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        result.setup.assert_not_called()
        result.post.assert_not_called()
        (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert expected in ignored[0]

    def test_inline_review_body_never_counts_as_a_verdict(self, db_path):
        """The verdict line inside an inline review comment is the wrong source."""
        task_id = "t-arb-inline"
        self._seed_parked_with_request(db_path, task_id)
        body = _verdict_body("MERGE", task_id)
        inline = _std(511, body, type_="inline_review")
        inline.update(path="dispatcher/x.py", line=3)

        result = self._run(db_path, [inline], conversation=[inline])

        self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        result.setup.assert_not_called()
        # Not a verdict, but still an ordinary recorded review comment.
        assert "issue_511" in _meta(db_path, task_id)["processed_review_comment_ids"]

    # -- parked stays parked (finding 3) ----------------------------------------------

    def test_conflict_while_waiting_stays_parked(self, db_path):
        task_id = "t-arb-conflict"
        self._seed_parked_with_request(db_path, task_id)

        result = self._run(db_path, [], mergeable="CONFLICTING")

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert "conflict_retries" not in meta
        result.conflict.assert_not_called()
        result.setup.assert_not_called()

    @pytest.mark.parametrize("park_type", ["human-gate", "approved", "arbitration"])
    def test_fetcher_identity_dedupes_graphql_rest_and_keeps_distinct_same_text(
        self, tmp_path: Path, park_type: str
    ):
        db_path = tmp_path / "test.db"
        _init_db(db_path)
        task_id = "t-review-identity"
        self._seed_parked_with_request(db_path, task_id)
        review_node = "PRR_kwDOV3R6EM8AAAABa_rTgg"
        issue_nodes = ["IC_kwDO1", "IC_kwDO2"]
        body = "The same feedback text from separate GitHub items."
        graphql_data = {
            "reviews": [
                {
                    "id": review_node,
                    "author": {"login": ALLOWED},
                    "authorAssociation": "OWNER",
                    "body": body,
                    "state": "COMMENTED",
                }
            ],
            "comments": [
                {
                    "id": node_id,
                    "author": {"login": ALLOWED},
                    "authorAssociation": "OWNER",
                    "body": body,
                }
                for node_id in issue_nodes
            ],
        }
        review_api: dict[str, list | None] = {
            "inline": [],
            "reviews": [{}] * 100 + [
                {
                    "id": 6106567554,
                    "node_id": review_node,
                    "user": {"login": ALLOWED},
                    "author_association": "OWNER",
                    "body": body,
                    "state": "COMMENTED",
                }
            ],
            "issues": [
                {
                    "id": 7001 + index,
                    "node_id": node_id,
                    "user": {"login": ALLOWED},
                    "author_association": "OWNER",
                    "body": body,
                }
                for index, node_id in enumerate(issue_nodes)
            ],
        }

        self._run(
            db_path,
            [],
            conversation=[],
            cycles=2,
            real_review_fetch=True,
            graphql_data=graphql_data,
            review_api=review_api,
        )

        recorded = _task_comments(db_path, task_id)
        assert len(recorded) == 3
        assert all(body in comment for comment in recorded)
        processed = set(_meta(db_path, task_id)["processed_review_comment_ids"])
        assert {
            "review_6106567554",
            f"review_{review_node}",
            "issue_7001",
            f"issue_{issue_nodes[0]}",
            "issue_7002",
            f"issue_{issue_nodes[1]}",
        } <= processed

        prior_ids = (
            [f"review_{review_node}", *(f"issue_{node}" for node in issue_nodes)],
            ["review_6106567554", "issue_7001", "issue_7002"],
        )
        all_ids = set().union(*prior_ids)
        confirmed_pairs = {
            "review_6106567554": f"review_{review_node}",
            "issue_7001": f"issue_{issue_nodes[0]}",
            "issue_7002": f"issue_{issue_nodes[1]}",
        }
        new_body = "Please fix the newly reported race in refresh()."
        new_node = "IC_kwDO_new"
        partial_graphql = {
            **graphql_data,
            "comments": [
                {**graphql_data["comments"][0], "id": new_node, "body": new_body},
                *graphql_data["comments"],
            ],
        }
        # Also cover tasks written by the previous version: both IDs are in a
        # flat list, but no associations have been confirmed yet.
        for index, identities in enumerate((*prior_ids, sorted(all_ids))):
            legacy_db = tmp_path / f"legacy-{index}.db"
            _init_db(legacy_db)
            legacy_meta: dict
            if park_type == "arbitration":
                self._seed_parked_with_request(legacy_db, task_id)
                legacy_meta = _meta(legacy_db, task_id)
            else:
                legacy_meta = {"blocked_reason_type": park_type}
                _seed(legacy_db, task_id, legacy_meta)
            legacy_meta["processed_review_comment_ids"] = identities
            _update_task(legacy_db, task_id, status="blocked", assignee="human", meta=legacy_meta)
            with sqlite3.connect(legacy_db) as conn:
                conn.executemany(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, 1)",
                    [(task_id, ALLOWED, body)] * 3,
                )
            # A timeout before overlap, overlap, then a successful but empty REST result.
            polls: list[tuple[dict[str, list | None], set[str]]] = [
                (dict(inline=[], reviews=None, issues=None), set(identities)),
                (review_api, all_ids),
                (dict(inline=[], reviews=[], issues=[]), all_ids),
            ]
            for poll, (rest, expected) in enumerate(polls):
                result = self._run(
                    legacy_db,
                    [],
                    conversation=[],
                    review_decision="",
                    real_review_fetch=True,
                    graphql_data=partial_graphql if poll == 0 and index else graphql_data,
                    review_api=rest,
                )
                result.setup.assert_not_called()
                result.spawn.assert_not_called()
                row = _row(legacy_db, task_id)
                assert (row["status"], row["assignee"]) == ("blocked", "human")
                meta = json.loads(row["metadata"])
                assert set(meta["processed_review_comment_ids"]) == expected
                assert meta.get("review_comment_id_aliases", {}) == (confirmed_pairs if poll else {})
                assert _task_comments(legacy_db, task_id) == [body] * 3

            result = self._run(
                legacy_db,
                [],
                conversation=[],
                review_decision="",
                cycles=2,
                real_review_fetch=True,
                graphql_data=partial_graphql,
                review_api=dict(inline=[], reviews=[], issues=None),
            )
            row = _row(legacy_db, task_id)
            if park_type == "arbitration":
                assert (row["status"], row["assignee"]) == ("blocked", "human")
                result.spawn.assert_not_called()
            else:
                assert (row["status"], row["assignee"]) == ("running", "zf-builder")
                result.spawn.assert_called_once()
            recorded = _task_comments(legacy_db, task_id)
            assert recorded[:-1] == [body] * 3
            assert new_body in recorded[-1]

    @pytest.mark.parametrize("arbitration", [False, True], ids=["ordinary", "arbitration"])
    def test_later_rest_review_timeout_keeps_confirmed_alias(self, db_path, arbitration):
        task_id = "t-review-partial-pages"
        old_body = "Already mirrored feedback."
        new_body = "Please fix the race in refresh()."
        old_review = {
            "id": "PRR_kwDO_old",
            "author": {"login": ALLOWED},
            "authorAssociation": "OWNER",
            "body": old_body,
            "state": "COMMENTED",
        }
        if arbitration:
            self._seed_parked_with_request(db_path, task_id)
        else:
            _seed(db_path, task_id, {"blocked_reason_type": "human-gate"})
        meta = _meta(db_path, task_id)
        meta["processed_review_comment_ids"] = ["review_6106567554"]
        _update_task(db_path, task_id, status="blocked", assignee="human", meta=meta)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, 1)",
                (task_id, ALLOWED, old_body),
            )

        rest_review = {
            "id": 6106567554,
            "node_id": old_review["id"],
            "user": {"login": ALLOWED},
            "author_association": "OWNER",
            "body": old_body,
            "state": "COMMENTED",
        }
        first_poll = self._run(
            db_path,
            [],
            review_decision="",
            real_review_fetch=True,
            graphql_data={"reviews": [old_review]},
            review_api=dict(inline=[], reviews=[rest_review, *([{}] * 99)], issues=[]),
            review_timeout_page=2,
        )
        assert [
            cmd[2].rsplit("&page=", 1)[1]
            for cmd in first_poll.gh_calls
            if cmd[:2] == ["gh", "api"] and "/pulls/9/reviews?" in cmd[2]
        ] == ["1", "2"]
        first_poll.spawn.assert_not_called()
        assert _meta(db_path, task_id).get("review_comment_id_aliases") == {
            "review_6106567554": "review_PRR_kwDO_old",
        }
        assert _task_comments(db_path, task_id) == [old_body]

        result = self._run(
            db_path,
            [],
            review_decision="",
            real_review_fetch=True,
            cycles=2,
            graphql_data={
                "reviews": [{**old_review, "id": "PRR_kwDO_new", "body": new_body}, old_review]
            },
            review_api=dict(inline=[], reviews=None, issues=[]),
        )
        row = _row(db_path, task_id)
        if arbitration:
            assert (row["status"], row["assignee"]) == ("blocked", "human")
            result.spawn.assert_not_called()
        else:
            assert (row["status"], row["assignee"]) == ("running", "zf-builder")
            result.spawn.assert_called_once()
        old_mirror, new_mirror = _task_comments(db_path, task_id)
        assert old_mirror == old_body
        assert new_body in new_mirror

    @pytest.mark.parametrize(
        "status, requested_at_ago",
        [
            (arb.STATUS_MERGE_APPROVED, 600),
            (arb.STATUS_ESCALATED, 600),
            (arb.STATUS_EXPIRED, 30 * 3600),
            (arb.STATUS_VOID, 600),
        ],
    )
    def test_ordinary_comments_after_a_settled_outcome_never_reroute(
        self, db_path, status, requested_at_ago
    ):
        task_id = "t-arb-settled"
        self._seed_parked_with_request(
            db_path,
            task_id,
            _parked_state(
                task_id,
                status=status,
                requested_at=int(time.time()) - requested_at_ago,
                void_reason="arbitration disabled"
                if status == arb.STATUS_VOID
                else None,
            ),
        )
        stale_reason = _meta(db_path, task_id)["blocked_reason"]
        current_reason = "Current human review reason"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET blocked_reason = ? WHERE id = ?",
                (current_reason, task_id),
            )
        follow_ups = [
            _std(
                600 + n,
                f"[AI:zf-reviewer] [Reviewer Feedback] Round {3 + n}: one more thing.",
                author="zf-reviewer",
            )
            for n in range(2)
        ]
        follow_ups.append(dict(follow_ups[0]))

        result = self._run(db_path, follow_ups, conversation=[], cycles=3)

        meta = self._assert_still_parked(db_path, task_id, status)
        assert _row(db_path, task_id)["blocked_reason"] == current_reason
        assert meta["blocked_reason"] == stale_reason
        assert not _activities(db_path, task_id, "blocked")
        assert "issue_600" in meta["processed_review_comment_ids"]
        assert "issue_601" in meta["processed_review_comment_ids"]
        result.post.assert_not_called()
        result.setup.assert_not_called()
        result.conflict.assert_not_called()
        assert (
            len(_activities(db_path, task_id, "review_cap_arbitration_requested")) == 0
        )
        assert len(_activities(db_path, task_id, "changes_requested")) == 0
        recorded = _task_comments(db_path, task_id)
        assert sum("one more thing" in body for body in recorded) == 2

    def test_operator_recovery_lifts_the_park_and_voids_the_request(self, db_path):
        """The recover CLI's reset (cap markers dropped, task handed back to the
        builder) is the one move besides a merged/closed PR that lifts a park."""
        task_id = "t-arb-recovered"
        self._seed_parked_with_request(db_path, task_id)
        meta = _meta(db_path, task_id)
        for key in (
            "review_cap_reached",
            "review_round",
            "commit_review_count",
            "blocked_reason",
            "blocked_reason_type",
        ):
            meta.pop(key, None)
        meta["awaiting_pr"] = True
        _update_task(
            db_path,
            task_id,
            status="running",
            assignee="zf-builder",
            meta=meta,
            workspace=str(_managed_workspace(db_path.parent, task_id)),
        )

        result = self._run(db_path, [], conversation=[], package=lambda *a, **k: True)

        state = _meta(db_path, task_id)[arb.STATE_KEY]
        assert state["status"] == arb.STATUS_VOID
        assert state["void_reason"] == "task-left-park"
        assert len(_activities(db_path, task_id, "review_cap_arbitration_void")) == 1
        result.package.assert_called_once()
        result.post.assert_not_called()

    def test_operator_feedback_hold_keeps_review_cap_parked(self, db_path):
        task_id = "t-arb-human-operator-hold"
        self._seed_parked_with_request(db_path, task_id)
        meta = _meta(db_path, task_id)
        meta["operator_pr_hold"] = True
        meta["operator_pr_hold_feedback"] = True
        _update_task(db_path, task_id, status="blocked", assignee="human", meta=meta)
        verdict = _std(
            525,
            _verdict_body("MERGE", task_id),
            author=ARBITER,
        )

        result = self._run(db_path, [verdict])

        parked = self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert "decision" not in parked[arb.STATE_KEY]
        result.setup.assert_not_called()
        result.spawn.assert_not_called()

    # -- consumption-time guards (finding 5) ------------------------------------------

    def test_disabling_arbitration_while_pending_voids_the_request(self, db_path):
        task_id = "t-arb-disabled"
        self._seed_parked_with_request(db_path, task_id)
        verdict = _std(520, _verdict_body("FIX", task_id))

        result = self._run(
            db_path, [verdict], env={"ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0"}
        )

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_VOID)
        assert meta[arb.STATE_KEY]["void_reason"] == "arbitration disabled"
        assert (
            "arbitration request voided (arbitration disabled)"
            in meta["blocked_reason"]
        )
        assert meta["blocked_reason_type"] == "human-gate"
        assert "decision" not in meta[arb.STATE_KEY]
        result.setup.assert_not_called()
        result.post.assert_not_called()
        (voided,) = _activities(db_path, task_id, "review_cap_arbitration_void")
        assert "stays parked for human review" in voided[0]

    def test_newly_reserved_task_voids_the_request(self, db_path):
        task_id = "t-arb-optout"
        self._seed_parked_with_request(db_path, task_id)
        meta = _meta(db_path, task_id)
        meta["permanently_blocked"] = True
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(meta), task_id),
            )
            conn.commit()
        verdict = _std(521, _verdict_body("MERGE", task_id))

        result = self._run(db_path, [verdict])

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_VOID)
        assert meta[arb.STATE_KEY]["void_reason"] == "task reserved for human review"
        assert "decision" not in meta[arb.STATE_KEY]
        result.setup.assert_not_called()

    def test_reply_after_the_deadline_is_not_applied(self, db_path):
        task_id = "t-arb-late"
        requested_at = int(time.time()) - 30 * 3600
        self._seed_parked_with_request(
            db_path, task_id, _parked_state(task_id, requested_at=requested_at)
        )
        posted_after_deadline = requested_at + 24 * 3600 + 600
        verdict = _std(
            522, _verdict_body("FIX", task_id), created_at=_iso(posted_after_deadline)
        )

        result = self._run(db_path, [verdict])

        meta = self._assert_still_parked(db_path, task_id, arb.STATUS_EXPIRED)
        assert "decision" not in meta[arb.STATE_KEY]
        assert _row(db_path, task_id)["blocked_reason"] == meta["blocked_reason"] == (
            "Review cap reached; arbiter did not answer within 24h; human decision required."
        )
        result.setup.assert_not_called()
        (ignored,) = _activities(db_path, task_id, "review_cap_arbitration_ignored")
        assert "posted-after-deadline" in ignored[0]
        assert len(_activities(db_path, task_id, "review_cap_arbitration_expired")) == 1

    @pytest.mark.parametrize("reject_followup", [False, True], ids=["blocked", "followup"])
    @pytest.mark.parametrize(
        ("status", "audit_suffix", "reason_detail", "verdict"),
        [
            (arb.STATUS_EXPIRED, "_expired", "arbiter did not answer within 24h; human decision required.", None),
            (arb.STATUS_VOID, "_void", "arbitration request voided (arbitration disabled); "
             "human review and merge decision required.", None),
            (arb.STATUS_MERGE_APPROVED, "", "arbiter approved the merge (Ready for a human decision.); "
             "awaiting merge by zf-gatekeeper.", "MERGE"),
            (arb.STATUS_ESCALATED, "", "arbiter escalated to human: Ready for a human decision.", "ESCALATE"),
        ],
        ids=["expiry", "void", "merge", "escalate"],
    )
    def test_arbitration_park_replacement_rolls_back_and_retries(
        self, db_path, caplog, reject_followup, status, audit_suffix, reason_detail, verdict
    ):
        action = "review_cap_arbitration" + audit_suffix
        task_id = "t-arb-retry"
        expiry = status == arb.STATUS_EXPIRED
        unset = ("ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS",) if expiry else ()
        if expiry:
            self._seed_reviewer_at_round_1(db_path, task_id)
            post = {**self.POSTED, "created_at": int(time.time()) - 25 * 3600}
            self._run(db_path, [_ROUND_2], conversation=[], post=post, unset=unset)
        else:
            self._seed_parked_with_request(db_path, task_id)
        initial = _row(db_path, task_id)
        initial_reason = initial["blocked_reason"]
        reason = f"Review cap reached; {reason_detail}"
        assert not expiry or not reason.startswith(initial_reason.rstrip(". "))
        env = {"ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0"} if status == arb.STATUS_VOID else None

        expected_comments = [_std(523, "I can review the follow-up tomorrow.")]
        standard_merge = verdict == "MERGE" and not reject_followup
        if verdict:
            body = _verdict_body(verdict, task_id, detail="Ready for a human decision.")
            expected_comments.append(_std(524, body))
        # Exercise verdicts from either feedback read boundary.
        incoming = expected_comments if standard_merge else expected_comments[:1]
        conversation = [
            _convo(cid, comment["body"], created_at=comment["created_at"])
            for cid, comment in enumerate(expected_comments, 523)
        ]
        poll = dict(conversation=conversation, env=env, unset=unset)
        audit_query = "SELECT action, details FROM task_activity WHERE task_id = ? ORDER BY id"
        with sqlite3.connect(db_path) as conn:
            if not (expiry or standard_merge):
                conn.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'dispatcher', 'blocked', ?, 1)",
                    (task_id, initial_reason),
                )
            initial_audit = conn.execute(audit_query, (task_id,)).fetchall()
        initial_comments = _task_comments(db_path, task_id)
        rejected = action if reject_followup else "blocked"
        with _reject_activity(db_path, rejected), caplog.at_level(logging.INFO):
            self._run(db_path, incoming, **poll)

        assert any("arbitration activity rejected" in msg for msg in caplog.messages)
        assert dict(_row(db_path, task_id)) == dict(initial)
        assert _task_comments(db_path, task_id) == initial_comments
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(audit_query, (task_id,)).fetchall() == initial_audit

        if expiry:
            # No answer triggers the default expiry even before late feedback.
            result = self._run(db_path, [], unset=unset)
            self._assert_still_parked(db_path, task_id, status)
            result.post.assert_not_called()
        self._run(db_path, incoming, cycles=2, **poll)

        meta = self._assert_still_parked(db_path, task_id, status)
        assert _row(db_path, task_id)["blocked_reason"] == meta["blocked_reason"] == reason
        assert meta["blocked_reason_type"] == "human-gate"
        assert sorted(meta["processed_review_comment_ids"]) == sorted([
            *json.loads(initial["metadata"])["processed_review_comment_ids"],
            *(comment["comment_id"] for comment in expected_comments),
        ])
        assert sorted(_task_comments(db_path, task_id)) == sorted([
            *initial_comments,
            *(f"**[GitHub PR Comment]**\n{comment['body']}" for comment in expected_comments),
        ])
        assert len(_activities(db_path, task_id, "review_comment")) == (
            sum(name == "review_comment" for name, _ in initial_audit) + len(expected_comments)
        )
        history = [(details,) for name, details in initial_audit if name == "blocked"]
        assert _activities(db_path, task_id, "blocked") == [*history, (reason,)]
        assert len(_activities(db_path, task_id, action)) == 1
        if expiry or verdict == "MERGE":
            if verdict == "MERGE":
                assert meta[arb.STATE_KEY]["decision_head"] == HEAD
            self._run(db_path, [] if expiry else incoming, pr_state="CLOSED" if expiry else "MERGED")
            final = _row(db_path, task_id)
            assert (final["status"], final["blocked_reason"]) == ("done", None)
            final_meta = json.loads(final["metadata"])
            assert "blocked_reason" not in final_meta
            if verdict == "MERGE":
                assert final_meta[arb.STATE_KEY]["status"] == arb.STATUS_MERGE_APPROVED
            assert _activities(db_path, task_id, "blocked") == [*history, (reason,)]

    def test_request_inside_the_24h_window_is_still_open(self, db_path):
        task_id = "t-arb-open"
        self._seed_parked_with_request(
            db_path, task_id, _parked_state(task_id, requested_at=int(time.time()) - 23 * 3600),
        )

        result = self._run(
            db_path, [], unset=("ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS",)
        )

        self._assert_still_parked(db_path, task_id, arb.STATUS_REQUESTED)
        assert not _activities(db_path, task_id, "review_cap_arbitration_expired")
        result.post.assert_not_called()

    def test_a_corrupt_attempt_counter_does_not_strand_the_task(self, db_path):
        task_id = "t-arb-corrupt"
        self._seed_parked_with_request(db_path, task_id, _parked_state(task_id, attempts="abc"))
        verdict = _std(540, _verdict_body("FIX", task_id))

        self._run(db_path, [verdict])

        settled = _meta(db_path, task_id)[arb.STATE_KEY]
        assert settled["status"] == arb.STATUS_FIX_REQUESTED
        assert settled["decision_comment_id"] == "issue_540"
        (recorded,) = _activities(db_path, task_id, "review_cap_arbitration")
        assert "Arbiter verdict FIX (attempt 0/2)" in recorded[0]

    def test_a_standing_approval_does_not_close_the_unreviewed_fix_round(self, fix_db):
        """A real fix round, consumed from a verdict, with an approval standing
        on the pre-fix head: across the pre-push packaging poll, and on the fix
        commit itself once pushed, the round stays open - no reviewer has seen
        the fix - so the builder's brief survives and nothing is parked for
        merge on that approval."""
        db_path, head = fix_db
        task_id = "t-arb-standing"
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state)
        self._run(
            db_path, [_std(501, _verdict_body("FIX", task_id, head=head))],
            head=head, real_checkout=True,
        )
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        workspace = Path(row["workspace_path"])
        spawned = self._run(db_path, [], head=head, conversation=[])
        spawned.spawn.assert_called_once()
        _git(workspace, "commit", "--allow-empty", "--no-gpg-sign", "-m", "Fix arbitration finding")
        fix_head = _git(workspace, "rev-parse", "HEAD")
        assert fix_head != head
        _builder_exits(db_path, task_id)
        pkg_calls, package = _packaged_fix()

        # Pre-push: the head GitHub reports is the head the approval is on; the
        # fix is still only in the worktree.
        self._run(
            db_path, [], conversation=[], head=head, review_decision="APPROVED", package=package,
        )

        assert pkg_calls == [task_id]
        meta = _meta(db_path, task_id)
        assert arb.fix_round_closed_by(meta) is None
        assert arb.fix_round_brief(meta) == arb.state_of(meta)["decision_body"]
        assert "approved" not in {
            a[0] for a in _activities(db_path, task_id, "pr_poll")
        }
        # Post-push: the fix is the head, the approval still answers the old one.
        _update_task(
            db_path,
            task_id,
            status="blocked",
            assignee="zf-reviewer",
            meta=meta,
            workspace=str(workspace),
        )
        standing = [{"state": "APPROVED", "commit": {"oid": head}}]
        self._run(
            db_path,
            [],
            conversation=[],
            head=fix_head,
            review_decision="APPROVED",
            reviews=standing,
        )
        meta = _meta(db_path, task_id)
        assert arb.fix_round_closed_by(meta) is None
        assert (
            arb.fix_round_brief(meta) and meta.get("blocked_reason_type") != "approved"
        )
        assert _row(db_path, task_id)["status"] == "blocked"  # not routed anywhere
        # The reviewer approves the fix commit: that closes the round.
        self._run(
            db_path,
            [],
            conversation=[],
            head=fix_head,
            review_decision="APPROVED",
            reviews=[{"state": "APPROVED", "commit": {"oid": fix_head}}],
        )
        assert arb.fix_round_closed_by(_meta(db_path, task_id)) == "approval"
        assert arb.fix_round_brief(_meta(db_path, task_id)) is None

    def test_recovery_after_an_approved_fix_round_keeps_the_closed_scope_out(self, fix_db):
        """A fix round the reviewer approved, then an operator recovery: the
        builder's prompt carries the operator's guidance and the reviewer's live
        feedback, and nothing of the closed verdict."""
        from dashboard.models import TaskRecoverRequest
        from dashboard.routes.tasks import recover_task

        db_path, head = fix_db
        task_id = "t-arb-recovered"
        state = _parked_state(task_id, request_head=head, request_key=_key(task_id, head))
        self._seed_parked_with_request(db_path, task_id, state)
        self._run(
            db_path, [_std(501, _verdict_body("FIX", task_id, head=head))],
            head=head, real_checkout=True,
        )
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        workspace = Path(row["workspace_path"])
        spawned = self._run(db_path, [], head=head, conversation=[])
        spawned.spawn.assert_called_once()
        _git(
            workspace, "commit", "--allow-empty", "--no-gpg-sign",
            "-m", "Fix arbitration finding",
        )
        fix_head = _git(workspace, "rev-parse", "HEAD")
        assert fix_head != head
        _builder_exits(db_path, task_id)
        pkg_calls, package = _packaged_fix()
        self._run(db_path, [], head=head, conversation=[], package=package)
        assert pkg_calls == [task_id]

        # After the reviewer exits, a GitHub reviewer approves the fix head.
        spawned = self._run(db_path, [], head=fix_head, conversation=[])
        spawned.spawn.assert_called_once()
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("running", "zf-reviewer")
        reap_mock_worker(db_path, task_id, int(time.time()))
        self._run(
            db_path, [], head=fix_head, conversation=[], review_decision="APPROVED",
        )
        row = _row(db_path, task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        assert arb.fix_round_closed_by(_meta(db_path, task_id)) == "approval"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'zf-reviewer', ?, ?)",
                (
                    task_id,
                    "[AI:zf-reviewer] [Reviewer Feedback] Rename the retry helper.",
                    _NOW,
                ),
            )
        with patch.dict(
            os.environ,
            {"ZEROFACTORY_DB": str(db_path), "ZEROFACTORY_SKIP_DISPATCHER": "1"},
        ):
            recover_task(
                task_id,
                TaskRecoverRequest(guidance="Keep the lock-free read.", actor="human"),
            )

        assert _row(db_path, task_id)["status"] == "todo"
        prompt = _builder_prompt(db_path, task_id, str(workspace))
        assert "Keep the lock-free read." in prompt
        assert "Rename the retry helper." in prompt
        assert "ARBITRATION VERDICT" not in prompt
        assert "race in refresh()" not in prompt


# --------------------------------------------------------------------------------------
# Cycle: what a poll does with a parked task
# --------------------------------------------------------------------------------------

_CYCLE = TestArbitrationCycle()

_PARKED = "t-park"
# Times here follow the clock the cycle runs on, not _NOW: a verdict dated in
# the future is ignored as such.
_POSTED_AT = int(time.time()) - 1800
# The request's earlier copy for the same attempt key: same key and head, posted
# two hours before the comment this cycle's own POST names.
_OLDER_AT = _POSTED_AT - 7200


def _tag(db_path: Path, task_id: str, tags: str) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE tasks SET tags = ? WHERE id = ?", (tags, task_id))


_TWO_DAYS_AGO = int(time.time()) - 48 * 3600
_OPEN_FIX_ROUND = dict(
    status=arb.STATUS_FIX_REQUESTED,
    decision=arb.VERDICT_FIX,
    decision_body="1. race in refresh()",
    decision_comment_id="issue_501",
)
# kind: (assignee, park code or None, at the review cap, arbitration-state
# overrides, extra metadata). A fix-round seed also gets the FIX handoff note.
_SEEDS = {
    # The reviewer approved the fix commit of an arbitration FIX round through the
    # CLI (``block --reason 'approved'``): parked, round still open.
    "cli-approved": ("human", "approved", False, _OPEN_FIX_ROUND, None),
    # ...or approved on the PR while the reviewer worker still holds the task.
    "pr-approved": ("zf-reviewer", None, False, _OPEN_FIX_ROUND, None),
    # A review-cap park: plain (arbitration off, spent or unavailable) ...
    "cap": ("human", "human-gate", True, None, None),
    # ... or waiting on a live request, fresh or long past its deadline.
    "request": ("human", "human-gate", True, {}, None),
    "request-old": ("human", "human-gate", True, {"requested_at": _TWO_DAYS_AGO}, None),
    # The cap recurring on a head whose earlier attempt ended in FIX.
    "fix-closed": (
        "zf-reviewer",
        "changes-requested",
        False,
        {**_OPEN_FIX_ROUND, "fix_round_closed_at": _NOW - 1800},
        {"review_round": 1, "commit_review_count": 1},
    ),
    # A human HOLD that is not a review-cap park, and a stuck worker.
    "hold": ("human", "human-gate", False, None, None),
    "stuck": ("human", "stuck", False, None, None),
}


def _seed_park(
    db_path: Path, task_id: str, kind: str, state_over: dict | None = None
) -> None:
    """A task parked ``blocked`` as ``kind`` describes it (see ``_SEEDS``);
    ``state_over`` amends its arbitration state."""
    assignee, park_type, at_cap, state, extra = _SEEDS[kind]
    meta: dict = {
        "last_reviewed_commit": HEAD,
        "processed_review_comment_ids": [],
        "packaged_by": "zf-builder",
    }
    if at_cap:
        meta.update(
            review_cap_reached=True,
            review_round=2,
            commit_review_count=2,
            blocked_reason="Review cap reached (2 rounds on commit)",
        )
    if park_type:
        meta["blocked_reason_type"] = park_type
    meta.update(extra or {})
    if state is not None:
        meta[arb.STATE_KEY] = state = _parked_state(
            task_id, **{**state, **(state_over or {})}
        )
    _seed(
        db_path,
        task_id,
        meta,
        assignee=assignee,
        workspace=str(_managed_workspace(db_path.parent, task_id)),
    )
    if state and state.get("decision") == arb.VERDICT_FIX:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) "
                "VALUES (?, 'zf-dispatcher', ?, ?)",
                (
                    task_id,
                    "[AI:zf-dispatcher] Arbitration fix round (1/2): the arbiter's "
                    "verdict below defines the scope of this round.\n\n"
                    "=== ARBITRATION VERDICT: FIX ===\n"
                    f"{state['decision_body']}",
                    _NOW,
                ),
            )


def _older_request_copy(**overrides) -> dict:
    return _convo(
        8999,
        _request_body(_key(_PARKED)),
        **{"created_at": _iso(_OLDER_AT), **overrides},
    )


_OLDER_DATED = _older_request_copy()
_OLDER_UNDATED = _older_request_copy(created_at="")
_ARB_OFF = {"ZEROFACTORY_REVIEW_CAP_ARBITRATION": "0"}
# The dispatcher's request and a recorded verdict: the protocol's own comments on
# the PR, never feedback about the change.
_PROTOCOL = [
    _std(1, _request_body(_key(_PARKED)), type_="issue_comment"),
    _std(2, _verdict_body("FIX", _PARKED), type_="issue_comment"),
]
_OWN_REQUEST = _std(1, _request_body(_key(_PARKED)))
# A genuine review that happens to open with the verdict words.
_BUG_IN_VERDICT = _std(
    77,
    "Bug in ARBITRATION VERDICT: a fresh request can inherit the previous "
    "deadline. The state must keep the comment id the POST returned.",
)
# Fresh reviewer feedback, and a plain PR comment a person left.
_FEEDBACK = _std(900, "Still racy: two dispatch cycles overlap in refresh().")
_FEEDBACK["state"] = "CHANGES_REQUESTED"
_NOTE = _std(901, "Rebased main this morning; the conflict is expected.")

# (park kind, reviewDecision, mergeable, PR comments (None: thread unreadable),
#  automerge, outcome). "-off" outcomes run with arbitration disabled.
_POLLS = [
    ("cli-approved", "CHANGES_REQUESTED", "MERGEABLE", [], False, "held"),
    ("cli-approved", "CHANGES_REQUESTED", "CONFLICTING", [], False, "held"),
    ("cli-approved", "APPROVED", "MERGEABLE", [], True, "merged"),
    ("cli-approved", "APPROVED", "CONFLICTING", [], True, "held"),
    ("cli-approved", "CHANGES_REQUESTED", "MERGEABLE", [_FEEDBACK], False, "builder"),
    ("pr-approved", "APPROVED", "MERGEABLE", [], False, "held"),
    ("pr-approved", "APPROVED", "CONFLICTING", [], False, "held"),
    ("pr-approved", "CHANGES_REQUESTED", "CONFLICTING", [], False, "conflict"),
    ("cap", "CHANGES_REQUESTED", "MERGEABLE", [], False, "held"),
    ("cap", "APPROVED", "MERGEABLE", [], True, "held"),
    ("cap", "APPROVED", "MERGEABLE", [], True, "held-off"),
    ("cap", "CHANGES_REQUESTED", "CONFLICTING", [_NOTE], False, "conflict"),
    ("cap", "CHANGES_REQUESTED", "MERGEABLE", [_FEEDBACK], False, "arb"),
    ("cap", "CHANGES_REQUESTED", "MERGEABLE", [_FEEDBACK], False, "repark"),
    ("cap", "CHANGES_REQUESTED", "CONFLICTING", _PROTOCOL, False, "held"),
    ("cap", "CHANGES_REQUESTED", "MERGEABLE", [_BUG_IN_VERDICT], False, "arb"),
    ("request", "CHANGES_REQUESTED", "MERGEABLE", [], False, "held"),
    ("request", "CHANGES_REQUESTED", "MERGEABLE", [_OWN_REQUEST], False, "held"),
    ("request", "CHANGES_REQUESTED", "MERGEABLE", [_BUG_IN_VERDICT], False, "held"),
    ("request-old", "CHANGES_REQUESTED", "MERGEABLE", None, False, "held"),
    ("hold", "CHANGES_REQUESTED", "MERGEABLE", [_FEEDBACK], False, "builder"),
    ("stuck", "CHANGES_REQUESTED", "MERGEABLE", [], False, "held"),
    ("stuck", "CHANGES_REQUESTED", "MERGEABLE", [_FEEDBACK], False, "builder"),
]


def _builder_prompt(db_path: Path, task_id: str, workspace: str) -> str:
    """The real builder prompt for the task as it stands in ``db_path``."""
    import dispatcher
    from dispatcher.worker_spawner import spawn_agent_worker

    prompts = []

    def capture_prompt(argv, *, stdin, **_kwargs):
        assert argv[argv.index("--query-file") + 1] == "-"
        prompts.append(stdin.read().decode())
        return mock_popen.return_value

    with (
        patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
        mock_native_worker(db_path) as mock_popen,
    ):
        mock_popen.side_effect = capture_prompt
        spawn_agent_worker(
            task_id=task_id,
            title="Fix Task",
            description="desc",
            priority="P1",
            assignee="zf-builder",
            workspace_path=workspace,
            branch_name=f"task/{task_id}",
            metadata=json.dumps({}),
            db_path=db_path,
        )
    mock_popen.assert_called_once()
    return prompts[0]


@pytest.mark.parametrize(
    ("kind", "decision", "mergeable", "comments", "automerge", "outcome"), _POLLS
)
def test_a_park_holds_until_new_feedback_arrives(
    db_path, kind, decision, mergeable, comments, automerge, outcome
):
    """C2-C4, B1/B2, D2, E2: what a poll does with a parked task is decided by the
    PR state, GitHub's decision and whether new feedback arrived - not by which
    signal parked it. A quiet poll holds every decision-wait park: no builder, no
    merge, no conflict routing, nothing expired. A reviewer's approval closes an
    arbitration fix round before anything else can route, so no path hands the
    closed verdict back to a builder's brief. New feedback - a review, a plain
    note, a bug report that merely opens with the verdict words - ends the hold."""
    _seed_park(db_path, _PARKED, kind)
    workspace = _row(db_path, _PARKED)["workspace_path"]
    checkout_options = {}
    if outcome == "builder":
        from dispatcher import worktree

        # Feedback can be recorded without Git, but publishing the queued
        # builder requires proof of a real, refreshed managed worktree.
        repo = db_path.parent
        checkout = Path(workspace) / repo.name
        head = _CYCLE._make_linked_checkout(repo, checkout, _PARKED)
        subprocess.run(["git", "remote", "add", "origin", str(repo)], cwd=repo, check=True)
        workspace = str(checkout)
        meta = dict(_meta(db_path, _PARKED), last_reviewed_commit=head)
        _update_task(db_path, _PARKED, status="blocked", assignee=_SEEDS[kind][0], meta=meta, workspace=workspace)
        checkout_options = {
            "head": head,
            "real_git": True,
            "reviews": [{"state": "CHANGES_REQUESTED", "commit": {"oid": head}}],
            "setup_worktree": worktree.setup_worktree,
        }
    if automerge:
        _tag(db_path, _PARKED, '["automerge"]')

    # A hold must survive being polled again; a route is settled in one cycle.
    result = _CYCLE._run(
        db_path,
        comments or [],
        review_decision=decision,
        mergeable=mergeable,
        env=_ARB_OFF if outcome in ("held-off", "repark") else None,
        thread_unknown=comments is None,
        cycles=2 if outcome.startswith("held") else 1,
        **checkout_options,
    )

    row = _row(db_path, _PARKED)
    meta = json.loads(row["metadata"])
    state = meta.get(arb.STATE_KEY, {})
    merge_targets = [cmd[3] for cmd in result.gh_calls if cmd[:3] == ["gh", "pr", "merge"]]
    assert merge_targets == ([PR] if outcome == "merged" else [])
    assert result.conflict.call_count == (1 if outcome == "conflict" else 0)
    # The fix round's handoff note stays on the task as history; nothing else
    # is new unless the poll copied feedback there.
    copies = _task_comments(db_path, _PARKED)
    if outcome in ("builder", "arb", "repark"):
        assert any(comments[0]["body"] in body for body in copies)
    elif not kind.startswith("request"):
        # A live request's poll records new comments for visibility only.
        assert len(copies) == (1 if kind in ("cli-approved", "pr-approved") else 0)

    if outcome == "builder":
        # ... and routed as a new round. The re-queued builder is asked to do
        # that work - not the verdict the reviewer already answered.
        assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
        assert row["workspace_path"] == workspace
        result.setup.assert_called_once()
        assert meta["review_round"] == 1
        prompt = _builder_prompt(db_path, _PARKED, workspace)
        assert "PULL REQUEST REVIEW COMMENTS TO ADDRESS" in prompt
        assert comments[0]["body"] in prompt
        assert "ARBITRATION VERDICT" not in prompt
        assert "Arbitration fix round" not in prompt
        return
    if outcome == "merged":
        assert row["status"] == "done"
        result.remove.assert_not_called()
        assert Path(workspace).is_dir()
        return
    if outcome == "arb":
        assert result.post.call_count == 1
        assert state["status"] == arb.STATUS_REQUESTED and state["attempts"] == 1
    if outcome in ("arb", "repark"):
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        assert meta["review_cap_reached"] is True
        assert (meta["review_round"], meta["commit_review_count"]) == (3, 3)
        return

    # Held, or routed to the conflict flow: still parked, nothing spawned.
    assert row["status"] == "blocked"
    assert row["assignee"] == (
        "human" if outcome.startswith("held") else _SEEDS[kind][0]
    )
    result.spawn.assert_not_called()
    result.setup.assert_not_called()
    if outcome == "conflict":
        return
    if kind in ("cli-approved", "pr-approved"):
        # The approval closed the round before anything could route on it, and
        # the conflicting PR neither requeued a builder nor merged.
        assert (
            state["fix_round_closed_at"] and state["fix_round_closed_by"] == "approval"
        )
        assert arb.fix_round_brief(meta) is None
        assert "review_round" not in meta and "commit_review_count" not in meta
        assert not _activities(db_path, _PARKED, "changes_requested")
        assert len(_activities(db_path, _PARKED, "approved")) == (kind == "pr-approved")
    if at_cap := _SEEDS[kind][2]:
        assert meta["review_cap_reached"] is True
        assert (meta["review_round"], meta["commit_review_count"]) == (2, 2)
        assert "conflict_retries" not in meta
        result.post.assert_not_called()
    if kind.startswith("request"):
        # A live request is neither expired nor voided on a poll that could not
        # read the thread; its own comment is not an ignored verdict, and neither
        # is a review that merely opens with the verdict words.
        assert state["status"] == arb.STATUS_REQUESTED
        for action in ("ignored", "expired", "void"):
            assert not _activities(db_path, _PARKED, f"review_cap_arbitration_{action}")


@pytest.mark.parametrize("kind", ["cap", "request"], ids=["at-cap", "awaiting-verdict"])
def test_a_park_with_its_parents_done_still_holds(tmp_path, kind):
    """A blocked child whose blocking parent has completed goes back to todo -
    unless it is parked on arbitration: that waits on a decision, and the poll
    over it must not lift the park through its parents either."""
    db_path = tmp_path / "test.db"
    _init_db(db_path)
    parent, child = "t-parent", "t-arb-parked"
    _seed(db_path, parent, {}, assignee="zf-builder")
    _update_task(db_path, parent, status="done", assignee="zf-builder", meta={})
    _seed_park(db_path, child, kind)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) VALUES (?, ?, 'blocks', ?)",
            (parent, child, _NOW),
        )

    _CYCLE._run(db_path, [])

    row = _row(db_path, child)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    assert not _activities(db_path, child, "unblock")


def _post_request(db_path: Path, comments: list[dict], thread: list[dict], **run):
    """Two cycles from a review-cap park that make the dispatcher post a request
    (``real_post``); the state they leave behind."""
    _CYCLE._run(db_path, comments, conversation=thread, real_post=True, cycles=2, **run)
    return _meta(db_path, _PARKED)[arb.STATE_KEY]


@pytest.mark.parametrize(
    ("posted_at", "adopted"),
    [
        (_POSTED_AT, False),  # posted: its own comment, by id
        (_POSTED_AT, True),  # adopted copy, verified by id on the next poll
        (None, True),  # adopted undated, GitHub not answering
        (None, False),  # posted with GitHub not answering
    ],
    ids=["posted", "adopted", "adopted-unverified", "posted-unverified"],
)
def test_the_deadline_follows_the_comment_the_post_named(tmp_path, posted_at, adopted):
    """A4, D1: an attempt key identifies the logical request, not the GitHub
    comment. A successful POST names its own comment and the deadline is bound
    to that id's GitHub timestamp even when a list readback exposes an older
    same-key copy; only a lost local state adopts that copy. Either way, with
    no verified time a verdict is not consumed, the deadline does not run and
    nothing is posted twice, until the poll reads the timestamp back."""
    db_path = tmp_path / "test.db"
    _init_db(db_path)
    _seed_park(db_path, _PARKED, "cap")
    key = _key(_PARKED)
    older = _OLDER_UNDATED if adopted else _OLDER_DATED
    thread = [
        older,
        # A verdict waiting to be read.
        _convo(2, _verdict_body("FIX", _PARKED), created_at=_iso(_POSTED_AT + 60)),
    ]
    # The review that hits the cap is what makes the cycle post the request. The
    # thread reads inside the posting: an unreadable one before the POST, or the
    # older copy before and after it.
    result = _CYCLE._run(
        db_path,
        [_FEEDBACK, _std(8999, _request_body(key))],
        conversation=thread,
        real_post=True,
        cycles=2,
        thread_calls=[[older]] if adopted else [None, [older]],
        issue_comment_api=[(0, _iso(_POSTED_AT))] if posted_at else [],
    )

    state = _meta(db_path, _PARKED)[arb.STATE_KEY]
    assert state["request_key"] == key and state["attempts"] == 1
    assert state["comment_id"] == ("issue_8999" if adopted else "issue_9001")
    assert bool(state.get("adopted")) == adopted
    # One request on the PR, however it got there: nothing is posted twice.
    assert sum("comment" in cmd for cmd in result.gh_calls) == (0 if adopted else 1)
    if posted_at is None:
        assert state["status"] == arb.STATUS_REQUESTED
        assert state["requested_at"] == 0 and state["timestamp_pending"]
    else:
        assert state["requested_at"] == posted_at
        assert not state.get("timestamp_pending")
        # Time verified: the second cycle consumed the verdict that was waiting.
        assert state["status"] == arb.STATUS_FIX_REQUESTED


@pytest.mark.parametrize(
    ("prior", "attempt"),
    [(1, 2), (-1, 1), ("abc", 1), (None, 1)],
    ids=["second", "negative", "nonnumeric", "null"],
)
def test_a_second_attempt_on_the_same_head_is_a_new_request(tmp_path, prior, attempt):
    """The cap recurs on a head that was already arbitrated: the next attempt is
    a new request - the earlier request, right there in a readable thread, is
    not adopted for it and its verdict does not apply. An unreadable attempt
    counter still mints a request, for attempt 1 (never one keyed on nonsense)."""
    db_path = tmp_path / "test.db"
    _init_db(db_path)
    _seed_park(db_path, _PARKED, "fix-closed", state_over={"attempts": prior})
    old = [_convo(501, _verdict_body("FIX", _PARKED), created_at=_iso(_OLDER_AT + 60))]
    if attempt == 2:
        old.insert(
            0, _convo(1, _request_body(_key(_PARKED)), created_at=_iso(_OLDER_AT))
        )
    state = _post_request(
        db_path,
        [_ROUND_2, _std(1, _request_body(_key(_PARKED)))],
        old,
        thread_calls=[old],
        issue_comment_api=[(0, _iso(_POSTED_AT))],
    )

    assert state["attempts"] == attempt
    assert state["request_key"] == _key(_PARKED, HEAD, attempt=attempt)
    assert state["comment_id"] == "issue_9001" and state["requested_at"] == _POSTED_AT
    assert "adopted" not in state and "decision" not in state
    # Exactly the new request was copied onto the task, no other attempt's.
    on_task = _dispatcher_comments(db_path, _PARKED)
    copied = [
        key
        for key in (_key(_PARKED), _key(_PARKED, HEAD, attempt=2))
        if any(f"REQUEST: {key}" in c for c in on_task)
    ]
    assert copied == [state["request_key"]]
