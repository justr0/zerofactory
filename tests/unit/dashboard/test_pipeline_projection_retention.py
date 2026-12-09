"""Historical outcomes cannot identify the current completion after retention."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import apply_status, read_facts


def _completion_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    apply_status(tasks, read_facts(conn.cursor(), tasks, db_path), db_path)
    status = task["pipeline_status"]
    return status["key"], status["label"]


def test_title_edit_cannot_revive_a_previous_completion_outcome(
    initialized_db, api_client, monkeypatch
):
    completed_at = 1_700_000_000
    rolled_back_at = completed_at - 86400
    prune_at = completed_at + 7 * 86400
    endpoint = "/api/plugins/zerofactory/tasks/task"

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
            "VALUES ('task', 'Complete me', 'done', 'zf-builder', ?, 100, ?)",
            ('{"no_commit_retries": 1}', completed_at),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES ('task', 'dispatcher', 'completed_no_diff', "
            "'No commits between branch and main; task marked done', ?)",
            (completed_at,),
        )
        conn.commit()

        # A clock rollback makes the newer transition audits expire first.
        with monkeypatch.context() as rollback:
            rollback.setattr("dashboard.routes.tasks.time.time", lambda: rolled_back_at)
            triaged = api_client.post(f"{endpoint}/triage")
            assert triaged.status_code == 200, triaged.text
            moved = api_client.post(
                f"{endpoint}/move",
                json={"status": "done", "assignee": "zf-builder", "no_pr": True},
            )
            assert moved.status_code == 200, moved.text
        transition = moved.json()
        assert (transition["prev_status"], transition["status"]) == ("triage", "done")
        assert _completion_status(conn, initialized_db) == ("done", "Done")

        with monkeypatch.context() as retention:
            retention.setattr(
                "dashboard.db.time", SimpleNamespace(time=lambda: prune_at)
            )
            assert prune_old_activity(conn, retention_days=7, vacuum=False) >= 2
        conn.commit()
        audits = conn.execute(
            "SELECT action, created_at FROM task_activity WHERE task_id = 'task'"
        )
        assert [tuple(row) for row in audits] == [("completed_no_diff", completed_at)]
        assert _completion_status(conn, initialized_db) == ("done", "Done")

        with monkeypatch.context() as caught_up:
            caught_up.setattr("dashboard.routes.tasks.time.time", lambda: prune_at + 1)
            edited = api_client.patch(
                endpoint, json={"title": "Edited after manual Done"}
            )
        assert edited.status_code == 200, edited.text
        row = conn.execute(
            "SELECT title, updated_at FROM tasks WHERE id = 'task'"
        ).fetchone()
        assert tuple(row) == ("Edited after manual Done", prune_at + 1)
        assert _completion_status(conn, initialized_db) == ("done", "Done")
