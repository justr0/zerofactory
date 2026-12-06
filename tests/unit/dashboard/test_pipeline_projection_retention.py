"""Historical outcomes cannot identify the current completion after retention."""

import json
import sqlite3
import subprocess
from contextlib import closing
from types import SimpleNamespace

import pytest

import dispatcher
from dashboard.db import prune_old_activity, row_to_dict
from dashboard.pipeline_status import apply_status, read_facts
from dispatcher import scheduler


@pytest.fixture
def retention_db(initialized_db, monkeypatch, tmp_path):
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row

        def complete(action, now):
            no_diff = action == "completed_no_diff"
            pr_url = None if no_diff else "https://github.com/org/repo/pull/1"
            status, assignee = (
                ("running", "zf-builder") if no_diff else ("blocked", "zf-reviewer")
            )
            workspace = str(tmp_path) if no_diff else None
            meta = (
                {
                    "awaiting_pr": True,
                    "no_commit_retries": 1,
                    "sessions": [
                        {"status": "finished", "pid": 54329, "ended_at": now - 1}
                    ],
                }
                if no_diff
                else {}
            )
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, workspace_path, pr_url, "
                "metadata, created_at, updated_at) "
                "VALUES ('task', 'Complete me', ?, ?, ?, ?, ?, 100, 100)",
                (status, assignee, workspace, pr_url, json.dumps(meta)),
            )
            conn.commit()
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone()
            with monkeypatch.context() as external:
                if no_diff:

                    def no_commits(*_args, **_kwargs):
                        raise subprocess.CalledProcessError(
                            1, ["git", "merge"], stderr="No commits between"
                        )

                    external.setattr(
                        dispatcher, "clean_stale_git_locks", lambda _: None
                    )
                    external.setattr(dispatcher, "get_git_dir", lambda _: None)
                    external.setattr(dispatcher, "get_status_files", lambda _: ([], []))
                    external.setattr(
                        dispatcher,
                        "check_unresolved_conflicts_safe",
                        lambda _: (True, [], ""),
                    )
                    for gate in (
                        "run_deterministic_precommit",
                        "run_deterministic_slop_gate",
                    ):
                        external.setattr(
                            dispatcher, gate, lambda *_, **__: (True, "", 0)
                        )
                    external.setattr(dispatcher, "pull_and_merge_main", no_commits)
                    external.setattr(
                        dispatcher, "_remove_worktree", lambda *_, **__: True
                    )
                    external.setattr(
                        scheduler.subprocess,
                        "run",
                        lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, ""),
                    )
                    scheduler._package_and_open_pr(
                        conn,
                        cursor,
                        row,
                        meta,
                        workspace,
                        tmp_path,
                        None,
                        None,
                        initialized_db,
                        now,
                    )
                else:
                    state = "OPEN" if action == "automerged" else action.upper()
                    pr = dict(
                        state=state,
                        url=pr_url,
                        reviewDecision="APPROVED",
                        mergeable="MERGEABLE",
                    )

                    def view_pr(cmd, **_kwargs):
                        assert cmd[:3] == ["gh", "pr", "view"]
                        return subprocess.CompletedProcess(cmd, 0, json.dumps(pr), "")

                    external.setattr(scheduler.subprocess, "run", view_pr)
                    external.setattr(
                        dispatcher, "fetch_pr_review_comments", lambda **_: []
                    )
                    external.setattr(
                        dispatcher, "is_task_automerge_enabled", lambda *_: True
                    )
                    external.setattr(
                        dispatcher,
                        "attempt_pr_automerge",
                        lambda *_, **__: (True, "merged"),
                    )
                    scheduler._poll_pr_and_route_review(
                        conn,
                        cursor,
                        row,
                        meta,
                        None,
                        tmp_path,
                        None,
                        None,
                        initialized_db,
                        now,
                    )
            conn.commit()

        yield conn, complete


def _completion_status(conn, db_path):
    task = row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = 'task'").fetchone())
    tasks = [task]
    apply_status(tasks, read_facts(conn.cursor(), tasks), db_path)
    status = task["pipeline_status"]
    return status["key"], status["label"]


@pytest.mark.parametrize(
    "action", ["merged", "automerged", "closed", "completed_no_diff"]
)
def test_title_edit_cannot_revive_a_previous_completion_outcome(
    retention_db, initialized_db, api_client, monkeypatch, action
):
    conn, complete = retention_db
    completed_at = 1_700_000_000
    rolled_back_at = completed_at - 86400
    complete(action, completed_at)
    original = conn.execute(
        "SELECT status, assignee, pr_url FROM tasks WHERE id = 'task'"
    ).fetchone()
    assert original["status"] == "done"

    audit_sql = (
        "SELECT id, action, created_at FROM task_activity "
        "WHERE task_id = 'task' ORDER BY id"
    )
    original_audits = [tuple(row) for row in conn.execute(audit_sql)]
    assert any(a == action and at == completed_at for _, a, at in original_audits)

    endpoint = "/api/plugins/zerofactory/tasks/task"
    with monkeypatch.context() as rollback:
        rollback.setattr("dashboard.routes.tasks.time.time", lambda: rolled_back_at)
        if original["pr_url"]:
            rollback.setattr(
                scheduler,
                "_read_pr_for_branch_cleanup",
                lambda url, _: {
                    "url": url,
                    "id": "PR_node",
                    "state": "CLOSED" if action == "closed" else "MERGED",
                },
            )
        triaged = api_client.post(f"{endpoint}/triage")
        assert triaged.status_code == 200, triaged.text
        moved = api_client.post(
            f"{endpoint}/move",
            json={"status": "done", "assignee": original["assignee"]},
        )
        assert moved.status_code == 200, moved.text
    assert (moved.json()["prev_status"], moved.json()["status"]) == ("triage", "done")
    assert _completion_status(conn, initialized_db) == ("done", "Done")

    newer = [tuple(row) for row in conn.execute(audit_sql)][len(original_audits) :]
    assert {"triage_dispatched", "move"} <= {a for _, a, _ in newer}
    assert all(at == rolled_back_at for _, _, at in newer)
    with monkeypatch.context() as retention:
        retention.setattr(
            "dashboard.db.time", SimpleNamespace(time=lambda: completed_at + 7 * 86400)
        )
        assert prune_old_activity(conn, retention_days=7, vacuum=False) == len(newer)
    conn.commit()
    assert [tuple(row) for row in conn.execute(audit_sql)] == original_audits
    assert _completion_status(conn, initialized_db) == ("done", "Done")

    edited_at = completed_at + 7 * 86400 + 1
    with monkeypatch.context() as caught_up:
        caught_up.setattr("dashboard.routes.tasks.time.time", lambda: edited_at)
        edited = api_client.patch(endpoint, json={"title": "Edited after manual Done"})
    assert edited.status_code == 200, edited.text
    row = conn.execute(
        "SELECT title, updated_at, assignee, pr_url, metadata FROM tasks WHERE id = 'task'"
    ).fetchone()
    assert (row["title"], row["updated_at"]) == ("Edited after manual Done", edited_at)
    assert (row["assignee"], row["pr_url"]) == (
        original["assignee"],
        original["pr_url"],
    )
    if action == "completed_no_diff":
        assert json.loads(row["metadata"])["no_commit_retries"] == 1
    assert _completion_status(conn, initialized_db) == ("done", "Done")
