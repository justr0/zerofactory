"""Unit tests for the Sequential Elephant-Goldfish Model (EGM) triage pipeline."""

import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

import dispatcher
from dashboard.db import init_db
from dashboard.models import (
    CommentCreate,
    InterviewReply,
    TaskApproveRequest,
    TaskMove,
    TaskRecoverRequest,
    TaskRejectRequest,
    TaskTriageRequest,
    TaskUpdate,
)
from dashboard.routes.tasks import (
    add_comment,
    approve_task,
    get_interview,
    move_task,
    recover_task,
    reject_task,
    reply_interview,
    triage_task,
    update_task,
)
from dispatcher.config import _active_workers
from dispatcher.process_manager import _register_active_worker
from dispatcher.reaper import ProcessState, reap_active_workers
from dispatcher.scheduler import run_dispatch_cycle
from dispatcher.worker_spawner import spawn_agent_worker
from tests.unit.dispatcher.test_reviewer_prompt import (
    mock_native_worker,
    mock_worker_identity,
    prompt_from_native_worker,
)


def reap_mock_worker(db_path: Path, task_id: str, now: int, retcode: int = 0) -> None:
    """Reap an exited worker with matching persisted and registered evidence."""
    with (
        sqlite3.connect(str(db_path)) as conn,
        patch.dict(_active_workers, clear=True),
        patch.object(dispatcher, "terminate_worker_process", return_value=True) as stop,
    ):
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        meta = json.loads(row["metadata"])
        pid = meta["worker_pid"]
        execution_id = meta.setdefault("worker_execution_id", f"test-{task_id}") or None
        identity = mock_worker_identity(pid, db_path, f"{pid:032x}")
        meta["worker_process_identity"] = identity
        conn.execute(
            "UPDATE tasks SET metadata = ?, worker_pid = ?, started_at = ? WHERE id = ?",
            (json.dumps(meta), pid, meta.get("started_at", now), task_id),
        )
        conn.commit()
        proc = MagicMock(pid=pid, _zerofactory_worker_execution_id=execution_id)
        proc.poll.return_value = retcode
        assert _register_active_worker(task_id, proc, db_path, identity=identity)

        assert reap_active_workers(conn.cursor(), now) == 1
        conn.commit()
        stop.assert_called_once_with(
            proc,
            pid,
            task_id=task_id,
            db_path=db_path.resolve(),
            identity=identity,
            cleanup_only=True,
            execution_id=execution_id,
            defer_cleanup=True,
        )


@pytest.fixture
def test_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "zerofactory.db"
    lock_file = tmp_path / "dispatcher.lock"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_file))
    monkeypatch.setenv("ZEROFACTORY_LOCK_PATH", str(lock_file))
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    init_db(force=True)
    return db_file


def test_claim_elephant_drafting(test_db: Path):
    """Dispatcher claims triage task for zf-orchestrator into status='running' with elephant_drafting phase."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-egm-1', 'Epic Triage', 'triage', 'zf-orchestrator', 'P1', ?, ?, ?)
            """,
            (json.dumps({"egm": True, "category": "epic"}), now, now),
        )
        conn.commit()

    with patch.object(dispatcher, "spawn_agent_worker", return_value=(999, "sess-1")):
        res = run_dispatch_cycle(db_path=test_db)
        assert res.get("ok")

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-egm-1'").fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == "zf-orchestrator"
        meta = json.loads(row["metadata"])
        assert meta["triage_phase"] == "elephant_drafting"
        assert meta["egm"] is True


