"""Unit tests for task recovery, bug reporting, and guardrails."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from dashboard.db import init_db
from dashboard.models import TaskCreate, TaskRecoverRequest, TaskReportBugRequest
from dashboard.routes.tasks import create_task, recover_task, report_task_bug
from paths import ZEROFACTORY_REPO, ZEROFACTORY_GITHUB_URL, ZEROFACTORY_ISSUES_URL


class TestTaskRecovery(unittest.TestCase):
    def setUp(self):
        self.tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_path = Path(self.tf.name)
        os.environ["ZEROFACTORY_DB"] = str(self.db_path)
        os.environ["ZEROFACTORY_SKIP_DISPATCHER"] = "1"
        init_db(force=True)

        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO boards (slug, description, created_at, updated_at) VALUES ('test-board', 'Test Board', 1, 1)"
            )
            conn.execute(
                "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES ('test-board', 'default', 'https://github.com/example/test.git', 1, 1)"
            )
            conn.commit()

    def tearDown(self):
        if self.db_path.exists():
            try:
                self.db_path.unlink()
            except Exception:
                pass

    def test_constants_defined(self):
        """Verify repository constants are canonical."""
        self.assertEqual(ZEROFACTORY_REPO, "hotcode-dev/zerofactory")
        self.assertEqual(
            ZEROFACTORY_GITHUB_URL, "https://github.com/hotcode-dev/zerofactory"
        )
        self.assertEqual(
            ZEROFACTORY_ISSUES_URL, "https://github.com/hotcode-dev/zerofactory/issues"
        )

    def test_recover_task_happy_path(self):
        """Orchestrator recovers a stuck task to todo, resets counters, and injects guidance."""
        from dashboard.models import TaskMove
        from dashboard.routes.tasks import move_task

        # 1. Create a task with failure counters and permanently_blocked
        req = TaskCreate(
            title="Stuck Precommit Task",
            description="Failing test",
            board_slug="test-board",
            status="blocked",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        with sqlite3.connect(str(self.db_path)) as conn:
            meta = {
                "blocked_reason_type": "stuck",
                "blocked_reason": "Deterministic worker spawn failure after 3 attempts (limit 3)",
                "precommit_retries": 3,
                "worker_failure_retries": 2,
                "spawn_failure_retries": 3,
                "last_spawn_failure": {"errno": 7, "error": "Argument list too long"},
                "spawn_failure_origin": {
                    "status": "todo",
                    "assignee": "zf-reviewer",
                    "triage_phase": "review",
                },
                "permanently_blocked": True,
                "awaiting_pr": True,
                "last_precommit_error": "AssertionError: expected 1 got 2",
            }
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(meta), task_id),
            )
            conn.commit()

        moved = move_task(
            task_id,
            TaskMove(status="blocked", actor="user", reason="Operator pause"),
        )
        self.assertTrue(moved["ok"])
        with sqlite3.connect(str(self.db_path)) as conn:
            assert (
                conn.execute(
                    "SELECT blocked_reason FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()[0]
                == "Operator pause"
            )

        # 2. Recover as zf-orchestrator
        res = recover_task(
            task_id,
            TaskRecoverRequest(
                guidance="Please update the test mock return value to 2 in test_auth.py",
                actor="zf-orchestrator",
            ),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "todo")
        self.assertEqual(res["assignee"], "zf-builder")
        self.assertEqual(res["orchestrator_recovery_count"], 1)

        # 3. Verify DB state
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(row["status"], "todo")
            self.assertEqual(row["assignee"], "zf-builder")
            saved_meta = json.loads(row["metadata"])
            self.assertNotIn("precommit_retries", saved_meta)
            self.assertNotIn("worker_failure_retries", saved_meta)
            self.assertNotIn("spawn_failure_retries", saved_meta)
            self.assertNotIn("last_spawn_failure", saved_meta)
            self.assertNotIn("spawn_failure_origin", saved_meta)
            self.assertNotIn("permanently_blocked", saved_meta)
            self.assertNotIn("awaiting_pr", saved_meta)
            self.assertEqual(saved_meta.get("orchestrator_recovery_count"), 1)
            self.assertEqual(saved_meta.get("recovered_by"), "zf-orchestrator")
            self.assertIsNone(row["blocked_reason"])
            self.assertNotIn("blocked_reason", saved_meta)
            self.assertNotIn("blocked_reason_type", saved_meta)

            # Verify guidance comment was posted
            comments = conn.execute(
                "SELECT * FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchall()
            bodies = "\n".join(comment["body"] for comment in comments)
            self.assertEqual(len(comments), 2)
            self.assertIn("Task Recovery", bodies)
            self.assertIn("test_auth.py", bodies)

    def test_move_to_builder_discards_saved_recovery_summary(self):
        """A recovery route abandoned for builder work must not retain its summary."""
        from dashboard.models import TaskCreate, TaskMove
        from dashboard.routes.tasks import move_task

        task_id = create_task(
            TaskCreate(
                title="Abandon recovery diagnosis",
                board_slug="test-board",
                status="todo",
                priority="P1",
            )
        )["id"]
        metadata = {
            "triage_phase": "recovery",
            "failure_summary": "Old merge conflict in src/old.py",
            "blocked_reason": "Deterministic worker spawn failure",
        }
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'todo', assignee = 'zf-orchestrator', metadata = ? WHERE id = ?",
                (json.dumps(metadata), task_id),
            )

        moved = move_task(
            task_id,
            TaskMove(status="todo", assignee="zf-builder", actor="user"),
        )
        self.assertTrue(moved["ok"])

        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        saved_meta = json.loads(row[0])
        self.assertNotIn("failure_summary", saved_meta)
        self.assertNotIn("triage_phase", saved_meta)

    def test_recovery_metadata_survives_nonzero_worker_exit(self):
        """A reaper must not overwrite recovery metadata from its old snapshot."""
        from dispatcher.reaper import reap_active_workers

        task_id = create_task(
            TaskCreate(
                title="Recover while worker exits",
                board_slug="test-board",
                status="todo",
                priority="P1",
            )
        )["id"]
        pid = 77881
        execution_id = "execution-before-recovery"
        running_metadata = {
            "worker_pid": pid,
            "worker_execution_id": execution_id,
        }
        with sqlite3.connect(self.db_path) as seed_conn:
            seed_conn.execute(
                "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
                "metadata = ? WHERE id = ?",
                (json.dumps(running_metadata), task_id),
            )

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        proc = MagicMock()
        proc.poll.return_value = 1
        operator_state = {}

        from dispatcher.state_machine import transition_task as apply_transition

        def recover_before_transition(*args, **kwargs):
            recover_task(
                task_id,
                TaskRecoverRequest(
                    guidance="Keep the recovery guidance",
                    actor="user",
                ),
            )
            with sqlite3.connect(self.db_path) as recovered_conn:
                operator_state["row"] = recovered_conn.execute(
                    "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            return apply_transition(*args, **kwargs)

        try:
            with (
                patch(
                    "dispatcher.reaper._current_worker_handle",
                    return_value=(proc, pid),
                ),
                patch(
                    "dispatcher.reaper._worker_process_identity",
                    return_value={"worker": "test"},
                ),
                patch(
                    "dispatcher.reaper._terminate_exited_worker_group",
                    return_value=True,
                ),
                patch(
                    "dispatcher.reaper.transition_task",
                    side_effect=recover_before_transition,
                ),
                patch("dispatcher.reaper._cleanup_reaped_worker"),
            ):
                self.assertEqual(
                    reap_active_workers(conn.cursor(), now=77890, db_path=self.db_path),
                    0,
                )

            row = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            self.assertEqual(tuple(row), tuple(operator_state["row"]))
            self.assertEqual(row["status"], "todo")
            saved_metadata = json.loads(row["metadata"])
            self.assertEqual(
                saved_metadata["orchestrator_guidance"],
                "Keep the recovery guidance",
            )
            self.assertEqual(saved_metadata["recovered_by"], "user")
            self.assertEqual(saved_metadata["worker_execution_id"], execution_id)
        finally:
            conn.close()

    def test_recover_task_guardrail_exceeded(self):
        """Second autonomous recovery attempt by zf-orchestrator is rejected."""
        req = TaskCreate(
            title="Repeat Failure Task",
            board_slug="test-board",
            status="blocked",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        with sqlite3.connect(str(self.db_path)) as conn:
            meta = {
                "blocked_reason_type": "stuck",
                "orchestrator_recovery_count": 1,
            }
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(meta), task_id),
            )
            conn.commit()

        # Orchestrator recovery attempt should raise HTTPException 400
        with self.assertRaises(HTTPException) as ctx:
            recover_task(
                task_id,
                TaskRecoverRequest(
                    guidance="Trying again",
                    actor="zf-orchestrator",
                ),
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("maximum orchestrator recovery limit", ctx.exception.detail)

    def test_recover_task_human_override_allowed(self):
        """A human developer can recover a task even if orchestrator recovery limit was reached."""
        req = TaskCreate(
            title="Human Recover Task",
            board_slug="test-board",
            status="blocked",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        with sqlite3.connect(str(self.db_path)) as conn:
            meta = {
                "blocked_reason_type": "stuck",
                "orchestrator_recovery_count": 1,
            }
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(meta), task_id),
            )
            conn.commit()

        # Human recovery succeeds
        res = recover_task(
            task_id,
            TaskRecoverRequest(
                guidance="Human fixed the environment",
                actor="user",
            ),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "todo")

    @unittest.skipUnless(sys.platform == "linux", "Linux worker identity required")
    def test_recovered_tracked_child_exit_is_reaped_before_redispatch(self):
        self.assertEqual(self._recovered_child_redispatch(race=False), 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux worker identity required")
    def test_recover_between_handoff_snapshot_and_stop(self):
        self.assertEqual(self._recovered_child_redispatch(race=True), 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux worker identity required")
    def test_recover_during_pr_create_no_diff(self):
        self.assertEqual(self._recovered_child_redispatch(race=True, no_diff=True), 0)

    def _recovered_child_redispatch(self, *, race, no_diff=False):
        """Recover revokes PR handoff teardown while keeping the live worker's slot."""
        import dispatcher
        from dispatcher import scheduler
        from dispatcher.config import _active_workers
        from dispatcher.process_manager import (
            _register_active_worker,
            _worker_identity_for_process,
        )

        task_id = create_task(
            TaskCreate(
                title="Re-dispatch after recovered worker exits",
                priority="P0",
                board_slug="test-board",
                status="running",
            )
        )["id"]
        queued_id = create_task(
            TaskCreate(
                title="Another queued task",
                board_slug="test-board",
                status="todo",
                priority="P3",
            )
        )["id"]
        worker = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
        assert worker.stdin is not None
        self.addCleanup(worker.wait, timeout=5)
        self.addCleanup(worker.stdin.close)
        identity = _worker_identity_for_process(worker, self.db_path, "a" * 32)
        self.assertIsNotNone(identity)
        pr_url = "" if no_diff else "https://github.com/example/test/pull/1"
        evidence = {
            "worker_pid": worker.pid,
            "worker_execution_id": "old-execution",
            "worker_process_identity": identity,
            "sessions": [{"session_id": "old-session", "status": "ongoing"}],
        }
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('max_concurrent_llm_workers', '1', 1)"
            )
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, metadata = ?, workspace_path = ?, pr_url = ? WHERE id = ?",
                (
                    worker.pid,
                    json.dumps(
                        {
                            **evidence,
                            "awaiting_pr": True,
                            "reviewer_handoff_pending": not no_diff,
                            "reviewer_handoff_worker_stop_unconfirmed": True,
                            "last_reviewer_handoff_error": "retry builder teardown",
                            "review_cap_reached": True,
                            "review_round": 2,
                        }
                    ),
                    str(workspace),
                    pr_url,
                    task_id,
                ),
            )
            conn.commit()
        spawn = MagicMock(return_value=(9292, "replacement-session"))

        def recover():
            with patch("dispatcher.process_manager.os.killpg") as killpg:
                result = recover_task(task_id, TaskRecoverRequest(actor="user"))
            killpg.assert_not_called()
            self.assertEqual(result["status"], "todo")

        stop_evidence = scheduler._worker_stop_evidence

        def recover_after_snapshot(row, meta):
            recover()
            return stop_evidence(row, meta)

        def git_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "pr", "create"]:
                recover()
                raise subprocess.CalledProcessError(1, cmd, stderr="No commits between")
            return subprocess.CompletedProcess(
                cmd, int(cmd[:3] == ["gh", "pr", "view"]), "", ""
            )

        with (
            patch.dict(os.environ),
            patch.dict(_active_workers),
            patch.multiple(
                dispatcher,
                get_dispatcher_lock_path=lambda: workspace / "dispatcher.lock",
                spawn_agent_worker=spawn,
                reap_active_workers=MagicMock(return_value=0),
                reap_active_scanners=MagicMock(),
                clean_stale_git_locks=MagicMock(return_value=0),
                resolve_task_repo_path=MagicMock(return_value=workspace),
                check_unresolved_conflicts_safe=MagicMock(return_value=(True, [], "")),
                get_git_dir=MagicMock(return_value=None),
                get_status_files=MagicMock(return_value=([], [])),
                run_deterministic_precommit=MagicMock(return_value=(True, "", 0)),
                run_deterministic_slop_gate=MagicMock(return_value=(True, "", 0)),
            ),
            patch.multiple(
                scheduler,
                _safe_task_workspace_path=MagicMock(return_value=str(workspace)),
                _poll_pr_and_route_review=MagicMock(return_value=False),
            ),
            patch.object(scheduler, "_remove_packaging_worktrees") as remove,
            patch.object(
                dispatcher, "pull_and_merge_main", return_value=(True, [], "")
            ) as merge,
            patch.object(
                dispatcher, "stop_task_worker", wraps=dispatcher.stop_task_worker
            ) as mock_stop,
            patch.object(
                scheduler,
                "_worker_stop_evidence",
                side_effect=stop_evidence if no_diff else recover_after_snapshot,
            ) as snapshot,
            patch(
                "dispatcher.process_manager.terminate_worker_process", return_value=False
            ) as terminate,
        ):
            os.environ.pop("ZEROFACTORY_SKIP_GIT", None)
            self.assertTrue(
                _register_active_worker(task_id, worker, self.db_path, identity)
            )
            if not race:
                recover()
            if no_diff:
                with patch.object(scheduler.subprocess, "run", side_effect=git_run):
                    self.assertTrue(scheduler.run_dispatch_cycle(self.db_path)["ok"])
            else:
                self.assertTrue(scheduler.run_dispatch_cycle(self.db_path)["ok"])
            terminate.assert_not_called()
            mock_stop.assert_not_called()
            remove.assert_not_called()
            spawn.assert_not_called()
            self.assertEqual(merge.call_count, int(no_diff))
            merge.reset_mock()
            self.assertIsNone(worker.poll())
            with sqlite3.connect(str(self.db_path)) as conn:
                status, pid, url, raw_meta, path = conn.execute(
                    "SELECT status, worker_pid, pr_url, metadata, workspace_path FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            self.assertEqual(
                (status, pid, url, path), ("todo", worker.pid, pr_url, str(workspace))
            )
            saved = json.loads(raw_meta)
            self.assertIsInstance(saved.pop("last_recovered_at"), int)
            self.assertEqual(saved.pop("previous_execution_turn")["worker_execution_id"], evidence["worker_execution_id"])
            self.assertEqual(saved, {**evidence, "recovered_by": "user"})
            worker.stdin.close()
            os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT)
            self.assertTrue(scheduler.run_dispatch_cycle(self.db_path)["ok"])
            self.assertNotIn(task_id, _active_workers)

        spawn.assert_called_once()
        merge.assert_called_once()
        mock_stop.assert_not_called()
        self.assertEqual(worker.returncode, 0)
        with sqlite3.connect(str(self.db_path)) as conn:
            rows = conn.execute("SELECT id, status, worker_pid FROM tasks").fetchall()
        self.assertCountEqual(
            rows, [(task_id, "running", 9292), (queued_id, "todo", None)]
        )
        return (remove if no_diff else snapshot).call_count

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_recover_during_spawn_defers_without_stopping_or_duplicate_launch(self):
        """Public Recover during startup preserves the worker for liveness deferral."""
        saved_meta = self._assert_recover_during_spawn(attachment_fails=False)
        self.assertEqual(saved_meta["session_id"], "inflight-session")

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_recover_during_spawn_survives_attachment_retry(self):
        saved_meta = self._assert_recover_during_spawn(attachment_fails=True)
        self.assertNotIn("session_id", saved_meta)

    def _assert_recover_during_spawn(self, *, attachment_fails):
        import dispatcher
        from dispatcher import scheduler
        from dispatcher.config import _active_workers

        task_id = create_task(
            TaskCreate(
                title="Recover during worker startup",
                board_slug="test-board",
                status="todo",
            )
        )["id"]
        workspace = self.db_path.parent / "startup-worktree"
        workspace.mkdir(exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE tasks SET workspace_path = ? WHERE id = ?",
                (str(workspace), task_id),
            )
        workers = []
        spawn_calls = []

        def spawn(*args, **kwargs):
            spawn_calls.append(args)
            worker = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            workers.append(worker)
            _active_workers[task_id] = worker
            for _ in range(2):  # A repeated Recover must not revoke the first deferral.
                recovered = recover_task(task_id, TaskRecoverRequest(actor="user"))
                self.assertEqual(recovered["status"], "todo")
            return worker.pid, "inflight-session"

        attach = scheduler._attach_spawned_worker

        def attach_worker(*args, **kwargs):
            if attachment_fails and not kwargs.get("recovered_only"):
                raise sqlite3.OperationalError("attachment failed")
            return attach(*args, **kwargs)

        try:
            with (
                patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": "1"}),
                patch.dict(_active_workers, {}, clear=True),
                patch.object(
                    dispatcher,
                    "get_dispatcher_lock_path",
                    return_value=self.db_path.parent / "dispatcher.lock",
                ),
                patch.object(dispatcher, "setup_worktree", return_value=str(workspace)),
                patch.object(dispatcher, "spawn_agent_worker", side_effect=spawn),
                patch.object(dispatcher, "reap_active_workers", return_value=0),
                patch.object(dispatcher, "reap_active_scanners"),
                patch.object(dispatcher, "clean_stale_git_locks", return_value=0),
                patch.object(dispatcher, "stop_task_worker") as mock_stop,
                patch.object(
                    scheduler, "_attach_spawned_worker", side_effect=attach_worker
                ),
            ):
                for _ in range(3):
                    self.assertTrue(scheduler.run_dispatch_cycle(self.db_path)["ok"])

            self.assertEqual(len(spawn_calls), 1)
            mock_stop.assert_not_called()
            self.assertIsNone(workers[0].poll())
            with sqlite3.connect(str(self.db_path)) as conn:
                row = conn.execute(
                    "SELECT status, worker_pid, metadata FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM superseded_worker_stops WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                )
            self.assertEqual(row[0], "todo")
            self.assertEqual(row[1], workers[0].pid)
            saved_meta = json.loads(row[2])
            self.assertEqual(saved_meta["sessions"][-1]["status"], "ongoing")
            self.assertNotIn("recovered_worker_execution_id", saved_meta)
            self.assertNotIn("worker_execution_id", saved_meta)
            return saved_meta
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.terminate()
                worker.wait(timeout=5)

    @patch("subprocess.run")
    def test_report_task_bug_duplicate_detection(self, mock_run):
        """Detects existing open issue on hotcode-dev/zerofactory and avoids duplicate creation."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "number": 105,
                        "title": "SQLite operational error database is locked",
                        "url": "https://github.com/hotcode-dev/zerofactory/issues/105",
                    }
                ]
            ),
        )

        req = TaskCreate(
            title="Database Locked Crash",
            board_slug="test-board",
            status="running",
        )
        task_id = create_task(req)["id"]

        res = report_task_bug(
            task_id,
            TaskReportBugRequest(
                title="SQLite operational error database is locked",
                body="Database lock during concurrent dispatch tick",
                actor="zf-orchestrator",
                create_issue=True,
            ),
        )

        self.assertTrue(res["ok"])
        self.assertTrue(res.get("duplicate"))
        self.assertEqual(
            res["issue_url"], "https://github.com/hotcode-dev/zerofactory/issues/105"
        )

        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(row["status"], "blocked")
            meta = json.loads(row["metadata"])
            self.assertEqual(meta["blocked_reason_type"], "human-gate")
            self.assertIn("105", meta["blocked_reason"])
            self.assertEqual(row["blocked_reason"], meta["blocked_reason"])

    @patch("subprocess.run")
    def test_report_task_bug_create_success(self, mock_run):
        """Creates new issue on hotcode-dev/zerofactory when no duplicate exists."""
        # 1. First run: check existing issues (empty)
        list_res = MagicMock(returncode=0, stdout="[]")
        # 2. Second run: create issue
        create_res = MagicMock(
            returncode=0,
            stdout="https://github.com/hotcode-dev/zerofactory/issues/120\n",
        )
        mock_run.side_effect = [list_res, create_res]

        req = TaskCreate(
            title="Worktree isolation error",
            board_slug="test-board",
            status="running",
        )
        task_id = create_task(req)["id"]

        res = report_task_bug(
            task_id,
            TaskReportBugRequest(
                title="Git worktree add failed with exit code 128",
                body="Fatal: cannot create worktree directory",
                actor="zf-orchestrator",
                create_issue=True,
            ),
        )

        self.assertTrue(res["ok"])
        self.assertFalse(res.get("duplicate", False))
        self.assertEqual(
            res["issue_url"], "https://github.com/hotcode-dev/zerofactory/issues/120"
        )

        # Verify ISSUE_TEMPLATE compliance: title [Bug]: prefix, bug/zerofactory labels, template markdown headers
        gh_create_cmd = mock_run.call_args_list[1][0][0]
        self.assertIn("--label", gh_create_cmd)
        self.assertIn("bug,zerofactory", gh_create_cmd)
        self.assertIn(
            "[Bug]: Git worktree add failed with exit code 128", gh_create_cmd
        )
        body_arg = gh_create_cmd[gh_create_cmd.index("--body") + 1]
        self.assertIn("### Problem Description", body_arg)
        self.assertIn("### Steps to Reproduce", body_arg)
        self.assertIn("### Expected vs Actual Behavior", body_arg)
        self.assertIn("### Zero Factory AI Investigation", body_arg)
        self.assertIn(
            "- [x] Request Zero Factory AI to investigate, reproduce, and prepare triage task",
            body_arg,
        )

        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(row["status"], "blocked")
            meta = json.loads(row["metadata"])
            self.assertEqual(row["blocked_reason"], meta["blocked_reason"])
            self.assertEqual(
                meta["zf_bug_report"]["issue_url"],
                "https://github.com/hotcode-dev/zerofactory/issues/120",
            )

    @patch("subprocess.run")
    def test_report_task_bug_optional_local_recording_default(self, mock_run):
        """When issue creation is not requested (default False), records defect locally without calling gh."""
        req = TaskCreate(
            title="Internal deadlock error",
            board_slug="test-board",
            status="running",
        )
        task_id = create_task(req)["id"]

        res = report_task_bug(
            task_id,
            TaskReportBugRequest(
                title="Internal dispatcher threading exception",
                body="Thread deadlocked on lock acquisition",
                actor="zf-orchestrator",
            ),
        )

        mock_run.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("issue_created", True))
        self.assertIsNone(res.get("issue_url"))
        self.assertIn("skipped", res["message"])

        with sqlite3.connect(str(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(row["status"], "blocked")
            meta = json.loads(row["metadata"])
            self.assertEqual(row["blocked_reason"], meta["blocked_reason"])
            self.assertFalse(meta["zf_bug_report"]["issue_created"])
            self.assertEqual(
                meta["zf_bug_report"]["title"],
                "Internal dispatcher threading exception",
            )
            self.assertIn(
                "Internal dispatcher threading exception", meta["blocked_reason"]
            )

    @patch("subprocess.run")
    def test_report_task_bug_explicit_no_issue(self, mock_run):
        """When create_issue=False is passed explicitly, skips gh even if global setting is enabled."""
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('auto_create_github_issues', 'true', 100)"
            )
            conn.commit()

        req = TaskCreate(
            title="Internal hook error",
            board_slug="test-board",
            status="running",
        )
        task_id = create_task(req)["id"]

        res = report_task_bug(
            task_id,
            TaskReportBugRequest(
                title="Hook callback raised exception",
                body="Error in on_dispatch_tick",
                actor="user",
                create_issue=False,
            ),
        )

        mock_run.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("issue_created", True))

    def test_cli_recover_command(self):
        """CLI recover subcommand invokes _recover_task and prints confirmation."""
        import io
        import contextlib
        import argparse
        import __init__ as zf_cli

        fake_ctx = MagicMock()
        zf_cli.register(fake_ctx)
        cmd_runner = fake_ctx.register_cli_command.call_args[1]["handler_fn"]

        req = TaskCreate(
            title="CLI Recover Task",
            board_slug="test-board",
            status="blocked",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        args = argparse.Namespace(
            action="recover",
            task_id=task_id,
            guidance="Fix syntax on line 10",
            actor="zf-orchestrator",
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_runner(args)

        out = buf.getvalue()
        self.assertIn("Recovered task", out)
        self.assertIn(task_id, out)
        self.assertIn("Fix syntax on line 10", out)

    @patch("subprocess.run")
    def test_cli_report_bug_command(self, mock_run):
        """CLI report-bug subcommand invokes _report_task_bug and prints issue URL."""
        import io
        import contextlib
        import argparse
        import __init__ as zf_cli

        fake_ctx = MagicMock()
        zf_cli.register(fake_ctx)
        cmd_runner = fake_ctx.register_cli_command.call_args[1]["handler_fn"]

        list_res = MagicMock(returncode=0, stdout="[]")
        create_res = MagicMock(
            returncode=0,
            stdout="https://github.com/hotcode-dev/zerofactory/issues/130\n",
        )
        mock_run.side_effect = [list_res, create_res]

        req = TaskCreate(
            title="CLI Report Bug Task",
            board_slug="test-board",
            status="running",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        args = argparse.Namespace(
            action="report-bug",
            task_id=task_id,
            title="Subprocess deadlock in git worktree add",
            body="Deadlock trace in git_ops.py",
            actor="zf-orchestrator",
            create_issue=True,
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_runner(args)

        out = buf.getvalue()
        self.assertIn("Zero Factory defect reported to hotcode-dev/zerofactory", out)
        self.assertIn("issues/130", out)

    @patch("subprocess.run")
    def test_cli_report_bug_no_issue_command(self, mock_run):
        """CLI report-bug with --no-issue records defect locally without calling gh."""
        import io
        import contextlib
        import argparse
        import __init__ as zf_cli

        fake_ctx = MagicMock()
        zf_cli.register(fake_ctx)
        cmd_runner = fake_ctx.register_cli_command.call_args[1]["handler_fn"]

        req = TaskCreate(
            title="CLI Report Bug No Issue Task",
            board_slug="test-board",
            status="running",
            priority="P1",
        )
        task_id = create_task(req)["id"]

        args = argparse.Namespace(
            action="report-bug",
            task_id=task_id,
            title="Worker crash on invalid json",
            body="Syntax error trace",
            actor="user",
            create_issue=False,
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_runner(args)

        gh_calls = [
            c
            for c in mock_run.call_args_list
            if c.args and c.args[0] and c.args[0][0] == "gh"
        ]
        self.assertEqual(len(gh_calls), 0)
        out = buf.getvalue()
        self.assertIn("Zero Factory defect recorded locally", out)
        self.assertIn("GitHub issue creation skipped", out)

    def test_cli_check_stuck_reports_deferred_marker_failures(self):
        import argparse
        import contextlib
        import io

        import __init__ as zf_cli
        import dispatcher

        fake_ctx = MagicMock()
        with patch.object(zf_cli, "_should_auto_start_dispatcher", return_value=False):
            zf_cli.register(fake_ctx)
        cmd_runner = fake_ctx.register_cli_command.call_args[1]["handler_fn"]
        args = argparse.Namespace(
            action="check-stuck",
            timeout=None,
            inactivity=None,
            task=None,
            reap=True,
        )
        result = {
            "ok": True,
            "reaped_count": 0,
            "reaped_tasks": [],
            "deferred_count": 1,
            "deferred_tasks": [
                {"id": "t-marker-failure", "reason": "marker store unavailable"}
            ],
        }
        output = io.StringIO()
        with (
            patch.object(zf_cli, "init_db"),
            patch.object(dispatcher, "check_stuck_tasks", return_value=[]),
            patch.object(dispatcher, "reap_stuck_tasks", return_value=result),
            contextlib.redirect_stdout(output),
        ):
            cmd_runner(args)

        text = output.getvalue()
        self.assertIn("Deferred 1 stuck task", text)
        self.assertIn("t-marker-failure: marker store unavailable", text)
        self.assertNotIn("No stuck tasks needed reaping", text)

    def test_sanitize_defect_body(self):
        """Sanitizer redacts home dir, API keys, and session tokens."""
        from dashboard.routes.tasks import _sanitize_defect_body
        from pathlib import Path

        home = str(Path.home())
        raw_text = f"Crash at {home}/git/myrepo with key sk-12345678901234567890 and token ghp_abcdefghijklmnopqrstu"
        sanitized = _sanitize_defect_body(raw_text)

        self.assertNotIn(home, sanitized)
        self.assertIn("~/git/myrepo", sanitized)
        self.assertNotIn("sk-12345678901234567890", sanitized)
        self.assertIn("sk-***REDACTED***", sanitized)
        self.assertNotIn("ghp_abcdefghijklmnopqrstu", sanitized)
        self.assertIn("ghp_***REDACTED***", sanitized)
