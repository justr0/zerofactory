"""Revived worker sessions must not report to the board or hand the task off.

A background-process notification can resume an ended session with a fresh turn
budget after the dispatcher already retired its dispatch: the turn-cap exit was
booked as ``worker_failed`` (and a retry or newer dispatch took over), yet
nothing stopped the revived session from acting on the task. The board must
refuse every report carrying a retired execution id, so a revival can never
record a second verdict or handoff (zf-jz-4e962cf8, PR #156 incident).
"""

import json
import os
import subprocess
import uuid
from unittest.mock import MagicMock, patch

import pytest

import dispatcher
import dispatcher.process_manager as process_manager
from dashboard.db import get_db_conn
from dispatcher.config import _active_workers
from dispatcher.reaper import reap_active_workers

TASKS_URL = "/api/plugins/zerofactory/tasks"


@pytest.fixture
def create_task(api_client, default_board):
    def create(title, **fields):
        task_id = _post(
            api_client, TASKS_URL, title=title, board_slug=default_board, **fields
        )["id"]
        return task_id, f"{TASKS_URL}/{task_id}"

    return create


def _post(api_client, url, **payload):
    response = api_client.post(url, json=payload or None)
    assert response.status_code == 200, response.text
    return response.json()


def _persisted_task(task_id):
    with get_db_conn() as conn:
        return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def _persisted_activity(task_id):
    with get_db_conn() as conn:
        return conn.execute(
            "SELECT action, actor, details FROM task_activity WHERE task_id = ? "
            "ORDER BY id",
            (task_id,),
        ).fetchall()


def _task_comments(task_id):
    with get_db_conn() as conn:
        return [
            row["body"]
            for row in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        ]


def _worker_identity(pid: int) -> dict:
    namespace = process_manager._pid_namespace_identity(os.getpid()) or (1, 2)
    return {
        "version": process_manager._WORKER_IDENTITY_VERSION,
        "db_path": str(process_manager._effective_marker_db_path(None)),
        "pid": pid,
        "pgid": pid,
        "start_time": 1,
        "boot_id": process_manager._kernel_boot_id() or "test-boot",
        "token": uuid.uuid4().hex,
        "pid_namespace": list(namespace),
    }


def _attach_worker(
    task_id, execution_id, pid=7171, extra_metadata=None, *, assignee="zf-reviewer"
):
    """Persist a running task owned by ``execution_id`` with a worker."""
    identity = _worker_identity(pid)
    metadata = {
        "worker_execution_id": execution_id,
        "worker_pid": pid,
        "worker_process_identity": identity,
        **(extra_metadata or {}),
    }
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = ?, "
            "worker_pid = ?, started_at = ?, metadata = ? WHERE id = ?",
            (assignee, pid, 1_800_000_000, json.dumps(metadata), task_id),
        )
    return identity


@pytest.fixture
def _synthetic_pid_namespace(monkeypatch):
    """Make fake worker PIDs testable as absent in the current procfs view."""
    namespace = process_manager._pid_namespace_identity(os.getpid()) or (1, 2)
    monkeypatch.setattr(
        process_manager, "_pid_namespace_identity", lambda _pid: namespace
    )
    monkeypatch.setattr(
        dispatcher, "terminate_worker_process", lambda *_args, **_kwargs: True
    )


@pytest.fixture
def _clean_worker_registry():
    with patch.dict(_active_workers, clear=True):
        yield


def _reap_cap_exit(task_id, identity, pid=7171):
    """Let the real reaper book a worker exit as a worker_failed retry."""
    mock_proc = MagicMock()
    mock_proc.pid = pid
    mock_proc.poll.return_value = 1
    _active_workers[task_id] = mock_proc
    process_manager._set_active_worker_db_identity(mock_proc, None, identity)
    with get_db_conn() as conn, conn:
        return reap_active_workers(conn.cursor(), now=9_000)


