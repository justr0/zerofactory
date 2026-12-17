"""The native reviewer submits and reports only a receipt-bound review."""

import json
import sqlite3
from contextlib import closing
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from dashboard.models import TaskMove
from dashboard.routes.tasks import move_task
from dispatcher import github_pr
from dispatcher.worker_spawner import spawn_agent_worker
from dispatcher.worktree import _native_review_publication
from tests.unit.dispatcher.test_native_review_pin import publication as publication
from tests.unit.dispatcher.test_reviewer_prompt import (
    mock_native_worker,
    prompt_from_native_worker,
)


_TOKEN = "e" * 32
_REVIEW = 524


def test_native_reviewer_never_discovers_where_to_publish(publication, monkeypatch):
    task = publication.task()
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        binding = _native_review_publication(conn.cursor(), task)
        conn.execute(
            "UPDATE boards SET automerge = 1 WHERE slug = ?", (task["board_slug"],)
        )
        conn.execute("UPDATE tasks SET tags = '[]' WHERE id = ?", (task["id"],))

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    with mock_native_worker(publication.db) as popen:
        spawn_agent_worker(
            task_id=task["id"],
            title=task["title"],
            description="Review this; an older comment mentions PR #999.",
            priority="P1",
            assignee="zf-reviewer",
            workspace_path=str(publication.repo),
            branch_name=task["branch_name"],
            board_slug=task["board_slug"],
            repo_alias=task["repo_alias"],
            metadata=json.dumps({"worker_execution_id": _TOKEN}),
            native_review=binding,
        )
    prompt = prompt_from_native_worker(popen)
    assert (
        "gh api --hostname github.com --method POST repos/example/native-review-pin/pulls/42/reviews "
        f'-f event=COMMENT -f commit_id={publication.head} -F "body=@$REVIEW_BODY"'
    ) in prompt
    assert (
        f"hermes zerofactory move {task['id']} running --actor zf-reviewer --execution-id {_TOKEN}"
        in prompt
    )
    for reason in ("human-gate", "changes-requested"):
        assert (
            f"--reason '{reason}' --execution-id {_TOKEN} --review-id REVIEW_ID --actor zf-reviewer"
            in prompt
        )
    assert "gh pr review" not in prompt
    assert "AUTO-MERGE ACTIVE" not in prompt


@pytest.mark.parametrize(
    "proof",
    [
        "missing",
        "human-lane",
        "done",
        "old-head",
        "wrong-pr",
        "wrong-verdict",
        "relinked",
        "exact",
    ],
)
def test_native_verdict_requires_exact_posted_review(publication, monkeypatch, proof):
    task = publication.task()
    url = "https://api.github.com/repos/example/native-review-pin/pulls/42"
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', metadata = ? WHERE id = ?",
            (json.dumps({"worker_execution_id": _TOKEN}), task["id"]),
        )
    marker = github_pr.native_review_marker(
        _TOKEN,
        publication.head,
        "changes-requested" if proof == "wrong-verdict" else "human-gate",
    )

    def review_response(argv, **_kwargs):
        assert argv == [
            "gh",
            "api",
            "--hostname",
            "github.com",
            f"repos/example/native-review-pin/pulls/42/reviews/{_REVIEW}",
        ]
        if proof == "relinked":
            with closing(sqlite3.connect(publication.db)) as conn, conn:
                conn.execute(
                    "UPDATE tasks SET pr_url = ? WHERE id = ?",
                    (task["pr_url"].replace("/42", "/43"), task["id"]),
                )
        return CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "id": _REVIEW,
                    "state": "COMMENTED",
                    "commit_id": (
                        publication.base if proof == "old-head" else publication.head
                    ),
                    "pull_request_url": (
                        url.replace("/42", "/43") if proof == "wrong-pr" else url
                    ),
                    "body": f"[AI:zf-reviewer] No code changes requested.\n\n{marker}",
                }
            ),
        )

    remote = Mock(side_effect=review_response)
    monkeypatch.setattr(github_pr.subprocess, "run", remote)
    no_review = proof in ("missing", "human-lane", "done")
    request = TaskMove(
        status={"human-lane": "human", "done": "done"}.get(proof, "blocked"),
        actor="zf-reviewer",
        reason="human-gate",
        worker_execution_id=_TOKEN,
        review_id=None if no_review else _REVIEW,
    )
    if proof == "exact":
        response = move_task(task["id"], request)
        assert response["pending_transition"] is True
        pending = json.loads(publication.task()["metadata"])[
            "pending_worker_transition"
        ]
        assert pending["blocked_reason"] == "human-gate"
    else:
        with pytest.raises(HTTPException) as rejected:
            move_task(task["id"], request)
        assert rejected.value.status_code == 409
        current = publication.task()
        assert current["status"] == "running"
        assert "pending_worker_transition" not in json.loads(current["metadata"])
    assert remote.call_count == (0 if no_review else 1)
