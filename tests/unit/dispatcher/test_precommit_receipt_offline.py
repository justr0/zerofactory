"""Offline gate: python3 -S -m unittest discover -s tests/unit/dispatcher -p test_precommit_receipt_offline.py."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

import dispatcher
from dispatcher import process_manager, reaper, scheduler


class PrecommitReceiptLifecycle(unittest.TestCase):
    pid = 827361
    task = "zf-offline-gate-rejection"
    execution = "offline-builder-execution"
    receipt = "pending_precommit_failure"

    def setUp(self):
        stack = self.enterContext(ExitStack())
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = root / "task.db"
        self.work = root / "checkout"
        self.build = self.work / "build"
        self.build.mkdir(parents=True)
        (self.build / "artifact").write_text("owned build output", encoding="utf-8")
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "HOME": str(root),
                    "HERMES_HOME": str(root / "hermes"),
                    "ZEROFACTORY_DB": str(self.db),
                    "ZEROFACTORY_SKIP_GIT": "",
                    "ZEROFACTORY_SKIP_WORKER_SPAWN": "",
                    "ZEROFACTORY_SKIP_DISPATCHER": "1",
                    "ZEROFACTORY_MAX_PRECOMMIT_RETRIES": "3",
                },
            )
        )
        self.conn = stack.enter_context(closing(sqlite3.connect(self.db)))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, description TEXT,
                status TEXT, assignee TEXT, metadata TEXT, workspace_path TEXT,
                workspace_kind TEXT, branch_name TEXT, pr_url TEXT, worker_pid INTEGER,
                started_at INTEGER, updated_at INTEGER, created_at INTEGER,
                board_slug TEXT, repo_alias TEXT, tenant TEXT, priority TEXT,
                skills TEXT, tags TEXT, blocked_reason TEXT);
            CREATE TABLE task_links (parent_id TEXT, child_id TEXT, link_type TEXT);
            CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT,
                author TEXT, body TEXT, created_at INTEGER);
            CREATE TABLE task_activity (id INTEGER PRIMARY KEY, task_id TEXT,
                actor TEXT, action TEXT, details TEXT, created_at INTEGER);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE boards (slug TEXT PRIMARY KEY, max_concurrent_running INTEGER);
        """)
        self.identity = {
            "version": 2,
            "pid": self.pid,
            "pgid": self.pid,
            "start_time": 1,
            "boot_id": "offline-boot",
            "token": "a" * 32,
            "db_path": str(self.db),
            "pid_namespace": [1, 2],
        }
        meta = {
            "awaiting_pr": True,
            "worker_execution_id": self.execution,
            "worker_process_identity": self.identity,
            "worker_pid": self.pid,
            "session_id": "builder-session",
            "started_at": 1,
            "sessions": [
                {
                    "session_id": "builder-session",
                    "pid": self.pid,
                    "status": "ongoing",
                    "worker_execution_id": self.execution,
                }
            ],
        }
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO tasks (id,title,status,assignee,metadata,workspace_path,
                    workspace_kind,branch_name,worker_pid,started_at,updated_at,created_at)
                VALUES (?, 'Rejected gate', 'running', 'zf-builder', ?, ?, 'dir', ?, ?, 1, 1, 1)
            """,
                (
                    self.task,
                    json.dumps(meta),
                    str(self.work),
                    f"task/{self.task}",
                    self.pid,
                ),
            )

        self.clean_locks = stack.enter_context(
            patch.object(dispatcher, "clean_stale_git_locks")
        )
        stack.enter_context(patch.object(dispatcher, "get_git_dir", return_value=None))
        stack.enter_context(
            patch.object(dispatcher, "get_status_files", return_value=([], []))
        )
        stack.enter_context(
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            )
        )
        stack.enter_context(
            patch.object(
                dispatcher,
                "get_dispatcher_lock_path",
                return_value=root / "dispatcher.lock",
            )
        )
        stack.enter_context(
            patch.object(dispatcher, "reap_active_scanners", return_value=0)
        )
        self.spawn = stack.enter_context(
            patch.object(
                dispatcher,
                "spawn_agent_worker",
                side_effect=AssertionError(
                    "writer dispatched while gate receipt is unsettled"
                ),
            )
        )
        self.precommit = stack.enter_context(
            patch.object(dispatcher, "run_deterministic_precommit")
        )
        self.slop = stack.enter_context(
            patch.object(dispatcher, "run_deterministic_slop_gate")
        )
        self.confirmed = False
        self.on_stop = None
        self.probe = stack.enter_context(
            patch.object(
                process_manager,
                "_worker_process_group_gone",
                side_effect=self.probe_owned_group,
            )
        )
        stack.enter_context(
            patch.object(process_manager, "terminate_process_group", return_value=False)
        )

    def probe_owned_group(self, proc, pid, identity):
        self.assertIsNone(proc)
        self.assertEqual((pid, identity), (self.pid, self.identity))
        self.assertTrue((self.build / "artifact").is_file())
        # A second connection can acquire a writer during process teardown.
        with closing(sqlite3.connect(self.db, timeout=0)) as other, other:
            other.execute("BEGIN IMMEDIATE")
            if self.on_stop:
                self.on_stop(other)
        return self.confirmed

    def current(self):
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (self.task,)
        ).fetchone()
        return row, json.loads(row["metadata"])

    def package(self, row, meta):
        return scheduler._package_candidate_safely(
            self.conn,
            self.conn.cursor(),
            row,
            meta,
            str(self.work),
            self.work,
            None,
            None,
            self.db,
            10,
        )

    def test_timeout_receipt_precedes_reaping_and_build_cleanup(self):
        self.precommit.return_value = False, "fixture build timed out", -1
        self.assertFalse(self.package(*self.current()))
        row, saved = self.current()
        self.assertEqual((row["status"], row["worker_pid"]), ("running", self.pid))
        self.assertEqual(
            (saved["precommit_retries"], saved["last_precommit_error"]),
            (1, "fixture build timed out"),
        )
        self.assertTrue(self.build.exists())
        self.assertFalse(self.conn.in_transaction)
        activity_query = (
            "SELECT actor, details FROM task_activity "
            "WHERE task_id = ? AND action = 'precommit_retry_deferred'"
        )
        waiting = self.conn.execute(activity_query, (self.task,)).fetchall()
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["actor"], "dispatcher")
        self.assertIn("confirmed worker teardown", waiting[0]["details"])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM task_comments").fetchone())

        # Repeated cycles must not run the gate again, mutate the checkout, or
        # dispatch a writer even well past the generic orphan/timeout grace.
        for _ in range(2):
            result = scheduler.run_dispatch_cycle(self.db)
            self.assertTrue(result["ok"] and not result.get("skipped"), result)
            self.assertEqual(self.current()[1], saved)
        self.precommit.assert_called_once()
        self.clean_locks.assert_called_once()
        self.slop.assert_not_called()
        self.spawn.assert_not_called()
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(
            self.conn.execute(activity_query, (self.task,)).fetchall(), waiting
        )
        self.assertIsNone(self.conn.execute("SELECT 1 FROM task_comments").fetchone())

        self.confirmed = True
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10000, self.db), 1
        )
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10001, self.db), 0
        )
        row, saved = self.current()
        self.assertEqual(
            (row["status"], row["assignee"], row["worker_pid"]),
            ("todo", "zf-builder", None),
        )
        self.assertFalse(self.build.exists())
        self.assertNotIn(self.receipt, saved)
        self.assertNotIn("worker_execution_id", saved)
        self.assertEqual(saved["precommit_retries"], 1)
        self.assertEqual(saved["sessions"][0]["status"], "finished")
        self.assertEqual(saved["last_precommit_error"], "fixture build timed out")
        notes = self.conn.execute("SELECT body FROM task_comments").fetchall()
        self.assertEqual(len(notes), 1)
        self.assertIn("fixture build timed out", notes[0][0])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE action = 'precommit_failed_retry'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(activity_query, (self.task,)).fetchall(), waiting
        )
        self.precommit.assert_called_once()

    def test_activity_insert_failure_rolls_back_gate_receipt_and_retry_charge(self):
        self.conn.executescript("""
            CREATE TRIGGER reject_deferred_activity BEFORE INSERT ON task_activity
            WHEN NEW.action = 'precommit_retry_deferred'
            BEGIN
                SELECT RAISE(ABORT, 'activity insert rejected');
            END;
        """)
        original = self.current()
        self.precommit.return_value = False, "fixture build timed out", -1

        self.assertFalse(self.package(*original))

        self.assertEqual(self.current(), original)
        self.assertFalse(self.conn.in_transaction)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM task_activity").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM task_comments").fetchone())
        self.assertTrue(self.build.exists())

    def test_slop_receipt_exhausts_existing_budget_and_preserves_diagnostic(self):
        _, meta = self.current()
        meta["precommit_retries"] = 3
        with self.conn:
            self.conn.execute("UPDATE tasks SET metadata = ?", (json.dumps(meta),))
        self.precommit.return_value = True, "", 0
        self.slop.return_value = (
            False,
            "[untested_production_diff] actual slop violation",
            1,
        )
        self.assertFalse(self.package(*self.current()))
        pending = self.current()[1]
        self.assertEqual(pending["precommit_retries"], 4)
        self.confirmed = True
        self.conn.executescript("""
            CREATE TRIGGER reject_retry_history BEFORE INSERT ON task_activity
            WHEN NEW.action = 'precommit_failed'
            BEGIN SELECT RAISE(ABORT, 'injected activity failure'); END;
        """)
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10000, self.db), 0
        )
        self.assertEqual(self.current()[0]["status"], "running")
        self.assertEqual(self.current()[1], pending)
        self.conn.execute("DROP TRIGGER reject_retry_history")
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10001, self.db), 1
        )
        row, meta = self.current()
        self.assertEqual(
            (row["status"], row["assignee"], meta["triage_phase"]),
            ("todo", "zf-orchestrator", "recovery"),
        )
        self.assertEqual(meta["precommit_retries"], 4)
        self.assertIn("actual slop violation", meta["last_precommit_error"])
        self.assertIn(
            "actual slop violation",
            self.conn.execute("SELECT body FROM task_comments").fetchone()[0],
        )
        self.assertNotIn(self.receipt, meta)
        self.assertTrue(self.build.exists())
        self.slop.assert_called_once()

    def test_reassignment_during_stop_does_not_receive_stale_accounting(self):
        self.precommit.return_value = False, "old owner's rejection", -1
        self.on_stop = lambda conn: conn.execute("UPDATE tasks SET assignee = 'human'")
        self.assertFalse(self.package(*self.current()))
        row, meta = self.current()
        self.assertEqual(row["assignee"], "human")
        self.assertNotIn(self.receipt, meta)
        self.assertNotIn("precommit_retries", meta)
        self.assertNotIn("last_precommit_error", meta)
        self.assertTrue(self.build.exists())

    def test_missing_worker_target_cannot_be_reaped_as_an_orphan(self):
        with self.conn:
            self.conn.execute(
                "UPDATE tasks SET worker_pid = NULL, started_at = NULL, metadata = ?",
                (
                    json.dumps(
                        {"awaiting_pr": True, "worker_teardown_unconfirmed": True}
                    ),
                ),
            )
        self.precommit.return_value = False, "orphan-shaped rejection", -1
        self.assertFalse(self.package(*self.current()))
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10000, self.db), 0
        )
        row, meta = self.current()
        self.assertEqual(row["status"], "running")
        self.assertEqual(meta["last_precommit_error"], "orphan-shaped rejection")
        self.assertEqual(meta["precommit_retries"], 1)
        self.assertTrue(self.build.exists())
        self.probe.assert_not_called()

    def test_receipt_cannot_stop_a_replacement_worker(self):
        self.precommit.return_value = False, "old worker's rejection", 1
        self.assertFalse(self.package(*self.current()))
        _, meta = self.current()
        meta["worker_execution_id"] = "replacement-worker"
        with self.conn:
            self.conn.execute("UPDATE tasks SET metadata = ?", (json.dumps(meta),))
        self.confirmed = True
        self.assertEqual(
            reaper.reap_active_workers(self.conn.cursor(), 10000, self.db), 0
        )
        self.probe.assert_called_once()
        self.assertEqual(self.current()[0]["status"], "running")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM task_comments").fetchone())
