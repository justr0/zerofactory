"""Offline regression for metadata handling in the daily blocker report."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import zf_daily_stats


class DailyStatsBlockerMetadataOffline(unittest.TestCase):
    def assert_blocker_rows(self, cases):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "board.db"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE boards (slug TEXT PRIMARY KEY, created_at INTEGER);
                    CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,
                        assignee TEXT, description TEXT, metadata TEXT, board_slug TEXT,
                        priority INTEGER, created_at INTEGER, updated_at INTEGER);
                    CREATE TABLE task_activity (task_id TEXT, action TEXT, details TEXT,
                        created_at INTEGER);
                    """
                )
                conn.executemany(
                    """INSERT INTO tasks
                       (id, title, status, assignee, description, metadata, priority)
                       VALUES (?, ?, 'blocked', 'operator', ?, ?, ?)""",
                    (
                        (task_id, title, description, metadata, priority)
                        for priority, (
                            task_id,
                            title,
                            metadata,
                            description,
                            _,
                        ) in enumerate(cases)
                    ),
                )

            stdout = io.StringIO()
            with (
                patch.dict(os.environ, ZEROFACTORY_DB=str(db_path)),
                redirect_stdout(stdout),
            ):
                self.assertEqual(zf_daily_stats.run_daily_stats(), 0)

        expected = [f"#### ⚠ Active Blockers ({len(cases)} tasks):"]
        expected.extend(
            f"- `{task_id}` (operator): {title} — *Reason: {reason}*"
            for task_id, title, _, _, reason in cases
        )
        report = stdout.getvalue()
        self.assertIn("\n".join(expected) + "\n\n", report)
        self.assertIn("#### Active Boards:", report)

    def test_non_object_json_uses_fallback_reasons(self):
        self.assert_blocker_rows(
            (
                ("null", "Waiting for review", "null", "Needs review", "Needs review"),
                (
                    "list",
                    "Missing fixture",
                    '[{"reason":"Ignore nested reason"}]',
                    "Fixture missing",
                    "Fixture missing",
                ),
                ("string", "No context", '"Not a reason"', "", "unspecified"),
                ("number", "Quota hit", "42", "Quota exceeded", "Quota exceeded"),
                ("boolean", "No detail", "false", None, "unspecified"),
            )
        )

    def test_metadata_decode_errors_use_fallback_reasons(self):
        get_limit = getattr(sys, "get_int_max_str_digits", None)
        if get_limit is not None:
            original_limit = get_limit()
            if original_limit == 0 or original_limit >= 5000:
                self.addCleanup(sys.set_int_max_str_digits, original_limit)
                sys.set_int_max_str_digits(4300)

        cases = (
            (
                "invalid-utf8",
                "Corrupt metadata",
                sqlite3.Binary(b'{"reason":"\xff"}'),
                "Recover task details",
                "Recover task details",
            ),
            (
                "oversized-int",
                "Oversized metadata integer",
                '{"count":' + "9" * 5000 + "}",
                None,
                "unspecified",
            ),
        )
        for case in cases:
            with self.subTest(task=case[0]):
                self.assert_blocker_rows((case,))

    def test_object_precedence_and_malformed_or_absent_fallbacks(self):
        self.assert_blocker_rows(
            (
                (
                    "primary",
                    "Review gate",
                    '{"blocked_reason":"Needs approval","reason":"Older note"}',
                    "Task description",
                    "Needs approval",
                ),
                (
                    "secondary",
                    "Dependency gate",
                    '{"blocked_reason":"","reason":"Waiting for dependency"}',
                    "Another description",
                    "Waiting for dependency",
                ),
                (
                    "empty",
                    "No metadata reason",
                    "{}",
                    "Waiting for owner",
                    "Waiting for owner",
                ),
                (
                    "malformed",
                    "Bad metadata",
                    '{"reason":',
                    "Retry later",
                    "Retry later",
                ),
                ("absent", "No metadata", None, None, "unspecified"),
            )
        )
