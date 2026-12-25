"""Integration tests for Task API endpoints (/api/plugins/zerofactory/tasks)."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from dashboard.db import get_db_conn
from tests.conftest import fake_home_env


@pytest.fixture
def spec_gate(create_task):
    task_id, url = create_task("Audited spec", status="triage", assignee="human")
    meta = {
        "triage_phase": "human_approval",
        "spec_approval_gate_id": "audit-a",
        "specification": "An audited draft",
        "revision_count": 2,
    }
    _set_block_reason(task_id, None, meta)
    return task_id, url


def test_spec_gate_rejects_invalid_requests_without_side_effects(
    api_client, spec_gate, monkeypatch
):
    task_id, url = spec_gate
    initial = _task_snapshot(api_client, task_id, url)
    for path, body, status in (
        ("reject", {"feedback": " "}, 422),
        ("reject", {"feedback": "Revise", "actor": " ZF-Goldfish "}, 403),
        ("reject", {"feedback": "Revise", "expected_spec_approval_gate_id": None}, 409),
        ("split", {}, 409),
        ("move", {"status": "todo"}, 409),
        ("move", {"status": "todo", "assignee": "zf-goldfish"}, 409),
        ("approve", {"split": True}, 400),
    ):
        assert api_client.post(f"{url}/{path}", json=body).status_code == status
    for key in (
        "revision_count",
        "spec_revision_comment_id",
        "spec_approval_gate_id",
        "triage_phase",
        "triage_mode",
        "egm_audit_saved",
        "egm_draft_saved",
        "worker_execution_id",
        "worker_failure_retries",
        "spawn_failure_retries",
        "orchestrator_recovery_count",
    ):
        assert api_client.patch(url, json={"metadata": {key: None}}).status_code == 400
    for body in ({"specification": "Different text"}, {"target_repos": []}):
        assert api_client.patch(url, json=body).status_code == 409
    with monkeypatch.context() as worker:
        worker.setenv("HERMES_PROFILE", "zf-orchestrator")
        for path, body in (
            ("triage", {"mode": "egm"}),
            ("reject", {"feedback": "Revise"}),
            ("approve", {}),
        ):
            response = api_client.post(f"{url}/{path}", json=body | {"actor": "user"})
            assert response.status_code == 403, response.text
    assert _task_snapshot(api_client, task_id, url) == initial


@pytest.mark.parametrize("queued_audit", [False, True], ids=["revision", "audit"])
def test_triage_start_cannot_replace_queued_egm_work(
    api_client, spec_gate, queued_audit
):
    task_id, url = spec_gate
    feedback = "Preserve the transaction's original deadline."
    if queued_audit:
        meta = {"triage_phase": "goldfish_auditing", "specification": "Draft"}
        _set_egm_task(task_id, "todo", "zf-goldfish", **meta)
    else:
        decision = dict(
            actor="user", feedback=feedback, expected_spec_approval_gate_id="audit-a"
        )
        _post(api_client, f"{url}/reject", **decision)
    before = _task_snapshot(api_client, task_id, url)
    if not queued_audit:
        row, _, comments = before
        meta = json.loads(row["metadata"])
        assert row["status"] == "triage" and row["assignee"] == "zf-orchestrator"
        assert meta["triage_phase"] == "elephant_drafting"
        assert (meta["specification"], meta["revision_count"]) == (
            "An audited draft",
            3,
        )
        (comment,) = comments["comments"]
        assert comment["id"] == meta["spec_revision_comment_id"]
        assert comment["author"] == "user"
        assert comment["body"].endswith(f"\n\n{feedback}")
    modes = ("egm",) if queued_audit else ("grill", "egm")
    for mode in modes:
        body = {"mode": mode, "actor": "user"}
        response = api_client.post(f"{url}/triage", json=body)
        assert response.status_code == 409, response.text
        assert _task_snapshot(api_client, task_id, url) == before


def test_one_decision_wins_concurrent_spec_gate(api_client, spec_gate):
    _, url = spec_gate
    body = {"expected_spec_approval_gate_id": "audit-a"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        approve = pool.submit(api_client.post, f"{url}/approve", json=body)
        reject = pool.submit(
            api_client.post, f"{url}/reject", json={**body, "feedback": "Revise"}
        )
        assert sorted((approve.result().status_code, reject.result().status_code)) == [
            200,
            409,
        ]
    detail = api_client.get(url).json()
    assert len(detail["task"]["comments"]) == 1


def test_approved_spec_keeps_egm_membership(api_client, spec_gate):
    task_id, url = spec_gate
    _post(api_client, f"{url}/approve")
    approved = _persisted_task(task_id)
    assert json.loads(approved["metadata"])["egm"] is True
    assert api_client.patch(url, json={"metadata": {"egm": False}}).status_code == 400
    assert api_client.post(f"{url}/approve").status_code == 409
    assert api_client.post(f"{url}/split").status_code == 409
    assert _persisted_task(task_id) == approved


@contextmanager
def _worker_execution(monkeypatch, tmp_path):
    from dispatcher.worker_handoff import EXECUTION_ID_ENV

    with monkeypatch.context() as worker:
        # Keep the default ~/.hermes lookup isolated without selecting a profile.
        for key, value in fake_home_env(tmp_path).items():
            worker.setenv(key, value)
        worker.delenv("HERMES_PROFILE", raising=False)
        worker.delenv("HERMES_HOME", raising=False)
        worker.setenv(EXECUTION_ID_ENV, "b" * 32)
        yield


def test_execution_context_preserves_ordinary_approval_attribution(
    api_client, create_task, monkeypatch, tmp_path
):
    task_id, url = create_task("Ordinary triage", status="triage", assignee="human")
    with _worker_execution(monkeypatch, tmp_path):
        _post(api_client, f"{url}/approve", actor="user")
    approved = _persisted_task(task_id)
    assert (approved["status"], approved["assignee"]) == ("todo", "zf-builder")
    assert json.loads(approved["metadata"])["approved_by"] == "user"


def test_generic_reassignment_cannot_start_spec_audit(api_client, create_task):
    task_id, url = create_task("Ordinary task", status="todo", assignee="zf-builder")
    initial = _persisted_task(task_id)
    assignment = {"assignee": "zf-goldfish"}
    assert api_client.patch(url, json=assignment).status_code == 409
    move = assignment | {"status": "todo"}
    assert api_client.post(f"{url}/move", json=move).status_code == 409
    assert _persisted_task(task_id) == initial


def _set_egm_task(task_id, status, assignee, *, workspace=None, **metadata):
    fields = status, assignee, json.dumps(metadata), workspace, task_id
    sql = (
        "UPDATE tasks SET status = ?, assignee = ?, metadata = ?, "
        "workspace_path = COALESCE(?, workspace_path), worker_pid = NULL, "
        "started_at = NULL WHERE id = ?"
    )
    with get_db_conn() as conn, conn:
        conn.execute(sql, fields)


@pytest.fixture
def claim_egm_execution(initialized_db, monkeypatch):
    import dispatcher

    # The queue, claim, and attachment are real; only launching a process is faked.
    monkeypatch.setattr(
        dispatcher, "spawn_agent_worker", Mock(return_value=(8000, "egm-session"))
    )
    monkeypatch.setattr(dispatcher, "reap_active_workers", Mock(return_value=0))

    def claim(task_id, assignee, **metadata):
        queued = "triage" if assignee == "zf-orchestrator" else "todo"
        workspace = str(initialized_db.parent)
        _set_egm_task(
            task_id, queued, assignee, workspace=workspace, egm=True, **metadata
        )
        result = dispatcher.run_dispatch_cycle(initialized_db)
        assert result["ok"] and not result.get("skipped"), result
        row = _persisted_task(task_id)
        assert row["status"] == "running" and row["assignee"] == assignee
        assert row["worker_pid"] == 8000
        return json.loads(row["metadata"])["worker_execution_id"]

    return claim


def test_egm_specification_save_requires_the_claimed_execution(
    api_client, create_task, claim_egm_execution
):
    task_id, url = create_task("Draft the specification")
    elephant = "zf-orchestrator"
    old = claim_egm_execution(task_id, elephant)
    api_client.patch(
        url, json={"specification": "Prior draft", "worker_execution_id": old}
    ).raise_for_status()
    prior = json.loads(_persisted_task(task_id)["metadata"])
    assert prior["egm_draft_saved"] == old
    artifact = {key: prior[key] for key in ("specification", "egm_draft_saved")}
    current = claim_egm_execution(task_id, elephant, **artifact)
    assert current != old
    before = _task_snapshot(api_client, task_id, url)
    retained = json.loads(before[0]["metadata"])
    assert retained["specification"] == "Prior draft"
    assert "egm_draft_saved" not in retained
    for payload in (
        {"specification": "No token"},
        {"specification": "Stale draft", "worker_execution_id": old},
        {
            "metadata": {"specification": "Stale metadata draft"},
            "worker_execution_id": old,
        },
    ):
        assert api_client.patch(url, json=payload).status_code == 409
        assert _task_snapshot(api_client, task_id, url) == before

    api_client.patch(
        url, json={"specification": "Fresh draft", "worker_execution_id": current}
    ).raise_for_status()
    saved = json.loads(_persisted_task(task_id)["metadata"])
    assert saved["specification"] == "Fresh draft"
    assert saved["egm_draft_saved"] == current
    after_save = _task_snapshot(api_client, task_id, url)
    stale = {"specification": "Late stale draft", "worker_execution_id": old}
    assert api_client.patch(url, json=stale).status_code == 409
    assert _task_snapshot(api_client, task_id, url) == after_save


def _assert_rejected_worker_reports(api_client, url, report, old, bad_body, verdict):
    no_token = report.copy()
    del no_token["worker_execution_id"]
    assert api_client.post(url, json=no_token).status_code == 409
    for token in (None, " ", old):
        stale = report | {"worker_execution_id": token}
        assert api_client.post(url, json=stale).status_code == 409
    assert api_client.post(url, json=report | {"author": "user"}).status_code == 409
    for overrides in ({"body": bad_body}, {"audit_verdict": verdict}):
        assert api_client.post(url, json=report | overrides).status_code == 422


def _answer_bound_interview(api_client, url, question_id, selection, *stale_ids):
    interview, reply_url = f"{url}/interview", f"{url}/interview-reply"
    pair = api_client.get(interview).raise_for_status().json()
    assert pair["question"]["id"] == pair["question_id"] == question_id
    assert pair["reply"] is None
    assert api_client.get(url).json()["task"]["interview_question_id"] == question_id
    answer = {"selection": selection, "advance": False}
    for stale in stale_ids:
        payload = answer | {"question_id": stale}
        assert api_client.post(reply_url, json=payload).status_code == 409
    reply = _post(api_client, reply_url, question_id=question_id, **answer)
    pair = api_client.get(interview).raise_for_status().json()
    assert pair["question"]["id"] == question_id
    assert pair["reply"]["id"] == reply["comment_id"]
    return pair


def test_elephant_question_stays_bound_through_operator_reply(
    api_client, create_task, claim_egm_execution
):
    task_id, url = create_task("Draft the specification")
    elephant, comments = "zf-orchestrator", f"{url}/comments"
    old = claim_egm_execution(task_id, elephant)
    token = claim_egm_execution(task_id, elephant)
    assert token != old
    question = "Which ID?\r\n- [ ] **Option A:** Stable"
    report = dict(
        author=elephant,
        body=question,
        interview_question=True,
        worker_execution_id=token,
    )
    before = _task_snapshot(api_client, task_id, url)
    _assert_rejected_worker_reports(
        api_client, comments, report, old, "\u00a0\u2028Wrong line.", "approved"
    )
    assert _task_snapshot(api_client, task_id, url) == before

    question_id = _post(api_client, comments, **report)["id"]
    saved = _task_snapshot(api_client, task_id, url)
    assert json.loads(saved[0]["metadata"])["egm_question_saved"] == [
        token,
        question_id,
    ]
    assert saved[2]["comments"][0]["body"] == (
        "### 🎯 Grill-with-Docs: Decision Required\n"
        "**Question:** Which ID?\n- [ ] **Option A:** Stable"
    )
    assert api_client.post(comments, json=report).status_code == 409
    assert _task_snapshot(api_client, task_id, url) == saved

    # Seed the pending state that the reaper produces after the worker exits.
    pending = dict(egm=True, awaiting_interview=True)
    pending["egm_interview_question_id"] = question_id
    _set_egm_task(task_id, "triage", "human", **pending)
    decoy = "Grill-with-Docs: Decision Required\nUse the unrelated legacy question?"
    later_id = _post(api_client, comments, body=decoy)["id"]
    _post(api_client, comments, body="[Grill-with-Docs Human Response] Selection: Fake")
    egm_pair = _answer_bound_interview(
        api_client, url, question_id, "Use stable keys", None, later_id
    )
    assert egm_pair["question_id"] is None

    # Start Grill on the same task after its EGM specification is approved.
    meta = json.loads(_persisted_task(task_id)["metadata"])
    meta.update(
        triage_phase="human_approval",
        spec_approval_gate_id="audit-a",
        specification="Use stable keys.",
    )
    _set_egm_task(task_id, "triage", "human", **meta)
    _post(api_client, f"{url}/approve", expected_spec_approval_gate_id="audit-a")
    _post(api_client, f"{url}/triage", mode="grill", actor="user")

    grill_id = _post(
        api_client,
        comments,
        author=elephant,
        body="Grill-with-Docs: Decision Required\nUse composite keys instead?",
    )["id"]
    meta = json.loads(_persisted_task(task_id)["metadata"])
    _set_egm_task(task_id, "triage", "human", **(meta | {"awaiting_interview": True}))
    _answer_bound_interview(
        api_client, url, grill_id, "Use composite keys", question_id
    )
    history = api_client.get(comments).raise_for_status().json()["comments"]
    assert egm_pair["question"] in history and egm_pair["reply"] in history


@pytest.mark.parametrize(
    ("verdict", "heading"),
    [
        ("approved", "### SPEC AUDIT: APPROVED"),
        ("revision-requested", "### SPEC AUDIT: REVISION REQUESTED"),
    ],
)
def test_goldfish_audit_binds_one_explicit_report_to_the_claimed_execution(
    api_client, create_task, claim_egm_execution, verdict, heading
):
    task_id, url = create_task("Audit the specification")
    goldfish, comments = "zf-goldfish", f"{url}/comments"
    old = claim_egm_execution(task_id, goldfish, specification="Draft one")
    body = "Audit findings for draft one."
    report = dict(author=goldfish, body=body, audit_verdict="approved")
    _post(api_client, comments, **report, worker_execution_id=old)
    artifact = dict(specification="Draft two", egm_audit_saved=old)
    current = claim_egm_execution(task_id, goldfish, **artifact)
    assert current != old

    report.update(body="Audit findings for draft two.", audit_verdict=verdict)
    report["worker_execution_id"] = current
    before = _task_snapshot(api_client, task_id, url)
    metadata = {"egm_audit_saved": current}
    forged = {"title": "Forged audit", "metadata": metadata}
    assert api_client.post(TASKS_URL, json=forged).status_code == 400
    assert api_client.patch(url, json={"metadata": metadata}).status_code == 400
    _assert_rejected_worker_reports(
        api_client, comments, report, old, " \n\t", "rejected"
    )
    assert _task_snapshot(api_client, task_id, url) == before

    ordinary = {}
    for author in (goldfish, "user"):
        note = dict(author=author, body=heading, worker_execution_id=current)
        ordinary[_post(api_client, comments, **note)["id"]] = (author, heading)
    state, _, comments_before = _task_snapshot(api_client, task_id, url)
    assert state == before[0]
    assert {
        row["id"]: (row["author"], row["body"])
        for row in comments_before["comments"]
        if row["id"] in ordinary
    } == ordinary

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = [
            pool.submit(api_client.post, comments, json=report) for _ in range(2)
        ]
        results = [future.result() for future in reports]
    assert sorted(result.status_code for result in results) == [200, 409]
    submitted = next(result.json() for result in results if result.is_success)
    state, _, page = accepted = _task_snapshot(api_client, task_id, url)
    meta = json.loads(state["metadata"])
    assert meta["egm_audit_saved"] == current
    assert not meta.get("awaiting_approval")
    assert page["comment_count"] == comments_before["comment_count"] + 1
    comment = next(row for row in page["comments"] if row["id"] == submitted["id"])
    assert (comment["author"], comment["body"]) == (
        report["author"],
        f"{heading}\n\n{report['body']}",
    )

    assert api_client.post(comments, json=report).status_code == 409
    assert _task_snapshot(api_client, task_id, url) == accepted


@pytest.mark.parametrize("running", [False, True])
def test_stop_cannot_release_or_revive_pending_spec(api_client, spec_gate, running):
    task_id, url = spec_gate
    if running:
        meta = dict(triage_phase="elephant_drafting", worker_failure_retries=1)
        _set_egm_task(task_id, "running", "zf-orchestrator", **meta)
    response = api_client.post(f"{url}/stop", params={"to_status": "todo"})
    assert response.status_code == 200, response.text
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("blocked", "human")
    meta = json.loads(row["metadata"])
    assert meta["egm"] is True
    assert meta.get("worker_failure_retries", 0) == int(running)
    response = api_client.post(
        f"{url}/move", json={"status": "triage", "assignee": "human"}
    )
    assert response.status_code == 409, response.text
    assert api_client.post(f"{url}/approve").status_code == 409


def test_task_lifecycle_crud(api_client, create_task):
    """Verify task creation, details fetch, updating, moving, and listing."""
    # 1. Create task
    task_id, url = create_task(
        "Build Integration Test Suite",
        description="Create modular pytest suites",
        status="triage",
        priority="P1",
        assignee="zf-builder",
    )
    assert task_id.startswith("zf-")

    # 2. Get task
    get_res = api_client.get(url)
    assert get_res.status_code == 200
    task = get_res.json()["task"]
    assert task["title"] == "Build Integration Test Suite"
    assert task["status"] == "triage"
    assert task["priority"] == "P1"

    # 3. Move task
    assert (
        _post(api_client, f"{url}/move", status="todo", actor="user")["status"]
        == "todo"
    )

    # 4. Update task
    update_res = api_client.patch(
        url,
        json={"title": "Build Integration Test Suite (Updated)", "priority": "P0"},
    )
    assert update_res.status_code == 200
    assert update_res.json()["ok"] is True

    # 5. Add comment
    _post(
        api_client, f"{url}/comments", author="zf-reviewer", body="Looking good so far!"
    )

    # 6. Verify comments & activities in details
    task_updated = api_client.get(url).json()["task"]
    assert task_updated["title"] == "Build Integration Test Suite (Updated)"
    assert task_updated["priority"] == "P0"
    assert len(task_updated["comments"]) == 1
    assert task_updated["comments"][0]["body"] == "Looking good so far!"
    assert len(task_updated["activity"]) >= 2

    # 7. List tasks with filter
    list_res = api_client.get("/api/plugins/zerofactory/tasks?status=todo&priority=P0")
    assert list_res.status_code == 200
    filtered_tasks = list_res.json()["tasks"]
    assert any(t["id"] == task_id for t in filtered_tasks)


ISSUE_URL = "https://github.com/example/zerofactory/issues/42"
TASKS_URL = "/api/plugins/zerofactory/tasks"


def _post(api_client, url, **payload):
    response = api_client.post(url, json=payload or None)
    assert response.status_code == 200, response.text
    return response.json()


def test_pipeline_status_prefers_current_pr_observation(
    api_client, create_task, initialized_db, monkeypatch
):
    from dashboard import pipeline_status
    from dispatcher import pipeline_observation as observation

    observed = now = 1_800_000_000
    monkeypatch.setattr(pipeline_status, "time", lambda: now)
    pr = "https://github.com/example/repo/pull/1"
    task_id, url = create_task("Approved pull request", status="blocked", pr_url=pr)
    _set_block_reason(task_id, None, {"blocked_reason_type": "approved"})

    def statuses():
        listed = api_client.get(TASKS_URL).raise_for_status().json()
        detail = api_client.get(url).raise_for_status().json()["task"]
        session = api_client.get(f"{url}/session").raise_for_status().json()
        assert session["metadata"] == detail["metadata"]
        assert session["metadata"]["blocked_reason_type"] == "approved"
        assert session["assignee"] == detail["assignee"] == "human"
        (entry,) = listed["tasks"]
        assert listed["count"] == 1
        assert entry["stage"] == detail["stage"] == "awaiting_merge"
        status = entry["pipeline_status"]
        assert status == session["pipeline_status"] == detail["pipeline_status"]
        return status

    unchecked = statuses()
    assert unchecked["key"] == "check_pr" and "observed_at" not in unchecked
    fence = observation.begin_pr_observation(_persisted_task(task_id), initialized_db)
    assert fence is not None
    fact = {"result": "manual", "pr": ["example", "repo", 1]}
    fact.update(node="PR_test", head="a" * 40, observed=observed)
    observation.publish_pr_observation(task_id, initialized_db, fence, fact)
    deadline = observed + pipeline_status.PR_OBSERVATION_TTL
    now = deadline - 0.5
    fresh = statuses()
    assert (fresh["key"], fresh["activity"]) == ("waiting_for_merge", None)
    assert (fresh["valid_until"], fresh["observed_at"]) == (deadline, now)
    assert "Verify the PR on GitHub" in fresh["next_action"]

    now = deadline
    expired = statuses()
    assert expired["key"] == "check_pr" and expired["valid_until"] is None
    assert "observed_at" not in expired
    now = observed
    api_client.patch(url, json={"pr_url": pr[:-1] + "2"}).raise_for_status()
    assert statuses()["key"] == "check_pr"


@pytest.mark.parametrize("endpoint", ["collection", "detail", "session", "sessions"])
def test_pipeline_status_reads_dependencies_in_task_snapshot(
    api_client, linked_tasks, monkeypatch, endpoint
):
    from dashboard.routes import tasks

    parent, child, downstream, url = linked_tasks
    _post(
        api_client, f"{url}/dependencies", child_id=downstream, link_type="relates_to"
    )
    read_facts = tasks.read_facts
    batches = []

    def change_links_after_task_read(cursor, rows, db_path):
        batches.append({row["id"] for row in rows})
        with get_db_conn() as writer, writer:
            writer.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
            sql = "DELETE FROM task_links WHERE parent_id=? AND child_id=?"
            writer.execute(sql, (child, downstream))
        return read_facts(cursor, rows, db_path)

    monkeypatch.setattr(tasks, "read_facts", change_links_after_task_read)
    path = {"collection": TASKS_URL, "detail": url}.get(endpoint, f"{url}/{endpoint}")
    body = api_client.get(path).raise_for_status().json()
    if endpoint == "collection":
        by_id = {task["id"]: task for task in body["tasks"]}
        assert batches == [{parent, child, downstream}]
        assert by_id[parent]["status"] == "todo"
        task = by_id[child]
        assert task["blocking_parent_count"] == 1
    else:
        task = body["task"] if endpoint == "detail" else body
        assert batches == [{child}]
        (link,) = task["parents"]
        assert (link["id"], link["status"]) == (parent, "todo")
        assert [link["id"] for link in task["children"]] == [downstream]
    status = task["pipeline_status"]
    assert status["key"] == "dependencies"
    assert status["next_action"] == "Inspect the linked blocking tasks."


@pytest.fixture
def create_task(api_client, default_board):
    def create(title, **fields):
        task_id = _post(
            api_client, TASKS_URL, title=title, board_slug=default_board, **fields
        )["id"]
        return task_id, f"{TASKS_URL}/{task_id}"

    return create


@pytest.fixture
def attach_builder_execution(monkeypatch):
    from dispatcher import process_manager

    # Run the real stop-task and transition guards; simulate only process teardown.
    terminate = Mock(return_value=True)
    monkeypatch.setattr(process_manager, "terminate_worker_process", terminate)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", Mock())

    def attach(task_id, execution_id, **metadata):
        pid = 4242
        metadata.setdefault("worker_process_identity", {"pid": pid})
        metadata.update(worker_execution_id=execution_id, worker_pid=pid)
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
                "worker_pid = ?, started_at = ?, metadata = ? WHERE id = ?",
                (pid, 1_800_000_000, json.dumps(metadata), task_id),
            )
        return terminate

    return attach


def _stub_bug_issues(monkeypatch, path, issue_title, before_write=None):
    run = subprocess.run
    issue = {"title": issue_title, "url": ISSUE_URL}
    issues = [issue] if path == "duplicate" else []

    def gh(command, **kwargs):
        if command[:2] != ["gh", "issue"]:
            return run(command, **kwargs)
        listing = command[2] == "list"
        if before_write and (not listing or path == "duplicate"):
            before_write()
        if listing:
            return subprocess.CompletedProcess(command, 0, json.dumps(issues), "")
        assert command[2] == "create"
        if path == "failed":
            return subprocess.CompletedProcess(command, 1, "", "creation failed")
        assert path == "created"
        issues.append(issue)
        return subprocess.CompletedProcess(command, 0, ISSUE_URL, "")

    monkeypatch.setattr(subprocess, "run", gh)


@pytest.fixture
def native_intake_nomination(tmp_path, monkeypatch, default_board, create_task):
    if sys.platform != "linux":
        pytest.skip("Native intake uses Linux database identity and file publication")

    inbox = tmp_path / "nominations"
    inbox.mkdir(mode=0o700)
    profiles = tmp_path / "profiles.json"
    profiles.touch(mode=0o600)
    profile = {
        "board_slug": default_board,
        "repo_alias": "native-checks",
        "git_url": "https://example.invalid/native.git",
        "target_branch": "main",
        "base_sha": "a" * 40,
        "builder_argv": ["/bin/false"],
        "check_argv": ["/bin/false"],
    }
    profiles.write_text(json.dumps({"reviewed": profile}), encoding="utf-8")
    digest = hashlib.sha256(
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATIONS", str(inbox))
    monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATION_PROFILES", str(profiles))
    monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATION_PROFILE", "reviewed")
    monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATION_DIGEST", digest)
    with get_db_conn() as conn, conn:
        conn.execute(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, target_branch, created_at, updated_at) "
            "VALUES (:board_slug, :repo_alias, :git_url, :target_branch, 1, 1)",
            profile,
        )
    task_id, task_url = create_task(
        "Pristine native candidate",
        status="todo",
        actor="user",
        repo_alias=profile["repo_alias"],
    )
    return SimpleNamespace(
        inbox=inbox,
        profiles=profiles,
        profile=profile,
        digest=digest,
        task_id=task_id,
        url=f"{task_url}/native-intake-nomination",
    )


def _intake_board_dump():
    with get_db_conn() as conn:
        return tuple(conn.iterdump())


@pytest.mark.parametrize(
    "binding",
    [
        "valid",
        "missing-profile",
        "malformed-profile",
        "stale-digest",
        "wrong-profile-name",
        "non-private-profile",
        "missing-inbox",
        "non-private-inbox",
        "inbox-file",
    ],
)
def test_native_intake_nomination_readiness_is_read_only(
    api_client, native_intake_nomination, monkeypatch, tmp_path, binding
):
    intake = native_intake_nomination
    if binding == "missing-profile":
        intake.profiles.unlink()
    elif binding == "malformed-profile":
        intake.profiles.write_text("{", encoding="utf-8")
    elif binding == "stale-digest":
        monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATION_DIGEST", "0" * 64)
    elif binding == "wrong-profile-name":
        monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATION_PROFILE", "unreviewed")
    elif binding == "non-private-profile":
        intake.profiles.chmod(0o644)
    elif binding == "missing-inbox":
        monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATIONS", str(tmp_path / "absent"))
    elif binding == "non-private-inbox":
        intake.inbox.chmod(0o755)
    elif binding == "inbox-file":
        monkeypatch.setenv("ZEROFACTORY_NATIVE_NOMINATIONS", str(intake.profiles))
    before = _intake_board_dump()

    missing_db = tmp_path / "missing.db"
    with monkeypatch.context() as unavailable:
        unavailable.setenv("ZEROFACTORY_DB", str(missing_db))
        readiness = api_client.get(intake.url)

    assert readiness.raise_for_status().json() == {"enabled": binding == "valid"}
    assert not missing_db.exists()
    assert not (tmp_path / "absent").exists()
    assert list(intake.inbox.iterdir()) == []
    assert _intake_board_dump() == before


def test_native_intake_nomination_pins_original_card_without_writing_board(
    api_client, native_intake_nomination
):
    intake = native_intake_nomination
    with get_db_conn() as conn:
        creation = dict(
            conn.execute(
                "SELECT tasks.created_at, task_activity.id AS event_id "
                "FROM tasks JOIN task_activity ON task_activity.task_id = tasks.id "
                "WHERE tasks.id = ? AND task_activity.action = 'create'",
                (intake.task_id,),
            ).fetchone()
        )
    before = _intake_board_dump()

    assert api_client.get(intake.url).raise_for_status().json() == {"enabled": True}
    assert list(intake.inbox.iterdir()) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(api_client.post, (intake.url, intake.url)))
    for result in results:
        assert result.raise_for_status().json() == {
            "status": "queued",
            "task_id": intake.task_id,
        }
    (nomination,) = intake.inbox.iterdir()
    assert nomination.name == f"{intake.task_id}.json"
    info = nomination.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_nlink == 1
    saved = json.loads(nomination.read_text(encoding="utf-8"))
    assert saved == {
        "task_id": intake.task_id,
        "profile": "reviewed",
        "profile_digest": intake.digest,
        "base_sha": intake.profile["base_sha"],
        "task_creation": creation,
    }

    # Even the same numeric event ID encoded with a different type is not
    # the exact creation pin. A later request must not replace the file.
    saved["task_creation"]["event_id"] = float(creation["event_id"])
    altered = json.dumps(saved)
    nomination.write_text(altered, encoding="utf-8")
    assert api_client.post(intake.url).status_code == 409
    assert nomination.read_text(encoding="utf-8") == altered
    assert _intake_board_dump() == before


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ("legacy-metadata", "legacy identity"),
        ("activity", "pristine"),
        ("linked-card", "linked tasks"),
        ("auto-merge", "auto-merge must be off"),
        ("wrong-repository", "does not match the profile"),
        ("stale-digest", "digest does not match"),
        ("extra-profile", "exactly one reviewed"),
    ],
)
def test_native_intake_nomination_rejects_ineligible_cards_and_profiles(
    api_client, create_task, native_intake_nomination, change, detail
):
    intake = native_intake_nomination
    assert api_client.get(intake.url).raise_for_status().json() == {"enabled": True}
    with get_db_conn() as conn, conn:
        if change == "legacy-metadata":
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps({"last_recovered_at": 1}), intake.task_id),
            )
        elif change == "activity":
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'status_change', 'triage -> todo', 1)",
                (intake.task_id,),
            )
        elif change == "linked-card":
            related, _ = create_task("Related card")
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id, created_at) VALUES (?, ?, 1)",
                (related, intake.task_id),
            )
        elif change == "auto-merge":
            conn.execute(
                "UPDATE boards SET automerge = 1 WHERE slug = ?",
                (intake.profile["board_slug"],),
            )
        elif change == "wrong-repository":
            conn.execute(
                "UPDATE board_repositories SET target_branch = 'next' WHERE board_slug = ?",
                (intake.profile["board_slug"],),
            )
        elif change == "stale-digest":
            intake.profiles.write_text(
                json.dumps({"reviewed": intake.profile | {"base_sha": "b" * 40}}),
                encoding="utf-8",
            )
        elif change == "extra-profile":
            intake.profiles.write_text(
                json.dumps({"reviewed": intake.profile, "other": intake.profile}),
                encoding="utf-8",
            )
    before = _intake_board_dump()

    assert api_client.get(intake.url).raise_for_status().json() == {
        "enabled": change not in {"stale-digest", "extra-profile"}
    }
    rejected = api_client.post(intake.url)
    assert rejected.status_code == 409, rejected.text
    assert detail in rejected.json()["detail"]
    assert list(intake.inbox.iterdir()) == []
    assert _intake_board_dump() == before


@pytest.mark.parametrize("alias", ["inbox", "profiles", "database", "nomination"])
def test_native_intake_nomination_refuses_symlinks(
    api_client, initialized_db, native_intake_nomination, monkeypatch, tmp_path, alias
):
    intake = native_intake_nomination
    before = _intake_board_dump()
    if alias == "nomination":
        target = tmp_path / "unchanged"
        target.write_text("not a nomination", encoding="utf-8")
        (intake.inbox / f"{intake.task_id}.json").symlink_to(target)
    else:
        env, target = {
            "inbox": ("ZEROFACTORY_NATIVE_NOMINATIONS", intake.inbox),
            "profiles": ("ZEROFACTORY_NATIVE_NOMINATION_PROFILES", intake.profiles),
            "database": ("ZEROFACTORY_DB", initialized_db),
        }[alias]
        symlink = tmp_path / "alias"
        symlink.symlink_to(target, target_is_directory=alias == "inbox")
        monkeypatch.setenv(env, str(symlink))

    assert api_client.get(intake.url).raise_for_status().json() == {
        "enabled": alias not in {"inbox", "profiles"}
    }
    assert api_client.post(intake.url).status_code == 409
    if alias == "nomination":
        assert target.read_text(encoding="utf-8") == "not a nomination"
    else:
        assert list(intake.inbox.iterdir()) == []
    assert _intake_board_dump() == before


def test_native_intake_nomination_refuses_automation_even_with_user_actor(
    api_client, native_intake_nomination, monkeypatch
):
    intake = native_intake_nomination
    before = _intake_board_dump()
    monkeypatch.setenv("HERMES_PROFILE", "zf-builder")

    rejected = api_client.post(intake.url, json={"actor": "user"})
    assert rejected.status_code == 403, rejected.text
    assert list(intake.inbox.iterdir()) == []
    assert _intake_board_dump() == before


def test_native_intake_nomination_disabled_without_complete_configuration(
    api_client, native_intake_nomination, monkeypatch
):
    intake = native_intake_nomination
    before = _intake_board_dump()
    monkeypatch.delenv("ZEROFACTORY_NATIVE_NOMINATION_DIGEST")

    assert api_client.get(intake.url).raise_for_status().json() == {"enabled": False}
    assert api_client.post(intake.url).status_code == 404
    assert list(intake.inbox.iterdir()) == []
    assert _intake_board_dump() == before


def _persisted_task(task_id):
    with get_db_conn() as conn:
        return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def _persisted_activity(task_id):
    with get_db_conn() as conn:
        return conn.execute(
            "SELECT action, actor, details, created_at FROM task_activity "
            "WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()


def _task_snapshot(api_client, task_id, url):
    comments = api_client.get(f"{url}/comments").raise_for_status().json()
    return _persisted_task(task_id), _persisted_activity(task_id), comments


def _set_block_reason(task_id, reason, metadata):
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET blocked_reason = ?, metadata = ? WHERE id = ?",
            (reason, json.dumps(metadata), task_id),
        )
        conn.commit()


def _set_human_gate(task_id, reason, /, **metadata):
    metadata.update(blocked_reason=reason, blocked_reason_type="human-gate")
    _set_block_reason(task_id, reason, metadata)


def _assert_no_block_reason(task):
    assert task["blocked_reason"] is None
    assert not {"blocked_reason", "blocked_reason_type"} & task["metadata"].keys()


def _activity(task, action):
    return [event for event in task["activity"] if event["action"] == action]


@pytest.mark.parametrize("status", ["blocked", "todo"])
def test_task_creation_reason_and_patch_guards(
    api_client, create_task, monkeypatch, status
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    reason = "Waiting for operator input\nKeep exact spacing. "
    metadata = dict(blocked_reason=reason, blocked_reason_type="human-gate")
    _, url = create_task(
        "Create task with a reason",
        status=status,
        actor="operator",
        metadata={**metadata, "source": "operator intake"},
    )
    created = api_client.get(url).json()["task"]
    assert created["status"] == status
    assert created["metadata"]["source"] == "operator intake"
    assert [(e["actor"], e["details"]) for e in _activity(created, "create")] == [
        ("operator", f"Task created in {status}")
    ]
    for payload in (
        {"status": "running"},
        {"metadata": {"blocked_reason": "Replacement reason"}},
        {"metadata": {"blocked_reason_type": "changes-requested"}},
    ):
        rejected = api_client.patch(url, json=payload)
        assert rejected.status_code == 400, rejected.text
        if "metadata" in payload:
            assert "/move" in rejected.json()["detail"]
        after = api_client.get(url).json()["task"]
        for key in ("status", "blocked_reason", "metadata", "activity"):
            assert after[key] == created[key]

    history = _activity(created, "blocked")
    if status == "todo":
        _assert_no_block_reason(created)
        assert history == []
        return
    assert created["blocked_reason"] == created["metadata"]["blocked_reason"] == reason
    assert created["metadata"]["blocked_reason_type"] == "human-gate"
    assert [(e["actor"], e["details"], e["created_at"]) for e in history] == [
        ("operator", reason, created["created_at"])
    ]
    _post(api_client, f"{url}/recover", actor="operator")
    recovered = api_client.get(url).json()["task"]
    assert recovered["status"] == "todo"
    _assert_no_block_reason(recovered)
    assert recovered["metadata"]["source"] == "operator intake"
    assert _activity(recovered, "blocked") == history


@pytest.mark.parametrize("submitted_proof", [None, {"revision": [1, 2, 3]}])
def test_generic_task_writes_cannot_set_review_cap_checkout(
    api_client, default_board, create_task, submitted_proof
):
    key = "review_cap_checkout"
    metadata = {key: submitted_proof}
    created = api_client.post(
        TASKS_URL,
        json={
            "title": "Untrusted proof",
            "board_slug": default_board,
            "metadata": metadata,
        },
    )
    assert created.status_code == 400, created.text

    task_id, url = create_task("Task with dispatcher-owned proof", status="blocked")
    _set_block_reason(task_id, None, {key: {"revision": [4, 5, 6]}})
    before = _persisted_task(task_id)
    patched = api_client.patch(
        url, json={"title": "Unexpected edit", "metadata": metadata}
    )
    assert patched.status_code == 400, patched.text
    after = _persisted_task(task_id)
    assert (after["title"], after["metadata"]) == (before["title"], before["metadata"])


def test_recover_retires_legacy_review_cap_checkout_and_terminal_authority(
    api_client, create_task, monkeypatch, tmp_path
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    key = "review_cap_checkout"
    workspace_path = str(tmp_path)
    pr_url = "https://github.com/example/repo/pull/42"
    task_id, url = create_task(
        "Review-cap recovery",
        status="blocked",
        assignee="human",
        workspace_path=workspace_path,
        pr_url=pr_url,
    )
    entry = tmp_path.lstat()
    proof = {
        "path": workspace_path,
        "pr_url": pr_url,
        "revision": [entry.st_dev, entry.st_ino, entry.st_ctime_ns],
    }
    reason = "Review cap reached; human decision required"
    _set_block_reason(
        task_id,
        reason,
        {key: proof, "review_cap_reached": True, "blocked_reason": reason},
    )

    assert _post(api_client, f"{url}/recover", actor="operator")["status"] == "todo"
    recovered = _persisted_task(task_id)
    metadata = json.loads(recovered["metadata"])
    assert key not in metadata
    assert "review_cap_reached" not in metadata
    assert metadata["review_checkout_journal_retired_at"] == {
        "legacy": True,
        "at": metadata["last_recovered_at"],
    }
    assert metadata["terminal_pr_cleanup"] is False
    assert (recovered["workspace_path"], recovered["pr_url"]) == (
        workspace_path,
        pr_url,
    )
    assert [
        event["actor"]
        for event in _persisted_activity(task_id)
        if event["action"] == "terminal_checkout_cleanup_retired"
    ] == ["operator"]
    _assert_no_block_reason({**recovered, "metadata": metadata})


@pytest.mark.parametrize(
    ("path", "actions"),
    [
        ("local", ("zf_bug_recorded", "zf_bug_recorded")),
        ("duplicate", (None, None)),
        ("failed", (None, None)),
        ("created", ("zf_bug_reported", None)),
    ],
)
def test_dashboard_park_history_survives_recovery(
    api_client, create_task, monkeypatch, path, actions
):
    from dashboard.routes import tasks as tasks_routes

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    now = 1_800_000_000
    monkeypatch.setattr(tasks_routes, "time", SimpleNamespace(time=lambda: now))
    title = "Worker queue stalls\non an empty board"
    linked_issue = path in ("created", "duplicate")
    _stub_bug_issues(monkeypatch, path, f"[Bug]: {title}")
    reason = (
        f"Waiting on Zero Factory bug fix: {ISSUE_URL}"
        if linked_issue
        else f"Internal Zero Factory defect: {title}"
    )
    task_id, url = create_task(title, status="blocked")
    _set_block_reason(task_id, "Different active reason", {"blocked_reason": reason})
    setup = _persisted_activity(task_id)
    expected_actions, expected_history = [], []
    for actor, action in zip(("reporter", "repeat-reporter"), actions, strict=True):
        result = _post(
            api_client,
            f"{url}/report-bug",
            actor=actor,
            title=title,
            create_issue=path != "local",
        )
        created_issue = action == "zf_bug_reported"
        assert result["issue_created"] == created_issue
        assert result.get("duplicate", False) == (linked_issue and not created_issue)
        assert result["issue_url"] == (ISSUE_URL if linked_issue else None)
        row = _persisted_task(task_id)
        assert (row["status"], row["assignee"]) == ("blocked", "human")
        assert (row["blocked_reason"], row["updated_at"]) == (reason, now)
        assert json.loads(row["metadata"])["blocked_reason"] == reason
        expected_history.append(("blocked", actor, reason, now))
        expected_actions.extend(("blocked", action) if action else ("blocked",))
        now += 1

    _post(api_client, f"{url}/recover", actor="operator")
    recovered = _persisted_task(task_id)
    assert recovered["status"] == "todo"
    _assert_no_block_reason(
        {**recovered, "metadata": json.loads(recovered["metadata"])}
    )
    activities = _persisted_activity(task_id)
    assert activities[: len(setup)] == setup
    new_activity = activities[len(setup) :]
    assert [row["action"] for row in new_activity] == [
        *expected_actions,
        "recover_task",
    ]
    assert [
        tuple(row) for row in new_activity if row["action"] == "blocked"
    ] == expected_history


@pytest.mark.parametrize(
    ("path", "column", "value"),
    [
        ("duplicate", "blocked_reason", "Operator pause"),
        ("duplicate", "status", "todo"),
        ("failed", "metadata", '{"operator_pr_hold": true}'),
        ("failed", "metadata", '{"blocked_reason_type": "approved"}'),
        ("created", "assignee", "operator"),
        ("created", "title", "Renamed by operator"),
    ],
)
def test_dashboard_bug_report_does_not_park_superseded_task(
    api_client, create_task, monkeypatch, path, column, value
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    title = "Worker queue stalls"
    task_id, url = create_task(title, status="blocked")
    _set_block_reason(task_id, "Waiting for triage", {})
    before = dict(_persisted_task(task_id))
    original_activity = _persisted_activity(task_id)

    def operator_update():
        with get_db_conn() as conn:
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute(
                f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, task_id)
            )
            conn.commit()

    _stub_bug_issues(monkeypatch, path, title, before_write=operator_update)
    payload = dict(title=title, create_issue=True, actor="reporter")
    result = api_client.post(f"{url}/report-bug", json=payload)
    assert result.status_code == 409, result.text
    detail = result.json()["detail"]
    assert "not recorded" in detail.lower()
    assert (ISSUE_URL in detail) == (path in {"created", "duplicate"})
    assert dict(_persisted_task(task_id)) == {**before, column: value}
    assert _persisted_activity(task_id) == original_activity
    assert api_client.get(url).json()["task"]["comments"] == []


def test_task_comment_pages(api_client: TestClient, create_task):
    task_id, detail = create_task("Discussion")
    other_id, other_detail = create_task("Other discussion")
    _, empty_detail = create_task("Empty discussion")
    comments = f"{detail}/comments"
    insert_sql = "INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)"
    original = [
        (i, task_id, "zf-builder", "Identical body", 100 + i // 4)
        for i in range(1, 221)
    ]
    with get_db_conn() as conn:
        conn.executemany(
            insert_sql, original + [(221, other_id, "user", "Other task", 155)]
        )
        conn.commit()

    def page(url, **params):
        response = api_client.get(url, params=params)
        assert response.status_code == 200, response.text
        data = response.json()
        return data.get("task", data)

    expected = list(range(220, 0, -1))
    for url in (detail, comments):
        for params, size in (({}, 99), ({"limit": 500}, 99), ({"limit": 2}, 2)):
            result = page(url, **params)
            assert [row["id"] for row in result["comments"]] == expected[:size]
            assert result["comment_count"] == len(original)
            last = original[expected[size - 1] - 1]
            assert result["next_cursor"] == {"created_at": last[4], "id": last[0]}
        for limit in (0, -1, "abc", "1.5", "1.0"):
            assert api_client.get(url, params={"limit": limit}).status_code == 422

    for params in (
        {"before_created_at": 130},
        {"before_id": 122},
        {"before_created_at": "invalid", "before_id": 122},
        {"before_created_at": "130.0", "before_id": 122},
        {"before_created_at": 130, "before_id": "122.0"},
        {"before_created_at": -1, "before_id": 122},
        {"before_created_at": 130, "before_id": 0},
        {"before_created_at": 130, "before_id": 2**63},
    ):
        assert api_client.get(comments, params=params).status_code == 422

    first = page(comments)
    cursor = first["next_cursor"]
    assert cursor == {"created_at": 130, "id": 122}
    with get_db_conn() as conn:
        conn.executemany(
            insert_sql,
            [
                (222, task_id, "user", "Newest insert", 156),
                (223, task_id, "user", "Tie insert", 130),
            ],
        )
        conn.commit()

    def older(boundary, **params):
        return page(
            comments,
            before_created_at=boundary["created_at"],
            before_id=boundary["id"],
            **params,
        )

    seen = [row["id"] for row in first["comments"]]
    for ids in (expected[99:198], expected[198:]):
        result = older(cursor)
        assert [row["id"] for row in result["comments"]] == ids
        assert result["comment_count"] == 222
        seen.extend(ids)
        cursor = result["next_cursor"]
    assert seen == expected
    assert cursor is None
    # Exactly limit rows remaining still exhausts the history.
    terminal = older({"created_at": 100, "id": 2}, limit=1)
    assert [row["id"] for row in terminal["comments"]] == [1]
    assert terminal["next_cursor"] is None
    assert older({"created_at": 100, "id": 1}) == {
        "ok": True,
        "comments": [],
        "comment_count": 222,
        "next_cursor": None,
    }

    for url in (detail, comments):
        fresh = page(url)
        assert [row["id"] for row in fresh["comments"]] == [222, *expected[:97], 223]
        assert fresh["comment_count"] == 222
    empty = {"ok": True, "comments": [], "comment_count": 0, "next_cursor": None}
    assert page(f"{empty_detail}/comments") == empty
    assert page(f"{TASKS_URL}/missing/comments") == empty
    assert api_client.get(f"{TASKS_URL}/missing").status_code == 404
    other = page(f"{other_detail}/comments")
    assert [row["id"] for row in other["comments"]] == [221]
    assert other["comment_count"] == 1
    assert other["next_cursor"] is None
    counts = {
        row["id"]: row["comment_count"]
        for row in api_client.get(TASKS_URL).json()["tasks"]
    }
    assert counts[task_id] == 222
    assert counts[other_id] == 1
    with get_db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM task_comments WHERE task_id = ? AND id <= 220 ORDER BY id",
            (task_id,),
        )
        assert [tuple(row) for row in rows] == original


def test_interview_reads_old_question_and_reply_outside_discussion(
    api_client: TestClient, create_task
):
    task_id, detail = create_task("Interview")
    url = f"{detail}/interview"
    assert api_client.get(f"{TASKS_URL}/missing/interview").status_code == 404
    assert api_client.get(url).json() == dict.fromkeys(
        ("question", "reply", "question_id", "active_interview")
    ) | {"ok": True}

    insert_sql = "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)"
    with get_db_conn() as conn:
        conn.executemany(
            insert_sql,
            [
                (task_id, "zf-orchestrator", "Grill-with-Docs: Decision Required", 1),
                (task_id, "zf-orchestrator", "Grill-with-Docs **Question:** How?", 1),
                (task_id, "user", "A legacy candidate before the marked reply", 1),
                (
                    task_id,
                    "human",
                    "[Grill-with-Docs Human Response] Selection: Option A",
                    1,
                ),
                (task_id, "human", "Grill-with-Docs Response: Option A confirmed", 1),
            ]
            + [(task_id, "zf-builder", "Repeated activity", 2)] * 100,
        )
        conn.commit()

    interview = api_client.get(url).json()
    assert interview["question"]["id"] == 2
    assert interview["reply"]["id"] == 4
    with get_db_conn() as conn:
        conn.execute(
            insert_sql,
            (task_id, "zf-orchestrator", "Grill-with-Docs: Decision Required again", 2),
        )
        conn.commit()
    pending = api_client.get(url).json()
    assert pending["question"]["id"] == 106
    assert pending["reply"] is None
    with get_db_conn() as conn:
        conn.executemany(
            insert_sql,
            [
                (task_id, "human", "Quoted [Grill-with-Docs Human Response] marker", 2),
                (task_id, "user", "Legacy unmarked answer", 2),
            ],
        )
        conn.commit()
    assert api_client.get(url).json()["reply"]["body"] == "Legacy unmarked answer"


@pytest.mark.parametrize(
    "body",
    [
        "[Grill-with-Docs Human Response] Option A: Stable keys",
        "[Grill-with-Docs Human Response] Option B: Generated keys",
        "[Grill-with-Docs Human Response] Option C: Composite keys",
        "[Grill-with-Docs Human Response] Selection: Option A",
        "[Grill-with-Docs Human Response]: Selection: Option A",
        "Grill-with-Docs Response: Option A confirmed",
        "Grill-with-Docs Response: Selection: Option A",
        "🎯 **[Grill-with-Docs Human Response]**\n"
        "**Selection:** \u00a0\u2003Clés stables 🔑\u2028Notes",
    ],
)
def test_pending_interview_reads_only_marked_replies(api_client, create_task, body):
    _, detail = create_task(
        "Pending interview",
        status="triage",
        assignee="human",
        metadata={"awaiting_interview": True},
    )
    comments = f"{detail}/comments"
    interview = f"{detail}/interview"
    question = _post(
        api_client,
        comments,
        author="zf-orchestrator",
        body=(
            "Grill-with-Docs: Decision Required\n"
            "**Question:** Should docs quote [Grill-with-Docs Human Response]?"
        ),
    )
    for author, discussion in [
        (
            "user",
            "The [Grill-with-Docs Human Response] marker does not imply Option A.",
        ),
        (
            "user",
            "Docs example: [Grill-with-Docs Human Response] Option A: Stable keys",
        ),
        (
            "user",
            "[Grill-with-Docs Human Response] is just the label; "
            "it does not mean Option A was selected.",
        ),
        ("human", "[Grill-with-Docs Human Response] Option A confirmed"),
        ("human", "[Grill-with-Docs Human Response] Option D: Stable keys"),
        ("human", "[Grill-with-Docs Human Response] Option A:"),
        ("human", "[Grill-with-Docs Human Response] Option A: \t\nStable keys"),
        ("operator", "Docs example: Grill-with-Docs Response: Option A"),
        ("operator", "[Grill-with-Docs Human Response] Selection:"),
        ("human", "Grill-with-Docs Response:"),
        (
            "human",
            "🎯 **[Grill-with-Docs Human Response]**\n"
            "**Selection:** \n\n**Additional Notes / Constraints:**\nOption A?",
        ),
        (
            "human",
            "🎯 **[Grill-with-Docs Human Response]**\n"
            "**Selection:** \u00a0\nUse stable keys as a note only.",
        ),
        ("human", "[Grill-with-Docs Human Response] Selection:\u2028Stable keys"),
        ("human", "Grill-with-Docs Response:\u2003\x85Stable keys"),
        ("human", "[Grill-with-Docs Human Response]"),
    ]:
        _post(api_client, comments, author=author, body=discussion)

    pair = api_client.get(interview).raise_for_status().json()
    assert pair["question"]["id"] == question["id"]
    assert pair["reply"] is None

    marked = _post(api_client, comments, author="operator", body=body)
    pair = api_client.get(interview).raise_for_status().json()
    assert pair["question"]["id"] == question["id"]
    assert pair["reply"]["id"] == marked["id"]


@pytest.mark.parametrize("unsafe", ["/tmp/outside", "../outside"])
def test_task_api_rejects_unsafe_path_components(
    api_client: TestClient, default_board: str, unsafe: str
):
    endpoint = "/api/plugins/zerofactory/tasks"
    for field, value in (
        ("task_id", unsafe),
        ("repo_alias", unsafe),
        ("target_repos", [unsafe]),
    ):
        body = {"title": "Unsafe", "board_slug": default_board, field: value}
        assert api_client.post(endpoint, json=body).status_code == 422

    task_id = api_client.post(
        endpoint, json={"title": "Safe", "board_slug": default_board}
    ).json()["id"]
    for field, value, status in (
        ("repo_alias", unsafe, 422),
        ("target_repos", [unsafe], 422),
        ("metadata", {"target_repos": [unsafe]}, 400),
    ):
        assert (
            api_client.patch(f"{endpoint}/{task_id}", json={field: value}).status_code
            == status
        )


def test_task_api_validates_linked_aliases_on_create_update_and_board_move(
    api_client: TestClient, default_board: str
):
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('other-board', 1, 1)"
        )
        conn.executemany(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
            [
                (default_board, "frontend", "https://example.com/frontend.git"),
                (default_board, "web", "https://example.com/web.git"),
                ("other-board", "backend", "https://example.com/backend.git"),
            ],
        )
        conn.commit()

    endpoint = "/api/plugins/zerofactory/tasks"

    def request_status(
        method: str, body: Mapping[str, object], task_id: str | None = None
    ) -> int:
        url = f"{endpoint}/{task_id}" if task_id else endpoint
        return api_client.request(method, url, json=body).status_code

    for field, value in (("repo_alias", "unlinked"), ("target_repos", ["unlinked"])):
        body = {"title": "Unlinked", "board_slug": default_board, field: value}
        assert request_status("POST", body) == 400

    created = api_client.post(
        endpoint,
        json={
            "title": "Linked repository task",
            "board_slug": default_board,
            "repo_alias": "frontend",
            "metadata": {"target_repos": ["frontend"]},
        },
    )
    task_id = created.json()["id"]

    for changes in (
        {"repo_alias": "unlinked"},
        {"metadata": {"target_repos": ["unlinked"]}},
        {"board_slug": "other-board"},
        {"board_slug": ""},
    ):
        assert request_status("PATCH", changes, task_id) == 400

    unchanged = api_client.get(f"{endpoint}/{task_id}").json()["task"]
    assert (unchanged["board_slug"], unchanged["repo_alias"]) == (
        default_board,
        "frontend",
    )
    assert unchanged["metadata"]["target_repos"] == ["frontend"]

    assert (
        request_status(
            "PATCH",
            {
                "board_slug": "other-board",
                "repo_alias": "backend",
                "target_repos": ["backend"],
                "metadata": {"target_repos": ["backend"]},
            },
            task_id,
        )
        == 200
    )
    task = api_client.get(f"{endpoint}/{task_id}").json()["task"]
    assert (task["board_slug"], task["repo_alias"]) == ("other-board", "backend")
    assert task["metadata"]["target_repos"] == ["backend"]


def _task_row(task_id: str) -> dict | None:
    with get_db_conn() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None


@pytest.mark.parametrize("proof", [{"phase": "published"}, None], ids=["proof", "null"])
def test_task_create_and_patch_reject_reserved_checkout_metadata(
    api_client: TestClient, default_board: str, proof: dict | None
):
    endpoint = "/api/plugins/zerofactory/tasks"
    existing = api_client.post(
        endpoint, json={"title": "Existing task", "board_slug": default_board}
    )
    assert existing.status_code == 200
    task_id = existing.json()["id"]
    before = _task_row(task_id)
    assert before is not None

    metadata = {"pending_checkout_add": proof}
    create = api_client.post(
        endpoint,
        json={
            "task_id": "zf-forged-checkout",
            "title": "Forged checkout",
            "board_slug": default_board,
            "metadata": metadata,
        },
    )
    update = api_client.patch(
        f"{endpoint}/{task_id}", json={"title": "Unexpected edit", "metadata": metadata}
    )
    for response in (create, update):
        assert response.status_code == 400
        assert (
            response.json()["detail"] == "Checkout provisioning metadata is reserved."
        )
    assert _task_row("zf-forged-checkout") is None
    assert _task_row(task_id) == before


@pytest.mark.parametrize("repo_alias", ["zerofactory", ""], ids=["explicit", "default"])
@pytest.mark.parametrize("proof", [{"phase": "published"}, None], ids=["proof", "null"])
def test_pending_checkout_blocks_task_ownership_changes_and_deletes(
    api_client: TestClient,
    default_board: str,
    tmp_path,
    proof: dict | None,
    repo_alias: str,
):
    tasks = "/api/plugins/zerofactory/tasks"
    boards = "/api/plugins/zerofactory/boards"
    other_board = "other-board"
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES (?, 1, 1)",
            (other_board,),
        )
        conn.executemany(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
            [
                (default_board, "alternate", "https://example.com/alternate.git"),
                (other_board, "zerofactory", "https://example.com/zerofactory.git"),
            ],
        )
        conn.commit()

    created = api_client.post(
        tasks,
        json={
            "title": "Pending checkout",
            "board_slug": default_board,
            "repo_alias": "zerofactory",
        },
    )
    assert created.status_code == 200
    task_id = created.json()["id"]
    task_url = f"{tasks}/{task_id}"
    board_url = f"{boards}/{default_board}"

    # Seed the persisted marker directly: the public API does not own it.
    metadata = {"pending_checkout_add": proof, "note": "keep"}
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, "
            "branch_name = ?, metadata = ?, repo_alias = ? WHERE id = ?",
            (
                str(tmp_path / "checkout"),
                f"task/{task_id}",
                json.dumps(metadata),
                repo_alias,
                task_id,
            ),
        )
        conn.commit()
    before = _task_row(task_id)
    assert before is not None

    for changes in (
        {"workspace_path": str(tmp_path / "replacement")},
        {"workspace_kind": "worktree"},
        {"branch_name": "task/replacement"},
        {"repo_alias": "alternate"},
        {"board_slug": other_board},
    ):
        response = api_client.patch(task_url, json=changes)
        assert response.status_code == 409, response.text
        assert _task_row(task_id) == before

    for url in (task_url, board_url):
        response = api_client.delete(url)
        assert response.status_code == 409, response.text
        assert _task_row(task_id) == before
    assert api_client.get(board_url).status_code == 200

    board_before = api_client.get(board_url).json()["board"]
    repos_url = f"{board_url}/repositories"
    repo_url = f"{repos_url}/zerofactory"
    for method, url, payload in (
        ("DELETE", repo_url, None),
        ("PATCH", repo_url, {"git_url": "https://example.com/replacement.git"}),
        ("PUT", repo_url, {"target_branch": "replacement"}),
        ("PATCH", board_url, {"target_branch": "replacement"}),
        (
            "PATCH",
            board_url,
            {
                "description": "Must roll back too",
                "repositories": [
                    {"repo_alias": "new", "git_url": "https://example.com/new.git"},
                    {
                        "repo_alias": "zerofactory",
                        "git_url": "https://example.com/new.git",
                    },
                ],
            },
        ),
    ):
        response = api_client.request(method, url, json=payload)
        assert response.status_code == 409, response.text
        assert "pending checkout provisioning" in response.json()["detail"]
        assert api_client.get(board_url).json()["board"] == board_before
        assert _task_row(task_id) == before

    primary = board_before["repositories"][0]
    assert (
        api_client.patch(
            repo_url,
            json={
                "git_url": primary["git_url"],
                "target_branch": primary["target_branch"],
                "additional_reviewer_usernames": ["reviewer"],
            },
        ).status_code
        == 200
    )
    assert (
        api_client.patch(
            board_url, json={"description": "A normal board edit"}
        ).status_code
        == 200
    )
    assert api_client.delete(f"{repos_url}/alternate").status_code == 200
    assert api_client.delete(f"{repos_url}/missing").status_code == 404

    # An ordinary PATCH can merge metadata without disturbing the marker.
    edited = api_client.patch(
        task_url,
        json={
            "title": "Edited title",
            "priority": "P0",
            "board_slug": default_board,
            "workspace_path": before["workspace_path"],
            "metadata": {"note": "updated"},
        },
    )
    assert edited.status_code == 200
    after = _task_row(task_id)
    assert after is not None
    assert after["title"] == "Edited title"
    assert after["priority"] == "P0"
    assert json.loads(after["metadata"]) == {**metadata, "note": "updated"}
    assert (
        api_client.post(
            f"{task_url}/comments", json={"body": "Checkout still in progress"}
        ).status_code
        == 200
    )
    assert _task_row(task_id) == after

    unrelated = api_client.post(
        tasks, json={"title": "Unrelated task", "board_slug": default_board}
    )
    assert unrelated.status_code == 200
    unrelated_id = unrelated.json()["id"]
    assert api_client.delete(f"{tasks}/{unrelated_id}").status_code == 200
    assert _task_row(unrelated_id) is None
    assert api_client.delete(f"{boards}/{other_board}").status_code == 200
    assert api_client.get(f"{boards}/{other_board}").status_code == 404
    assert _task_row(task_id) == after


@pytest.mark.parametrize("purpose", ["fresh_checkout", "pr_conflict"])
def test_pending_purpose_bound_checkout_rejects_task_patch_writes(
    api_client: TestClient, default_board: str, purpose: str
):
    tasks = "/api/plugins/zerofactory/tasks"
    title = "Pending exact checkout"
    created = api_client.post(tasks, json={"title": title, "board_slug": default_board})
    assert created.status_code == 200
    task_id = created.json()["id"]
    task_url = f"{tasks}/{task_id}"

    # Only dispatch can install a journal. Use a fixed old timestamp so any
    # attempted write, even one that sets an unchanged value, is observable.
    metadata = {"pending_checkout_add": {"purpose": purpose, "phase": "published"}}
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET metadata = ?, updated_at = 1 WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()
    before = _task_row(task_id)
    assert before is not None

    for changes in (
        {"title": "Edited title"},
        {"description": "Edited description"},
        {"tags": ["edited"]},
        {"metadata": {"note": "edited"}},
        {"priority": "P0"},
        {"title": title},
    ):
        response = api_client.patch(task_url, json=changes)
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == (
            "Resolve pending checkout provisioning before editing this task."
        )
        assert _task_row(task_id) == before

    response = api_client.patch(task_url, json={})
    assert response.status_code == 200, response.text
    assert _task_row(task_id) == before


@pytest.mark.parametrize("change", ["workspace", "repository", "board", "assignee"])
def test_patch_retires_deferred_feedback_on_owner_change(
    api_client, create_task, default_board, monkeypatch, change
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('other-board', 1, 1)"
        )
        conn.executemany(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
            [
                (default_board, "frontend", "https://example.com/frontend.git"),
                (default_board, "backend", "https://example.com/backend.git"),
                ("other-board", "frontend", "https://example.com/frontend.git"),
            ],
        )
        conn.commit()

    workspace = "/original/checkout"
    pr_url = "https://github.com/example/repo/pull/42"
    task_id, url = create_task(
        "Deferred review feedback",
        status="todo",
        assignee="zf-reviewer",
        repo_alias="frontend",
        workspace_path=workspace,
        pr_url=pr_url,
    )
    pending = {
        "source": ["todo", "zf-reviewer", pr_url, None],
        "verdict": {"pr_url": pr_url, "decision": "CHANGES_REQUESTED"},
    }
    _set_block_reason(task_id, None, {"pending_review_builder_route": pending})
    assert (
        api_client.patch(
            url, json={"title": "Renamed", "workspace_path": workspace}
        ).status_code
        == 200
    )
    assert json.loads(_persisted_task(task_id)["metadata"]) == {
        "pending_review_builder_route": pending
    }
    key, replacement, original = {
        "workspace": ("workspace_path", "/replacement/checkout", workspace),
        "repository": ("repo_alias", "backend", "frontend"),
        "board": ("board_slug", "other-board", default_board),
        "assignee": ("assignee", "zf-builder", "zf-reviewer"),
    }[change]
    for value in (replacement, original):
        updated = api_client.patch(url, json={key: value})
        assert updated.status_code == 200, updated.text
        saved = _persisted_task(task_id)
        assert saved[key] == value
        assert json.loads(saved["metadata"]) == {
            "operator_pr_hold": True,
            "terminal_pr_cleanup": False,
        }
    assert [
        event["actor"]
        for event in _persisted_activity(task_id)
        if event["action"] == "review_builder_route_retired"
    ] == ["user"]
    _post(api_client, f"{url}/recover", actor="operator")
    recovered = json.loads(_persisted_task(task_id)["metadata"])
    assert "operator_pr_hold" not in recovered
    assert "pending_review_builder_route" not in recovered
    assert recovered["terminal_pr_cleanup"] is False


@pytest.mark.parametrize("saved_pr_suffix", ["", "/files"])
def test_recover_retires_deferred_review_handoff_without_holding_task(
    api_client, create_task, monkeypatch, saved_pr_suffix
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    from dispatcher.scheduler import _review_builder_route_source

    pr_url = "https://github.com/example/repo/pull/42"
    saved_pr_url = pr_url + saved_pr_suffix
    task_id, url = create_task(
        "Recover accepted review feedback",
        status="blocked",
        assignee="human",
        pr_url=saved_pr_url,
    )
    reason = "changes-requested"
    feedback = "Handle the empty input case."
    comment_id = "PRRC_42"
    _set_block_reason(task_id, reason, {"blocked_reason_type": reason})
    pending = {
        "source": _review_builder_route_source(_persisted_task(task_id)),
        "verdict": {"pr_url": pr_url, "decision": "APPROVED", "approval_at": ""},
    }
    _set_block_reason(
        task_id,
        reason,
        {
            "blocked_reason_type": reason,
            "pending_review_builder_route": pending,
            "processed_review_comment_ids": [comment_id],
        },
    )
    _post(api_client, f"{url}/comments", author="zf-reviewer", body=feedback)
    with get_db_conn() as conn:
        block_floor = conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'zf-reviewer', 'blocked', 'changes-requested', 1)",
            (task_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'zf-reviewer', 'review_comment', ?, 1)",
            (task_id, feedback),
        )
        conn.commit()

    _post(api_client, f"{url}/recover", actor="operator")

    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"], row["pr_url"]) == (
        "todo",
        "zf-builder",
        saved_pr_url,
    )
    saved = json.loads(row["metadata"])
    assert "pending_review_builder_route" not in saved
    assert "operator_pr_hold" not in saved
    assert saved["terminal_pr_cleanup"] is False
    assert saved["processed_review_comment_ids"] == [comment_id]
    assert saved["review_approval_requires_head"] == {
        "pr_url": pr_url,
        "block_id": block_floor,
    }
    task = api_client.get(url).json()["task"]
    assert any(comment["body"] == feedback for comment in task["comments"])
    history = [
        (event["action"], event["actor"]) for event in _persisted_activity(task_id)
    ]
    assert ("review_comment", "zf-reviewer") in history
    assert ("review_builder_route_retired", "operator") in history


@pytest.mark.parametrize(
    "journals",
    [
        {"pr_conflict_checkout_journal": {"id": 1}},
        {"review_fix_checkout_journal": {"id": 2}},
        {
            "pr_conflict_checkout_journal": None,
            "review_fix_checkout_journal": {"id": 2},
        },
    ],
)
def test_recover_retires_standalone_checkout_journals(
    api_client, create_task, monkeypatch, journals
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    pr_url = "https://github.com/example/repo/pull/42"
    task_id, url = create_task(
        "Recover deferred checkout work",
        status="blocked",
        assignee="human",
        pr_url=pr_url,
    )
    _set_human_gate(task_id, "Waiting for an operator", **journals)

    _post(api_client, f"{url}/recover", actor="operator")

    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"], row["pr_url"]) == (
        "todo",
        "zf-builder",
        pr_url,
    )
    saved = json.loads(row["metadata"])
    assert not journals.keys() & saved.keys()
    assert "operator_pr_hold" not in saved
    assert saved["terminal_pr_cleanup"] is False
    assert saved["review_checkout_journal_retired_at"] == saved["last_recovered_at"]
    assert [
        event["actor"]
        for event in _persisted_activity(task_id)
        if event["action"] == "terminal_checkout_cleanup_retired"
    ] == ["operator"]
    response = api_client.patch(
        url, json={"metadata": {"review_checkout_journal_retired_at": None}}
    )
    assert response.status_code == 400, response.text


@pytest.mark.parametrize(
    ("method", "route", "status", "payload"),
    [
        ("POST", "recover", "blocked", {"guidance": "Try again"}),
        ("PUT", "recover", "blocked", {"guidance": "Try again"}),
        ("POST", "split", "triage", {"repos": ["zerofactory", "alternate"]}),
        ("POST", "move", "todo", {"status": "human"}),
        ("POST", "move", "todo", {"status": "todo", "assignee": "zf-reviewer"}),
        ("POST", "stop", "todo", {}),
        ("POST", "triage", "todo", {}),
        ("POST", "approve", "triage", {}),
        ("POST", "reject", "triage", {"feedback": "Revise the specification"}),
        ("POST", "interview-reply", "triage", {"selection": "First"}),
        ("POST", "report-bug", "todo", {"title": "Test defect", "create_issue": False}),
    ],
)
def test_pending_checkout_rejects_lifecycle_without_changing_published_task(
    api_client: TestClient, default_board: str, tmp_path, method, route, status, payload
):
    tasks = "/api/plugins/zerofactory/tasks"
    created = api_client.post(
        tasks, json={"title": "Pending checkout", "board_slug": default_board}
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    task_url = f"{tasks}/{task_id}"
    metadata = {
        "pending_checkout_add": {"phase": "published"},
        "target_repos": ["zerofactory", "alternate"],
        "awaiting_interview": True,
    }
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, workspace_kind = 'dir', workspace_path = ?, "
            "branch_name = ?, metadata = ? WHERE id = ?",
            (
                status,
                str(tmp_path / "checkout"),
                f"task/{task_id}",
                json.dumps(metadata),
                task_id,
            ),
        )
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    before = _task_row(task_id)
    details_before = api_client.get(task_url).json()["task"]

    response = api_client.request(method, f"{task_url}/{route}", json=payload)

    assert response.status_code == 409, response.text
    assert "pending checkout provisioning" in response.json()["detail"]
    assert _task_row(task_id) == before
    details_after = api_client.get(task_url).json()["task"]
    assert details_after["comments"] == details_before["comments"]
    assert details_after["activity"] == details_before["activity"]
    with get_db_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == count


def test_report_bug_rejects_invalid_recovery_count_before_github(
    api_client: TestClient, default_board: str, monkeypatch
):
    tasks = "/api/plugins/zerofactory/tasks"
    created = api_client.post(
        tasks,
        json={
            "title": "Task with invalid metadata",
            "board_slug": default_board,
            "metadata": {"orchestrator_recovery_count": None},
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    task_url = f"{tasks}/{task_id}"
    before = _task_row(task_id)
    assert json.loads(before["metadata"])["orchestrator_recovery_count"] is None
    details_before = api_client.get(task_url).json()["task"]

    def unexpected_gh(cmd, **kwargs):
        pytest.fail(f"Invalid recovery count must not reach GitHub: {cmd}")

    monkeypatch.setattr(subprocess, "run", unexpected_gh)
    response = api_client.post(
        f"{task_url}/report-bug", json={"title": "Test defect", "create_issue": True}
    )

    assert response.status_code == 409, response.text
    assert "orchestrator_recovery_count" in response.json()["detail"]
    assert _task_row(task_id) == before
    assert api_client.get(task_url).json()["task"] == details_before


@pytest.mark.parametrize(
    ("change", "conflict"),
    [
        ("pending", "pending checkout provisioning"),
        ("status", "ownership"),
        ("owner", "ownership"),
        ("deleted", "not found"),
        ("invalid_counter", "orchestrator_recovery_count"),
        ("metadata", None),
    ],
)
def test_report_bug_rechecks_task_after_unlocked_github_calls(
    api_client: TestClient,
    default_board: str,
    monkeypatch,
    change: str,
    conflict: str | None,
):
    tasks = "/api/plugins/zerofactory/tasks"
    task_id, other_id = (
        api_client.post(
            tasks, json={"title": title, "board_slug": default_board, "status": "todo"}
        ).json()["id"]
        for title in ("Task with a defect", "Unrelated task")
    )
    task_url = f"{tasks}/{task_id}"
    before = api_client.get(task_url).json()["task"]
    issue_url = "https://github.com/hotcode-dev/zerofactory/issues/73"
    calls = []
    concurrent_row = None

    def run_gh(cmd, **kwargs):
        nonlocal concurrent_row
        assert cmd[:2] == ["gh", "issue"]
        action = cmd[2]
        with get_db_conn() as conn:
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute("UPDATE tasks SET title = ? WHERE id = ?", (action, other_id))
            if action == "create":
                if change == "pending":
                    conn.execute(
                        "UPDATE tasks SET metadata = json_set(metadata, "
                        "'$.pending_checkout_add', json(?)) WHERE id = ?",
                        (json.dumps({"phase": "published"}), task_id),
                    )
                elif change == "status":
                    conn.execute(
                        "UPDATE tasks SET status = 'triage' WHERE id = ?", (task_id,)
                    )
                elif change == "owner":
                    conn.execute(
                        "UPDATE tasks SET assignee = 'zf-reviewer' WHERE id = ?",
                        (task_id,),
                    )
                elif change == "deleted":
                    conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
                elif change == "invalid_counter":
                    conn.execute(
                        "UPDATE tasks SET metadata = json_set(metadata, "
                        "'$.orchestrator_recovery_count', NULL) WHERE id = ?",
                        (task_id,),
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET metadata = json_set(metadata, '$.note', ?) "
                        "WHERE id = ?",
                        ("concurrent edit", task_id),
                    )
            conn.commit()
        concurrent_row = _task_row(task_id)
        calls.append(action)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="[]" if action == "list" else f"{issue_url}\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run_gh)
    response = api_client.post(
        f"{task_url}/report-bug", json={"title": "Test defect", "create_issue": True}
    )

    assert calls == ["list", "create"]
    assert _task_row(other_id)["title"] == "create"
    if change == "deleted":
        assert response.status_code == 404, response.text
        detail = response.json()["detail"]
        assert conflict and conflict in detail
        assert "Defect was not recorded on the task." in detail
        assert f"GitHub issue created: {issue_url}" in detail
        assert _task_row(task_id) is None
        return
    after = api_client.get(task_url).json()["task"]
    if change == "metadata":
        assert response.status_code == 200, response.text
        assert response.json()["issue_url"] == issue_url
        assert after["status"] == "blocked"
        assert after["assignee"] == "human"
        assert after["metadata"]["note"] == "concurrent edit"
        assert after["metadata"]["zf_bug_report"]["issue_url"] == issue_url
        assert len(after["comments"]) == len(before["comments"]) + 1
    else:
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert conflict and conflict in detail
        assert f"GitHub issue created: {issue_url}" in detail
        assert "Defect was not recorded on the task." in detail
        assert _task_row(task_id) == concurrent_row
        assert after["comments"] == before["comments"]
        assert after["activity"] == before["activity"]


@pytest.mark.parametrize(
    ("metadata", "expected_progress"),
    [
        (
            json.dumps(
                {
                    "session_id": "session-1",
                    "sessions": [
                        {
                            "session_id": "session-1",
                            "status": "ongoing",
                            "turn_count": 2,
                            "message_count": 3,
                        }
                    ],
                }
            ),
            True,
        ),
        ("{invalid", False),
        (json.dumps(["not", "an", "object"]), False),
    ],
    ids=["dict-metadata", "invalid-metadata", "non-object-metadata"],
)
def test_list_tasks_normalizes_metadata_for_session_progress(
    api_client, create_task, metadata: str, expected_progress: bool
):
    task_id, _ = create_task("Metadata listing regression")
    with get_db_conn() as conn:
        conn.execute("UPDATE tasks SET metadata = ? WHERE id = ?", (metadata, task_id))
        conn.commit()

    response = api_client.get("/api/plugins/zerofactory/tasks")

    assert response.status_code == 200
    task = next(task for task in response.json()["tasks"] if task["id"] == task_id)
    if expected_progress:
        assert task["session_progress"]["has_session"] is True
        assert task["session_progress"]["sessions"][0]["turn_count"] == 2
    else:
        assert "session_progress" not in task


@pytest.mark.parametrize(
    ("turn_count", "message_count", "expected_turns", "expected_messages"),
    [
        ("2", "3", 2, 3),
        ("invalid", None, 0, 0),
        (2, 3, 2, 3),
    ],
    ids=["numeric-strings", "invalid-counters", "integer-counters"],
)
def test_list_tasks_handles_malformed_session_counters(
    api_client,
    create_task,
    turn_count: object,
    message_count: object,
    expected_turns: int,
    expected_messages: int,
):
    task_id, _ = create_task(
        "Malformed session counter listing",
        metadata={
            "sessions": [{"turn_count": turn_count, "message_count": message_count}]
        },
    )

    response = api_client.get("/api/plugins/zerofactory/tasks")

    assert response.status_code == 200
    task = next(task for task in response.json()["tasks"] if task["id"] == task_id)
    assert task["session_progress"]["turn_count"] == expected_turns
    assert task["session_progress"]["message_count"] == expected_messages


@pytest.mark.parametrize("route", ["session", "sessions"])
def test_task_session_routes_share_response_and_not_found_behavior(
    api_client, create_task, route
):
    _, url = create_task(
        "Session endpoint compatibility",
        metadata={
            "session_id": "session-1",
            "sessions": [{"session_id": "session-1", "status": "ongoing"}],
        },
    )
    response = api_client.get(f"{url}/{route}")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["session_progress"]["has_session"] is True
    assert body["sessions"] == body["session_progress"]["sessions"]
    assert body["sessions"][0]["session_id"] == "session-1"

    missing = api_client.get(f"{TASKS_URL}/missing-task/{route}")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Task 'missing-task' not found"


@pytest.fixture
def linked_tasks(api_client, default_board, create_task):
    aliases = ("common-lib", "order-service", "api-gateway")
    with get_db_conn() as conn, conn:
        conn.executemany(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
            [
                (default_board, alias, f"https://example.com/{alias}.git")
                for alias in aliases
            ],
        )
    agent = {"status": "todo", "assignee": "zf-builder"}
    parent, _ = create_task("Parent Task", repo_alias="common-lib", **agent)
    child, child_url = create_task("Child Task", repo_alias="order-service", **agent)
    peer, _ = create_task("Peer Task", repo_alias="api-gateway", **agent)
    blocker = _post(
        api_client, f"{child_url}/dependencies", parent_id=parent, link_type="blocks"
    )
    assert (blocker["ok"], blocker["link_type"]) == (True, "blocks")
    return parent, child, peer, child_url


def test_task_dependencies(api_client, linked_tasks):
    """Verify linking and unlinking dependencies with repo_alias and link_type."""
    parent, child, peer, child_url = linked_tasks
    parent_task = (
        api_client.get(f"{TASKS_URL}/{parent}").raise_for_status().json()["task"]
    )
    assert parent_task["repo_alias"] == "common-lib"
    links = f"{TASKS_URL}/{peer}/dependencies"
    peer_link = _post(api_client, links, parent_id=child, link_type="relates_to")
    assert peer_link["link_type"] == "relates_to"

    def assert_session_links(count):
        detail = api_client.get(child_url).raise_for_status().json()["task"]
        assert detail["blocking_parent_count"] == count
        assert (detail["pipeline_status"]["key"] == "dependencies") == bool(count)
        for route in ("session", "sessions"):
            session = api_client.get(f"{child_url}/{route}").raise_for_status().json()
            for field in ("parents", "children", "pipeline_status"):
                assert session[field] == detail[field]
        return detail

    details = assert_session_links(1)
    for field, expected in (
        ("parents", (parent, "blocks", "common-lib")),
        ("children", (peer, "relates_to", "api-gateway")),
    ):
        (link,) = details[field]
        assert (link["id"], link["link_type"], link["repo_alias"]) == expected
    delete = api_client.delete(f"{child_url}/dependencies/{parent}").raise_for_status()
    assert delete.json()["ok"] is True
    child_after = assert_session_links(0)
    assert child_after["parents"] == []
    assert child_after["children"] == details["children"]


def test_task_grill_with_docs_triage_and_interview_reply(api_client, create_task):
    """Verify Grill-with-Docs triage dispatch and human interview reply workflow."""
    task_id, url = create_task(
        "Add Database Sharding",
        description="Partition tenant database across nodes",
        status="blocked",
        assignee="zf-builder",
    )
    _set_human_gate(task_id, "Waiting for triage")

    triage = _post(api_client, f"{url}/triage")
    assert (triage["status"], triage["assignee"]) == ("triage", "zf-orchestrator")
    task_details = api_client.get(url).json()["task"]
    assert task_details["status"] == "triage"
    assert task_details["assignee"] == "zf-orchestrator"
    _assert_no_block_reason(task_details)

    # 3. Simulate zf-orchestrator posting a Grill-with-Docs question
    question_body = (
        "### 🎯 Grill-with-Docs: Decision Required\n"
        "**Question:** Which partitioning key should be used for sharding?\n"
        "- [ ] **Option A:** Tenant ID hash (even distribution)\n"
        "- [ ] **Option B:** Geographic Region (latency optimized)\n"
        "**Documentation Context:** openwiki/architecture.md recommends tenant isolation."
    )
    _post(api_client, f"{url}/comments", author="zf-orchestrator", body=question_body)
    _set_human_gate(task_id, "stale", awaiting_interview=True)
    _post(
        api_client, f"{url}/comments", author="human", body="An earlier discussion note"
    )
    rejected = api_client.post(
        f"{url}/interview-reply",
        json={"selection": " \t\n", "notes": "Not a selection", "advance": False},
    )
    assert rejected.status_code == 422
    assert api_client.get(f"{url}/interview").json()["reply"] is None

    reply = _post(
        api_client,
        f"{url}/interview-reply",
        selection="Option A: Tenant ID hash (even distribution)",
        notes="Ensure consistent hashing is used with 128 virtual nodes.",
        advance=False,
    )
    assert reply["ok"] is True
    assert reply["status"] == "triage"
    task_after = api_client.get(url).json()["task"]
    pair = api_client.get(f"{url}/interview").json()
    assert pair["question"]["body"] == question_body
    assert pair["reply"]["id"] == reply["comment_id"]
    text = pair["reply"]["body"]
    assert "[Grill-with-Docs Human Response]" in text
    assert "Option A" in text and "consistent hashing" in text
    assert "awaiting_interview" not in task_after["metadata"]
    _assert_no_block_reason(task_after)


@pytest.mark.parametrize("egm", [False, True], ids=["grill", "egm"])
def test_execution_context_cannot_answer_egm_interview(
    api_client, create_task, monkeypatch, tmp_path, egm
):
    task_id, url = create_task("Pending interview", status="triage", assignee="human")
    reply_url = f"{url}/interview-reply"
    _set_block_reason(task_id, None, {"egm": egm, "awaiting_interview": True})
    before = _task_snapshot(api_client, task_id, url)
    payload = {"selection": "Use stable keys", "advance": False}
    with _worker_execution(monkeypatch, tmp_path):
        result = api_client.post(reply_url, json=payload)
        if egm:
            assert result.status_code == 403
            denial = result.json()["detail"]
            assert denial == "Only an operator may answer an EGM interview."
            assert _task_snapshot(api_client, task_id, url) == before
        else:
            result.raise_for_status()
    if egm:
        _post(api_client, reply_url, **payload)
    updated = _persisted_task(task_id)
    assert updated["assignee"] == "zf-orchestrator"
    assert not json.loads(updated["metadata"]).get("awaiting_interview")


@pytest.mark.parametrize("takeover", [False, True], ids=["metadata", "comment"])
def test_interview_reply_requires_current_question_when_bound(
    api_client, create_task, monkeypatch, takeover
):
    from dashboard.routes import tasks

    task_id, url = create_task("Pending interview", status="triage", assignee="human")
    reply_url = f"{url}/interview-reply"
    monkeypatch.delenv("ZEROFACTORY_SKIP_DISPATCHER", raising=False)
    monkeypatch.delenv("ZEROFACTORY_DISABLE_DISPATCHER", raising=False)
    dispatch = Mock()
    monkeypatch.setattr(tasks, "_trigger_async_dispatch", dispatch)

    def interview(stage="interview"):
        pair = api_client.get(f"{url}/interview").raise_for_status().json()
        for suffix in ("", "/session", "/sessions"):
            body = api_client.get(url + suffix).raise_for_status().json()
            task = body if suffix else body["task"]
            assert task["stage"] == stage
            assert task["interview_question_id"] == pair["question_id"]
        return pair

    def reopen(**metadata):
        _set_human_gate(task_id, "Pending", awaiting_interview=True, **metadata)
        return interview()

    def reject_stale(question_id):
        before = _task_snapshot(api_client, task_id, url)
        res = api_client.post(
            reply_url, json={"selection": "Option A", "question_id": question_id}
        )
        assert res.status_code == 409 and "Refresh the task" in res.json()["detail"]
        assert _task_snapshot(api_client, task_id, url) == before
        dispatch.assert_not_called()

    def insert_comment(body):
        # Deliberately tie timestamps: the later question should win by ID.
        with get_db_conn() as conn, conn:
            return conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) "
                "VALUES (?, 'zf-orchestrator', ?, 1)",
                (task_id, body),
            ).lastrowid

    def fallback(spec):
        pair = reopen(active_interview=spec)
        assert pair["question"] is pair["reply"] is None
        assert pair["active_interview"] == spec
        assert pair["question_id"].startswith("metadata:")
        return pair["question_id"]

    assert reopen()["question_id"] is None
    reject_stale(1)
    spec = {"question": "Stable keys?", "options": [{"id": "A", "title": "Stable"}]}
    pair = reopen(active_interview=spec, last_interview_reply={"selection": "Earlier"})
    assert pair["active_interview"] is pair["question_id"] is None
    observed = fallback(spec)
    spec = {"options": [{"title": "Stable", "id": "A"}], "question": "Stable keys?"}
    assert fallback(spec) == observed
    spec["question"] = "Composite keys?"
    current = fallback(spec)
    reject_stale(observed)

    if takeover:
        initial = insert_comment("Grill-with-Docs: Decision Required\nOption A: Stable")
        reject_stale(current)
        assert interview()["question_id"] == initial
        current = insert_comment(
            "Grill-with-Docs **Question:** What about composite keys?"
        )
        insert_comment("Discussion quoting Grill-with-Docs: Decision Required")
        pair = interview()
        assert pair["question"]["id"] == pair["question_id"] == current
        assert pair["reply"] is pair["active_interview"] is None
        reject_stale(initial)

    selection = "Use composite keys"
    reply = _post(api_client, reply_url, selection=selection, question_id=current)
    dispatch.assert_called_once_with("interview_reply")
    pair = interview("grill")
    assert pair["active_interview"] is pair["question_id"] is None
    comments = api_client.get(f"{url}/comments").raise_for_status().json()["comments"]
    if takeover:
        assert pair["question"]["id"] == current
        assert pair["reply"]["id"] == reply["comment_id"]
    else:
        assert pair["question"] is pair["reply"] is None
        assert len(comments) == 1
    comment = comments[0]
    assert comment["id"] == reply["comment_id"] and selection in comment["body"]


def _hold_dispatcher_owner_lock() -> int:
    """Hold the owner lock the way a dispatch loop in another process would."""
    from dispatcher import fcntl

    owner_path = Path(os.environ["ZEROFACTORY_LOCK_PATH"] + ".owner")
    fd = os.open(str(owner_path), os.O_RDWR | os.O_CREAT, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@pytest.mark.parametrize("held", [True, False], ids=["owner_elsewhere", "unowned"])
def test_move_to_todo_dispatches_only_when_no_other_loop_owner(
    api_client, create_task, monkeypatch, held
):
    """API moves leave the cycle to the loop owner; otherwise one cycle runs."""
    import dispatcher
    from dashboard.routes import tasks

    monkeypatch.delenv("ZEROFACTORY_SKIP_DISPATCHER", raising=False)
    monkeypatch.delenv("ZEROFACTORY_DISABLE_DISPATCHER", raising=False)

    lock_fd = _hold_dispatcher_owner_lock() if held else None
    try:
        spawn = Mock()
        monkeypatch.setattr(tasks, "Thread", spawn)
        task_id, url = create_task(
            "Owner-gated move", status="triage", assignee="zf-builder"
        )
        response = api_client.post(f"{url}/move", json={"status": "todo"})
    finally:
        if lock_fd is not None:
            from dispatcher import fcntl

            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "id": task_id,
        "status": "todo",
        "prev_status": "triage",
        "reason": None,
        "outcome": "moved",
    }
    assert _persisted_task(task_id)["status"] == "todo"
    if held:
        spawn.assert_not_called()
    else:
        spawn.assert_called_once()
        kwargs = spawn.call_args.kwargs
        assert kwargs["daemon"] is True
        assert kwargs["args"] == (dispatcher.run_dispatch_cycle,)


@pytest.mark.parametrize("status", ["done", "running", "triage"])
def test_interview_reply_rejects_non_pending_task_without_mutation(
    api_client, create_task, status
):
    """Replies are accepted only while a triage task explicitly awaits input."""
    task_id, url = create_task(
        "Not awaiting interview", status=status, assignee="zf-builder"
    )
    _set_block_reason(
        task_id, None, {"blocked_reason": "keep", "blocked_reason_type": "human-gate"}
    )
    before = api_client.get(url).json()["task"]
    reply_res = api_client.post(
        f"{url}/interview-reply", json={"selection": "Option A", "advance": False}
    )
    assert reply_res.status_code == 400
    after = api_client.get(url).json()["task"]
    for field in ("status", "assignee", "metadata", "comments", "activity"):
        assert after[field] == before[field]


@pytest.mark.parametrize(
    "change",
    ["packaging", "replacement", "unconfirmed", "pending", "quarantine", "current"],
)
def test_stop_requires_current_confirmed_execution(
    api_client,
    create_task,
    attach_builder_execution,
    initialized_db,
    monkeypatch,
    change,
):
    from dispatcher import process_manager as pm
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    task_id, url = create_task("Stop the observed worker")
    # Simulate the Windows launcher's liveness result; no real process is targeted.
    identity = {
        "version": pm._WORKER_WINDOWS_IDENTITY_VERSION,
        "platform": "windows",
        "db_path": str(initialized_db.resolve()),
        "pid": 4242,
        "token": "a" * 32,
        "creation_time": 1000,
        "boot_id": "b" * 16,
        "job_membership_confirmed": True,
    }
    proc = SimpleNamespace(pid=4242, _zerofactory_worker_execution_id="observed")
    pm._set_active_worker_db_identity(proc, initialized_db, identity)
    monkeypatch.setattr(pm, "IS_WINDOWS", True)
    monkeypatch.setattr(pm, "_win_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setitem(pm._active_workers, task_id, proc)
    observe = Mock(return_value=True)
    monkeypatch.setattr(pm, "observe_windows_worker", observe)
    runtime = {"worker_process_identity": identity, "started_at": 1_800_000_000}
    terminate = attach_builder_execution(task_id, "observed", **runtime)
    with get_db_conn() as conn, conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
    status = api_client.get(url).raise_for_status().json()["task"]["pipeline_status"]
    expected = status["worker_execution_id"]
    observe.return_value = change != "unconfirmed"
    if change in {"packaging", "replacement", "pending"}:
        if change == "packaging":
            runtime["awaiting_pr"] = True  # Handoff retains the builder's execution ID.
        elif change == "replacement":
            proc._zerofactory_worker_execution_id = "new"
        else:
            runtime["superseded_worker_stop_pending"] = {"worker_execution_id": "old"}
        attach_builder_execution(
            task_id, proc._zerofactory_worker_execution_id, **runtime
        )
    if change == "quarantine":
        with get_db_conn() as conn, conn:
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, identity, created_at) "
                "VALUES (?, 'old', 4243, ?, 1)",
                (task_id, json.dumps({**identity, "pid": 4243})),
            )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/stop", params={"expected_execution_id": expected})
    if change == "current":
        assert res.raise_for_status().json()["stopped"] is True
        saved = _persisted_task(task_id)
        assert (saved["status"], saved["worker_pid"]) == ("blocked", None)
        terminate.assert_called_once()
        assert terminate.call_args.kwargs["execution_id"] == expected
    else:
        assert res.status_code == 409 and "Refresh the task" in res.json()["detail"]
        terminate.assert_not_called()
        assert _task_snapshot(api_client, task_id, url) == before
        if change == "quarantine":
            with get_db_conn() as conn:
                stopped = conn.execute(
                    "SELECT worker_execution_id, state FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                assert tuple(stopped) == ("old", "quarantined")


def _windows_worker_identity(initialized_db, pid=4242):
    from dispatcher import process_manager as pm

    return {
        "version": pm._WORKER_WINDOWS_IDENTITY_VERSION,
        "platform": "windows",
        "db_path": str(initialized_db.resolve()),
        "pid": pid,
        "token": "a" * 32,
        "creation_time": 1000,
        "boot_id": "b" * 16,
        "job_membership_confirmed": True,
    }


def _seed_running_row_without_execution(
    task_id, initialized_db, monkeypatch, *, row_state
):
    """Seed a running row that carries no current worker execution.

    detached: the normal post-reap packaging row — awaiting_pr set, no PID,
    worker identity or execution id. pending-checkout: the same detached
    packaging row carrying the checkout journal the reaper preserves
    (tests/unit/dispatcher/test_reaper.py covers this row shape). residual:
    the dashboard process still holds the exited builder's registry handle
    (pre-reap packaging handoff) while the row has no execution id.
    """
    from dispatcher import process_manager as pm

    if row_state == "residual":
        identity = _windows_worker_identity(initialized_db)
        proc = SimpleNamespace(pid=identity["pid"])
        pm._set_active_worker_db_identity(proc, initialized_db, identity)
        monkeypatch.setitem(pm._active_workers, task_id, proc)
        metadata = {"worker_process_identity": identity}
    else:
        metadata = {"awaiting_pr": True}
        if row_state == "pending-checkout":
            metadata.update(
                spawning_at=1_799_999_600,
                pending_checkout_add={"phase": "published"},
            )
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = NULL, started_at = ?, metadata = ? WHERE id = ?",
            (1_800_000_000, json.dumps(metadata), task_id),
        )


CONTRACT_MATRIX_PR_URL = "https://github.com/justr0/zerofactory/pull/199"


@pytest.mark.parametrize(
    ("row_state", "target_status", "field"),
    [
        (row_state, target_status, field)
        for row_state, fields in (
            ("detached", ("absent", "empty", "null", "stale")),
            ("pending-checkout", ("absent", "empty", "null", "stale")),
            ("residual", ("absent", "empty", "null", "stale")),
            ("live", ("absent", "empty", "null", "stale", "exact")),
        )
        for target_status in ("blocked", "todo", "done", "running")
        for field in fields
    ],
)
def test_move_running_operator_contract_matrix(
    api_client,
    create_task,
    attach_builder_execution,
    initialized_db,
    monkeypatch,
    row_state,
    target_status,
    field,
):
    """One operator contract for running rows, whichever path the move takes.

    A running row without a current worker execution answers 409 naming
    Recover before the checkout guard, the Done authorization, teardown or
    any write, for every target and every supplied value, leaving the
    packaging metadata intact. A live worker's move is driven by the row's
    current execution id; every supplied value (an empty string or JSON null
    included) must match it, so only an omitted or exact id reaches the
    stubbed Done authorization. A matching move stops the worker with the
    row's current id and persists the target row.
    """
    from dispatcher import process_manager as pm
    from dispatcher import scheduler as dispatcher_scheduler

    task_id, url = create_task("Operator move contract matrix")
    if row_state == "live":
        attach_builder_execution(
            task_id,
            "execution-current",
            worker_process_identity=_windows_worker_identity(initialized_db),
        )
    else:
        _seed_running_row_without_execution(
            task_id, initialized_db, monkeypatch, row_state=row_state
        )
        # Confirm from the persisted row that each shape activates the guard
        # it is named for: the detached packaging row carries awaiting_pr
        # alone; the pending-checkout row carries the checkout journal the
        # checkout guard reads; the residual row carries worker identity the
        # detached rows do not.
        seeded_meta = json.loads(_persisted_task(task_id)["metadata"])
        assert "worker_execution_id" not in seeded_meta
        if row_state == "detached":
            assert seeded_meta == {"awaiting_pr": True}
        elif row_state == "pending-checkout":
            assert "pending_checkout_add" in seeded_meta
            assert "worker_process_identity" not in seeded_meta
        else:
            assert "worker_process_identity" in seeded_meta
            assert "pending_checkout_add" not in seeded_meta
    terminate = pm.terminate_worker_process
    terminate.reset_mock()
    authorize = Mock(return_value=None)
    if target_status == "done":
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET pr_url = ? WHERE id = ?",
                (CONTRACT_MATRIX_PR_URL, task_id),
            )
        monkeypatch.setattr(
            dispatcher_scheduler, "_authorize_manual_pr_close", authorize
        )

    payload = {"status": target_status, "actor": "user"}
    if target_status == "blocked":
        payload["assignee"] = "human"
    if field != "absent":
        payload["worker_execution_id"] = {
            "empty": "",
            "null": None,
            "stale": "execution-stale",
            "exact": "execution-current",
        }[field]

    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json=payload)
    if target_status == "done":
        if row_state == "live" and field in ("absent", "exact"):
            authorize.assert_called_once_with(task_id, CONTRACT_MATRIX_PR_URL)
        else:
            authorize.assert_not_called()
    if row_state != "live":
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert "no current worker execution" in detail
        assert "Recover" in detail
        # Nothing about the row changes: status, assignee, packaging
        # metadata such as awaiting_pr, and no activity row for the move.
        assert _task_snapshot(api_client, task_id, url) == before
        terminate.assert_not_called()
    elif target_status == "done":
        # With a live execution, only an omitted or exact id reaches the
        # GitHub preflight; every other supplied value is refused first.
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        if field in ("absent", "exact"):
            assert "Could not verify the linked GitHub pull request" in detail
        else:
            assert "does not match" in detail
            assert "current worker execution" in detail
        assert _task_snapshot(api_client, task_id, url) == before
        terminate.assert_not_called()
    elif field in ("absent", "exact"):
        assert res.raise_for_status().json()["status"] == target_status
        if target_status in ("blocked", "todo"):
            # The move stops the live worker with the row's current id and
            # persists the requeued row.
            saved = _persisted_task(task_id)
            assert (saved["status"], saved["assignee"]) == (
                target_status,
                "human" if target_status == "blocked" else "zf-builder",
            )
            assert saved["worker_pid"] is None
            terminate.assert_called_once()
            assert terminate.call_args.kwargs["execution_id"] == "execution-current"
        else:
            terminate.assert_not_called()
    else:
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert "does not match" in detail
        assert "current worker execution" in detail
        assert _task_snapshot(api_client, task_id, url) == before
        terminate.assert_not_called()


def test_move_agent_actual_move_reports_execution_conflict(
    api_client, create_task, initialized_db, monkeypatch
):
    """An agent-labelled request that is not a worker report gets the conflict.

    zf-builder Move to Todo on detached packaging enters an ordinary move
    path, not a worker-report branch: it answers the
    no-current-execution/Recover 409 and leaves the row, its metadata and
    its activity unchanged. The report shapes keep their own contract: a
    completion report on the same row is parked ("Completion ignored").
    """
    task_id, url = create_task("Agent actual move execution conflict")
    _seed_running_row_without_execution(
        task_id, initialized_db, monkeypatch, row_state="detached"
    )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": "zf-builder"})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "no current worker execution" in detail
    assert "Recover" in detail
    assert _task_snapshot(api_client, task_id, url) == before

    # The ownership-report shape on the same row is still parked, unchanged.
    res = api_client.post(f"{url}/move", json={"status": "done", "actor": "zf-builder"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ignored"] is True
    assert "Completion ignored" in body["reason"]
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert after_task == before[0]
    assert any(item["action"] == "move_rejected" for item in after_activity)


def test_move_done_no_pr_guard_reports_execution_conflict_first(
    api_client, create_task, attach_builder_execution, initialized_db, monkeypatch
):
    """The --no-pr guards cannot mask the execution conflict.

    On a detached packaging row with a linked PR, no_pr: true answers the
    no-current-execution/Recover 409 ahead of every --no-pr guard — the
    row-dependent Done guard for an operator and the request-shape guard for
    a Move to Todo or a dispatcher Done — and the GitHub authorization is
    never reached. A request that passes execution validation keeps the
    existing 400.
    """
    from dispatcher import scheduler as dispatcher_scheduler

    authorize = Mock()
    monkeypatch.setattr(dispatcher_scheduler, "_authorize_manual_pr_close", authorize)
    task_id, url = create_task("Done no-pr guard after the execution check")
    _seed_running_row_without_execution(
        task_id, initialized_db, monkeypatch, row_state="detached"
    )
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET pr_url = ? WHERE id = ?",
            (CONTRACT_MATRIX_PR_URL, task_id),
        )
    before = _task_snapshot(api_client, task_id, url)
    for payload in (
        {"status": "done", "actor": "user", "no_pr": True},
        {"status": "todo", "actor": "user", "no_pr": True},
        {"status": "done", "actor": "dispatcher", "no_pr": True},
    ):
        res = api_client.post(f"{url}/move", json=payload)
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert "no current worker execution" in detail
        assert "Recover" in detail
        assert _task_snapshot(api_client, task_id, url) == before
    authorize.assert_not_called()

    # A live worker passes execution validation, so the request-shape guard
    # keeps its existing 400 without touching the row.
    attach_builder_execution(task_id, "execution-current")
    res = api_client.post(
        f"{url}/move", json={"status": "todo", "actor": "user", "no_pr": True}
    )
    assert res.status_code == 400, res.text
    assert "--no-pr is only valid" in res.json()["detail"]

    # An invalid --no-pr request is refused by the request-shape guard before
    # any checkout answer, on the Done preflight too: with an adapter
    # execution context the human-only 400 answers ahead of the checkout
    # journal, and the same request without one still names the checkout.
    # The ambient Hermes profile is isolated so the classification depends
    # only on the request and the adapter context below.
    monkeypatch.setattr("dashboard.routes.tasks.get_active_profile", lambda: None)
    monkeypatch.setenv("ZEROFACTORY_WORKER_EXECUTION_ID", "execution-ambient")
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'todo', pr_url = NULL, worker_pid = NULL, "
            "started_at = NULL, metadata = ? WHERE id = ?",
            (json.dumps({"pending_checkout_add": {"phase": "published"}}), task_id),
        )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(
        f"{url}/move", json={"status": "done", "actor": "user", "no_pr": True}
    )
    assert res.status_code == 400, res.text
    assert "--no-pr is only valid" in res.json()["detail"]
    assert _task_snapshot(api_client, task_id, url) == before

    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    res = api_client.post(
        f"{url}/move", json={"status": "done", "actor": "user", "no_pr": True}
    )
    assert res.status_code == 409, res.text
    assert "pending checkout provisioning" in res.json()["detail"]
    assert _task_snapshot(api_client, task_id, url) == before

    from dashboard.routes import tasks as task_routes

    real_execution_conflict = task_routes._running_move_execution_conflict
    for request_shape_invalid in (True, False):
        attach_builder_execution(task_id, "execution-current")
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET pr_url = ? WHERE id = ?",
                (CONTRACT_MATRIX_PR_URL, task_id),
            )
        detached = {}

        def conflict_then_detach(status, current_id, supplied_id=None, **kwargs):
            result = real_execution_conflict(status, current_id, supplied_id, **kwargs)
            if not detached:
                with get_db_conn() as conn, conn:
                    conn.execute(
                        "UPDATE tasks SET worker_pid = NULL, started_at = NULL, "
                        "metadata = ? WHERE id = ?",
                        (json.dumps({"awaiting_pr": True}), task_id),
                    )
                detached["snapshot"] = _task_snapshot(api_client, task_id, url)
            return result

        authorize.reset_mock()
        with monkeypatch.context() as patcher:
            patcher.setattr(
                task_routes, "_running_move_execution_conflict", conflict_then_detach
            )
            patcher.setattr(task_routes, "get_active_profile", lambda: None)
            if request_shape_invalid:
                patcher.setenv("ZEROFACTORY_WORKER_EXECUTION_ID", "a" * 32)
            else:
                patcher.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
            payload = {"status": "done", "actor": "user", "no_pr": True}
            res = api_client.post(f"{url}/move", json=payload)
        assert res.status_code == 409, res.text
        assert "no current worker execution" in res.json()["detail"]
        assert "Recover" in res.json()["detail"]
        assert _task_snapshot(api_client, task_id, url) == detached["snapshot"]
        authorize.assert_not_called()

    attach_builder_execution(task_id, "execution-current")
    linked_pr_before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(
        f"{url}/move",
        json={
            "status": "done",
            "actor": "user",
            "no_pr": True,
            "worker_execution_id": "execution-current",
        },
    )
    assert res.status_code == 400, res.text
    assert "--no-pr is only valid" in res.json()["detail"]
    assert _task_snapshot(api_client, task_id, url) == linked_pr_before
    authorize.assert_not_called()

    # Preserve the preflight request-shape refusal even if ambient actor
    # classification changes before the locked reread. Otherwise the linked
    # task could be closed without either that refusal or GitHub authorization.
    from dashboard.routes import tasks as task_routes

    terminate = attach_builder_execution(task_id, "execution-current")
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET pr_url = ? WHERE id = ?",
            (CONTRACT_MATRIX_PR_URL, task_id),
        )
    before = _task_snapshot(api_client, task_id, url)
    actor_classes = iter(("dispatcher", "user"))
    authorize.reset_mock()
    with monkeypatch.context() as patcher:
        patcher.setattr(
            task_routes,
            "_spec_actor",
            lambda requested, **kwargs: next(actor_classes),
        )
        res = api_client.post(
            f"{url}/move",
            json={
                "status": "done",
                "actor": "user",
                "no_pr": True,
                "worker_execution_id": "execution-current",
            },
        )
    assert res.status_code == 400, res.text
    assert "--no-pr is only valid" in res.json()["detail"]
    assert _task_snapshot(api_client, task_id, url) == before
    terminate.assert_not_called()
    authorize.assert_not_called()


@pytest.mark.parametrize("authorized", [True, False], ids=["authorized", "unverified"])
def test_move_done_detach_during_authorization_reports_execution_conflict(
    api_client,
    create_task,
    attach_builder_execution,
    initialized_db,
    monkeypatch,
    authorized,
):
    """A worker detaching during Done authorization still names Recover.

    Both outcomes of the GitHub lookup are covered: the locked reread checks
    the row's execution conflict before the authorization snapshot mismatch
    and before the lookup's own refusal, so the move answers the
    no-current-execution/Recover 409 whether the authorization succeeds or
    returns None, and the move itself writes nothing.
    """
    from dispatcher import scheduler as dispatcher_scheduler

    task_id, url = create_task("Done authorization observes the detach")
    attach_builder_execution(task_id, "execution-current")
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET pr_url = ? WHERE id = ?",
            (CONTRACT_MATRIX_PR_URL, task_id),
        )

    detached_snapshot = []

    def authorize_and_detach(task_id, pr_url):
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET worker_pid = NULL, started_at = ?, metadata = ? "
                "WHERE id = ?",
                (1_800_000_000, json.dumps({"awaiting_pr": True}), task_id),
            )
        detached_snapshot.append(_task_snapshot(api_client, task_id, url))
        return {"manual_pr_id": 199} if authorized else None

    monkeypatch.setattr(
        dispatcher_scheduler, "_authorize_manual_pr_close", authorize_and_detach
    )

    res = api_client.post(f"{url}/move", json={"status": "done", "actor": "user"})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "no current worker execution" in detail
    assert "Recover" in detail
    # The only change is the simulated detach itself: the move wrote nothing.
    assert len(detached_snapshot) == 1
    detached_task = detached_snapshot[0][0]
    assert detached_task["status"] == "running"
    assert detached_task["worker_pid"] is None
    assert json.loads(detached_task["metadata"]) == {"awaiting_pr": True}
    assert _task_snapshot(api_client, task_id, url) == detached_snapshot[0]


def test_move_running_other_teardown_refusal_returns_its_own_409(
    api_client, create_task, attach_builder_execution, initialized_db
):
    """A teardown refusal other than the missing-execution state keeps its message."""
    task_id, url = create_task("Move refused by the pending-outcome guard")
    attach_builder_execution(
        task_id,
        "execution-current",
        worker_process_identity=_windows_worker_identity(initialized_db),
        pending_worker_transition={
            "status": "blocked",
            "blocked_reason": None,
            "target_assignee": "human",
            "metadata_patch": {},
            "actor": "zf-builder",
            "comment": None,
            "worker_execution_id": "execution-current",
        },
    )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(
        f"{url}/move",
        json={"status": "blocked", "assignee": "human", "actor": "user"},
    )
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "requires confirmed teardown" in detail
    assert "worker_execution_id" not in detail
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


def test_move_todo_stale_pending_outcome_returns_its_own_409(
    api_client, create_task, attach_builder_execution, initialized_db
):
    """A stale pending outcome refuses Move to Todo with its own 409, not 500.

    The route's stop succeeds, so the refusal comes from the transition's
    pending-outcome guard: the stored outcome no longer belongs to the
    current execution. The row and its activity are unchanged.
    """
    task_id, url = create_task("Move to todo refused by the stale pending outcome")
    attach_builder_execution(
        task_id,
        "execution-current",
        worker_process_identity=_windows_worker_identity(initialized_db),
        pending_worker_transition={
            "status": "blocked",
            "blocked_reason": None,
            "target_assignee": "human",
            "metadata_patch": {},
            "actor": "zf-builder",
            "comment": None,
            "worker_execution_id": "execution-stale",
        },
    )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": "user"})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "requires confirmed teardown" in detail
    assert "worker_execution_id" not in detail
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


def test_move_replacement_race_refusal_returns_its_own_409(
    api_client, create_task, attach_builder_execution, initialized_db, monkeypatch
):
    """The replacement-worker race refusal is a 409 with its own message.

    The route's own stop confirms teardown, a replacement execution attaches
    before the transition, and the transition's teardown-snapshot guard
    refuses: the move answers 409 naming the changed row, and the replacement
    row stays intact with no move activity.
    """
    import dispatcher

    task_id, url = create_task("Move refused by the replacement race")
    attach_builder_execution(task_id, "execution-current")
    replacement_metadata = {
        "worker_pid": 5151,
        "worker_execution_id": "execution-replacement",
        "worker_process_identity": {"pid": 5151},
    }
    real_stop = dispatcher.stop_task_worker

    def attach_replacement_during_stop(task_id, *, cursor, **kwargs):
        stopped = real_stop(task_id, cursor=cursor, **kwargs)
        cursor.execute(
            "UPDATE tasks SET status = 'running', worker_pid = 5151, "
            "started_at = 2000, metadata = ? WHERE id = ?",
            (json.dumps(replacement_metadata), task_id),
        )
        cursor.connection.commit()
        return stopped

    monkeypatch.setattr(dispatcher, "stop_task_worker", attach_replacement_during_stop)

    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": "user"})
    assert res.status_code == 409, res.text
    assert "changed after teardown" in res.json()["detail"]
    saved = _persisted_task(task_id)
    assert (saved["status"], saved["assignee"]) == ("running", "zf-builder")
    assert (saved["worker_pid"], saved["started_at"]) == (5151, 2000)
    assert json.loads(saved["metadata"]) == replacement_metadata
    assert _persisted_activity(task_id) == before[1]


@pytest.mark.parametrize("actor", ["system", "dispatcher"])
def test_move_running_automation_actor_detached_packaging_conflict(
    api_client, create_task, initialized_db, monkeypatch, actor
):
    """A non-operator move hits the same no-current-execution contract.

    The missing-execution check is scoped to the row, not the actor: a
    same-status automation move of a detached packaging row would otherwise
    rewrite packaging state such as awaiting_pr silently, so it answers 409
    naming Recover, with the whole row — metadata included — unchanged.
    """
    from unittest.mock import Mock

    from dispatcher import process_manager as pm

    task_id, url = create_task("Automation actor move contract")
    _seed_running_row_without_execution(
        task_id, initialized_db, monkeypatch, row_state="detached"
    )
    terminate = Mock(return_value=True)
    monkeypatch.setattr(pm, "terminate_worker_process", terminate)

    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "running", "actor": actor})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "no current worker execution" in detail
    assert "Recover" in detail
    assert _task_snapshot(api_client, task_id, url) == before
    terminate.assert_not_called()


@pytest.mark.parametrize("actor", ["user", "system", "dispatcher"])
def test_move_human_transition_refusal_keeps_unconfirmed_shape(
    api_client, create_task, attach_builder_execution, initialized_db, actor
):
    """A Move to Human keeps the unconfirmed shape for a transition refusal.

    The ordinary Move to Human stops nothing, so the typed refusal comes
    straight from the transition's pending-outcome guard: the Human lane
    answers it with the unconfirmed shape and the refusal's own message as
    the reason for every actor, and the row and its activity are unchanged.
    """
    task_id, url = create_task("Move to human refused by the pending outcome")
    attach_builder_execution(
        task_id,
        "execution-current",
        pending_worker_transition={
            "status": "blocked",
            "blocked_reason": None,
            "target_assignee": "human",
            "metadata_patch": {},
            "actor": "zf-builder",
            "comment": None,
            "worker_execution_id": "execution-stale",
        },
    )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "human", "actor": actor})
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["outcome"] == "unconfirmed"
    assert "requires confirmed teardown" in body["reason"]
    assert body["status"] == "running"
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


@pytest.mark.parametrize("raw_metadata", ["null", "[]"])
def test_move_running_non_object_metadata_reports_execution_conflict(
    api_client, create_task, initialized_db, raw_metadata
):
    """Non-object metadata cannot reach a .get() on the locked row.

    A running row stored with JSON null or [] carries no worker execution
    id: the locked metadata is parsed once with the Done preflight's object
    check, so the move answers the no-current-execution 409 instead of a
    server error, and nothing about the row changes.
    """
    task_id, url = create_task("Non-object metadata move")
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = NULL, started_at = ?, metadata = ? WHERE id = ?",
            (1_800_000_000, raw_metadata, task_id),
        )
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(
        f"{url}/move",
        json={"status": "blocked", "assignee": "human", "actor": "user"},
    )
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "no current worker execution" in detail
    assert "Recover" in detail
    assert _task_snapshot(api_client, task_id, url) == before


def test_move_running_stop_refusal_returns_its_own_409(
    api_client, create_task, initialized_db, monkeypatch
):
    """A refusal from the stop before an explicit Move to Todo is a 409."""
    from dispatcher import process_manager as pm

    task_id, url = create_task("Move to todo refuses at the stop marker")
    identity = _windows_worker_identity(initialized_db)
    proc = SimpleNamespace(pid=identity["pid"])
    pm._set_active_worker_db_identity(proc, initialized_db, identity)
    monkeypatch.setitem(pm._active_workers, task_id, proc)
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = NULL, started_at = ?, metadata = ? WHERE id = ?",
            (
                1_800_000_000,
                json.dumps(
                    {
                        "worker_process_identity": identity,
                        "worker_execution_id": "execution-current",
                    }
                ),
                task_id,
            ),
        )
    marker = Mock(side_effect=OSError("marker unavailable"))
    monkeypatch.setattr(pm, "mark_deliberate_stop", marker)
    is_alive = Mock(return_value=True)
    monkeypatch.setattr(pm, "is_pid_alive", is_alive)
    terminate_group = Mock(return_value=True)
    monkeypatch.setattr(pm, "terminate_process_group", terminate_group)
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": "user"})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "stop marker" in detail
    marker.assert_called_once()
    is_alive.assert_not_called()
    terminate_group.assert_not_called()
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


def test_move_running_non_marker_stop_refusal_returns_its_own_409(
    api_client, create_task, initialized_db, monkeypatch
):
    """A non-marker refusal from the Move-to-Todo stop is a 409, not a 500."""
    from dispatcher import process_manager as pm

    task_id, url = create_task("Move to todo refused by the stop target guard")
    identity = _windows_worker_identity(initialized_db)
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = 1, started_at = ?, metadata = ? WHERE id = ?",
            (
                1_800_000_000,
                json.dumps(
                    {
                        "worker_process_identity": identity,
                        "worker_execution_id": "execution-current",
                    }
                ),
                task_id,
            ),
        )
    marker = Mock()
    monkeypatch.setattr(pm, "mark_deliberate_stop", marker)
    is_alive = Mock(return_value=True)
    monkeypatch.setattr(pm, "is_pid_alive", is_alive)
    terminate_group = Mock(return_value=True)
    monkeypatch.setattr(pm, "terminate_process_group", terminate_group)
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": "user"})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "no verified teardown target" in detail
    marker.assert_not_called()
    is_alive.assert_not_called()
    terminate_group.assert_not_called()
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


@pytest.mark.parametrize("move_actor", ["user", "system", "dispatcher"])
def test_move_running_unconfirmed_teardown_stop_refusal_returns_its_own_409(
    api_client, create_task, initialized_db, monkeypatch, move_actor
):
    """A teardown attempt the stop cannot confirm is a 409, not a 500.

    Every actor that reaches the route's own pre-transition stop on a
    running row — an operator or the automation actors — gets the typed
    refusal's own message; the row and its activity stay unchanged.
    """
    from dispatcher import process_manager as pm

    task_id, url = create_task("Move to todo stops an unconfirmable worker")
    identity = _windows_worker_identity(initialized_db)
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
            "worker_pid = 4242, started_at = ?, metadata = ? WHERE id = ?",
            (
                1_800_000_000,
                json.dumps(
                    {
                        "worker_process_identity": identity,
                        "worker_execution_id": "execution-current",
                    }
                ),
                task_id,
            ),
        )
    marker = Mock()
    monkeypatch.setattr(pm, "mark_deliberate_stop", marker)
    is_alive = Mock(return_value=True)
    monkeypatch.setattr(pm, "is_pid_alive", is_alive)
    inspect = Mock(return_value=True)
    monkeypatch.setattr(pm, "inspect_process_identity", inspect)
    group_probe = Mock(return_value=False)
    monkeypatch.setattr(pm, "_worker_process_group_gone", group_probe)
    terminate_group = Mock(return_value=False)
    monkeypatch.setattr(pm, "terminate_process_group", terminate_group)
    before = _task_snapshot(api_client, task_id, url)
    res = api_client.post(f"{url}/move", json={"status": "todo", "actor": move_actor})
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert "Could not confirm worker process-group teardown" in detail
    marker.assert_called_once()
    terminate_group.assert_called_once()
    after_task, after_activity, _ = _task_snapshot(api_client, task_id, url)
    assert (after_task, after_activity) == before[:2]


def test_move_done_semantics_human_terminal_vs_agent_awaiting_pr(
    api_client, create_task, monkeypatch, attach_builder_execution
):
    """Human moves are terminal; builder completion queues PR packaging."""
    task_id, url = create_task(
        "Done Semantics Task", status="todo", assignee="zf-builder"
    )
    move_url = f"{url}/move"

    def metadata():
        return api_client.get(url).json()["task"]["metadata"]

    rejected = api_client.post(move_url, json={"status": "done", "actor": "user"})
    assert rejected.status_code == 400
    for actor in ("zf-builder", "dispatcher"):
        rejected = api_client.post(
            move_url, json={"status": "done", "actor": actor, "no_pr": True}
        )
        assert rejected.status_code == 400
    closed = _post(api_client, move_url, status="done", actor="user", no_pr=True)
    assert closed["status"] == "done"
    assert metadata().get("awaiting_pr") is None
    assert metadata()["no_pr_decision"]["actor"] == "user"
    _post(api_client, move_url, status="todo", actor="user")
    assert metadata().get("awaiting_pr") is None
    assert "no_pr_decision" not in metadata()

    # Give the builder an owned execution before reporting completion.
    terminate = attach_builder_execution(task_id, "execution-current")
    completion = _post(
        api_client,
        move_url,
        status="done",
        actor="zf-builder",
        worker_execution_id="execution-current",
    )
    assert completion.get("ignored") is not True
    meta = metadata()
    assert meta.get("awaiting_pr") is True
    assert meta["worker_execution_id"] == "execution-current"
    assert meta["builder_completion_reported"] == "execution-current"
    assert _persisted_task(task_id)["worker_pid"] == 4242
    terminate.assert_not_called()

    requeued = _post(api_client, move_url, status="todo", actor="user")
    assert requeued["status"] == "todo"
    terminate.assert_called_once()
    assert terminate.call_args.kwargs["execution_id"] == "execution-current"
    assert _persisted_task(task_id)["worker_pid"] is None
    assert "worker_execution_id" not in metadata()
    assert "builder_completion_reported" not in metadata()
    assert "awaiting_pr" not in metadata()

    # A human close with an open PR marks it for archival until requeued.
    pr_url = "https://github.com/example/repo/pull/42"
    monkeypatch.setattr(
        "dispatcher.scheduler._read_pr_for_branch_cleanup",
        lambda url, _cwd: {"url": url, "id": "PR_42", "state": "OPEN"},
    )
    assert api_client.patch(url, json={"pr_url": pr_url}).status_code == 200
    _post(api_client, move_url, status="done", actor="user")
    meta = metadata()
    assert meta.get("close_pr") == {
        "pr_url": pr_url,
        "manual_pr_id": "PR_42",
        "branch_lease": None,
    }
    assert meta.get("awaiting_pr") is None
    _post(api_client, move_url, status="todo", actor="user")
    assert metadata().get("close_pr") is None


@pytest.mark.parametrize(
    ("reason", "assignee", "legacy_column_reason"),
    [
        ("approved", "human", None),
        ("changes-requested", "zf-reviewer", None),
        ("Human Review & Merge", "human", None),
        ("Human Review & Merge", "human", "Obsolete worker failure"),
    ],
)
def test_blocked_assignment_and_same_status_reason(
    api_client, create_task, reason, assignee, legacy_column_reason
):
    task_id, url = create_task("Review verdict", status="todo", assignee="zf-reviewer")
    move_url = f"{url}/move"
    _post(api_client, move_url, status="blocked", actor="zf-reviewer", reason=reason)
    parked = api_client.get(url).json()["task"]
    assert parked["assignee"] == assignee
    if reason != "Human Review & Merge":
        return
    assert parked["blocked_reason"] == reason

    replacement = "Updated manual reason"
    _post(api_client, move_url, status="blocked", actor="user", reason=replacement)
    parked = api_client.get(url).json()["task"]
    assert parked["assignee"] == "human"
    assert (
        parked["blocked_reason"] == parked["metadata"]["blocked_reason"] == replacement
    )
    history = _activity(parked, "blocked")
    assert [event["details"] for event in history].count(replacement) == 1

    # Force a write without replacing the reason by clearing old packaging metadata.
    _set_block_reason(
        task_id, legacy_column_reason, {**parked["metadata"], "close_pr": True}
    )
    _post(api_client, move_url, status="blocked", actor="user")
    kept = api_client.get(url).json()["task"]
    assert kept["status"] == "blocked"
    assert "close_pr" not in kept["metadata"]
    assert kept["blocked_reason"] == legacy_column_reason
    assert kept["metadata"]["blocked_reason"] == replacement
    assert kept["metadata"]["blocked_reason_type"] == "human-gate"
    assert _activity(kept, "blocked") == history


@pytest.mark.parametrize("change", ["recover", "replace-pr"])
def test_approved_review_reason_survives_pr_edits_and_recovery_keeps_history(
    api_client, create_task, monkeypatch, tmp_path, change
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    pr_url, workspace = "https://github.com/example/repo/pull/42", str(tmp_path)
    reason, key = "Reviewer approved; awaiting human merge", "review_park_cleanup"
    entry = tmp_path.stat()
    meta = {
        "blocked_reason": reason,
        "blocked_reason_type": "approved",
        "legacy_review_park_pr": {
            "pr_url": "https://github.com/example/repo/pull/44",
            "row_pr_url": pr_url,
        },
        key: {
            "owner": {
                "pr_url": pr_url,
                "workspace_path": workspace,
                "assignee": "human",
            },
            "pr_url": pr_url,
            "repo_path": str(tmp_path.parent),
            "checkout_revision": [entry.st_dev, entry.st_ino, entry.st_ctime_ns],
        },
    }
    task_id, url = create_task(
        "Approved review park",
        status="blocked",
        assignee="human",
        pr_url=pr_url,
        workspace_path=workspace,
        metadata={"blocked_reason": reason, "blocked_reason_type": "approved"},
    )
    _set_block_reason(task_id, reason, meta)
    _post(api_client, f"{url}/move", status="blocked", actor="operator", reason=reason)
    assert api_client.get(url).json()["task"]["metadata"] == meta
    if change == "replace-pr":
        history = _activity(api_client.get(url).json()["task"], "blocked")
        for payload in (
            {"title": "Parked", "pr_url": pr_url, "metadata": {"source": "operator"}},
            {"pr_url": "https://github.com/example/repo/pull/43"},
            {"pr_url": pr_url},
        ):
            response = api_client.patch(url, json=payload)
            assert response.status_code == 200, response.text
            saved = api_client.get(url).json()["task"]
            assert (saved["pr_url"], saved["blocked_reason"]) == (
                payload["pr_url"],
                reason,
            )
            if "title" in payload:
                assert saved["metadata"][key] == meta[key]
                assert (
                    saved["metadata"]["legacy_review_park_pr"]
                    == meta["legacy_review_park_pr"]
                )
                assert "terminal_pr_cleanup" not in saved["metadata"]
            else:
                assert key not in saved["metadata"]
                assert "legacy_review_park_pr" not in saved["metadata"]
                assert saved["metadata"]["terminal_pr_cleanup"] is False
            assert saved["metadata"]["source"] == "operator"
            assert saved["metadata"]["blocked_reason_type"] == "approved"
            assert _activity(saved, "blocked") == history
        assert (
            sum(
                event["action"] == "review_park_cleanup_retired"
                for event in _persisted_activity(task_id)
            )
            == 1
        )
        return

    assert _post(api_client, f"{url}/recover", actor="operator")["status"] == "todo"
    _assert_no_block_reason(api_client.get(url).json()["task"])
    recovered_meta = json.loads(_persisted_task(task_id)["metadata"])
    assert key not in recovered_meta
    assert "legacy_review_park_pr" not in recovered_meta
    assert recovered_meta["terminal_pr_cleanup"] is False
    manual_reason = "Paused for operator edits"
    _post(
        api_client,
        f"{url}/move",
        status="blocked",
        actor="operator",
        reason=manual_reason,
    )
    reblocked = api_client.get(url).json()["task"]
    assert (reblocked["status"], reblocked["assignee"]) == ("blocked", "human")
    assert (reblocked["pr_url"], reblocked["workspace_path"]) == (pr_url, workspace)
    assert (
        reblocked["blocked_reason"]
        == reblocked["metadata"]["blocked_reason"]
        == manual_reason
    )
    assert key not in reblocked["metadata"]
    assert reblocked["metadata"]["terminal_pr_cleanup"] is False
    assert [
        e["details"] for e in _persisted_activity(task_id) if e["action"] == "blocked"
    ] == [reason, reason, manual_reason]


def test_blocked_move_with_empty_reason_preserves_typed_park(api_client, create_task):
    reason = "  Stuck  "
    task_id, url = create_task(
        "Stuck task",
        status="blocked",
        assignee="human",
        metadata={"blocked_reason": reason, "blocked_reason_type": "stuck"},
    )
    parked = _persisted_task(task_id)
    metadata = json.loads(parked["metadata"])
    assert parked["blocked_reason"] == metadata["blocked_reason"] == reason
    assert metadata["blocked_reason_type"] == "stuck"
    history = _persisted_activity(task_id)
    assert [row["details"] for row in history if row["action"] == "blocked"] == [reason]

    move_url = f"{url}/move"
    for payload in ({}, {"reason": ""}):
        # Clear obsolete packaging metadata through a real same-status write.
        _set_block_reason(task_id, reason, {**metadata, "close_pr": True})
        moved = _post(
            api_client, move_url, status="blocked", actor="operator", **payload
        )
        saved = _persisted_task(task_id)
        assert moved["status"] == saved["status"] == "blocked"
        assert saved["blocked_reason"] == reason
        assert json.loads(saved["metadata"]) == metadata
        assert _persisted_activity(task_id) == history

    _post(api_client, move_url, status="blocked", actor="operator", reason=reason)
    saved = _persisted_task(task_id)
    assert saved["blocked_reason"] == reason
    assert json.loads(saved["metadata"]) == metadata
    activity = _persisted_activity(task_id)
    assert activity[: len(history)] == history
    assert [
        tuple(row) for row in activity[len(history) :] if row["action"] == "blocked"
    ] == [("blocked", "operator", reason, saved["updated_at"])]


def test_unknown_status_rejected(api_client, create_task):
    """Unknown status values are rejected by the move endpoint."""
    _, url = create_task("Status validation", status="todo")

    res = api_client.post(
        f"{url}/move", json={"status": "bogus-status", "actor": "user"}
    )
    # Rejected by model validation (422) or status validation (400)
    assert res.status_code in (400, 422)


def test_stale_agent_completion_cannot_clobber_parked_state(
    api_client, create_task, attach_builder_execution
):
    """A builder's old completion cannot reopen a review or terminal park.

    A changes-requested park only accepts completion after a new builder
    execution has taken ownership of the running task.
    """
    task_id, url = create_task(
        "Stale completion guard", status="todo", assignee="zf-reviewer"
    )

    # Parked states: approved / human-gate / stuck must all reject the zombie.
    for parked_reason in ("approved", "human-gate", "stuck"):
        park_res = api_client.post(
            f"/api/plugins/zerofactory/tasks/{task_id}/move",
            json={"status": "blocked", "actor": "zf-reviewer", "reason": parked_reason},
        )
        assert park_res.status_code == 200

        stale_res = api_client.post(
            f"/api/plugins/zerofactory/tasks/{task_id}/move",
            json={"status": "done", "actor": "zf-builder"},
        )
        assert stale_res.status_code == 200
        assert stale_res.json()["ignored"] is True
        assert stale_res.json()["status"] == "blocked"

        # State unchanged: still blocked, and the block reason survives.
        check = api_client.get(url).json()["task"]
        assert check["status"] == "blocked"
        assert check["metadata"]["blocked_reason_type"] == parked_reason

    # Changes-requested remains builder-bound, but an untracked report is rejected.
    park_res = api_client.post(
        f"{url}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "changes-requested",
        },
    )
    assert park_res.status_code == 200, park_res.text
    assert park_res.json()["status"] == "blocked"
    assert api_client.get(url).json()["task"]["metadata"]["blocked_reason_type"] == (
        "changes-requested"
    )
    stale_fix = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "zf-builder"},
    )
    assert stale_fix.json()["ignored"] is True

    # The next dispatcher-tracked builder execution can complete the fix.
    terminate = attach_builder_execution(
        task_id, "execution-fix", blocked_reason_type="changes-requested"
    )
    fix_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": "execution-fix",
        },
    )
    assert fix_res.status_code == 200
    assert "ignored" not in fix_res.json()
    assert fix_res.json()["status"] == "running"

    # Terminal 'done' is also protected: a late completion cannot resurrect it.
    terminal = _post(api_client, f"{url}/move", status="done", actor="user", no_pr=True)
    assert terminal["status"] == "done"
    terminate.assert_called_once()
    assert terminate.call_args.kwargs["execution_id"] == "execution-fix"
    assert _persisted_task(task_id)["worker_pid"] is None

    late_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": "execution-fix",
        },
    )
    assert late_res.status_code == 200
    assert late_res.json()["ignored"] is True
    assert api_client.get(url).json()["task"]["status"] == "done"


def test_late_builder_completion_rejected_after_reviewer_handoff(
    api_client, create_task
):
    """A builder report from an untracked worker cannot reclaim reviewer work."""
    _, url = create_task(
        "Reviewer handoff late completion",
        status="running",
        assignee="zf-reviewer",
        metadata={"review_round": 1},
    )

    before = api_client.get(url).json()["task"]
    response = api_client.post(
        f"{url}/move",
        json={"status": "done", "actor": "zf-builder"},
    )

    assert response.status_code == 200
    assert response.json()["ignored"] is True
    after = api_client.get(url).json()["task"]
    assert after["status"] == before["status"] == "running"
    assert after["assignee"] == before["assignee"] == "zf-reviewer"
    assert after["metadata"] == before["metadata"]
    assert any(item["action"] == "move_rejected" for item in after["activity"])


def test_agent_running_or_done_report_requires_current_worker_execution(
    api_client, create_task, monkeypatch
):
    """Only the execution currently tracked for a running assignee can report completion."""

    # No tracked execution: a workerless todo task cannot be claimed by an agent report.
    _, url = create_task(
        "Workerless completion report", status="todo", assignee="zf-builder"
    )
    response = api_client.post(
        f"{url}/move", json={"status": "running", "actor": "zf-builder"}
    )
    assert response.status_code == 200
    assert response.json()["ignored"] is True
    task = api_client.get(url).json()["task"]
    assert task["status"] == "todo"
    assert task["metadata"].get("worker_execution_id") is None
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # Matching assignee is not enough when a running row has no tracked execution.
    _, url = create_task(
        "Workerless running completion report",
        status="running",
        assignee="zf-builder",
        metadata={"review_round": 1},
    )
    original_metadata = api_client.get(url).json()["task"]["metadata"]
    response = api_client.post(
        f"{url}/move", json={"status": "done", "actor": "zf-builder"}
    )
    assert response.status_code == 200
    assert response.json()["ignored"] is True
    task = api_client.get(url).json()["task"]
    assert task["status"] == "running"
    assert task["metadata"] == original_metadata
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # Orchestrator running reports share the worker-report branch: without a
    # current execution they are rejected instead of silently acknowledged.
    task_id, url = create_task(
        "Untracked orchestrator running report",
        status="running",
        assignee="zf-orchestrator",
        metadata={"worker_failure_retries": 2},
    )
    before_row = _persisted_task(task_id)
    before_activity = _persisted_activity(task_id)
    with monkeypatch.context() as no_token:
        no_token.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
        no_token.delenv("HERMES_SESSION_ID", raising=False)
        response = api_client.post(
            f"{url}/move", json={"status": "running", "actor": "zf-orchestrator"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["ignored"] is True
    assert (
        "no matching dispatcher-tracked worker execution" in response.json()["reason"]
    )
    after_row = _persisted_task(task_id)
    assert tuple(after_row) == tuple(before_row)
    assert _persisted_activity(task_id) != before_activity
    assert _persisted_activity(task_id)[-1]["action"] == "move_rejected"

    # The same ownership probe is acknowledged without a write when the
    # orchestrator supplies its current execution ID.
    task_id, url = create_task(
        "Tracked orchestrator running report",
        status="running",
        assignee="zf-orchestrator",
    )
    _set_block_reason(
        task_id,
        None,
        {
            "worker_execution_id": "execution-orchestrator",
            "worker_failure_retries": 2,
        },
    )
    before_row = _persisted_task(task_id)
    before_activity = _persisted_activity(task_id)
    response = api_client.post(
        f"{url}/move",
        json={
            "status": "running",
            "actor": "zf-orchestrator",
            "worker_execution_id": "execution-orchestrator",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "moved"
    assert tuple(_persisted_task(task_id)) == tuple(before_row)
    assert _persisted_activity(task_id) == before_activity

    # A replacement builder has the same role but a different dispatcher execution id.
    task_id, url = create_task(
        "Replaced worker completion report",
        status="running",
        assignee="zf-builder",
    )
    _set_block_reason(task_id, None, {"worker_execution_id": "execution-new"})
    response = api_client.post(
        f"{url}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": "execution-old",
        },
    )
    assert response.json()["ignored"] is True
    task = api_client.get(url).json()["task"]
    assert task["status"] == "running"
    assert task["metadata"]["worker_execution_id"] == "execution-new"
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # A human move in the drafting lane remaps to triage, so it stays a
    # worker triage report: an untracked orchestrator's report is rejected,
    # never accepted, and the row is unchanged.
    task_id, url = create_task(
        "Untracked drafting human report",
        status="running",
        assignee="zf-orchestrator",
    )
    _set_block_reason(task_id, None, {"triage_phase": "elephant_drafting"})
    original_metadata = api_client.get(url).json()["task"]["metadata"]
    response = api_client.post(
        f"{url}/move", json={"status": "human", "actor": "zf-orchestrator"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ignored"] is True
    assert "Worker triage report ignored" in body["reason"]
    task = api_client.get(url).json()["task"]
    assert task["status"] == "running"
    assert task["metadata"] == original_metadata
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # The explicit triage report on the same row is rejected the same way.
    response = api_client.post(
        f"{url}/move", json={"status": "triage", "actor": "zf-orchestrator"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["ignored"] is True

    # With the current execution attached, both the Human alias and explicit
    # triage use the effective target and assignee for token resolution and
    # record the same pending worker transition.
    for status in ("human", "triage"):
        task_id, url = create_task(
            f"Tracked drafting {status} report",
            status="running",
            assignee="zf-orchestrator",
        )
        metadata = {
            "triage_phase": "elephant_drafting",
            "worker_execution_id": "execution-current",
            "worker_pid": 4242,
            "worker_process_identity": {"pid": 4242},
        }
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, started_at = ?, metadata = ? "
                "WHERE id = ?",
                (4242, 1_800_000_000, json.dumps(metadata), task_id),
            )
        payload = {
            "status": status,
            "actor": "zf-orchestrator",
            "worker_execution_id": "execution-current",
        }
        if status == "triage":
            payload["assignee"] = "human"
        response = api_client.post(f"{url}/move", json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["outcome"] == "pending"
        assert body["pending_transition"] is True
        task = api_client.get(url).json()["task"]
        assert task["status"] == "running"
        assert task["metadata"]["pending_worker_transition"]["status"] == "triage"
        assert (
            task["metadata"]["pending_worker_transition"]["target_assignee"] == "human"
        )


def test_recovered_reviewer_marker_clears_when_task_ownership_changes(
    api_client, create_task
):
    _, url = create_task(
        "Recovered reviewer ownership change",
        status="todo",
        assignee="zf-reviewer",
        metadata={"reviewer_orphan_recovered": True},
    )
    _post(api_client, f"{url}/move", status="todo", assignee="zf-builder", actor="user")
    task = api_client.get(url).json()["task"]
    assert task["assignee"] == "zf-builder"
    assert "reviewer_orphan_recovered" not in task["metadata"]


def test_triage_task_split_multi_repo(api_client: TestClient):
    """Verify decomposing a multi-repo triage task into separate todo tasks per repo."""
    # 1. Create a multi-repo board with frontend and backend
    board_res = api_client.post(
        "/api/plugins/zerofactory/boards",
        json={
            "slug": "split-test-board",
            "description": "Multi-repo Split Board",
            "repositories": [
                {
                    "repo_alias": "frontend",
                    "git_url": "https://github.com/org/front.git",
                },
                {"repo_alias": "backend", "git_url": "https://github.com/org/back.git"},
            ],
        },
    )
    assert board_res.status_code == 200
    board_slug = board_res.json()["slug"]

    # 2. Create a triage task targeting both repositories
    parent_id = _post(
        api_client,
        TASKS_URL,
        title="[Triage] [Bug] Session token serialization mismatch",
        description="Token signature mismatch across gateway and service",
        board_slug=board_slug,
        status="triage",
        priority="P0",
        target_repos=["frontend", "backend"],
    )["id"]
    url = f"{TASKS_URL}/{parent_id}"
    detail_res = api_client.get(url)
    assert detail_res.status_code == 200
    parent_task = detail_res.json()["task"]
    assert parent_task["status"] == "triage"
    assert parent_task.get("target_repos") == ["frontend", "backend"]
    _set_human_gate(parent_id, "Old split gate", **parent_task["metadata"])

    # 3. Call split endpoint
    split_data = _post(api_client, f"{url}/split")
    assert split_data["ok"] is True
    assert split_data["parent_task_id"] == parent_id
    created = split_data["created_tasks"]
    assert len(created) == 2
    assert {(c["repo_alias"], c["status"], c["assignee"]) for c in created} == {
        ("frontend", "todo", "zf-builder"),
        ("backend", "todo", "zf-builder"),
    }

    # 4. Verify parent task moved to done and has task_links and summary comments
    parent_after = api_client.get(url).json()["task"]
    assert parent_after["status"] == "done"
    assert parent_after["assignee"] == "zf-orchestrator"
    _assert_no_block_reason(parent_after)
    children = parent_after.get("children", [])
    assert len(children) == 2
    assert all(c["link_type"] == "relates_to" for c in children)
    comments = parent_after.get("comments", [])
    assert any("Triage Decomposition Complete" in c["body"] for c in comments)


def test_move_task_preserves_title_without_mutating(api_client, create_task):
    """Moving a task from triage to todo/running preserves the title intact as-is."""
    raw_title = "[Triage] [Bug] Invalid name in npm comman in readme.md"
    _, url = create_task(raw_title, status="triage", assignee="zf-orchestrator")

    # Orchestrator promotes single-repo task to todo
    _post(
        api_client,
        f"{url}/move",
        status="todo",
        assignee="zf-builder",
        actor="zf-orchestrator",
    )

    task = api_client.get(url).json()["task"]
    assert task["status"] == "todo"
    assert task["assignee"] == "zf-builder"
    assert task["title"] == raw_title


def test_4_column_move_human_and_stage_derivation(api_client, create_task):
    """Verify 4-column UI drop ('human' / 'todo'), stage derivation, and assignee auto-normalization."""
    _, url = create_task("Stage Derivation Test", status="triage")
    move_url = f"{url}/move"

    t0 = api_client.get(url).json()["task"]
    assert t0["assignee"] == "human"
    assert t0["stage"] == "triage"
    assert t0["ui_column"] == "human"

    # Move from triage(human) -> todo without assignee auto-assigns zf-builder
    _post(api_client, move_url, status="todo", actor="user")
    t1 = api_client.get(url).json()["task"]
    assert t1["status"] == "todo"
    assert t1["assignee"] == "zf-builder"
    assert t1["stage"] == "building"
    assert t1["ui_column"] == "todo"

    # Drop onto 'human' column from todo maps to blocked(human)
    _post(api_client, move_url, status="human", actor="user")
    t2 = api_client.get(url).json()["task"]
    assert t2["status"] == "blocked"
    assert t2["assignee"] == "human"
    assert t2["stage"] == "blocked"
    assert t2["ui_column"] == "human"

    # Drop from blocked(human) back onto 'todo' auto-assigns zf-builder
    _post(api_client, move_url, status="todo", actor="user")
    t3 = api_client.get(url).json()["task"]
    assert t3["status"] == "todo"
    assert t3["assignee"] == "zf-builder"
    assert t3["stage"] == "building"
    assert t3["ui_column"] == "todo"


def test_late_report_from_earlier_stage_cannot_pull_rerouted_task_back(
    api_client, create_task
):
    """Regression (zf-jae-035201b6): a task re-routed builder -> reviewer was pulled
    back to running/packaging by the builder whose terminate had been skipped, and
    later gated a second time by a reviewer that outlived its own re-route. A `done`
    or reviewer `blocked` report from the profile that no longer owns the task is
    stale and changes nothing."""
    _, url = create_task(
        "Stale stage report guard", status="todo", assignee="zf-builder"
    )
    move_url = f"{url}/move"

    # builder's stage: a reviewer's block belongs to a later stage
    late_block = _post(
        api_client,
        move_url,
        status="blocked",
        actor="zf-reviewer",
        reason="changes-requested",
    )
    assert late_block["ignored"] is True
    assert late_block["status"] == "todo"

    # handed to the reviewer: the builder's late completion is stale
    _post(api_client, move_url, status="todo", assignee="zf-reviewer", actor="user")
    late_done = _post(api_client, move_url, status="done", actor="zf-builder")
    assert late_done["ignored"] is True
    assert late_done["status"] == "todo"

    detail = api_client.get(url).json()["task"]
    assert detail["status"] == "todo"
    assert detail["assignee"] == "zf-reviewer"
    assert "awaiting_pr" not in str(detail.get("metadata"))

    # the owner's own report still applies
    own = _post(
        api_client,
        move_url,
        status="blocked",
        actor="zf-reviewer",
        reason="changes-requested",
    )
    assert not own.get("ignored")
    assert own["status"] == "blocked"
    own_detail = api_client.get(url).json()["task"]
    # the handler parks it; routing to the builder is the dispatcher's job
    assert own_detail["assignee"] == "zf-reviewer"