def test_triage_worker_concurrency_cap(test_db: Path):
    """At most 1 triage worker (zf-orchestrator or zf-goldfish) can run concurrently."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        # 1 running orchestrator
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('running-orch', 'Active Drafting', 'running', 'zf-orchestrator', 'P0', ?, ?, ?)
            """,
            (
                json.dumps({"triage_phase": "elephant_drafting", "worker_pid": 111}),
                now,
                now,
            ),
        )
        # 1 queued triage task
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('queued-orch', 'Queued Triage', 'triage', 'zf-orchestrator', 'P1', ?, ?, ?)
            """,
            (json.dumps({"egm": True}), now, now),
        )
        conn.commit()

    with patch.object(dispatcher, "spawn_agent_worker") as mock_spawn:
        res = run_dispatch_cycle(db_path=test_db)
        mock_spawn.assert_not_called()

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = 'queued-orch'"
        ).fetchone()
        assert row["status"] == "triage"


def test_reaper_elephant_exit_transitions_to_goldfish(test_db: Path):
    """When elephant exits 0 with spec recorded, reaper transitions task to todo for zf-goldfish."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-egm-2', 'Elephant Finished', 'running', 'zf-orchestrator', 'P1', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "elephant_drafting",
                        "egm": True,
                        "specification": "### System Architecture\nDefined components and contracts.",
                        "egm_draft_saved": "test-task-egm-2",
                        "worker_pid": 8888,
                        "sessions": [{"status": "ongoing", "started_at": now}],
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()

    reap_mock_worker(test_db, "task-egm-2", now)

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-egm-2'").fetchone()
        assert row["status"] == "todo"
        assert row["assignee"] == "zf-goldfish"
        meta = json.loads(row["metadata"])
        assert meta["triage_phase"] == "goldfish_auditing"


def test_claim_goldfish_auditing(test_db: Path):
    """Dispatcher claims goldfish task from todo into status='running'."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-gold-1', 'Goldfish Audit Task', 'todo', 'zf-goldfish', 'P1', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "goldfish_auditing",
                        "specification": "### Spec\nTest spec",
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()

    with patch.object(
        dispatcher, "spawn_agent_worker", return_value=(5555, "goldfish-sess-1")
    ):
        res = run_dispatch_cycle(db_path=test_db)
        assert res.get("ok")

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-gold-1'").fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == "zf-goldfish"
        meta = json.loads(row["metadata"])
        assert meta["triage_phase"] == "goldfish_auditing"


def test_clean_goldfish_exit_with_submitted_audit_waits_for_operator(test_db: Path):
    now = int(time.time())
    execution_id = "4" * 32
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-gold-2', 'Goldfish Audit Running', 'running', 'zf-goldfish', 'P1', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "goldfish_auditing",
                        "specification": "Spec content",
                        "worker_execution_id": execution_id,
                        "worker_pid": 4444,
                        "sessions": [{"status": "ongoing", "started_at": now}],
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()
    add_comment(
        "task-gold-2",
        CommentCreate(
            author="zf-goldfish",
            body="No blockers.",
            audit_verdict="approved",
            worker_execution_id=execution_id,
        ),
    )
    with pytest.raises(HTTPException) as premature:
        approve_task("task-gold-2")
    assert premature.value.status_code == 409

    reap_mock_worker(test_db, "task-gold-2", now)

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-gold-2'").fetchone()
        assert row["status"] == "triage"
        assert row["assignee"] == "human"
        meta = json.loads(row["metadata"])
        assert meta["triage_phase"] == "human_approval"
        assert meta["awaiting_approval"] is True
        assert meta["spec_approval_gate_id"]

    with pytest.raises(HTTPException) as automated_approve:
        approve_task(
            "task-gold-2",
            TaskApproveRequest(
                actor="zf-goldfish",
                expected_spec_approval_gate_id=meta["spec_approval_gate_id"],
            ),
        )
    assert automated_approve.value.status_code == 403


def test_approve_single_repo(test_db: Path):
    """Approving single-repo triage task moves it to todo for zf-builder."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-appr-1', 'Single Repo Spec', 'triage', 'human', 'P1', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "human_approval",
                        "awaiting_approval": True,
                        "blocked_reason": "Old gate",
                        "blocked_reason_type": "human-gate",
                        "specification": "Single repo implementation spec",
                    }
                ),
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE tasks SET blocked_reason = 'Old gate' WHERE id = 'task-appr-1'"
        )
        conn.commit()

    res = approve_task("task-appr-1", TaskApproveRequest(actor="reviewer"))
    assert res["status"] == "todo"
    assert res["assignee"] == "zf-builder"

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-appr-1'").fetchone()
        meta = json.loads(row["metadata"])
        assert row["blocked_reason"] is None
        assert "blocked_reason" not in meta
        assert "blocked_reason_type" not in meta
        assert meta["triage_phase"] == "approved"
        assert meta.get("awaiting_approval") is None
        assert meta["approved_by"] == "reviewer"


