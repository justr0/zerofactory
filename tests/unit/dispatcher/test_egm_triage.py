"""Unit tests for the Sequential Elephant-Goldfish Model (EGM) triage pipeline."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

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
    router,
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


def reap_mock_worker(
    db_path: Path, task_id: str, now: int, retcode: int | None = 0
) -> None:
    """Reap a mock worker; a successful mock builder has reported completion."""
    with (
        sqlite3.connect(str(db_path)) as conn,
        patch.dict(_active_workers, clear=True),
        patch.object(dispatcher, "terminate_worker_process", return_value=True) as stop,
        patch(
            "dispatcher.reaper.get_process_exit_code",
            return_value=(ProcessState.CRASHED, -1),
        ),
    ):
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        meta = json.loads(row["metadata"])
        pid = meta["worker_pid"]
        execution_id = meta.setdefault("worker_execution_id", f"test-{task_id}") or None
        if retcode == 0 and row["assignee"] == "zf-builder":
            meta["builder_completion_reported"] = execution_id
        identity = mock_worker_identity(pid, db_path, f"{pid:032x}")
        meta["worker_process_identity"] = identity
        conn.execute(
            "UPDATE tasks SET metadata = ?, worker_pid = ?, started_at = ? WHERE id = ?",
            (json.dumps(meta), pid, meta.get("started_at", now), task_id),
        )
        conn.commit()
        proc = None
        if retcode is not None:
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


ELEPHANT = "zf-orchestrator"
GOLDFISH = "zf-goldfish"


class EgmTask:
    id = "egm"
    title = "Revise Spec"

    def __init__(self, path, conn):
        self.path = path
        self.conn = conn
        self.now = int(time.time())

    def insert(self, status, assignee, *, task_id=None, **metadata):
        self.conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'P1', ?, ?, ?)",
            (
                task_id or self.id,
                self.title,
                status,
                assignee,
                json.dumps(metadata),
                self.now,
                self.now,
            ),
        )
        self.conn.commit()

    def insert_comment(self, author, body, *, task_id=None, at=None):
        comment = self.conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id or self.id, author, body, self.now if at is None else at),
        )
        self.conn.commit()
        return comment.lastrowid

    def assert_state(self, status, assignee):
        row = self.conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (self.id,)
        ).fetchone()
        assert (row["status"], row["assignee"]) == (status, assignee)
        return json.loads(row["metadata"])

    def start(self, assignee, pid=8000):
        with patch.object(
            dispatcher, "spawn_agent_worker", return_value=(pid, assignee)
        ):
            assert run_dispatch_cycle(db_path=self.path)["ok"]
        return self.assert_state("running", assignee)

    def reap(self, retcode=0):
        reap_mock_worker(self.path, self.id, self.now, retcode)

    def handoff(self, execution_id, retcode=0):
        move = move_task(
            self.id,
            TaskMove(
                status="triage",
                actor=ELEPHANT,
                assignee="human",
                worker_execution_id=execution_id,
            ),
        )
        assert move["status"] == "running" and move["pending_transition"]
        self.reap(retcode)

    def audit(self, execution_id, verdict="approved", body="No blockers."):
        return add_comment(
            self.id,
            CommentCreate(
                author=GOLDFISH,
                body=body,
                audit_verdict=verdict,
                worker_execution_id=execution_id,
            ),
        )

    def save_draft(self, execution_id, draft):
        update_task(
            self.id, TaskUpdate(specification=draft, worker_execution_id=execution_id)
        )

    def prompt(self, assignee, metadata):
        with mock_native_worker(self.path, pid=7000) as popen:
            spawn_agent_worker(
                self.id,
                self.title,
                "Goal",
                "P1",
                assignee,
                str(self.path.parent),
                "main",
                metadata=json.dumps(metadata),
            )
            return prompt_from_native_worker(popen)


@pytest.fixture
def egm_task(test_db):
    with closing(sqlite3.connect(test_db)) as conn:
        conn.row_factory = sqlite3.Row
        yield EgmTask(test_db, conn)


def assert_conflict(operation, *args):
    with pytest.raises(HTTPException) as error:
        operation(*args)
    assert error.value.status_code == 409


def assert_revision_feedback(prompt, feedback):
    assert prompt.count("Latest accepted human revision feedback") == 1
    assert prompt.count(feedback) == 1
    assert f"Latest accepted human revision feedback:\n{feedback}" in prompt


def assert_interview_failure(metadata, retries, prior_draft):
    assert metadata["worker_failure_retries"] == retries
    assert metadata["specification"] == prior_draft
    assert (
        "without saving a valid question" in metadata["last_worker_failure"]["reason"]
    )
    assert not metadata.get("awaiting_interview")
    assert "pending_worker_transition" not in metadata


@pytest.mark.parametrize(
    "metadata",
    [{"category": "epic"}, {"egm": False, "target_repos": ["backend", "frontend"]}],
)
def test_claim_elephant_drafting(egm_task, metadata):
    egm_task.insert("triage", ELEPHANT, **metadata)
    meta = egm_task.start(ELEPHANT)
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


def test_reaper_elephant_exit_transitions_to_goldfish(egm_task):
    egm_task.insert(
        "running",
        ELEPHANT,
        triage_phase="elephant_drafting",
        egm=True,
        specification="### System Architecture\nDefined components and contracts.",
        egm_draft_saved=f"test-{egm_task.id}",
        worker_pid=8888,
        sessions=[{"status": "ongoing", "started_at": egm_task.now}],
    )
    egm_task.reap()
    assert (
        egm_task.assert_state("todo", GOLDFISH)["triage_phase"] == "goldfish_auditing"
    )


def test_claim_goldfish_auditing(egm_task):
    egm_task.insert(
        "todo",
        GOLDFISH,
        triage_phase="goldfish_auditing",
        specification="### Spec\nTest spec",
    )
    assert egm_task.start(GOLDFISH)["triage_phase"] == "goldfish_auditing"


def test_clean_goldfish_exit_with_submitted_audit_waits_for_operator(egm_task):
    execution_id = "4" * 32
    egm_task.insert(
        "running",
        GOLDFISH,
        triage_phase="goldfish_auditing",
        specification="Spec content",
        worker_execution_id=execution_id,
        worker_pid=4444,
        sessions=[{"status": "ongoing", "started_at": egm_task.now}],
    )
    egm_task.audit(execution_id)
    assert_conflict(approve_task, egm_task.id)

    egm_task.reap()
    meta = egm_task.assert_state("triage", "human")
    assert meta["triage_phase"] == "human_approval"
    assert meta["awaiting_approval"] is True
    assert meta["spec_approval_gate_id"]

    with pytest.raises(HTTPException) as automated_approve:
        approve_task(
            egm_task.id,
            TaskApproveRequest(
                actor=GOLDFISH,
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


def exercise_revision_interview(task, meta, prior_draft, feedback_id):
    task.handoff(meta["worker_execution_id"])
    saved = task.assert_state("triage", ELEPHANT)
    assert_interview_failure(saved, 1, prior_draft)
    assert saved["spec_revision_comment_id"] == feedback_id
    assert get_interview(task.id)["question_id"] is None

    execution_id = task.start(ELEPHANT, pid=8002)["worker_execution_id"]
    clarifications = []
    for pid, topic in enumerate(("keys", "identifiers"), 8003):
        title = f"Which {topic} should the draft use?"
        selection = f"Option A: Stable {topic}"
        question_tail = f"End of {topic} question."
        reply_tail = f"Persist {topic} across restarts."
        question_id = add_comment(
            task.id,
            CommentCreate(
                author=ELEPHANT,
                body=f"{title}\n- [ ] **Option A:** Stable {topic}\n"
                f"- [ ] **Option B:** Generated {topic}\n\n"
                + "Question details. " * 240
                + question_tail,
                interview_question=True,
                worker_execution_id=execution_id,
            ),
        )["id"]
        task.handoff(execution_id)
        interview = get_interview(task.id)
        assert interview["question_id"] == question_id
        assert interview["reply"] is None
        reply_id = reply_interview(
            task.id,
            InterviewReply(
                selection=selection,
                notes="Detailed rationale. " * 220 + reply_tail,
                question_id=question_id,
                advance=False,
            ),
        )["comment_id"]
        interview = get_interview(task.id)
        for kind, comment_id, marker, tail in (
            ("question", question_id, title, question_tail),
            ("reply", reply_id, selection, reply_tail),
        ):
            comment = interview[kind]
            assert comment["id"] == comment_id
            assert comment["body"].endswith(tail)
            clarifications.append((comment, marker))
        next_execution_id = task.start(ELEPHANT, pid=pid)["worker_execution_id"]
        assert next_execution_id != execution_id
        execution_id = next_execution_id

    task.save_draft(execution_id, prior_draft)
    task.handoff(execution_id)
    saved = task.assert_state("triage", ELEPHANT)
    assert_interview_failure(saved, 2, prior_draft)
    assert saved["spec_revision_comment_id"] == feedback_id
    assert get_interview(task.id)["question_id"] is None
    assert_conflict(
        reply_interview,
        task.id,
        InterviewReply(selection="Option B", question_id=question_id, advance=False),
    )
    return task.start(ELEPHANT, pid=8005), clarifications


def exercise_invalid_revision_drafts(task, meta, prior_draft):
    execution_id = meta["worker_execution_id"]
    with TestClient(FastAPI(routes=router.routes)) as client:
        for invalid in (
            {"specification": ""},
            {"specification": "\u00a0\t\n"},
            {"specification": None},
            {"metadata": {"specification": None}},
            {"metadata": {"specification": " \t\n"}},
        ):
            response = client.patch(
                f"/tasks/{task.id}",
                json={**invalid, "worker_execution_id": execution_id},
            )
            assert response.status_code == 400, (invalid, response.text)
            # Rejected PATCHes must preserve both the audited draft and the receipt.
            assert task.assert_state("running", ELEPHANT) == meta

    task.reap()
    saved = task.assert_state("triage", ELEPHANT)
    assert saved["worker_failure_retries"] == 1
    assert "without saving a draft" in saved["last_worker_failure"]["reason"]
    assert saved["specification"] == prior_draft
    assert saved["spec_revision_comment_id"] == meta["spec_revision_comment_id"]

    retry = task.start(ELEPHANT, pid=8002)
    assert retry["worker_execution_id"] != execution_id
    return retry


def test_repeated_human_revisions_are_redrafted_and_audited(egm_task):
    task = egm_task
    task.insert("triage", "human", awaiting_approval=True, specification="Draft 0")
    gate = None
    draft = "Draft 0"
    accepted = []
    clarifications = []
    for round_no in range(1, 5):
        feedback = f"Address requirement {round_no}."
        req = TaskRejectRequest(
            feedback=f"  {feedback}  ", expected_spec_approval_gate_id=gate
        )
        res = reject_task(task.id, req)
        assert (res["status"], res["assignee"]) == ("triage", ELEPHANT)
        meta = res["metadata"]
        assert meta["revision_count"] == round_no
        assert not meta.get("permanently_blocked")
        assert not res["spec_approval_open"]
        comment_id = meta["spec_revision_comment_id"]
        body, created_at = task.conn.execute(
            "SELECT body, created_at FROM task_comments WHERE id = ?", (comment_id,)
        ).fetchone()
        assert f"Revision Requested (Round {round_no})" in body
        assert body.endswith(f"\n\n{feedback}")
        accepted.append(comment_id)
        task.insert_comment("user", "Ordinary note", at=created_at)

        meta = task.start(ELEPHANT)
        if round_no == 2:
            meta = exercise_invalid_revision_drafts(task, meta, draft)
        elif round_no == 3:
            meta, clarifications = exercise_revision_interview(
                task, meta, draft, comment_id
            )
        prompt = task.prompt(ELEPHANT, meta)
        assert f"Prior draft to revise:\n{draft}" in prompt
        assert_revision_feedback(prompt, body)
        if round_no == 3:
            latest = max(comment["created_at"] for comment, _ in clarifications)
            for _ in range(51):
                task.insert_comment("user", "Note", at=latest)

        # An identical draft still needs a fresh audit and approval gate.
        draft = f"Draft {round_no}" if round_no < 4 else draft
        task.save_draft(meta["worker_execution_id"], draft)
        task.reap()
        audit_meta = task.start(GOLDFISH, pid=8001)
        audit_prompt = task.prompt(GOLDFISH, audit_meta)
        assert f"Revision Round {round_no}" in audit_prompt
        assert f"```markdown\n{draft}\n```" in audit_prompt
        assert_revision_feedback(audit_prompt, body)
        for rendered in (prompt, audit_prompt):
            for comment, marker in clarifications:
                assert rendered.count(marker) == (round_no == 3)
                if round_no == 3:
                    assert comment["body"] in rendered
        execution_id = audit_meta["worker_execution_id"]
        task.audit(
            execution_id,
            "revision-requested",
            "The draft still needs a concrete failure policy.",
        )
        task.reap()
        gate = task.assert_state("triage", "human")["spec_approval_gate_id"]
        assert gate != req.expected_spec_approval_gate_id
        assert_conflict(reject_task, task.id, req)
        assert_conflict(
            approve_task,
            task.id,
            TaskApproveRequest(
                expected_spec_approval_gate_id=req.expected_spec_approval_gate_id
            ),
        )

    assert [
        row[0]
        for row in task.conn.execute(
            "SELECT id FROM task_comments WHERE task_id = ? AND body LIKE '%[Revision Requested%' ORDER BY id",
            (task.id,),
        )
    ] == accepted
    assert [
        dict(row)
        for row in task.conn.execute(
            "SELECT * FROM task_comments WHERE task_id = ? AND id BETWEEN ? AND ? ORDER BY id",
            (task.id, clarifications[0][0]["id"], clarifications[-1][0]["id"]),
        )
    ] == [comment for comment, _ in clarifications]
    result = approve_task(
        task.id, TaskApproveRequest(expected_spec_approval_gate_id=gate)
    )
    assert (result["status"], result["assignee"]) == ("todo", "zf-builder")
    assert result["metadata"]["revision_count"] == 4


@pytest.mark.parametrize("prior_spec", ["Stale draft", " "])
def test_clean_elephant_exit_without_save_uses_failure_budget(egm_task, prior_spec):
    egm_task.insert(
        "running",
        ELEPHANT,
        egm=True,
        triage_phase="elephant_drafting",
        worker_pid=8899,
        specification=prior_spec,
    )
    egm_task.reap()
    meta = egm_task.assert_state("triage", ELEPHANT)
    assert meta["worker_failure_retries"] == 1
    assert "without saving a draft" in meta["last_worker_failure"]["reason"]
    assert meta["specification"] == prior_spec


@pytest.mark.parametrize("output", ["dangling", "wrong-task", "blank", "bad-marker"])
def test_lost_elephant_with_invalid_interview_output_exhausts_retry(egm_task, output):
    task = egm_task
    limit = dispatcher.get_max_worker_retries()
    task.insert(
        "running",
        ELEPHANT,
        egm=True,
        triage_phase="elephant_drafting",
        worker_pid=8899,
        worker_execution_id="current",
        worker_failure_retries=limit - 1,
        specification="Prior draft",
    )
    if output == "wrong-task":
        task.insert("todo", "human", task_id="other")
    question = "\u00a0\u2028Options below" if output == "blank" else "Which keys?"
    comment_id = task.insert_comment(
        ELEPHANT,
        f"### 🎯 Grill-with-Docs: Decision Required\n**Question:** {question}",
        task_id="other" if output == "wrong-task" else task.id,
    )
    binding = {"dangling": comment_id + 1, "bad-marker": str(comment_id)}.get(
        output, comment_id
    )
    task.conn.execute(
        "UPDATE tasks SET metadata = json_set(metadata, '$.egm_question_saved', json(?)) WHERE id = ?",
        (json.dumps(["current", binding]), task.id),
    )
    task.conn.commit()
    task.handoff("current", retcode=None)
    meta = task.assert_state("blocked", "human")
    assert_interview_failure(meta, limit, "Prior draft")
    assert "awaiting_interview" not in meta
    assert [
        row["action"]
        for row in task.conn.execute(
            "SELECT action FROM task_activity WHERE task_id = ? "
            "AND (action LIKE 'worker_failed%' OR action LIKE 'worker_timeout%')",
            (task.id,),
        )
    ] == ["worker_failed_permanently"]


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
    egm_task, specification, audit_marker, reason
):
    egm_task.insert(
        "running",
        GOLDFISH,
        egm=True,
        triage_phase="goldfish_auditing",
        specification=specification,
        worker_pid=8900,
        worker_execution_id="current",
        egm_audit_saved=audit_marker,
    )
    egm_task.reap()
    meta = egm_task.assert_state("todo", GOLDFISH)
    assert meta["worker_failure_retries"] == 1
    assert reason in meta["last_worker_failure"]["reason"]
    assert not meta.get("awaiting_approval")


@pytest.mark.parametrize(
    ("outcome", "retcode", "reason"),
    [
        pytest.param("nonzero", 1, None, id="nonzero"),
        pytest.param("lost", None, None, id="lost"),
        pytest.param("no-audit", 0, "without submitting an audit", id="no-audit"),
        pytest.param("old-audit", 0, "without submitting an audit", id="old-audit"),
        pytest.param("no-verdict", 0, "without submitting an audit", id="no-verdict"),
    ],
)
def test_goldfish_retry_exhaustion_cannot_release_revised_spec(
    egm_task, outcome, retcode, reason
):
    task = egm_task
    old_execution_id = "a" * 32 if outcome == "old-audit" else None
    task.insert(
        "todo",
        GOLDFISH,
        egm=True,
        triage_phase="goldfish_auditing",
        specification="Revised draft",
        revision_count=3,
        **({"egm_audit_saved": old_execution_id} if old_execution_id else {}),
    )
    if old_execution_id:
        task.insert_comment(GOLDFISH, "### SPEC AUDIT: APPROVED")

    limit = dispatcher.get_max_worker_retries()
    for retry in range(1, limit + 1):
        execution_id = task.start(GOLDFISH, pid=8900)["worker_execution_id"]
        if retry == 1 and outcome in {"no-audit", "old-audit"}:
            assert_conflict(task.audit, old_execution_id)
        if outcome == "no-verdict":
            task.audit(execution_id, verdict=None, body="### SPEC AUDIT: APPROVED")
        task.reap(retcode)
        meta = task.assert_state("todo", GOLDFISH if retry < limit else ELEPHANT)
        assert meta["worker_failure_retries"] == retry
        assert not meta.get("awaiting_approval")
        assert not meta.get("spec_approval_gate_id")
        if retcode is None:
            assert meta["last_worker_failure"]["reason"] == "PID not found"
        elif reason:
            assert reason in meta["last_worker_failure"]["reason"]
    assert meta["triage_phase"] == "recovery"
    assert_conflict(recover_task, task.id, TaskRecoverRequest(actor=ELEPHANT))
    assert_conflict(approve_task, task.id)
    task.start(ELEPHANT, pid=8901)
    task.reap()
    res = recover_task(task.id, TaskRecoverRequest(actor="operator"))
    assert (res["status"], res["assignee"]) == ("triage", ELEPHANT)
    assert res["orchestrator_recovery_count"] == 1
    meta = task.assert_state("triage", ELEPHANT)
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
        from dispatcher import worker_spawner

        report_path = (
            worker_spawner._paths.get_hermes_profiles_root()
            / "zf-goldfish"
            / "cache"
            / "scratch"
            / "zf-goldfish-audit-task-gold-p.md"
        )
        assert "Never put report text inside a shell command" in prompt
        for verdict in ("approved", "revision-requested"):
            assert (
                f"hermes zerofactory comment task-gold-p --body-file {report_path} "
                f"--author zf-goldfish --audit-verdict {verdict}\n"
            ) in prompt
        assert "### SPEC AUDIT:" not in prompt


def test_goldfish_prompt_command_carries_dispatch_token(tmp_path: Path):
    """The gateway runs a worker's shell commands with an earlier worker's environment."""
    token = "e" * 32
    meta = json.dumps({"specification": "Draft", "worker_execution_id": token})
    db_path = tmp_path / "zf.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, assignee TEXT, "
            "tags TEXT, metadata TEXT, repo_alias TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES (?, 'running', 'zf-goldfish', '[]', ?, NULL)",
            ("task-gold-t", meta),
        )
    with mock_native_worker(db_path, pid=9999) as mock_popen:
        spawn_agent_worker(
            task_id="task-gold-t",
            title="Gateway",
            description="Build gateway",
            priority="P1",
            assignee="zf-goldfish",
            workspace_path=str(tmp_path),
            branch_name="main",
            board_slug="test-board",
            metadata=meta,
        )
        prompt = prompt_from_native_worker(mock_popen)
    for verdict in ("approved", "revision-requested"):
        assert f"--audit-verdict {verdict} --execution-id {token}\n" in prompt


def test_triage_task_grill_mode(egm_task):
    task = egm_task
    task.insert(
        "triage",
        "human",
        category="epic",
        egm=True,
        triage_phase="human_approval",
        awaiting_approval=True,
        specification="Use stable keys.",
        spec_approval_gate_id="audit-a",
    )
    approve_task(task.id, TaskApproveRequest(expected_spec_approval_gate_id="audit-a"))
    task.assert_state("todo", "zf-builder")

    res = triage_task(task.id, TaskTriageRequest(mode="grill"))
    assert res["ok"] is True
    assert res["mode"] == "grill"
    assert (res["status"], res["assignee"]) == ("triage", ELEPHANT)
    queued = task.assert_state("triage", ELEPHANT)
    with mock_native_worker(task.path, pid=888) as popen:
        assert run_dispatch_cycle(db_path=task.path)["ok"]
        prompt = prompt_from_native_worker(popen)
        assert "Grill-with-Docs Triage Protocol" in prompt
        assert "Elephant Drafting Protocol" not in prompt
        for meta in (queued, task.assert_state("running", ELEPHANT)):
            assert meta["egm"] is False
            assert "triage_phase" not in meta

        description = "Use composite keys; test duplicate IDs."
        update_task(task.id, TaskUpdate(description=description))
        with patch("dispatcher.state_machine.terminate_task_worker"):
            move_task(
                task.id, TaskMove(status="todo", assignee="zf-builder", actor=ELEPHANT)
            )
    task.assert_state("todo", "zf-builder")
    row = task.conn.execute(
        "SELECT description FROM tasks WHERE id = ?", (task.id,)
    ).fetchone()
    assert row["description"] == description


def test_triage_task_egm_mode(egm_task):
    task = egm_task
    task.insert("triage", "human")
    res = triage_task(task.id, TaskTriageRequest(mode="egm"))
    assert res["ok"] is True
    assert res["mode"] == "egm"
    assert (res["status"], res["assignee"]) == ("triage", ELEPHANT)
    queued = task.assert_state("triage", ELEPHANT)
    for meta in (queued, task.start(ELEPHANT)):
        assert meta["egm"] is True
        assert meta["triage_phase"] == "elephant_drafting"
