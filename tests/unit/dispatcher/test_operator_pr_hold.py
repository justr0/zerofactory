"""Board Move/Recover through the real dispatcher, SQLite and disposable Git."""

import json
import os
import sqlite3
import subprocess
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import dispatcher
import native_broker_registry
from dispatcher.scheduler import run_dispatch_cycle
from migrations import run_migrations


_TASK = "scratch-hold"
_BRANCH = f"task/{_TASK}"
_PR = "https://github.com/example/scratch/pull/50"
_RELINKED_PR = "https://github.com/example/scratch/pull/51"


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=True
    ).stdout.strip()


class TestOperatorPRHold(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(
            patch.object(native_broker_registry, "_account_home", return_value=root)
        )
        self.db = root / "board.db"
        workspaces = root / "workspaces"
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ZEROFACTORY_", "HERMES_", "GIT_"))
        }
        env.update(
            HOME=str(root),
            USERPROFILE=str(root),
            HERMES_HOME=str(root / "hermes"),
            OPENWIKI_CONFIG_DIR=str(root / "openwiki"),
            ZEROFACTORY_DB=str(self.db),
            ZEROFACTORY_LOCK_PATH=str(root / "dispatch.lock"),
            ZEROFACTORY_WORKSPACES_DIR=str(workspaces),
            ZEROFACTORY_DISABLE_DISPATCHER="1",
            ZEROFACTORY_SKIP_CRON_SYNC="1",
            ZEROFACTORY_SKIP_UPDATE_CHECK="1",
            ZEROFACTORY_SKIP_GH_API="1",
            ZEROFACTORY_MAX_REVIEW_ROUNDS="2",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ALLOW_PROTOCOL="file",
        )
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.repo = workspaces / "scratch" / "repos" / "scratch"
        self.repo.mkdir(parents=True)
        _git(self.repo, "init", "-b", "main", "--template=")
        _git(self.repo, "config", "user.name", "Hold lifecycle test")
        _git(self.repo, "config", "user.email", "hold-test@example.invalid")
        (self.repo / "result").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", "result")
        _git(self.repo, "commit", "-m", "Base")
        _git(self.repo, "remote", "add", "origin", str(self.repo))
        self.workspace = workspaces / "scratch" / "worktrees" / _TASK / self.repo.name
        self.workspace.parent.mkdir(parents=True)
        _git(self.repo, "worktree", "add", "-b", _BRANCH, str(self.workspace))
        (self.workspace / "result").write_text("reviewed\n", encoding="utf-8")
        _git(self.workspace, "commit", "-am", "Reviewed work")
        self.head = _git(self.workspace, "rev-parse", "HEAD")
        self.now = int(time.time()) - 60
        self.pr = dict(
            id="PR_scratch",
            url=_PR,
            state="OPEN",
            reviewDecision=None,
            mergeable="MERGEABLE",
            headRefOid=self.head,
            headRefName=_BRANCH,
            baseRefName="main",
            isCrossRepository=False,
            reviews=[],
        )
        self.pr_available = True
        self.views = []
        self.github_commands = []
        run = subprocess.run

        def run_command(cmd, *args, **kwargs):
            if cmd[0] != "gh":
                return run(cmd, *args, **kwargs)
            self.github_commands.append(cmd)
            assert cmd[:3] == ["gh", "pr", "view"], cmd
            assert cmd[3] in (_PR, _RELINKED_PR, _BRANCH), cmd
            self.views.append(cmd[3])
            if not self.pr_available:
                return subprocess.CompletedProcess(cmd, 1, stderr="PR not found")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(self.pr))

        self.enterContext(patch.object(subprocess, "run", side_effect=run_command))
        self.spawn = self.enterContext(
            patch.object(dispatcher, "spawn_agent_worker", return_value=(None, None))
        )
        self.stop = self.enterContext(patch.object(dispatcher, "stop_task_worker"))
        with self.connect() as conn, conn:
            run_migrations(conn)
            conn.execute(
                "INSERT INTO boards (slug, automerge, max_concurrent_running, "
                "created_at, updated_at) VALUES ('scratch', 0, 1, ?, ?)",
                (self.now, self.now),
            )
            conn.execute(
                "INSERT INTO board_repositories (board_slug, repo_alias, git_url, "
                "target_branch, created_at, updated_at) VALUES ('scratch', 'scratch', "
                "?, 'main', ?, ?)",
                (str(self.repo), self.now, self.now),
            )

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def seed_review(self, reason, *, assignee="zf-reviewer", rounds=0):
        meta = dict(
            blocked_reason=reason,
            blocked_reason_type=(
                "changes-requested" if reason == "changes-requested" else "human-gate"
            ),
            review_round=rounds,
            commit_review_count=rounds,
        )
        if rounds:
            meta["last_reviewed_commit"] = self.head
        with self.connect() as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, title, board_slug, status, assignee, pr_url, "
                "workspace_kind, workspace_path, branch_name, blocked_reason, metadata, "
                "created_at, updated_at) VALUES (?, 'Review task', 'scratch', 'blocked', "
                "?, ?, 'dir', ?, ?, ?, ?, ?, ?)",
                (
                    _TASK,
                    assignee,
                    _PR,
                    str(self.workspace),
                    _BRANCH,
                    reason,
                    json.dumps(meta),
                    self.now,
                    self.now,
                ),
            )
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, ?, 'blocked', ?, ?)",
                (
                    _TASK,
                    "user" if assignee == "human" else "zf-reviewer",
                    reason,
                    self.now,
                ),
            )

    def row(self, status, assignee):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (_TASK,)).fetchone()
        assert (row["status"], row["assignee"], row["worker_pid"]) == (
            status,
            assignee,
            None,
        )
        return row, json.loads(row["metadata"])

    def feedback(self, review_id, body):
        self.pr["reviews"].append(
            dict(
                id=str(review_id),
                author={"login": "reviewer"},
                authorAssociation="MEMBER",
                body=body,
                state="COMMENTED",
                commit={"oid": self.head},
            )
        )

    def cycle(self):
        self.views.clear()
        self.github_commands.clear()
        result = run_dispatch_cycle(self.db)
        assert result["ok"] and not result.get("skipped"), result
        assert all(cmd[:3] == ["gh", "pr", "view"] for cmd in self.github_commands)
        self.spawn.assert_not_called()

    def assert_reviewer_dispatches_next(self):
        assert run_dispatch_cycle(self.db)["ok"]
        self.spawn.assert_called_once()
        assert self.spawn.call_args.args[0] == _TASK
        assert self.spawn.call_args.args[4] == "zf-reviewer"

    def history(self, action):
        with self.connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT details FROM task_activity WHERE task_id = ? AND action = ? ORDER BY id",
                    (_TASK, action),
                )
            ]

    def saturate_board(self):
        with self.connect() as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, title, board_slug, status, assignee, created_at, updated_at) "
                "VALUES ('busy', 'Occupied board slot', 'scratch', 'running', 'human', ?, ?)",
                (self.now, self.now),
            )

    def move_to_human(self, **extra):
        from dashboard.routes.tasks import TaskMove, move_task

        result = move_task(
            _TASK, TaskMove(status="human", actor="user", no_pr=False, **extra)
        )
        assert result["ok"] and not result.get("ignored")
        row, _ = self.row("blocked", "human")
        return row["blocked_reason"]

    def release(self):
        from dashboard.routes.tasks import TaskMove, move_task

        result = move_task(
            _TASK, TaskMove(status="todo", assignee="zf-builder", actor="user")
        )
        assert result["ok"] and not result.get("ignored")

    def introduce_conflict(self):
        (self.repo / "result").write_text("conflicting base\n", encoding="utf-8")
        _git(self.repo, "commit", "-am", "Conflicting main")
        self.pr["mergeable"] = "CONFLICTING"

    def report_defect(self):
        from dashboard.routes.tasks import TaskReportBugRequest, report_task_bug

        result = report_task_bug(
            _TASK,
            TaskReportBugRequest(
                title="Reviewer runtime lost its session",
                actor="user",
                create_issue=False,
            ),
        )
        assert result["ok"] and not result["issue_created"]

    def assert_held(self, reason, rounds):
        row, meta = self.row("blocked", "human")
        assert row["blocked_reason"] == reason
        assert row["workspace_path"] == str(self.workspace)
        assert meta["review_round"] == meta["commit_review_count"] == rounds
        assert not meta.get("processed_review_comment_ids")
        assert not self.history("review_comment")
        assert not self.history("changes_requested")
        assert not self.history("review_cap_reached")
        self.stop.assert_not_called()

    def test_reasonless_board_move_holds_linked_pr(self):
        self.seed_review("changes-requested")
        self.pr["reviewDecision"] = "CHANGES_REQUESTED"
        self.feedback(31, "Please add regression coverage.")
        reason = self.move_to_human()
        self.cycle()
        assert self.views == [_PR]
        self.assert_held(reason, 0)

    def test_explicit_hold_and_release_reach_same_head_cap_without_slots(self):
        self.seed_review("changes-requested", rounds=1)
        self.introduce_conflict()
        # No GitHub aggregate verdict or new comment: the existing local verdict
        # must survive the operator replacing the displayed block reason.
        reason = self.move_to_human(reason="human-gate")
        assert reason == "human-gate"
        self.cycle()
        self.assert_held(reason, 1)
        self.saturate_board()
        self.release()
        self.cycle()
        row, meta = self.row("blocked", "human")
        assert self.head[:7] in row["blocked_reason"]
        assert meta["review_round"] == meta["commit_review_count"] == 2
        assert meta["last_reviewed_commit"] == self.head
        assert not self.history("changes_requested")
        self.cycle()
        assert len(self.history("review_cap_reached")) == 1
        assert not self.history("review_comment")
        assert not self.history("pr_conflict")

    def test_release_routes_below_cap_conflict_with_the_review_verdict(self):
        self.seed_review("Awaiting reviewer verdict")
        self.introduce_conflict()
        reason = self.move_to_human()
        self.feedback(31, "Please cover the failure path.")
        self.cycle()
        self.assert_held(reason, 0)
        self.release()
        self.cycle()
        row, meta = self.row("todo", "zf-builder")
        assert meta["review_round"] == meta["commit_review_count"] == 1
        assert meta["last_reviewed_commit"] == self.head
        assert set(meta["processed_review_comment_ids"]) == {"review_31"}
        assert (
            len(self.history("review_comment")) == len(self.history("pr_conflict")) == 1
        )
        assert "Round 1/2" in self.history("changes_requested")[0]
        assert "UU result" in _git(row["workspace_path"], "status", "--porcelain")
        self.saturate_board()
        self.cycle()
        assert (
            len(self.history("review_comment")) == len(self.history("pr_conflict")) == 1
        )

    def assert_released_review_retires(self, reason, checkout_head):
        self.cycle()
        _, meta = self.row("todo", "zf-reviewer")
        assert "operator_pr_review" not in meta
        assert meta["last_reviewed_commit"] == self.head
        assert meta["review_round"] == meta["commit_review_count"] == 1
        assert not meta.get("processed_review_comment_ids")
        assert not self.history("changes_requested")
        assert not self.history("review_cap_reached")
        assert not self.history("review_comment")
        assert not self.history("pr_conflict")
        assert len(retirements := self.history("operator_pr_review_retired")) == 1
        assert reason in retirements[0]
        assert _git(self.workspace, "rev-parse", "HEAD") == checkout_head

    def assert_conflicting_release_without_feedback(self, *, recover):
        self.seed_review("Awaiting reviewer verdict", rounds=1)
        reason = self.move_to_human()
        self.introduce_conflict()

        def git_state():
            return (
                _git(self.repo, "for-each-ref"),
                _git(self.repo, "worktree", "list", "--porcelain"),
                _git(self.workspace, "status", "--porcelain"),
            )

        before = git_state()
        self.cycle()
        self.assert_held(reason, 1)
        _, held = self.row("blocked", "human")
        pin = held["operator_pr_review"]
        assert pin["head"] == self.head and not pin.get("changes_requested")

        if recover:
            from dashboard.routes.tasks import TaskRecoverRequest, recover_task

            assert recover_task(_TASK, TaskRecoverRequest(actor="user"))["ok"]
        else:
            self.release()

        # Neither unknown mergeability nor a conflict lacking exact PR proof
        # authorizes retirement. Once both are known, the next cycle can claim.
        for evidence in (
            {"mergeable": "UNKNOWN"},
            {"id": None},
        ):
            with patch.dict(self.pr, evidence):
                self.cycle()
                assert _PR in self.views
            _, meta = self.row("todo", "zf-reviewer")
            assert meta["operator_pr_review"] == pin
            assert not self.history("operator_pr_review_retired")

        self.assert_released_review_retires(
            "PR is conflicting; nothing deferred", self.head
        )
        row, _ = self.row("todo", "zf-reviewer")
        assert row["workspace_path"] == str(self.workspace)
        assert git_state() == before
        self.stop.assert_not_called()
        self.assert_reviewer_dispatches_next()

    def test_move_to_todo_retires_conflicting_review_without_feedback(self):
        self.assert_conflicting_release_without_feedback(recover=False)

    def test_recover_retires_conflicting_review_without_feedback(self):
        self.assert_conflicting_release_without_feedback(recover=True)

    def test_release_retires_old_verdict_when_exact_pr_head_advances(self):
        self.seed_review("changes-requested", rounds=1)
        self.move_to_human(reason="Pause for operator")
        new_head = _git(
            self.workspace,
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            self.head,
            "-m",
            "New head",
        )
        self.pr.update(
            headRefOid=new_head,
            reviewDecision="CHANGES_REQUESTED",
            mergeable="CONFLICTING",
        )
        self.feedback(31, "This feedback was on the old head.")
        self.release()

        self.pr_available = False
        self.cycle()
        assert self.views == [_PR]
        _, meta = self.row("todo", "zf-reviewer")
        assert meta["operator_pr_review"]["head"] == self.head

        self.pr_available = True
        self.pr["url"] = _RELINKED_PR
        self.cycle()
        _, meta = self.row("todo", "zf-reviewer")
        assert meta["operator_pr_review"]["head"] == self.head
        assert not self.history("operator_pr_review_retired")

        self.pr["url"] = _PR
        self.assert_released_review_retires("PR head changed", self.head)
        self.assert_reviewer_dispatches_next()

    def test_release_retires_old_verdict_when_checkout_revision_changes(self):
        self.seed_review("changes-requested", rounds=1)
        self.move_to_human(reason="Pause for operator")
        self.release()
        self.pr["reviewDecision"] = "CHANGES_REQUESTED"
        self.feedback(31, "Please add a regression case for empty input.")
        _git(self.workspace, "commit", "--allow-empty", "-m", "Local checkout advances")

        self.assert_released_review_retires(
            "checkout changed", _git(self.workspace, "rev-parse", "HEAD")
        )
        self.assert_reviewer_dispatches_next()

    def test_relink_requires_new_release_without_reusing_old_verdict(self):
        from dashboard.routes.tasks import TaskUpdate, update_task

        self.seed_review("changes-requested", rounds=1)
        self.move_to_human()
        self.release()
        assert update_task(_TASK, TaskUpdate(pr_url=_RELINKED_PR))["ok"]
        self.pr.update(id="PR_relinked", url=_RELINKED_PR)
        self.feedback(31, "Please cover empty input on the replacement PR.")
        self.cycle()
        row, _ = self.row("todo", "zf-reviewer")
        assert row["pr_url"] == _RELINKED_PR and self.views == [_RELINKED_PR]
        assert not self.history("review_comment")

        self.pr["reviews"].clear()
        self.release()
        self.pr_available = False
        self.cycle()
        assert self.views == [_RELINKED_PR]
        self.row("todo", "zf-reviewer")
        self.pr_available = True
        self.cycle()
        assert self.views == [_RELINKED_PR]
        self.row("todo", "zf-reviewer")
        assert not self.history("changes_requested")
        assert not self.history("review_comment")
        assert not self.history("review_cap_reached")
        self.assert_reviewer_dispatches_next()

    def test_recover_defect_park_routes_to_builder_and_resets_review_rounds(self):
        from dashboard.routes.tasks import TaskRecoverRequest, recover_task

        self.seed_review("changes-requested", rounds=1)
        self.report_defect()
        row, meta = self.row("blocked", "human")
        assert row["blocked_reason"].startswith("Internal Zero Factory defect:")
        assert meta["review_round"] == meta["commit_review_count"] == 1
        assert recover_task(_TASK, TaskRecoverRequest(actor="user"))["ok"]

        row, meta = self.row("todo", "zf-builder")
        assert row["blocked_reason"] is None
        assert row["pr_url"] == _PR
        assert not meta.get("review_round") and not meta.get("commit_review_count")
        assert "operator_pr_review" not in meta

    def test_explicit_hold_can_still_release_after_a_defect_report(self):
        from dashboard.routes.tasks import TaskRecoverRequest, recover_task

        self.seed_review("changes-requested", rounds=1)
        self.report_defect()
        reason = self.move_to_human(reason="Pause for operator")
        self.feedback(31, "Please add a regression case for empty input.")
        self.cycle()
        self.assert_held(reason, 1)

        assert recover_task(_TASK, TaskRecoverRequest(actor="user"))["ok"]
        self.cycle()
        _, meta = self.row("blocked", "human")
        assert meta["review_round"] == meta["commit_review_count"] == 2
        assert len(self.history("review_cap_reached")) == 1

    def test_recover_routes_commented_only_review_once(self):
        from dashboard.routes.tasks import TaskRecoverRequest, recover_task

        self.seed_review("Awaiting reviewer verdict")
        reason = self.move_to_human(reason="Pause for operator")
        body = "Please add a regression case for empty input."
        self.feedback(31, body)
        self.cycle()
        self.assert_held(reason, 0)
        assert recover_task(_TASK, TaskRecoverRequest(actor="user"))["ok"]
        # A worker slot is available here: a generic builder must not be
        # spawned before the PR poll has published the reviewed route.
        self.cycle()
        _, meta = self.row("todo", "zf-builder")
        assert meta["review_round"] == meta["commit_review_count"] == 1
        assert meta["last_reviewed_commit"] == self.head
        assert set(meta["processed_review_comment_ids"]) == {"review_31"}
        assert len(routes := self.history("changes_requested")) == 1
        assert "Round 1/2" in routes[0]
        assert body in self.history("review_comment")[0]
        self.saturate_board()
        self.cycle()
        assert self.history("changes_requested") == routes
        assert len(self.history("review_comment")) == 1
        with self.connect() as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM task_comments WHERE task_id = ? AND body LIKE ?",
                    (_TASK, f"%{body}%"),
                ).fetchone()[0]
                == 1
            )

    def test_legacy_hold_ignores_conflict_and_distinct_comments(self):
        # Previous releases represented an explicit Hold as a blocked/human
        # row plus the matching operator-authored block audit, with no flag.
        self.seed_review("Pause for operator", assignee="human", rounds=1)
        self.introduce_conflict()
        refs = _git(self.repo, "for-each-ref")
        worktrees = _git(self.repo, "worktree", "list", "--porcelain")
        for review_id, body in (
            (31, "Please add a regression case for empty input."),
            (32, "Please fix handling of duplicate input."),
        ):
            self.feedback(review_id, body)
            self.cycle()
            assert self.views == [_PR]
            self.assert_held("Pause for operator", 1)
            _, meta = self.row("blocked", "human")
            assert meta["last_reviewed_commit"] == self.head
            assert not {
                "conflict_retries",
                "pr_conflict_checkout_journal",
                "pending_checkout_add",
                "pending_review_builder_route",
            }.intersection(meta)
            assert _git(self.repo, "for-each-ref") == refs
            assert _git(self.repo, "worktree", "list", "--porcelain") == worktrees
            assert (self.workspace / "result").read_text(
                encoding="utf-8"
            ) == "reviewed\n"
            with self.connect() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM task_comments WHERE task_id = ?", (_TASK,)
                ).fetchone()