def test_approve_multi_repo_splits(test_db: Path):
    """Approving multi-repo triage task decomposes into per-repo child tasks with spec inherited."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at) VALUES ('test-board', 'Test Board', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES ('test-board', 'backend', 'https://github.com/org/backend.git', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES ('test-board', 'frontend', 'https://github.com/org/frontend.git', ?, ?)",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO tasks (id, title, description, status, assignee, priority, board_slug, metadata, created_at, updated_at)
            VALUES ('task-split-1', '[Triage] Multi-Repo Epic', 'Parent goal', 'triage', 'human', 'P1', 'test-board', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "human_approval",
                        "awaiting_approval": True,
                        "target_repos": ["backend", "frontend"],
                        "specification": "Shared interface contracts and boundaries",
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()

    res = approve_task("task-split-1", TaskApproveRequest(actor="tech-lead"))
    assert "created_tasks" in res
    assert len(res["created_tasks"]) == 2
    with pytest.raises(HTTPException) as repeated:
        approve_task("task-split-1", TaskApproveRequest(actor="tech-lead"))
    assert repeated.value.status_code == 409

    # Original parent task should be done
    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        parent = conn.execute(
            "SELECT * FROM tasks WHERE id = 'task-split-1'"
        ).fetchone()
        assert parent["status"] == "done"

        # Check child task inherited specification
        children = conn.execute(
            "SELECT * FROM tasks WHERE id != 'task-split-1'"
        ).fetchall()
        for child in children:
            assert child["status"] == "todo"
            assert child["assignee"] == "zf-builder"
            assert "Shared interface contracts and boundaries" in child["description"]


def test_reject_first_round_returns_to_elephant(test_db: Path):
    """Rejecting spec increments revision_count and routes back to zf-orchestrator in triage."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-rej-1', 'Spec to Revise', 'triage', 'human', 'P1', ?, ?, ?)
            """,
            (
                json.dumps(
                    {
                        "triage_phase": "human_approval",
                        "awaiting_approval": True,
                        "blocked_reason": "Old gate",
                        "blocked_reason_type": "human-gate",
                        "specification": "Initial spec draft",
                    }
                ),
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE tasks SET blocked_reason = 'Old gate' WHERE id = 'task-rej-1'"
        )
        conn.commit()

    res = reject_task(
        "task-rej-1",
        TaskRejectRequest(
            feedback="Please remove unnecessary abstractions", actor="reviewer"
        ),
    )
    assert res["status"] == "triage"
    assert res["assignee"] == "zf-orchestrator"

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-rej-1'").fetchone()
        meta = json.loads(row["metadata"])
        assert row["blocked_reason"] is None
        assert "blocked_reason" not in meta
        assert "blocked_reason_type" not in meta
        assert meta["revision_count"] == 1
        assert meta["triage_phase"] == "elephant_drafting"
        assert meta.get("awaiting_approval") is None

        # Verify comment was posted
        comments = conn.execute(
            "SELECT * FROM task_comments WHERE task_id = 'task-rej-1'"
        ).fetchall()
        assert len(comments) == 1
        assert "Please remove unnecessary abstractions" in comments[0]["body"]


def test_repeated_human_revisions_are_redrafted_and_audited(test_db: Path):
    now = int(time.time())
    task_id = "task-revisions"
    with sqlite3.connect(test_db) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES (?, 'Revise Spec', 'triage', 'human', 'P1', ?, ?, ?)
            """,
            (
                task_id,
                json.dumps({"awaiting_approval": True, "specification": "Draft 0"}),
                now,
                now,
            ),
        )
        conn.commit()

        def start_worker(assignee: str, pid: int) -> dict:
            with patch.object(
                dispatcher, "spawn_agent_worker", return_value=(pid, assignee)
            ):
                assert run_dispatch_cycle(db_path=test_db)["ok"]
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert (row["status"], row["assignee"]) == ("running", assignee)
            return json.loads(row["metadata"])

        gate = None
        accepted = []
        for round_no in range(1, 5):
            feedback = f"Address requirement {round_no}."
            req = TaskRejectRequest(
                feedback=f"  {feedback}  ", expected_spec_approval_gate_id=gate
            )
            res = reject_task(task_id, req)
            assert (res["status"], res["assignee"]) == ("triage", "zf-orchestrator")
            meta = res["metadata"]
            assert meta["revision_count"] == round_no
            assert not meta.get("permanently_blocked")
            assert not res["spec_approval_open"]
            comment_id = meta["spec_revision_comment_id"]
            comment = conn.execute(
                "SELECT body, created_at FROM task_comments WHERE id = ?", (comment_id,)
            ).fetchone()
            assert f"Revision Requested (Round {round_no})" in comment["body"]
            assert comment["body"].endswith(f"\n\n{feedback}")
            accepted.append(comment_id)
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'user', 'Ordinary note', ?)",
                (task_id, comment["created_at"]),
            )
            conn.commit()

            meta = start_worker("zf-orchestrator", 8000)
            execution_id = meta["worker_execution_id"]
            if round_no == 3:
                question_id = add_comment(
                    task_id,
                    CommentCreate(
                        author="zf-orchestrator",
                        body="### 🎯 Grill-with-Docs: Decision Required\n"
                        "**Question:** Which keys should the draft use?\n"
                        "- [ ] **Option A:** Stable keys\n"
                        "- [ ] **Option B:** Generated keys",
                    ),
                )["id"]
                move = move_task(
                    task_id,
                    TaskMove(
                        status="triage",
                        actor="zf-orchestrator",
                        assignee="human",
                        worker_execution_id=execution_id,
                    ),
                )
                assert move["status"] == "running" and move["pending_transition"]
                reap_mock_worker(test_db, task_id, now)
                interview = get_interview(task_id)
                assert interview["question_id"] == question_id
                assert interview["reply"] is None
                reply_interview(
                    task_id,
                    InterviewReply(
                        selection="Option A: Stable keys",
                        question_id=question_id,
                        advance=False,
                    ),
                )
                meta = start_worker("zf-orchestrator", 8002)
                assert meta["worker_execution_id"] != execution_id
                execution_id = meta["worker_execution_id"]

            with mock_native_worker(test_db, pid=7000) as popen:
                spawn_agent_worker(
                    task_id,
                    "Revise Spec",
                    "Goal",
                    "P1",
                    "zf-orchestrator",
                    str(test_db.parent),
                    "main",
                    metadata=json.dumps(meta),
                )
                prompt = prompt_from_native_worker(popen)
                assert f"Prior draft to revise:\nDraft {round_no - 1}" in prompt
                assert prompt.count("Latest accepted human revision feedback") == 1
                assert prompt.count(comment["body"]) == 1
                assert (
                    "Latest accepted human revision feedback:\n" + comment["body"]
                    in prompt
                )
                if round_no == 3:
                    assert get_interview(task_id)["reply"]["body"] in prompt

            draft = "Draft 3" if round_no == 4 else f"Draft {round_no}"
            update_task(
                task_id,
                TaskUpdate(specification=draft, worker_execution_id=execution_id),
            )
            reap_mock_worker(test_db, task_id, now)
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert (row["status"], row["assignee"]) == ("todo", "zf-goldfish")
            with mock_native_worker(test_db, pid=7001) as popen:
                spawn_agent_worker(
                    task_id,
                    "Revise Spec",
                    "Goal",
                    "P1",
                    "zf-goldfish",
                    str(test_db.parent),
                    "main",
                    metadata=row["metadata"],
                )
                prompt = prompt_from_native_worker(popen)
                assert f"Revision Round {round_no}" in prompt
                assert f"```markdown\n{draft}\n```" in prompt
                assert prompt.count("Latest accepted human revision feedback") == 1
                assert prompt.count(comment["body"]) == 1
                assert (
                    "Latest accepted human revision feedback:\n" + comment["body"]
                    in prompt
                )
            execution_id = start_worker("zf-goldfish", 8001)["worker_execution_id"]
            add_comment(
                task_id,
                CommentCreate(
                    author="zf-goldfish",
                    body="The draft still needs a concrete failure policy.",
                    audit_verdict="revision-requested",
                    worker_execution_id=execution_id,
                ),
            )
            reap_mock_worker(test_db, task_id, now)
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            assert (row["status"], row["assignee"]) == ("triage", "human")
            gate = json.loads(row["metadata"])["spec_approval_gate_id"]
            assert gate != req.expected_spec_approval_gate_id
            with pytest.raises(HTTPException) as stale_reject:
                reject_task(task_id, req)
            with pytest.raises(HTTPException) as stale_approve:
                approve_task(
                    task_id,
                    TaskApproveRequest(
                        expected_spec_approval_gate_id=req.expected_spec_approval_gate_id
                    ),
                )
            assert (
                stale_reject.value.status_code == stale_approve.value.status_code == 409
            )

        assert [
            row[0]
            for row in conn.execute(
                "SELECT id FROM task_comments WHERE task_id = ? AND body LIKE '%[Revision Requested%' ORDER BY id",
                (task_id,),
            )
        ] == accepted
        result = approve_task(
            task_id, TaskApproveRequest(expected_spec_approval_gate_id=gate)
        )
        assert (result["status"], result["assignee"]) == ("todo", "zf-builder")
        assert result["metadata"]["revision_count"] == 4