def test_revived_reviewer_after_worker_failed_cannot_report(
    api_client, create_task, _synthetic_pid_namespace, _clean_worker_registry
):
    """A session revived after its turn-cap exit was booked as worker_failed
    finds its dispatch retired. The prompt's pre-write instruction is the gate
    that stops it before any GitHub or board write; this test characterizes the
    board refusal that instruction relies on."""
    task_id, url = create_task("Review reaped at the turn cap")
    identity = _attach_worker(task_id, "exec-cap-1")

    assert _reap_cap_exit(task_id, identity) == 1
    row = _persisted_task(task_id)
    assert row["status"] == "todo"
    meta = json.loads(row["metadata"])
    assert meta["worker_failure_retries"] == 1
    assert "worker_failed" in [a["action"] for a in _persisted_activity(task_id)]

    # The revived session probes the board exactly as the injected guard tells
    # it to before its first GitHub write: the retired execution id is refused
    # (the task is no longer running under that dispatch), so it must stop.
    probe = _post(
        api_client,
        f"{url}/move",
        status="running",
        actor="zf-reviewer",
        worker_execution_id="exec-cap-1",
    )
    assert probe["ignored"] is True
    assert "no matching dispatcher-tracked worker execution" in probe["reason"]

    row = _persisted_task(task_id)
    assert row["status"] == "todo"
    meta = json.loads(row["metadata"])
    assert meta["worker_failure_retries"] == 1
    assert not any("changes-requested" in body for body in _task_comments(task_id))
    assert "move" not in [a["action"] for a in _persisted_activity(task_id)]


def test_revived_reviewer_cannot_report_while_newer_dispatch_runs(
    api_client, create_task
):
    """With a newer dispatch tracked on the running task, the revived session's
    probe and verdict are refused and the board records no second handoff."""
    task_id, url = create_task("Review superseded by attempt 3")
    _attach_worker(task_id, "exec-attempt-3")

    probe = _post(
        api_client,
        f"{url}/move",
        status="running",
        actor="zf-reviewer",
        worker_execution_id="exec-attempt-2",
    )
    assert probe["ignored"] is True
    assert "no matching dispatcher-tracked worker execution" in probe["reason"]

    # Positive control: the tracked dispatch is accepted by the same probe,
    # which acknowledges ownership without rewriting the row.
    tracked = _post(
        api_client,
        f"{url}/move",
        status="running",
        actor="zf-reviewer",
        worker_execution_id="exec-attempt-3",
    )
    assert tracked.get("ignored") is not True
    assert tracked.get("outcome") == "moved"

    verdict = _post(
        api_client,
        f"{url}/move",
        status="blocked",
        actor="zf-reviewer",
        reason="changes-requested",
        worker_execution_id="exec-attempt-2",
    )
    assert verdict["ignored"] is True
    assert (
        "Worker block report ignored: no matching dispatcher-tracked worker execution"
        in verdict["reason"]
    )

    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"]) == ("running", "zf-reviewer")
    meta = json.loads(row["metadata"])
    assert meta.get("blocked_reason_type") != "changes-requested"
    assert not any("changes-requested" in body for body in _task_comments(task_id))
    assert "move" not in [a["action"] for a in _persisted_activity(task_id)]


def test_tracked_reviewer_probe_preserves_task_metadata(api_client, create_task):
    """An accepted same-status running report from the tracked dispatch is a
    pure ownership acknowledgement: it must not rewrite the row, so the live
    reviewer's failure budget and packaging state survive the probe."""
    task_id, url = create_task("Probe is a pure ownership acknowledgement")
    _attach_worker(
        task_id,
        "exec-attempt-3",
        extra_metadata={
            "worker_failure_retries": 2,
            "last_worker_failure": {
                "retcode": 0,
                "failed_at": 1_800_000_000,
                "reason": "agent.max_turns",
            },
            "awaiting_pr": True,
            "reviewer_orphan_recovered": True,
        },
    )
    before = _persisted_task(task_id)
    actions_before = [a["action"] for a in _persisted_activity(task_id)]

    probe = _post(
        api_client,
        f"{url}/move",
        status="running",
        actor="zf-reviewer",
        worker_execution_id="exec-attempt-3",
    )

    assert probe["ok"] is True
    assert probe["outcome"] == "moved"
    assert probe.get("ignored") is not True
    after = _persisted_task(task_id)
    # No fresh-start rewrite: the row, metadata included, is untouched.
    assert tuple(after) == tuple(before)
    meta = json.loads(after["metadata"])
    assert meta["worker_failure_retries"] == 2
    assert meta["last_worker_failure"]["reason"] == "agent.max_turns"
    assert meta["awaiting_pr"] is True
    assert meta["worker_execution_id"] == "exec-attempt-3"
    assert [a["action"] for a in _persisted_activity(task_id)] == actions_before


