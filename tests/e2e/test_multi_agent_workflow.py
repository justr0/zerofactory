"""End-to-End validation of the autonomous multi-agent pipeline and Git worktrees."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import dispatcher
from dashboard.plugin_api import (
    BoardCreate,
    CommentCreate,
    DependencyLink,
    TaskCreate,
    TaskMove,
    add_comment,
    add_dependency,
    create_board,
    create_task,
    get_activities,
    get_task,
    init_db,
    move_task,
)
from dispatcher import process_manager
from dispatcher.reaper import reap_active_workers
from dispatcher.worktree_provision import supports_durable_checkout_add
from tests.conftest import HOME_ENV_KEYS, fake_home_env, force_rmtree
from tests.unit.dispatcher.test_reviewer_prompt import mock_worker_identity


class TestMultiAgentLifecycleE2E(unittest.TestCase):
    """End-to-End validation of the autonomous multi-agent pipeline and Git worktrees."""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="zf-e2e-")
        self.addCleanup(force_rmtree, self.td)
        self.db_path = Path(self.td) / "lifecycle.db"
        self.lock_path = Path(self.td) / "lifecycle_lock.lock"
        self.fake_home = Path(self.td) / "home"
        self.fake_home.mkdir(parents=True)

        self.orig_env = {
            "ZEROFACTORY_DB": os.environ.get("ZEROFACTORY_DB"),
            "ZEROFACTORY_LOCK_PATH": os.environ.get("ZEROFACTORY_LOCK_PATH"),
            "ZEROFACTORY_SKIP_GIT": os.environ.get("ZEROFACTORY_SKIP_GIT"),
            "ZEROFACTORY_SKIP_WORKER_SPAWN": os.environ.get(
                "ZEROFACTORY_SKIP_WORKER_SPAWN"
            ),
            "ZEROFACTORY_DISABLE_DISPATCHER": os.environ.get(
                "ZEROFACTORY_DISABLE_DISPATCHER"
            ),
            "ZEROFACTORY_MAX_REVIEW_ROUNDS": os.environ.get(
                "ZEROFACTORY_MAX_REVIEW_ROUNDS"
            ),
            "HERMES_HOME": os.environ.get("HERMES_HOME"),
            "GIT_ALLOW_PROTOCOL": os.environ.get("GIT_ALLOW_PROTOCOL"),
            "ZEROFACTORY_WORKSPACES_DIR": os.environ.get("ZEROFACTORY_WORKSPACES_DIR"),
            **{key: os.environ.get(key) for key in HOME_ENV_KEYS},
        }
        self.addCleanup(self._restore_env)

        os.environ["ZEROFACTORY_DB"] = str(self.db_path)
        os.environ["ZEROFACTORY_LOCK_PATH"] = str(self.lock_path)
        os.environ["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
        os.environ.update(fake_home_env(self.fake_home))
        os.environ["HERMES_HOME"] = str(self.fake_home / ".hermes")
        os.environ["ZEROFACTORY_MAX_REVIEW_ROUNDS"] = "2"
        os.environ["GIT_ALLOW_PROTOCOL"] = "file"
        os.environ.pop("ZEROFACTORY_WORKSPACES_DIR", None)
        os.environ.pop("ZEROFACTORY_SKIP_GIT", None)  # Enable real git operations
        os.environ["ZEROFACTORY_SKIP_WORKER_SPAWN"] = "1"  # Only fake workers below
        init_db(force=True)

        # Initialize real git test repository under fake home
        self.repo_dir = self.fake_home / "git" / "main_repo"
        self.repo_dir.mkdir(parents=True)
        self._git(self.repo_dir, "init", "-b", "main")
        self._git(self.repo_dir, "config", "user.name", "ZeroFactory E2E")
        self._git(self.repo_dir, "config", "user.email", "e2e@zerofactory.ai")
        (self.repo_dir / "README.md").write_text("# Zero Factory E2E Repo\n")
        self._git(self.repo_dir, "add", "README.md")
        self._git(self.repo_dir, "commit", "-m", "chore: initial commit")
        self.remote_dir = self.fake_home / "git" / "origin.git"
        self._git(self.repo_dir, "init", "--bare", "-b", "main", str(self.remote_dir))
        self._git(self.repo_dir, "remote", "add", "origin", str(self.remote_dir))
        self._git(self.repo_dir, "push", "-u", "origin", "main")

        # Create Kanban board pointing to this local git repository
        b_res = create_board(
            BoardCreate(
                git_url=str(self.repo_dir), description="E2E Lifecycle Repository"
            )
        )
        self.board_slug = b_res["slug"]

        # Git for Windows refuses ``git worktree add`` once ``<dest>/.git`` reaches
        # 220 characters ("'$GIT_DIR' too big") and ``core.longpaths`` does not
        # lift it, so a deep temporary home makes every worktree uncreatable.
        longest_dest = (
            self.fake_home
            / ".zerofactory"
            / "workspaces"
            / self.board_slug
            / "worktrees"
            / ("t" * 16)
            / ("r" * len(self.board_slug))
        )
        if sys.platform == "win32" and len(str(longest_dest)) > 215:
            self.skipTest(
                f"git worktree destination would be {len(str(longest_dest))} "
                "characters; Git for Windows caps it at 215"
            )

        self.worker_pids = count(424242)
        self.workers = self.enterContext(
            patch.dict(process_manager._active_workers, clear=True)
        )
        self.enterContext(
            patch.object(
                process_manager, "_worker_process_group_gone", self._worker_group_gone
            )
        )
        self.enterContext(
            patch.object(
                process_manager, "terminate_process_group", self._stop_worker_group
            )
        )

    def _restore_env(self):
        for k, v in self.orig_env.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def _git(self, cwd: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
        )
        return res.stdout.strip()

    def _dispatch(self):
        with patch.object(
            dispatcher, "spawn_agent_worker", side_effect=self._spawn_worker
        ):
            return dispatcher.run_dispatch_cycle(self.db_path)

    def _spawn_worker(self, task_id, *_args, metadata, db_path, **_kwargs):
        self.assertEqual(db_path.resolve(), self.db_path.resolve())
        pid = next(self.worker_pids)
        execution_id = json.loads(metadata)["worker_execution_id"]
        self.assertTrue(execution_id)
        proc = SimpleNamespace(
            pid=pid,
            task_id=task_id,
            poll=Mock(return_value=None),
            _zerofactory_worker_execution_id=execution_id,
        )
        identity = mock_worker_identity(pid, db_path, f"{pid:032x}")
        self.assertTrue(
            process_manager._register_active_worker(task_id, proc, db_path, identity)
        )
        return pid, f"session-{pid}"

    def _assert_owned_group(self, proc, pid, identity):
        self.assertIsNotNone(proc)
        self.assertIs(self.workers[proc.task_id], proc)
        self.assertEqual(proc.pid, pid)
        self.assertEqual(
            process_manager.get_worker_process_identity(
                proc.task_id, db_path=self.db_path
            ),
            identity,
        )

    def _worker_group_gone(self, proc, pid, identity):
        self._assert_owned_group(proc, pid, identity)
        return proc.poll() is not None

    def _stop_worker_group(self, proc, pid, *, identity, _signal_started, **_kwargs):
        self._assert_owned_group(proc, pid, identity)
        proc.poll.return_value = -15
        _signal_started[0] = True
        return True

    def _report_worker(self, task_id, actor, status, reason=None):
        task = get_task(task_id)["task"]
        self.assertEqual((task["status"], task["assignee"]), ("running", actor))
        execution_id = task["metadata"]["worker_execution_id"]
        proc = self.workers[task_id]
        self.assertEqual(execution_id, proc._zerofactory_worker_execution_id)
        result = move_task(
            task_id,
            TaskMove(
                status=status,
                actor=actor,
                reason=reason,
                worker_execution_id=execution_id,
            ),
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result.get("ignored"))
        self.assertEqual(get_task(task_id)["task"]["status"], "running")
        proc.poll.return_value = 0
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cleanup = []
            self.assertEqual(
                reap_active_workers(
                    conn.cursor(),
                    int(time.time()),
                    self.db_path,
                    post_commit_callbacks=cleanup,
                ),
                1,
            )
            conn.commit()
            for callback in cleanup:
                callback()
        self.assertNotIn(task_id, self.workers)

    @contextmanager
    def _github_pull_request(self, task_id, number):
        branch = f"task/{task_id}"
        state = {
            "id": f"PR_test_{number}",
            "state": "OPEN",
            "reviewDecision": None,
            "mergeable": "MERGEABLE",
            "url": f"https://github.com/example/repo/pull/{number}",
            "headRefName": branch,
            "isCrossRepository": False,
            "headRepository": {"id": "R_test_repo", "nameWithOwner": "example/repo"},
            "reviews": [],
        }
        created = False
        run = subprocess.run

        def mock_gh(cmd, *args, **kwargs):
            nonlocal created
            if cmd[0] != "gh":
                return run(cmd, *args, **kwargs)
            if list(cmd[:3]) == ["gh", "pr", "create"]:
                self.assertFalse(created)
                created = True
                return subprocess.CompletedProcess(cmd, 0, state["url"], "")
            if list(cmd[:3]) == ["gh", "pr", "view"]:
                if not created or cmd[3] not in (branch, state["url"]):
                    return subprocess.CompletedProcess(cmd, 1, "", "PR not found")
                # GitHub's advertised PR head must be the actual published commit.
                state["headRefOid"] = self._git(
                    self.remote_dir, "rev-parse", f"refs/heads/{branch}"
                )
                return subprocess.CompletedProcess(cmd, 0, json.dumps(state), "")
            if list(cmd[:2]) == ["gh", "api"]:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            raise AssertionError(f"Unexpected GitHub command: {cmd}")

        with patch("subprocess.run", side_effect=mock_gh):
            yield state

    def test_01_full_delivery_cycle_builder_review_rounds_approval_and_merge(self):
        """Complete E2E autonomous delivery flow:
        Triage -> Todo -> Running (Builder) -> PR -> 3 Review Rounds -> Approved -> Merged -> Done.
        """
        # Step 1: Create goal task in 'todo'
        t_res = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="Implement User Authentication",
                description="Add JWT token generation and validation tests",
                status="todo",
                assignee="zf-builder",
                priority="P1",
            )
        )
        task_id = t_res["id"]

        # Step 2: Dispatcher dispatch cycle -> todo -> running with worktree
        disp_res1 = self._dispatch()
        self.assertTrue(disp_res1["ok"])

        # Verify task is running and worktree was created
        t_info1 = get_task(task_id)["task"]
        self.assertEqual(t_info1["status"], "running")
        self.assertEqual(t_info1["assignee"], "zf-builder")
        self.assertIsNotNone(t_info1.get("workspace_path"))
        worktree_path = Path(t_info1["workspace_path"])
        self.assertTrue(worktree_path.exists())
        self.assertTrue((worktree_path / ".git").exists())

        # Step 3: zf-builder commits code and tests in worktree
        (worktree_path / "auth.py").write_text(
            "def generate_jwt(): return 'token-123'\n"
        )
        (worktree_path / "test_auth.py").write_text(
            "from auth import generate_jwt\ndef test(): assert generate_jwt()\n"
        )
        self._git(worktree_path, "add", ".")
        self._git(
            worktree_path,
            "commit",
            "-m",
            "feat(auth): add JWT token generator and tests",
        )

        # Builder completes implementation and marks done for packaging
        self._report_worker(task_id, "zf-builder", "done")

        with self._github_pull_request(task_id, 101) as pr:
            # Package and open the PR, then claim a separate reviewer execution.
            self.assertTrue(self._dispatch()["ok"])
            reviewer_task = get_task(task_id)["task"]
            self.assertEqual(reviewer_task["status"], "todo")
            self.assertEqual(reviewer_task["assignee"], "zf-reviewer")
            self.assertEqual(reviewer_task["pr_url"], pr["url"])
            self.assertTrue(self._dispatch()["ok"])
            reviewer_checkout = Path(get_task(task_id)["task"]["workspace_path"])

            for comment in (
                "Round 1 Review: Test coverage is sufficient. Edge cases validated.",
                "Round 2 Review: Token generation performance verified.",
                "Round 3 Review: Code clean and formatted. Ready for human merge.",
            ):
                add_comment(task_id, CommentCreate(author="zf-reviewer", body=comment))

            self._report_worker(task_id, "zf-reviewer", "blocked", "human-gate")
            pr["reviewDecision"] = "APPROVED"
            pr["reviews"] = [
                {
                    "id": "PRR_test_101",
                    "state": "APPROVED",
                    "commit": {
                        "oid": self._git(reviewer_checkout, "rev-parse", "HEAD")
                    },
                }
            ]
            self.assertTrue(self._dispatch()["ok"])
            approved = get_task(task_id)["task"]
            self.assertEqual(
                (approved["status"], approved["assignee"]), ("blocked", "human")
            )
            self.assertEqual(approved["metadata"]["blocked_reason_type"], "approved")

            pr["state"] = "MERGED"
            self.assertTrue(self._dispatch()["ok"])
        # Task is done and worktree is cleaned up
        t_info4 = get_task(task_id)["task"]
        self.assertEqual(t_info4["status"], "done")
        # Titles carry no lifecycle state markers at all
        for marker in ("[Human Review]", "[PR Conflict]", "[PR Opened by"):
            self.assertNotIn(
                marker,
                t_info4["title"],
                "Task titles must not carry lifecycle state markers",
            )
        self.assertFalse(
            worktree_path.exists(), "Worktree directory must be cleaned up on merge"
        )
        self.assertFalse(reviewer_checkout.exists())

        # Verify activity timeline records full history
        acts = get_activities(limit=50)["activities"]
        actions = [a["action"] for a in acts if a["task_id"] == task_id]
        self.assertIn("start", actions)
        self.assertIn("comment", actions)
        self.assertIn("approved", actions)
        self.assertIn("merged", actions)

    def test_02_reviewer_changes_requested_loop(self):
        """Reviewer requests changes -> routes back to zf-builder -> builder fixes -> re-submits."""
        can_refresh = supports_durable_checkout_add(self.repo_dir)
        t_res = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="Refactor Cache Layer",
                status="todo",
                assignee="zf-builder",
            )
        )
        task_id = t_res["id"]

        # Run cycle to dispatch to running and setup worktree
        self._dispatch()
        t_info = get_task(task_id)["task"]
        self.assertEqual(t_info["status"], "running")
        worktree_path = Path(t_info["workspace_path"])
        (worktree_path / "cache.py").write_text("class Cache: pass\n")
        self._git(worktree_path, "add", ".")
        self._git(worktree_path, "commit", "-m", "feat: initial cache")

        # Builder finishes initial implementation
        self._report_worker(task_id, "zf-builder", "done")

        with self._github_pull_request(task_id, 102) as pr:
            self.assertTrue(self._dispatch()["ok"])
            reviewer_task = get_task(task_id)["task"]
            self.assertEqual(
                (reviewer_task["status"], reviewer_task["assignee"]),
                ("todo", "zf-reviewer"),
            )
            self.assertEqual(reviewer_task["pr_url"], pr["url"])
            self.assertTrue(self._dispatch()["ok"])
            self._report_worker(task_id, "zf-reviewer", "blocked", "changes-requested")
            pr["reviewDecision"] = "CHANGES_REQUESTED"
            self.assertTrue(self._dispatch()["ok"])

            t_after_changes = get_task(task_id)["task"]
            if not can_refresh:
                self.assertEqual(t_after_changes["status"], "blocked")
                self.assertEqual(t_after_changes["pr_url"], pr["url"])
                self.assertNotIn(task_id, self.workers)
                return
            self.assertEqual(
                (t_after_changes["status"], t_after_changes["assignee"]),
                ("todo", "zf-builder"),
            )
            self.assertEqual(t_after_changes["metadata"]["review_round"], 1)

            pr["reviewDecision"] = None
            self.assertTrue(self._dispatch()["ok"])
            builder_task = get_task(task_id)["task"]
            self.assertEqual(builder_task["status"], "running")
            worktree_path = Path(builder_task["workspace_path"])
            reviewed_head = pr["headRefOid"]
            self.assertEqual(
                self._git(worktree_path, "rev-parse", "HEAD"), reviewed_head
            )

            (worktree_path / "cache.py").write_text(
                "class Cache:\n    def get(self): return None\n"
            )
            self._git(worktree_path, "add", ".")
            self._git(worktree_path, "commit", "-m", "fix: implement get method")
            self._report_worker(task_id, "zf-builder", "done")
            self.assertTrue(self._dispatch()["ok"])

            t_rerouted = get_task(task_id)["task"]
            self.assertEqual(
                (t_rerouted["status"], t_rerouted["assignee"]), ("todo", "zf-reviewer")
            )
            self.assertEqual(t_rerouted["pr_url"], pr["url"])
            self.assertNotEqual(
                self._git(self.remote_dir, "rev-parse", f"refs/heads/task/{task_id}"),
                reviewed_head,
            )

    def test_03_merge_conflict_detection_and_builder_reroute(self):
        """PR merge conflict routes task back to zf-builder for resolution
        (conflict state tracked in metadata.conflict_retries, not the title)."""
        pr_url = "https://github.com/example/repo/pull/103"
        t_res = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="Add Config Parser",
                status="blocked",
                assignee="zf-reviewer",
            )
        )
        task_id = t_res["id"]
        repo_alias = get_task(task_id)["task"]["repo_alias"]
        rev_ws = (
            self.fake_home
            / ".zerofactory"
            / "workspaces"
            / self.board_slug
            / "worktrees"
            / task_id
            / repo_alias
        )
        rev_ws.parent.mkdir(parents=True, exist_ok=True)
        branch_name = f"task/{task_id}"
        subprocess.run(
            ["git", "worktree", "add", str(rev_ws), "-b", branch_name],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
        )

        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET pr_url = ?, branch_name = ?, workspace_path = ? WHERE id = ?",
                (pr_url, branch_name, str(rev_ws), task_id),
            )
            conn.commit()

        gh_state = {
            "state": "OPEN",
            "reviewDecision": None,
            "mergeable": "CONFLICTING",
            "url": pr_url,
        }
        orig_run = subprocess.run

        def mock_gh(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)):
                if (
                    len(cmd) >= 3
                    and cmd[0] == "gh"
                    and cmd[1] == "pr"
                    and cmd[2] == "view"
                ):
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout=json.dumps(gh_state), stderr=""
                    )
                if cmd and cmd[0] == "gh":
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return orig_run(cmd, *a, **kw)

        with patch("subprocess.run", side_effect=mock_gh):
            self._dispatch()

        t_conf = get_task(task_id)["task"]
        self.assertEqual(t_conf["status"], "todo")
        self.assertEqual(t_conf["assignee"], "zf-builder")
        conf_meta = t_conf["metadata"] or {}
        if isinstance(conf_meta, str):
            conf_meta = json.loads(conf_meta or "{}")
        self.assertGreaterEqual(int(conf_meta.get("conflict_retries", 0)), 1)

    def test_04_dependency_dag_blocking_and_cascading_unblock(self):
        """Parent task completion unblocks dependent child task."""
        # Parent task
        t_parent = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="Database Schema Setup",
                status="todo",
                assignee="zf-builder",
            )
        )["id"]

        # Child task blocked on parent
        t_child = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="API Endpoints Setup",
                status="todo",
                assignee="zf-builder",
            )
        )["id"]

        add_dependency(
            t_parent,
            DependencyLink(parent_id=t_parent, child_id=t_child, link_type="blocks"),
        )
        # Seed a dependency wait rather than using Move to Blocked, which
        # creates a human decision gate that dependencies must not release.
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (t_child,))

        # While parent is running, dispatch does not unblock child
        self._dispatch()
        self.assertEqual(get_task(t_parent)["task"]["status"], "running")
        self.assertEqual(get_task(t_child)["task"]["status"], "blocked")

        # Mark parent as done
        closed = move_task(t_parent, TaskMove(status="done", actor="user", no_pr=True))
        self.assertEqual(closed["status"], "done")

        # Next dispatch automatically unblocks child
        res = self._dispatch()
        self.assertTrue(res["ok"])
        self.assertEqual(res.get("unblocked"), 1)
        # Child is unblocked and promoted/dispatched
        self.assertIn(get_task(t_child)["task"]["status"], ("todo", "running"))
        acts = get_activities(limit=20)["activities"]
        self.assertTrue(
            any(a["action"] == "unblock" and a["task_id"] == t_child for a in acts)
        )

    def test_05_manually_done_task_is_terminal_and_never_redispatched(self):
        """A human moving a task to 'done' is terminal: the dispatcher must not
        package it, open a PR, or route it back to 'todo' afterwards."""
        t_res = create_task(
            TaskCreate(
                board_slug=self.board_slug,
                title="Manually Closed Task",
                description="Must stay done once closed by a human",
                status="todo",
                assignee="zf-builder",
                priority="P2",
            )
        )
        task_id = t_res["id"]

        # Dispatch -> running with a real worktree
        disp_res = self._dispatch()
        self.assertTrue(disp_res["ok"])
        t_info = get_task(task_id)["task"]
        self.assertEqual(t_info["status"], "running")
        worktree_path = Path(t_info["workspace_path"])
        self.assertTrue(worktree_path.exists())
        proc = self.workers[task_id]
        self.assertIsNone(proc.poll())

        # Human closes the task manually while the worktree still exists
        move_task(task_id, TaskMove(status="done", actor="user", no_pr=True))
        self.assertEqual(get_task(task_id)["task"]["status"], "done")
        self.assertEqual(proc.poll(), -15)
        self.assertNotIn(task_id, self.workers)

        # Even with git/gh fully functional, the task must stay done
        pr_url = "https://github.com/example/repo/pull/555"
        orig_run = subprocess.run

        def mock_gh_run(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "gh":
                if "create" in cmd:
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout=pr_url, stderr=""
                    )
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout="", stderr="not found"
                )
            if (
                isinstance(cmd, (list, tuple))
                and len(cmd) >= 2
                and cmd[0] == "git"
                and cmd[1] == "push"
            ):
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="", stderr=""
                )
            return orig_run(cmd, *args, **kwargs)

        with patch("subprocess.run", side_effect=mock_gh_run):
            disp_res2 = self._dispatch()
        self.assertTrue(disp_res2["ok"])

        # Regression: the task must NOT have been dispatched back to todo/reviewer
        t_info2 = get_task(task_id)["task"]
        self.assertEqual(t_info2["status"], "done")
        self.assertNotEqual(t_info2["assignee"], "zf-reviewer")
        self.assertIsNone(t_info2.get("workspace_path"))
        self.assertFalse(worktree_path.exists())
        actions = [a["action"] for a in t_info2["activity"]]
        self.assertNotIn("pr_opened", actions)
        self.assertNotIn("changes_requested", actions)

        with sqlite3.connect(str(self.db_path)) as conn:
            meta_raw = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
        self.assertNotIn("awaiting_pr", meta_raw or "")


if __name__ == "__main__":
    unittest.main()