@pytest.mark.parametrize("prior_spec", ["Stale draft", " "])
def test_clean_elephant_exit_without_save_uses_failure_budget(test_db, prior_spec):
    now = int(time.time())
    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at) "
            "VALUES ('draft', 'Draft', 'running', 'zf-orchestrator', 'P1', ?, ?, ?)",
            (
                json.dumps(
                    {
                        "egm": True,
                        "triage_phase": "elephant_drafting",
                        "worker_pid": 8899,
                        "specification": prior_spec,
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()
        reap_mock_worker(test_db, "draft", now)
        status, assignee, metadata = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = 'draft'"
        ).fetchone()
        assert (status, assignee) == ("triage", "zf-orchestrator")
        meta = json.loads(metadata)
        assert meta["worker_failure_retries"] == 1
        assert "without saving a draft" in meta["last_worker_failure"]["reason"]
        assert meta["specification"] == prior_spec


@pytest.mark.parametrize(
    ("specification", "audit_marker", "reason"),
    [
        ("\u00a0", "current", "without a valid specification"),
        (42, "current", "without a valid specification"),
        ("Revised draft", "", "without submitting an audit"),
    ],
    ids=["blank-spec", "invalid-spec", "empty-audit-marker"],
)
def test_clean_goldfish_exit_with_invalid_completion_evidence_retries(
    test_db, specification, audit_marker, reason
):
    now = int(time.time())
    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at) "
            "VALUES ('invalid-audit', 'Audit', 'running', 'zf-goldfish', 'P1', ?, ?, ?)",
            (
                json.dumps(
                    {
                        "egm": True,
                        "triage_phase": "goldfish_auditing",
                        "specification": specification,
                        "worker_pid": 8900,
                        "worker_execution_id": "current",
                        "egm_audit_saved": audit_marker,
                    }
                ),
                now,
                now,
            ),
        )
        conn.commit()
        reap_mock_worker(test_db, "invalid-audit", now)
        status, assignee, metadata = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = 'invalid-audit'"
        ).fetchone()
        assert (status, assignee) == ("todo", "zf-goldfish")
        meta = json.loads(metadata)
        assert meta["worker_failure_retries"] == 1
        assert reason in meta["last_worker_failure"]["reason"]
        assert not meta.get("awaiting_approval")