def test_accepted_probe_does_not_reset_the_cap_exit_budget(
    api_client, create_task, _synthetic_pid_namespace, _clean_worker_registry
):
    """After an accepted probe, a third consecutive cap exit must still book
    3/3 and route the task to recovery, not restart the reviewer's budget."""
    task_id, url = create_task("Probe keeps the 3-strike budget intact")
    identity = _attach_worker(
        task_id,
        "exec-attempt-3",
        extra_metadata={
            "worker_failure_retries": 2,
            "last_worker_failure": {
                "retcode": 0,
                "failed_at": 1_800_000_000,
                "reason": "agent.max_turns",
            },
        },
    )
    probe = _post(
        api_client,
        f"{url}/move",
        status="running",
        actor="zf-reviewer",
        worker_execution_id="exec-attempt-3",
    )
    assert probe.get("ignored") is not True

    assert _reap_cap_exit(task_id, identity) == 1

    row = _persisted_task(task_id)
    meta = json.loads(row["metadata"])
    assert meta["worker_failure_retries"] == 3
    assert (row["status"], row["assignee"]) == ("todo", "zf-orchestrator")
    assert meta["triage_phase"] == "recovery"
    assert "worker_failed_permanently" in [
        a["action"] for a in _persisted_activity(task_id)
    ]


