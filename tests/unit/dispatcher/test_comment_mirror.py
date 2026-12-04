"""Transaction and uniqueness guarantees for GitHub review mirrors."""

import sqlite3
from contextlib import closing

import pytest

from dispatcher.comment_mirror import mirror_github_review_comment
from migrations import run_migrations


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "mirrors.db"
    with closing(sqlite3.connect(path)) as conn:
        run_migrations(conn)
        conn.executemany(
            "INSERT INTO tasks (id, title, created_at, updated_at) VALUES (?, ?, 1, 1)",
            [("task-one", "First task"), ("task-two", "Second task")],
        )
        conn.commit()
    return path


def test_mirror_is_uncommitted_and_retry_is_deduplicated_by_task(db_path):
    with (
        closing(sqlite3.connect(db_path)) as first,
        closing(sqlite3.connect(db_path)) as second,
    ):
        item = ("task-one", "review_1", "reviewer", "Feedback", 2)
        assert mirror_github_review_comment(
            first.cursor(), *item, activity_details="Review received"
        )
        assert first.in_transaction
        assert second.execute("SELECT * FROM github_review_mirrors").fetchall() == []
        assert second.execute("SELECT * FROM task_comments").fetchall() == []
        assert second.execute("SELECT * FROM task_activity").fetchall() == []
        first.rollback()

        assert mirror_github_review_comment(
            second.cursor(), *item, activity_details="Review received"
        )
        second.commit()

        assert not mirror_github_review_comment(
            first.cursor(),
            "task-one",
            "review_1",
            "different author",
            "Changed feedback",
            3,
            activity_details="Duplicate activity",
        )
        assert mirror_github_review_comment(
            first.cursor(), "task-two", "review_1", "reviewer", "Another task", 4
        )
        assert mirror_github_review_comment(
            first.cursor(), "task-one", "inline_1", "reviewer", "Another item", 5
        )
        first.commit()

        assert second.execute(
            "SELECT task_id, github_item_id FROM github_review_mirrors ORDER BY 1, 2"
        ).fetchall() == [
            ("task-one", "inline_1"),
            ("task-one", "review_1"),
            ("task-two", "review_1"),
        ]
        assert second.execute(
            "SELECT task_id, author, body, created_at FROM task_comments ORDER BY id"
        ).fetchall() == [
            ("task-one", "reviewer", "Feedback", 2),
            ("task-two", "reviewer", "Another task", 4),
            ("task-one", "reviewer", "Another item", 5),
        ]
        assert second.execute(
            "SELECT task_id, actor, action, details, created_at FROM task_activity"
        ).fetchall() == [("task-one", "reviewer", "review_comment", "Review received", 2)]


@pytest.mark.parametrize("table", ["task_comments", "task_activity"])
def test_mirror_write_failure_rolls_back_claim_without_rolling_back_caller(db_path, table):
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            f"CREATE TRIGGER reject_mirror BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'rejected mirror'); END"
        )
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = 'task-one'")
        item = ("task-one", "issue_1", "reviewer", "Verdict", 2)
        with pytest.raises(sqlite3.IntegrityError, match="rejected mirror"):
            mirror_github_review_comment(
                conn.cursor(),
                *item,
                activity_details="Arbitration verdict",
                activity_actor="dispatcher",
            )
        conn.commit()

        assert conn.execute(
            "SELECT status FROM tasks WHERE id = 'task-one'"
        ).fetchone() == ("blocked",)
        assert conn.execute("SELECT * FROM github_review_mirrors").fetchall() == []
        assert conn.execute("SELECT * FROM task_comments").fetchall() == []
        assert conn.execute("SELECT * FROM task_activity").fetchall() == []

        conn.execute("DROP TRIGGER reject_mirror")
        assert mirror_github_review_comment(
            conn.cursor(),
            *item,
            activity_details="Arbitration verdict",
            activity_actor="dispatcher",
        )
        conn.commit()
        assert conn.execute("SELECT actor, details FROM task_activity").fetchall() == [
            ("dispatcher", "Arbitration verdict")
        ]