@pytest.mark.parametrize("outcome", ["nonzero", "lost", "no-audit", "old-audit"])
def test_goldfish_retry_exhaustion_cannot_release_revised_spec(test_db, outcome):
    now = int(time.time())
    old_execution_id = "a" * 32
    with sqlite3.connect(test_db) as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at) "
            "VALUES ('audit', 'Audit', 'todo', 'zf-goldfish', 'P1', ?, ?, ?)",
            (
                json.dumps(
                    {
                        "egm": True,
                        "triage_phase": "goldfish_auditing",
                        "specification": "Revised draft",
                        "revision_count": 3,
                        **(
                            {"egm_audit_saved": old_execution_id}
                            if outcome == "old-audit"
                            else {}
                        ),
                    }
                ),
                now,
                now,
            ),
        )
        if outcome == "old-audit":
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) "
                "VALUES ('audit', 'zf-goldfish', '### SPEC AUDIT: APPROVED', ?)",
                (now,),
            )
        conn.commit()
        max_retries = dispatcher.get_max_worker_retries()
        for retry in range(1, max_retries + 1):
            with patch.object(
                dispatcher, "spawn_agent_worker", return_value=(8900, "goldfish")
            ):
                assert run_dispatch_cycle(db_path=test_db)["ok"]
            if retry == 1 and outcome in {"no-audit", "old-audit"}:
                reported_id = old_execution_id if outcome == "old-audit" else None
                with pytest.raises(HTTPException) as unowned_audit:
                    add_comment(
                        "audit",
                        CommentCreate(
                            author="zf-goldfish",
                            body="No blockers.",
                            audit_verdict="approved",
                            worker_execution_id=reported_id,
                        ),
                    )
                assert unowned_audit.value.status_code == 409
            if outcome == "lost":
                identity = mock_worker_identity(8900, test_db, f"{8900:032x}")
                conn.execute(
                    "UPDATE tasks SET metadata = json_set(metadata, '$.worker_process_identity', json(?)) WHERE id = 'audit'",
                    (json.dumps(identity),),
                )
                conn.commit()
                with (
                    patch.dict(_active_workers, clear=True),
                    patch(
                        "dispatcher.reaper._probe_worker",
                        return_value=(None, ProcessState.CRASHED),
                    ),
                    patch.object(
                        dispatcher, "terminate_worker_process", return_value=True
                    ),
                ):
                    conn.row_factory = sqlite3.Row
                    assert reap_active_workers(conn.cursor(), now) == 1
                    conn.commit()
            else:
                reap_mock_worker(
                    test_db, "audit", now, retcode=1 if outcome == "nonzero" else 0
                )
            status, assignee, metadata = conn.execute(
                "SELECT status, assignee, metadata FROM tasks WHERE id = 'audit'"
            ).fetchone()
            meta = json.loads(metadata)
            assert meta["worker_failure_retries"] == retry
            assert not meta.get("awaiting_approval")
            assert not meta.get("spec_approval_gate_id")
            if retry < max_retries:
                assert (status, assignee) == ("todo", "zf-goldfish")
            if outcome in {"no-audit", "old-audit"}:
                assert (
                    "without submitting an audit"
                    in meta["last_worker_failure"]["reason"]
                )
            if outcome == "lost":
                assert meta["last_worker_failure"]["reason"] == "PID not found"
        status, assignee, metadata = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = 'audit'"
        ).fetchone()
        assert (status, assignee, json.loads(metadata)["triage_phase"]) == (
            "todo",
            "zf-orchestrator",
            "recovery",
        )
        with pytest.raises(HTTPException) as auto_recover:
            recover_task("audit", TaskRecoverRequest(actor="zf-orchestrator"))
        assert auto_recover.value.status_code == 409
        with pytest.raises(HTTPException) as premature:
            approve_task("audit")
        assert premature.value.status_code == 409
        with patch.object(
            dispatcher, "spawn_agent_worker", return_value=(8901, "diagnosis")
        ):
            assert run_dispatch_cycle(db_path=test_db)["ok"]
        reap_mock_worker(test_db, "audit", now)
        res = recover_task("audit", TaskRecoverRequest(actor="operator"))
        assert (res["status"], res["assignee"]) == ("triage", "zf-orchestrator")
        assert res["orchestrator_recovery_count"] == 1
        meta = json.loads(
            conn.execute("SELECT metadata FROM tasks WHERE id = 'audit'").fetchone()[0]
        )
        assert meta["revision_count"] == 3
        assert meta["triage_phase"] == "elephant_drafting"
        assert not meta.get("awaiting_approval")


