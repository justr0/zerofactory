"""Completion labels reflect only the evidence left by normal audit retention."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import apply_status, read_facts


@pytest.fixture
def retention_db(initialized_db):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, pr_url, created_at, updated_at) "
            "VALUES ('task', 'Completed', 'done', 'https://github.com/org/repo/pull/1', 100, 100)"
        )
        yield conn, initialized_db


def _completion_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    apply_status(tasks, read_facts(conn.cursor(), tasks), db_path)
    status = task["pipeline_status"]
    return status["key"], status["label"]


@pytest.mark.parametrize("expired", [True, False], ids=["expired", "at-cutoff"])
@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("merged", ("merged", "Merged")),
        ("automerged", ("merged", "Merged")),
        ("closed", ("pr_closed", "PR closed")),
        ("completed_no_diff", ("no_changes", "Completed without changes")),
    ],
)
def test_completion_after_pruning(retention_db, monkeypatch, action, expected, expired):
    conn, db_path = retention_db
    now = 1_700_000_000
    cutoff = now - 7 * 86400
    monkeypatch.setattr("dashboard.db.time", SimpleNamespace(time=lambda: now))
    conn.execute(
        "INSERT INTO task_activity (task_id, actor, action, created_at) VALUES (?, ?, ?, ?)",
        ("task", "dispatcher", action, cutoff - int(expired)),
    )
    assert _completion_status(conn, db_path) == expected

    prune_old_activity(conn, retention_days=7, vacuum=False)

    retained = conn.execute("SELECT action FROM task_activity").fetchall()
    assert [row["action"] for row in retained] == ([] if expired else [action])
    # A PR link remains on the task even when no outcome evidence survives.
    expected_after_prune = ("done", "Done") if expired else expected
    assert _completion_status(conn, db_path) == expected_after_prune
