import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing import get_context

import pytest

from dispatcher import pipeline_observation as observation


def _packaging_child(row, db, channel):
    with sqlite3.connect(db) as conn:
        finish = observation.begin_packaging(row, db, conn)
        channel.send(finish is not None)
        if channel.recv() and finish is not None:
            finish()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize("crash", [False, True])
def test_packaging_attempt_across_processes(initialized_db, crash):
    context = get_context("spawn")
    parent, child = context.Pipe()
    row = dict(id="test-packaging", status="running", metadata={"awaiting_pr": True})
    process = context.Process(
        target=_packaging_child, args=(row, initialized_db, child)
    )
    process.start()
    child.close()
    try:
        assert parent.poll(10) and parent.recv()
        with ThreadPoolExecutor(4) as executor:
            assert all(
                executor.map(
                    lambda _: observation.packaging_active(
                        row, initialized_db, [], None
                    ),
                    range(8),
                )
            )
        assert not observation.packaging_active(
            dict(row, status="todo"), initialized_db, [], None
        )
        assert not observation.packaging_active(
            row, initialized_db.with_name("other.db"), [], None
        )
        assert not observation.packaging_active(
            row, initialized_db, [{"id": 500}], None
        )
        if crash:
            process.terminate()
        else:
            parent.send(True)
        process.join(10)
        assert not process.is_alive()
        assert not observation.packaging_active(row, initialized_db, [], None)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        parent.close()


def test_pr_observation_compacts_polls_without_losing_activity(initialized_db):
    task_id = "approved-pr"
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.executemany(
                "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
                "VALUES (?, ?, 'running', 'zf-builder', '{\"awaiting_pr\":true}', 1, 1)",
                [(task_id, "Approved PR"), ("other-pr", "Another PR")],
            )
            retry_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            retry_meta = {"awaiting_pr": True, "packaging_retries": 1}
            conn.execute(
                "UPDATE tasks SET metadata = ?, updated_at = 2 WHERE id = ?",
                (json.dumps(retry_meta), task_id),
            )
            observation.record_packaging_retry(conn.cursor(), retry_row, retry_meta, 2)
            conn.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', pr_url = ?, "
                'metadata = \'{"blocked_reason_type":"approved"}\', updated_at = 4 WHERE id = ?',
                ("https://github.com/example/repo/pull/1", task_id),
            )
            conn.executemany(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (task_id, "dispatcher", "packaging", "Packaging started", 1),
                    (task_id, "dispatcher", "status_changed", "Approval parked", 4),
                    (task_id, "human", "pipeline_pr_observed", "Operator history", 5),
                    ("other-pr", "dispatcher", "pipeline_pr_observed", "Other task", 6),
                ],
            )

        def recent_activity(for_task):
            return [
                tuple(event)
                for event in conn.execute(
                    "SELECT id, actor, action, details FROM task_activity "
                    "WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 50",
                    (for_task,),
                )
            ]

        history = recent_activity(task_id)
        other_history = recent_activity("other-pr")
        assert any(event[2] == "pipeline_packaging_retry" for event in history)

        # An upgrade may already have multiple obsolete dispatcher observations.
        with conn:
            conn.executemany(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'dispatcher', 'pipeline_pr_observed', '{}', ?)",
                [(task_id, 7), (task_id, 8)],
            )
        parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        def begin_poll():
            fence = observation.begin_pr_observation(parked, initialized_db)
            assert fence is not None
            return fence

        manual = {
            "result": "manual",
            "reason": "clean",
            "pr": ("example", "repo", 1),
            "node": "PR_example",
            "head": "a" * 40,
        }
        stale_fence = begin_poll()
        for _ in range(55):
            observation.publish_pr_observation(
                task_id, initialized_db, begin_poll(), manual
            )
        latest, *retained = recent_activity(task_id)
        assert retained == history
        assert latest[0] > stale_fence[1]
        assert latest[1:3] == ("dispatcher", "pipeline_pr_observed")
        assert json.loads(latest[3])["result"] == "manual"

        changed = dict(manual, result="blocked", reason="github_hold", head="b" * 40)
        observation.publish_pr_observation(
            task_id, initialized_db, begin_poll(), changed
        )
        blocked, *retained = recent_activity(task_id)
        assert retained == history
        assert blocked[0] > latest[0]
        assert json.loads(blocked[3])["result"] == "blocked"
        assert json.loads(blocked[3])["head"] == changed["head"]

        observation.publish_pr_observation(
            task_id, initialized_db, begin_poll(), {"result": "unknown"}
        )
        unknown, *retained = recent_activity(task_id)
        assert retained == history
        assert unknown[0] > blocked[0]
        assert json.loads(unknown[3])["result"] == "unknown"

        observation.publish_pr_observation(task_id, initialized_db, stale_fence, manual)
        assert recent_activity(task_id) == [unknown, *history]
        assert recent_activity("other-pr") == other_history