def test_goldfish_prompt_generation(tmp_path: Path):
    """spawn_agent_worker generates contrarian spec audit prompt for zf-goldfish."""
    meta = json.dumps(
        {
            "specification": "### Microservice Interface\nExpose gRPC endpoint.",
            "revision_count": 1,
        }
    )
    with mock_native_worker(tmp_path / "zf.db", pid=9999) as mock_popen:
        pid, _ = spawn_agent_worker(
            task_id="task-gold-p",
            title="gRPC Gateway",
            description="Build gateway",
            priority="P1",
            assignee="zf-goldfish",
            workspace_path=str(tmp_path),
            branch_name="main",
            board_slug="test-board",
            metadata=meta,
        )
        assert pid == 9999
        prompt = prompt_from_native_worker(mock_popen)
        assert "Spec Auditor (zf-goldfish)" in prompt
        assert "Expose gRPC endpoint" in prompt
        assert "Ponytail 7-Rung Ladder of Laziness" in prompt
        for verdict in ("approved", "revision-requested"):
            assert (
                'hermes zerofactory comment task-gold-p "<audit report markdown>" '
                f"--author zf-goldfish --audit-verdict {verdict}"
            ) in prompt
        assert "### SPEC AUDIT:" not in prompt


def test_triage_task_grill_mode(test_db: Path):
    """Triggering triage with mode='grill' sets up Grill triage without egm or elephant_drafting."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-grill-1', 'Small Fix', 'triage', 'human', 'P2', '{}', ?, ?)
            """,
            (now, now),
        )
        conn.commit()

    res = triage_task("task-grill-1", TaskTriageRequest(mode="grill"))
    assert res["ok"] is True
    assert res["mode"] == "grill"
    assert res["status"] == "triage"
    assert res["assignee"] == "zf-orchestrator"

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-grill-1'").fetchone()
        meta = json.loads(row["metadata"])
        assert meta.get("egm") is False
        assert "triage_phase" not in meta

    with patch.object(
        dispatcher, "spawn_agent_worker", return_value=(888, "sess-grill")
    ):
        run_res = run_dispatch_cycle(db_path=test_db)
        assert run_res.get("ok")

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = 'task-grill-1'").fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == "zf-orchestrator"
        meta = json.loads(row["metadata"])
        assert meta.get("egm") is False
        assert "triage_phase" not in meta


