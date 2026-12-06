"""Expired audit history must not change a task's displayed completion outcome."""

import sqlite3
from contextlib import closing
from time import time

import pytest

from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import apply_status, read_facts


@pytest.fixture
def retention_db(initialized_db):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            INSERT INTO tasks (id, title, status, created_at, updated_at)
            VALUES ('task', 'Completed', 'done', 100, 100),
                   ('other', 'Reopened', 'todo', 100, 100);
        """)
        yield conn, initialized_db


def _completion_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    apply_status(tasks, read_facts(conn.cursor(), tasks), db_path)
    status = task["pipeline_status"]
    return status["key"], status["label"]


def _activity(conn, *events):
    conn.executemany(
        "INSERT INTO task_activity (task_id, actor, action, created_at) VALUES (?, ?, ?, ?)",
        events,
    )


def _retained_activity(conn):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT task_id, actor, action FROM task_activity ORDER BY id"
        )
    ]


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("merged", ("merged", "Merged")),
        ("automerged", ("merged", "Merged")),
        ("closed", ("pr_closed", "PR closed")),
        ("completed_no_diff", ("no_changes", "Completed without changes")),
    ],
)
def test_pruning_keeps_only_current_terminal_outcome(retention_db, action, expected):
    conn, db_path = retention_db
    expired = int(time()) - 8 * 86400
    _activity(
        conn,
        ("task", "dispatcher", "merged", expired),
        ("task", "user", "status_change", expired),
        ("task", "dispatcher", action, expired),
        ("task", "user", "closed", expired),
        ("task", "user", "comment", expired),
        ("other", "dispatcher", "automerged", expired),
    )
    assert _completion_status(conn, db_path) == expected

    prune_old_activity(conn, retention_days=7, vacuum=False)

    assert _completion_status(conn, db_path) == expected
    assert _retained_activity(conn) == [("task", "dispatcher", action)]


@pytest.mark.parametrize("outcome_age", [8, 1], ids=["expired", "clock-skew"])
def test_pruning_does_not_resurrect_previous_outcome(retention_db, outcome_age):
    conn, db_path = retention_db
    now = int(time())
    expired = now - 8 * 86400
    _activity(
        conn,
        ("task", "dispatcher", "automerged", now - outcome_age * 86400),
        ("task", "user", "status_change", expired),
        ("task", "user", "manual_done", expired),
    )
    assert _completion_status(conn, db_path) == ("done", "Done")

    prune_old_activity(conn, retention_days=7, vacuum=False)

    assert _completion_status(conn, db_path) == ("done", "Done")
    retained = [("task", "user", "manual_done")]
    if outcome_age < 7:
        retained.insert(0, ("task", "dispatcher", "automerged"))
    assert _retained_activity(conn) == retained