@pytest.mark.parametrize(
    "exit_codes", [(1, 0), (1, 2, 3)], ids=["clean-reap", "exhausted-retries"]
)
def test_builder_completion_report_preserves_retry_budget_until_reap(
    api_client,
    create_task,
    initialized_db,
    monkeypatch,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    exit_codes,
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    monkeypatch.setenv("ZEROFACTORY_MAX_WORKER_RETRIES", "3")
    task_id, url = create_task("Builder retries after reporting Done", status="todo")
    execution_ids = set()

    def spawn(task_id, *_args, metadata, db_path, **_kwargs):
        proc = MagicMock()
        proc.pid = 700_000 + len(execution_ids)
        proc.poll.return_value = None
        proc._zerofactory_worker_execution_id = json.loads(metadata)[
            "worker_execution_id"
        ]
        assert process_manager._register_active_worker(
            task_id, proc, db_path, identity=_worker_identity(proc.pid)
        )
        return proc.pid, None

    monkeypatch.setattr(dispatcher, "spawn_agent_worker", spawn)
    previous_failure = None
    for attempt, retcode in enumerate(exit_codes, 1):
        cycle = dispatcher.run_dispatch_cycle(db_path=initialized_db)
        assert cycle["ok"] and cycle["dispatched"] == 1, cycle
        row = _persisted_task(task_id)
        assert (row["status"], row["assignee"]) == ("running", "zf-builder")
        proc = _active_workers[task_id]
        assert row["worker_pid"] == proc.pid
        metadata = json.loads(row["metadata"])
        execution_id = metadata["worker_execution_id"]
        assert execution_id and execution_id not in execution_ids
        execution_ids.add(execution_id)

        if previous_failure is not None:
            report = _post(
                api_client,
                f"{url}/move",
                status="done",
                actor="zf-builder",
                worker_execution_id=execution_id,
            )
            assert report["outcome"] == "moved" and report.get("ignored") is not True
            row = _persisted_task(task_id)
            assert row["status"] == "running"
            metadata = json.loads(row["metadata"])
            assert metadata["awaiting_pr"] is True
            assert metadata["builder_completion_reported"] == execution_id
            assert metadata["worker_failure_retries"] == attempt - 1
            assert metadata["last_worker_failure"] == previous_failure

        proc.poll.return_value = retcode
        now = row["started_at"] + 1
        callbacks = []
        with get_db_conn() as conn:
            reaped = reap_active_workers(
                conn.cursor(), now, post_commit_callbacks=callbacks
            )
            assert reaped == 1
            conn.commit()
            for callback in callbacks:
                callback()

        row = _persisted_task(task_id)
        metadata = json.loads(row["metadata"])
        activity = _persisted_activity(task_id)[-1]
        assert row["worker_pid"] is None
        if retcode == 0:
            assert (row["status"], row["assignee"]) == ("running", "zf-builder")
            assert metadata["awaiting_pr"] is True
            assert "worker_failure_retries" not in metadata
            assert "last_worker_failure" not in metadata
            assert activity["action"] == "worker_done"
        else:
            assert metadata["worker_failure_retries"] == attempt
            previous_failure = {"retcode": retcode, "failed_at": now}
            assert metadata["last_worker_failure"] == previous_failure
            assert not metadata.get("awaiting_pr")
            if attempt < 3:
                assert (row["status"], row["assignee"]) == ("todo", "zf-builder")
                assert activity["action"] == "worker_failed"
                assert f"attempt {attempt}/3" in activity["details"]
            else:
                assert (row["status"], row["assignee"]) == ("todo", "zf-orchestrator")
                assert metadata["triage_phase"] == "recovery"
                assert activity["action"] == "worker_failed_permanently"
                assert "3/3 retries exceeded" in activity["details"]


@pytest.mark.parametrize("retcode", [0, 1], ids=["clean-exit", "nonzero-exit"])
def test_pending_builder_verdict_packages_only_after_clean_exit(
    api_client,
    initialized_db,
    git_repo,
    tmp_path,
    monkeypatch,
    _synthetic_pid_namespace,
    _clean_worker_registry,
    retcode,
):
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    workspace_root = tmp_path / "workspaces"
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(workspace_root))
    board_slug = _post(
        api_client,
        "/api/plugins/zerofactory/boards",
        slug="local-test",
        git_url=str(git_repo),
    )["slug"]
    task_id = _post(
        api_client, TASKS_URL, title="Builder pending verdict", board_slug=board_slug
    )["id"]
    workspace = workspace_root / board_slug / "worktrees" / task_id / git_repo.name
    workspace.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(workspace)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET workspace_path = ? WHERE id = ?",
            (str(workspace), task_id),
        )

    execution_id = "builder-retry"
    old_failure = {"retcode": 17, "failed_at": 1_799_999_900}
    identity = _attach_worker(
        task_id,
        execution_id,
        assignee="zf-builder",
        extra_metadata={
            "worker_failure_retries": 2,
            "last_worker_failure": old_failure,
        },
    )
    proc = MagicMock(pid=identity["pid"])
    proc.poll.return_value = None
    proc._zerofactory_worker_execution_id = execution_id
    assert process_manager._register_active_worker(
        task_id, proc, initialized_db, identity=identity
    )

    move_url = f"{TASKS_URL}/{task_id}/move"
    report = {"actor": "zf-builder", "worker_execution_id": execution_id}
    assert _post(api_client, move_url, status="done", **report)["outcome"] == "moved"
    verdict = _post(
        api_client, move_url, status="blocked", reason="changes-requested", **report
    )
    assert (verdict["status"], verdict["outcome"]) == ("running", "pending")
    pending_meta = json.loads(_persisted_task(task_id)["metadata"])
    assert pending_meta["builder_completion_reported"] == execution_id
    assert pending_meta["awaiting_pr"] is True
    assert pending_meta["worker_failure_retries"] == 2
    assert pending_meta["last_worker_failure"] == old_failure

    proc.poll.return_value = retcode
    cycle = dispatcher.run_dispatch_cycle(db_path=initialized_db)
    assert cycle["ok"] and cycle["reaped"] == 1, cycle
    row = _persisted_task(task_id)
    assert (row["status"], row["assignee"], row["blocked_reason"]) == (
        "blocked",
        "zf-builder",
        "changes-requested",
    )
    assert row["worker_pid"] is None and not row["pr_url"]
    meta = json.loads(row["metadata"])
    assert "pending_worker_transition" not in meta
    assert meta["blocked_reason_type"] == "changes-requested"
    if retcode == 0:
        assert "worker_failure_retries" not in meta
        assert "last_worker_failure" not in meta
    else:
        assert meta["worker_failure_retries"] == 2
        assert meta["last_worker_failure"] == old_failure

    # Run real packaging up to the local precommit subprocess, then stop before push.
    precommit = MagicMock(return_value=(False, "test stops before push", 1))
    monkeypatch.setattr(dispatcher, "run_deterministic_precommit", precommit)
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT")
    cycle = dispatcher.run_dispatch_cycle(db_path=initialized_db)
    assert cycle["ok"] and not cycle.get("skipped"), cycle
    if retcode == 0:
        precommit.assert_called_once_with(workspace.resolve(), target_branch="main")
    else:
        precommit.assert_not_called()