def test_triage_task_egm_mode(test_db: Path):
    """Triggering triage with mode='egm' sets up Sequential EGM with elephant_drafting phase."""
    now = int(time.time())
    with sqlite3.connect(str(test_db)) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at)
            VALUES ('task-egm-mode-1', 'Epic Initiative', 'triage', 'human', 'P1', '{}', ?, ?)
            """,
            (now, now),
        )
        conn.commit()

    res = triage_task("task-egm-mode-1", TaskTriageRequest(mode="egm"))
    assert res["ok"] is True
    assert res["mode"] == "egm"
    assert res["status"] == "triage"
    assert res["assignee"] == "zf-orchestrator"

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = 'task-egm-mode-1'"
        ).fetchone()
        meta = json.loads(row["metadata"])
        assert meta.get("egm") is True
        assert meta.get("triage_phase") == "elephant_drafting"

    with patch.object(dispatcher, "spawn_agent_worker", return_value=(777, "sess-egm")):
        run_res = run_dispatch_cycle(db_path=test_db)
        assert run_res.get("ok")

    with sqlite3.connect(str(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = 'task-egm-mode-1'"
        ).fetchone()
        assert row["status"] == "running"
        assert row["assignee"] == "zf-orchestrator"
        meta = json.loads(row["metadata"])
        assert meta.get("egm") is True
        assert meta.get("triage_phase") == "elephant_drafting"
