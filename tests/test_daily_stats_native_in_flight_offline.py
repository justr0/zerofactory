"""Offline regression for the daily metrics report's native job visibility."""

import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import zf_daily_stats


class DailyStatsNativeInFlightOffline(unittest.TestCase):
    def test_native_active_phases_are_not_reported_as_blockers(self):
        now = 1_800_000_000
        native_jobs = (
            ("native-starting", "Starting build", "starting"),
            ("native-running", "Running build", "running"),
            ("native-queued", "Queued build", "queued"),
            ("native-held", "Held build", "held"),
            ("native-packaged", "Packaged build", "packaged"),
            ("native-cancelled", "Cancelled build", "cancelled"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "board.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE boards (slug TEXT PRIMARY KEY, created_at INTEGER);
                    CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,
                        assignee TEXT DEFAULT 'operator', description TEXT, metadata TEXT,
                        board_slug TEXT DEFAULT 'stats', priority INTEGER DEFAULT 2,
                        created_at INTEGER, updated_at INTEGER);
                    CREATE TABLE task_activity (task_id TEXT, action TEXT, details TEXT,
                        created_at INTEGER);
                    CREATE TABLE native_jobs (task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                        phase TEXT, created_at INTEGER);
                    INSERT INTO boards VALUES ('stats', 1);
                    """
                )
                conn.executemany(
                    "INSERT INTO tasks (id, title, status, updated_at) VALUES (?, ?, ?, ?)",
                    [
                        (task_id, title, "blocked", now)
                        for task_id, title, _ in native_jobs
                    ]
                    + [
                        ("ordinary-blocker", "Needs a decision", "blocked", now),
                        ("legacy-running", "Legacy build", "running", now - 240),
                    ],
                )
                conn.executemany(
                    "INSERT INTO native_jobs VALUES (?, ?, ?)",
                    ((task_id, phase, now) for task_id, _, phase in native_jobs),
                )

            stdout = io.StringIO()
            with (
                patch.dict(os.environ, ZEROFACTORY_DB=str(db_path)),
                patch.object(zf_daily_stats.time, "time", return_value=now),
                redirect_stdout(stdout),
            ):
                self.assertEqual(zf_daily_stats.run_daily_stats(), 0)

        report = stdout.getvalue()
        self.assertIn(
            "#### Native Intake In Flight (2 tasks):\n"
            "- `native-running`: Running build (phase: `running`)\n"
            "- `native-starting`: Starting build (phase: `starting`)\n\n",
            report,
        )
        _, heading, rest = report.partition("#### ⚠ Active Blockers (5 tasks):\n")
        self.assertTrue(heading, report)
        blockers = rest.partition("\n\n")[0]
        self.assertCountEqual(
            [line.split("`")[1] for line in blockers.splitlines()],
            [
                "ordinary-blocker",
                "native-queued",
                "native-held",
                "native-packaged",
                "native-cancelled",
            ],
        )
        self.assertIn(
            "#### ⚡ Currently In-Flight (1 tasks):\n"
            "- `legacy-running` (operator): Legacy build (active for 4m)\n\n",
            report,
        )
        self.assertIn("| `blocked` | 7 |", report)
        self.assertIn("| `running` | 1 |", report)
        self.assertIn("| **Total** | **8** |", report)
