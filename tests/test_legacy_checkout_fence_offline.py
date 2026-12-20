"""Offline lifecycle checks: python -BS -m unittest tests.test_legacy_checkout_fence_offline."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from dispatcher import (
    git_ops,
    legacy_checkout_fence,
    scheduler,
    state_machine,
    worker_spawner,
    worktree,
)


class LegacyCheckoutFenceOffline(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "hermes"
        self.home.mkdir()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.workspace = root / "checkout"
        self.db = root / "board.db"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HERMES_HOME": str(self.home),
                    "HOME": str(root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "ZEROFACTORY_DB": str(self.db),
                },
                clear=True,
            )
        )

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.repo, *args], text=True
        ).strip()

    def test_unknown_admission_is_refused_after_restart_in_another_profile(self):
        self.assertFalse(legacy_checkout_fence.active())
        marker = legacy_checkout_fence.activate()
        self.assertEqual(marker, legacy_checkout_fence.activate())
        profile = self.home / "profiles" / "zf-builder"
        profile.mkdir(parents=True)
        code = (
            "from dispatcher.worker_spawner import spawn_agent_worker, WorkerSpawnRejected\n"
            "try:\n"
            "    spawn_agent_worker('unknown', '', '', 'P2', 'zf-builder', None, None)\n"
            "except WorkerSpawnRejected as e:\n"
            "    print(e)\n"
            "else:\n"
            "    raise AssertionError('worker admission was not refused')\n"
        )
        output = subprocess.check_output(
            [sys.executable, "-BS", "-c", code],
            env={
                **os.environ,
                "HERMES_HOME": str(profile),
                "ZEROFACTORY_DB": str(profile / "other.db"),
            },
            text=True,
        )
        self.assertEqual(output.strip(), legacy_checkout_fence.REFUSAL)

    def test_uncertain_policy_storage_refuses_legacy_admission(self):
        root = self.home / "zerofactory-stop-markers"
        root.mkdir()
        (root / "legacy-checkout-fence").symlink_to(self.home / "missing")
        self.assertTrue(legacy_checkout_fence.active())
        with self.assertRaises(OSError):
            legacy_checkout_fence.activate()
        self.assertIsNone(
            worktree.setup_worktree(None, "unknown", "", "zf-builder", None, self.db)
        )

    def test_obstructed_shared_marker_root_holds_task_without_activation(self):
        self.assertFalse(legacy_checkout_fence.active())
        root = self.home / "zerofactory-stop-markers"
        root.write_text("not a directory", encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "CREATE TABLE tasks (id PRIMARY KEY, status, assignee, "
                "worker_pid, started_at, blocked_reason, metadata)"
            )
            conn.execute(
                "INSERT INTO tasks VALUES "
                "('exposed', 'running', 'zf-reviewer', NULL, NULL, NULL, '{}')"
            )
            conn.commit()
            before = conn.total_changes
            with self.assertRaises(state_machine.InvalidStateTransitionError) as held:
                state_machine.transition_task(conn, "exposed", "todo")
            self.assertEqual(str(held.exception), legacy_checkout_fence.REFUSAL)
            self.assertEqual(conn.total_changes, before)

    def test_fenced_pr_observation_cannot_route_a_conflict(self):
        legacy_checkout_fence.activate()
        url = "https://github.com/example/project/pull/12"
        row = {"id": "conflict", "pr_url": url, "metadata": "{}"}
        pr = {
            "id": "PR_example",
            "url": url,
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "mergeable": "CONFLICTING",
        }
        response = subprocess.CompletedProcess([], 0, json.dumps(pr))
        observation = {}
        with (
            closing(sqlite3.connect(self.db)) as conn,
            patch.object(
                scheduler,
                "_view_pr",
                return_value=response,
            ) as view,
        ):
            conn.execute("CREATE TABLE tasks (id PRIMARY KEY, status)")
            conn.execute("INSERT INTO tasks VALUES ('conflict', 'blocked')")
            conn.commit()
            self.assertTrue(
                scheduler._poll_pr_and_route_review_impl(
                    conn,
                    conn.cursor(),
                    row,
                    {},
                    str(self.workspace),
                    self.repo,
                    None,
                    None,
                    self.db,
                    1,
                    observation=observation,
                )
            )
            view.assert_called_once_with(url, None)
            self.assertEqual(observation["result"], "blocked")
            self.assertEqual(
                conn.execute("SELECT status FROM tasks").fetchone(), ("blocked",)
            )

    def test_stale_package_and_cleanup_keep_real_git_checkout_and_task(self):
        self.git("init", "-q")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "base",
            "--allow-empty",
        )
        self.git("worktree", "add", "-qb", "task/exposed", self.workspace)
        sentinel = self.workspace / "untracked"
        sentinel.write_text("must survive", encoding="utf-8")
        build = self.workspace / "build"
        build.mkdir()
        artifact = build / "unfinished"
        artifact.write_text("preserve even partial builds", encoding="utf-8")
        ref = self.git("rev-parse", "task/exposed")
        inventory = self.git("worktree", "list", "--porcelain")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "CREATE TABLE tasks (id, workspace_path, assignee, repo_alias, status, metadata)"
            )
            cursor.execute(
                "INSERT INTO tasks VALUES ('exposed', ?, 'zf-builder', 'old', 'blocked', ?)",
                (
                    str(self.workspace),
                    json.dumps({"awaiting_pr": True, "packaging_retries": 2}),
                ),
            )
            snapshot = cursor.execute("SELECT * FROM tasks").fetchone()
            conn.commit()
            legacy_checkout_fence.activate()
            alias = self.repo.parent / "aliased-checkout"
            alias.symlink_to(self.workspace, target_is_directory=True)
            cursor.execute(
                "UPDATE tasks SET workspace_path = ?, assignee = 'zf-reviewer', repo_alias = 'new'",
                (str(alias),),
            )
            conn.commit()
            rebound = cursor.execute("SELECT * FROM tasks").fetchone()
            for attempt in (snapshot, rebound):
                meta = json.loads(attempt["metadata"])
                self.assertFalse(
                    scheduler._package_and_open_pr(
                        conn,
                        cursor,
                        attempt,
                        meta,
                        attempt["workspace_path"],
                        self.repo,
                        None,
                        None,
                        self.db,
                        1,
                    )
                )
                scheduler._handle_packaging_failure(
                    cursor, attempt, "old failure", 2, meta
                )
                with self.assertRaisesRegex(
                    worker_spawner.WorkerSpawnRejected, "cannot be proven revoked"
                ):
                    worker_spawner.spawn_agent_worker(
                        attempt["id"],
                        "",
                        "",
                        "P2",
                        attempt["assignee"],
                        attempt["workspace_path"],
                        "task/exposed",
                        db_path=self.db,
                    )
            self.assertFalse(worktree._remove_worktree(str(self.workspace), self.repo))
            self.assertFalse(
                worktree._route_precommit_failure(
                    cursor,
                    "exposed",
                    str(self.workspace),
                    "timed out",
                    2,
                    -1,
                    {"precommit_retries": 1},
                    None,
                )
            )
            self.assertFalse(
                scheduler._cleanup_terminal_pr_checkout(cursor, snapshot, {}, self.db)
            )
            self.assertEqual(cursor.execute("SELECT * FROM tasks").fetchone(), rebound)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "must survive")
        self.assertEqual(
            artifact.read_text(encoding="utf-8"), "preserve even partial builds"
        )
        self.assertEqual(self.git("rev-parse", "task/exposed"), ref)
        self.assertEqual(self.git("worktree", "list", "--porcelain"), inventory)
        self.assertEqual(
            git_ops.get_default_branch(self.repo), self.git("branch", "--show-current")
        )
