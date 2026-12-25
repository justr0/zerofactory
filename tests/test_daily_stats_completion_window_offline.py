"""Offline regression for the daily metrics report's completion window."""

import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import zf_daily_stats


class DailyStatsCompletionWindowOffline(unittest.TestCase):
    def test_velocity_counts_activity_in_the_inclusive_snapshot_window(self):
        now = 1_800_000_000
        cutoff = now - 86400
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "board.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE boards (slug TEXT PRIMARY KEY, created_at INTEGER);
                    CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,
                        assignee TEXT, description TEXT, metadata TEXT,
                        board_slug TEXT DEFAULT 'stats', priority INTEGER,
                        created_at INTEGER, updated_at INTEGER);
                    CREATE TABLE task_activity (task_id TEXT, action TEXT, details TEXT,
                        created_at INTEGER);
                    INSERT INTO boards VALUES ('stats', 1);
                    """
                )
                conn.executemany(
                    "INSERT INTO tasks (id, title, status, updated_at) VALUES (?, ?, ?, ?)",
                    (
                        ("at-now", "At snapshot", "done", now + 1),
                        ("recompleted", "Completed again", "todo", now - 5),
                        ("at-cutoff", "At cutoff", "done", cutoff - 1),
                        ("ahead", "After snapshot", "done", now),
                        ("behind", "Before cutoff", "done", now),
                    ),
                )
                conn.executemany(
                    "INSERT INTO task_activity VALUES (?, 'status_change', ?, ?)",
                    (
                        ("at-now", "running -> done", now),
                        ("recompleted", "running -> done", now - 10),
                        ("recompleted", "done -> todo", now - 5),
                        ("recompleted", "running -> done", now - 60),
                        ("recompleted", "done -> todo", now - 30),
                        ("at-cutoff", "running -> done", cutoff),
                        ("ahead", "running -> done", now + 1),
                        ("behind", "running -> done", cutoff - 1),
                    ),
                )

            stdout = io.StringIO()
            with (
                patch.dict(os.environ, ZEROFACTORY_DB=str(db_path)),
                patch.object(zf_daily_stats.time, "time", return_value=now),
                redirect_stdout(stdout),
            ):
                zf_daily_stats.run_daily_stats()

        _, _, velocity = stdout.getvalue().partition("#### 24-Hour Velocity:\n")
        self.assertEqual(
            velocity.partition("\n\n")[0],
            "- **Tasks Completed in Last 24h:** 4\n"
            "  - `at-now`: At snapshot (stats)\n"
            "  - `recompleted`: Completed again (stats)\n"
            "  - `recompleted`: Completed again (stats)\n"
            "  - `at-cutoff`: At cutoff (stats)",
        )
