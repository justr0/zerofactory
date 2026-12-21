"""Unit tests for dashboard dispatcher start/stop and setup status routes."""

from __future__ import annotations

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_client() -> TestClient:
    from dashboard.plugin_api import router

    app = FastAPI()
    app.include_router(router, prefix="/api/plugins/zerofactory")
    return TestClient(app)


@pytest.fixture
def dispatch_setup(tmp_path, monkeypatch):
    import profile_manager
    from dispatcher import scheduler

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "zf.db"))
    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    monkeypatch.setattr(scheduler, "is_worker_or_child_process", lambda: False)


def test_dispatch_start_rejects_when_profiles_missing(dispatch_setup):
    resp = _make_client().post("/api/plugins/zerofactory/dispatch/start")
    assert resp.status_code == 400
    assert "hermes zerofactory setup" in resp.json()["detail"]


def test_dispatch_start_and_stop_lifecycle(dispatch_setup, monkeypatch):
    import profile_manager
    from dashboard.routes import cron as cron_routes
    from dispatcher import scheduler as sched

    monkeypatch.setattr(cron_routes, "ensure_builtin_cron_jobs", lambda: None)
    monkeypatch.setattr(sched, "run_dispatch_cycle", lambda *a, **kw: {"ok": True})

    profile_manager.ensure_zf_profiles()

    client = _make_client()

    def assert_dispatcher_status(running):
        status = client.get("/api/plugins/zerofactory/setup/status").json()
        assert status["dispatcher_running"] is running
        assert status["dispatcher_in_process"] is running

    try:
        assert_dispatcher_status(False)

        # Start from UI endpoint
        start_resp = client.post("/api/plugins/zerofactory/dispatch/start")
        assert start_resp.status_code == 200
        start_data = start_resp.json()
        assert start_data["ok"] is True
        assert start_data["started"] is True
        assert start_data["dispatcher_running"] is True
        assert start_data["dispatcher_in_process"] is True

        assert_dispatcher_status(True)

        # Second start is idempotent
        start_again = client.post("/api/plugins/zerofactory/dispatch/start").json()
        assert start_again["ok"] is True
        assert start_again["started"] is False

        # Stop from UI endpoint
        stop_resp = client.post("/api/plugins/zerofactory/dispatch/stop")
        assert stop_resp.status_code == 200
        stop_data = stop_resp.json()
        assert stop_data["ok"] is True
        assert stop_data["stopped"] is True
        assert stop_data["dispatcher_running"] is False

        assert_dispatcher_status(False)
    finally:
        sched.stop_background_dispatcher()


def test_fenced_recovery_and_retry_preserve_existing_operator_hold(
    api_client, initialized_db, tmp_path
):
    import json
    import sqlite3
    from contextlib import closing

    from dispatcher import legacy_checkout_fence

    task_id = "zf-fenced-hold"
    url = f"/api/plugins/zerofactory/tasks/{task_id}"
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    metadata = json.dumps(
        {"operator_pr_hold": True, "blocked_reason_type": "human-gate"}
    )
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (id, title, status, assignee, workspace_path, "
            "metadata, blocked_reason, created_at, updated_at) "
            "VALUES (?, 'Held checkout', 'blocked', 'human', ?, ?, 'Owner hold', 1, 1)",
            (task_id, str(workspace), metadata),
        )
    (tmp_path / "hermes").mkdir(exist_ok=True)
    legacy_checkout_fence.activate()

    before = api_client.get(url)
    assert before.status_code == 200, before.text
    for route, body in (
        ("recover", {"actor": "human"}),
        ("move", {"status": "todo", "actor": "human"}),
    ):
        refused = api_client.post(f"{url}/{route}", json=body)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == legacy_checkout_fence.REFUSAL
    after = api_client.get(url)
    assert after.status_code == 200, after.text
    assert after.json() == before.json()


@pytest.mark.parametrize(
    "case",
    [
        "current",
        "wrong-token",
        "missing-token",
        "omitted-actor",
        "other-profile",
        "unbound-legacy",
        "foreign-pr",
        "foreign-repository",
        "already-todo",
        "reassigned",
        "redirect",
        "pending-verdict",
        "operator-hold",
        "requeue",
        "concurrent-replacement",
    ],
)
def test_fenced_native_reviewer_running_probe(
    api_client, default_board, tmp_path, monkeypatch, case
):
    import json
    import uuid
    from contextlib import contextmanager

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks
    from dispatcher import legacy_checkout_fence, native_lane

    task_id = "native-review"
    branch = f"task/{task_id}"
    repository = "example/native-review"
    pr_url = f"https://github.com/{repository}/pull/42"
    execution_id = uuid.uuid4().hex
    metadata = {
        "worker_execution_id": execution_id,
        "worker_failure_retries": 2,
        "last_worker_failure": "earlier dispatch ended",
    }
    if case == "pending-verdict":
        metadata["pending_worker_transition"] = {"worker_execution_id": execution_id}
    if case == "operator-hold":
        metadata["operator_pr_hold"] = True

    with get_db_conn() as conn, conn:
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, target_branch, "
            "created_at, updated_at) VALUES (?, 'review', ?, 'main', 1, 1)",
            (default_board, f"https://github.com/{repository}.git"),
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, repo_alias, "
            "branch_name, pr_url, created_at, updated_at) "
            "VALUES (?, ?, 'Review publication', 'todo', 'zf-reviewer', 'review', ?, ?, 1, 1)",
            (task_id, default_board, branch, pr_url),
        )
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, drained, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'test', 1, '[]', '[]', 'packaged', 1, 1)",
            (
                task_id,
                default_board,
                str(tmp_path / "sandbox"),
                str(tmp_path / "state"),
                str(tmp_path / "cgroup"),
            ),
        )
        job = conn.execute(
            "SELECT * FROM native_jobs WHERE task_id = ?", (task_id,)
        ).fetchone()
        native_lane._archive_native_job(conn, job, 3, "packaged")
        conn.execute(
            "INSERT INTO native_publication_receipts (task_id, board_slug, repo_alias, "
            "repository, target_branch, task_branch, base_sha, head_sha, artifact_sha256, pr_url) "
            "VALUES (?, ?, 'review', ?, 'main', ?, ?, ?, ?, ?)",
            (
                task_id,
                default_board,
                repository,
                branch,
                "a" * 40,
                "b" * 40,
                "c" * 64,
                pr_url,
            ),
        )

        if case == "unbound-legacy":
            # A copied PR URL and matching token do not transfer the receipt.
            task_id = "legacy-review"
            conn.execute(
                "INSERT INTO tasks (id, board_slug, title, status, assignee, repo_alias, "
                "branch_name, pr_url, created_at, updated_at) "
                "VALUES (?, ?, 'Legacy review', 'running', 'zf-reviewer', 'review', ?, ?, 1, 1)",
                (task_id, default_board, f"task/{task_id}", pr_url),
            )
        conn.execute(
            "UPDATE tasks SET status = ?, assignee = ?, pr_url = ?, metadata = ?, "
            "worker_pid = 4242, started_at = 2 WHERE id = ?",
            (
                "todo" if case == "already-todo" else "running",
                "zf-builder" if case == "reassigned" else "zf-reviewer",
                pr_url.replace("/42", "/43") if case == "foreign-pr" else pr_url,
                json.dumps(metadata),
                task_id,
            ),
        )
        if case == "foreign-repository":
            conn.execute(
                "UPDATE board_repositories SET git_url = 'https://github.com/other/repo.git' "
                "WHERE board_slug = ? AND repo_alias = 'review'",
                (default_board,),
            )

    (tmp_path / "hermes").mkdir(exist_ok=True)
    fence = legacy_checkout_fence.activate()

    def snapshot():
        with get_db_conn() as conn:
            return tuple(
                conn.execute(f"SELECT * FROM {table}").fetchall()
                for table in (
                    "tasks",
                    "task_activity",
                    "task_comments",
                    "native_publications",
                )
            )

    before = snapshot()

    def unexpected(*args, **kwargs):
        pytest.fail("An ownership probe must not call a mutation or dispatch hook")

    for hook in ("transition_task", "log_activity", "_trigger_async_dispatch"):
        monkeypatch.setattr(tasks, hook, unexpected)

    # CLI payload of `move <task> running --actor zf-reviewer --execution-id ...`.
    payload = {
        "status": "running",
        "actor": "zf-reviewer",
        "worker_execution_id": execution_id,
        "assignee": None,
        "reason": None,
        "no_pr": False,
    }
    if case == "wrong-token":
        payload["worker_execution_id"] = uuid.uuid4().hex
    elif case == "missing-token":
        del payload["worker_execution_id"]
        monkeypatch.setenv("ZEROFACTORY_WORKER_EXECUTION_ID", execution_id)
    elif case == "omitted-actor":
        del payload["actor"]
        monkeypatch.setenv("HERMES_PROFILE", "zf-reviewer")
    elif case == "other-profile":
        monkeypatch.setenv("HERMES_PROFILE", "zf-builder")
    elif case == "redirect":
        payload["assignee"] = "zf-builder"
    elif case == "requeue":
        payload["status"] = "todo"
    elif case == "concurrent-replacement":
        # Another writer wins immediately before the route acquires its lock.
        # The old request must not succeed on an earlier snapshot.
        replacement = json.dumps(metadata | {"worker_execution_id": uuid.uuid4().hex})

        @contextmanager
        def interleaved_connection():
            def before_lock(sql):
                if sql == "BEGIN IMMEDIATE":
                    with get_db_conn() as writer, writer:
                        writer.execute(
                            "UPDATE tasks SET metadata = ? WHERE id = ?",
                            (replacement, task_id),
                        )

            with get_db_conn() as conn:
                conn.set_trace_callback(before_lock)
                yield conn

        monkeypatch.setattr(tasks, "get_db_conn", interleaved_connection)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move", json=payload
    )
    if case == "current":
        assert response.status_code == 200, response.text
        assert response.json() == {
            "ok": True,
            "id": task_id,
            "status": "running",
            "prev_status": "running",
            "reason": None,
            "outcome": "moved",
        }
    else:
        assert response.status_code == 409, response.text

    if case == "concurrent-replacement":
        after = snapshot()
        assert after[1:] == before[1:]
        assert [dict(row) for row in after[0]] == [
            dict(row) | {"metadata": replacement} for row in before[0]
        ]
    else:
        assert snapshot() == before
    assert not tuple(fence.iterdir())


@pytest.mark.parametrize("winner", ["receipt", "recover", "reassign"])
def test_gate_rejection_and_public_task_ownership_are_ordered(
    api_client, initialized_db, tmp_path, monkeypatch, winner
):
    import json
    import sqlite3
    from contextlib import closing

    import dispatcher
    from dispatcher.worktree import _handle_precommit_failure

    task_id = "zf-gate-receipt"
    base = "/api/plugins/zerofactory"
    task_url = f"{base}/tasks/{task_id}"
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    original = {"awaiting_pr": True}
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at) "
            "VALUES ('gate-receipt', 'Gate receipt board', 1, 1)"
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, "
            "workspace_path, workspace_kind, metadata, created_at, updated_at) "
            "VALUES (?, 'gate-receipt', 'Gate rejection', 'running', 'zf-builder', "
            "?, 'dir', ?, 1, 1)",
            (task_id, str(workspace), json.dumps(original)),
        )

    def stop(*args, **kwargs):
        if winner == "recover":
            response = api_client.post(f"{task_url}/recover", json={"actor": "human"})
            assert response.status_code == 200, response.text
        elif winner == "reassign":
            response = api_client.patch(task_url, json={"assignee": "zf-reviewer"})
            assert response.status_code == 200, response.text
        return False

    monkeypatch.setattr(dispatcher, "stop_task_worker", stop)
    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        _handle_precommit_failure(
            conn.cursor(),
            task_id,
            str(workspace),
            "new gate failure",
            2,
            expected_row=row,
            db_path=initialized_db,
        )

        def stored():
            return conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()

        current = stored()
        metadata = json.loads(current["metadata"])
        if winner != "receipt":
            if winner == "recover":
                assert current["status"] == "todo"
            else:
                assert current["assignee"] == "zf-reviewer"
            assert (
                not {
                    "pending_precommit_failure",
                    "precommit_retries",
                    "last_precommit_error",
                }
                & metadata.keys()
            )
            return

        assert metadata["last_precommit_error"] == "new gate failure"
        assert metadata["precommit_retries"] == 1
        forged = {"metadata": {"pending_precommit_failure": {}}}
        for method, url, body in (
            ("POST", f"{base}/tasks", {"title": "Forged failure", **forged}),
            ("PATCH", task_url, forged),
        ):
            response = api_client.request(method, url, json=body)
            assert response.status_code == 400, response.text

        for method, url, body in (
            ("POST", f"{task_url}/recover", {"actor": "human"}),
            ("POST", f"{task_url}/move", {"status": "todo", "actor": "human"}),
            ("POST", f"{task_url}/stop", None),
            ("PATCH", task_url, {"assignee": "zf-reviewer"}),
            ("PATCH", task_url, {"workspace_path": str(tmp_path / "replacement")}),
            ("PATCH", task_url, {"metadata": {"precommit_retries": 0}}),
            ("DELETE", task_url, None),
            ("DELETE", f"{base}/boards/gate-receipt", None),
        ):
            response = api_client.request(method, url, json=body)
            assert response.status_code == 409, response.text
            assert "teardown" in response.json()["detail"]
            assert tuple(stored()) == tuple(current)


def test_single_task_reap_reports_deferred_worker_stop(tmp_path, monkeypatch):
    import dispatcher
    from dashboard.routes import dispatch as dispatch_routes

    task_id = "t-still-running"
    monkeypatch.setattr(dispatch_routes, "get_db_path", lambda: tmp_path / "zf.db")
    monkeypatch.setattr(
        dispatcher,
        "reap_stuck_tasks",
        lambda **kwargs: {
            "ok": True,
            "reaped_tasks": [],
            "deferred_tasks": [
                {
                    "id": task_id,
                    "reason": "Stop marker store unavailable; task remains running",
                }
            ],
        },
    )

    response = _make_client().post(f"/api/plugins/zerofactory/tasks/{task_id}/reap")
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "status": "deferred",
        "task_id": task_id,
        "reason": "Stop marker store unavailable; task remains running",
    }


@pytest.mark.parametrize("worker", [True, False], ids=["worker", "operator"])
def test_triage_dispatch_preserves_request_profile(
    api_client, default_board, tmp_path, monkeypatch, worker
):
    import sys
    from contextvars import Context, ContextVar
    from threading import Thread
    from types import SimpleNamespace

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks

    for key in ("ZEROFACTORY_SKIP_DISPATCHER", "ZEROFACTORY_DISABLE_DISPATCHER"):
        monkeypatch.delenv(key, raising=False)
    home = ContextVar("hermes_home_override", default=None)
    constants = SimpleNamespace(get_hermes_home_override=home.get)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    with get_db_conn() as conn, conn:
        rows = [("parent", "done"), ("child", "blocked"), ("requested", "todo")]
        conn.executemany(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'zf-builder', 1, 1)",
            [(tid, default_board, tid, state) for tid, state in rows],
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, created_at) VALUES ('parent', 'child', 1)"
        )

    threads = []

    def make_thread(*, target, args, daemon):
        # Do not inherit the request's context, even on free-threaded Python.
        thread = Thread(target=Context().run, args=(target, *args), daemon=daemon)
        threads.append(thread)
        return thread

    monkeypatch.setattr(tasks, "Thread", make_thread)
    home.set(str(tmp_path / "profiles" / "zf-reviewer") if worker else None)
    response = api_client.post("/api/plugins/zerofactory/tasks/requested/triage")
    assert response.status_code == 200, response.text
    (thread,) = threads
    thread.join(timeout=5)
    assert not thread.is_alive()
    with get_db_conn() as conn:
        if worker:
            child, requested = conn.execute(
                "SELECT status, assignee FROM tasks WHERE id IN ('child', 'requested') ORDER BY id"
            ).fetchall()
            assert child["status"] == "blocked"
            assert tuple(requested) == ("triage", "zf-orchestrator")
        unblocked = conn.execute(
            "SELECT 1 FROM task_activity WHERE task_id = 'child' AND action = 'unblock'"
        ).fetchone()
    assert bool(unblocked) is not worker


def _seed_running_worker_task(
    board_slug: str,
    task_id: str,
    worker_execution_id: str,
    assignee: str = "zf-builder",
    **extra_metadata,
) -> None:
    import json

    from dashboard.db import get_db_conn

    metadata = {"worker_pid": 4242, "worker_execution_id": worker_execution_id}
    with get_db_conn() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                id, board_slug, title, status, assignee, metadata,
                created_at, updated_at
            ) VALUES (?, ?, 'Worker report', 'running', ?, ?, 1, 1)
            """,
            (task_id, board_slug, assignee, json.dumps(metadata | extra_metadata)),
        )
        conn.commit()


@pytest.mark.parametrize("current_execution", [True, False], ids=["current", "stale"])
def test_move_route_validates_explicit_worker_id_without_session_token(
    api_client, default_board, monkeypatch, current_execution
):
    import json
    import uuid
    from unittest.mock import MagicMock

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-explicit-worker-id-{uuid.uuid4().hex}"
    stored_execution_id = uuid.uuid4().hex
    execution_id = stored_execution_id if current_execution else uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, stored_execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    resolve_execution = MagicMock(wraps=tasks_routes.resolve_worker_execution_id)
    transition = MagicMock()
    monkeypatch.setattr(tasks_routes, "resolve_worker_execution_id", resolve_execution)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-builder",
            "reason": "changes-requested",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    resolve_execution.assert_called_once_with(execution_id, actor="zf-builder")
    body = response.json()
    if current_execution:
        assert body["status"] == "blocked"
        transition.assert_called_once()
        assert transition.call_args.kwargs["worker_execution_id"] == execution_id
        assert transition.call_args.kwargs["operator_action"] is False
        return

    assert body["ignored"] is True
    assert body["status"] == "running"
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, blocked_reason FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        blocked_events = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = 'blocked'",
            (task_id,),
        ).fetchone()[0]
    assert row["status"] == "running"
    assert row["blocked_reason"] is None
    assert blocked_events == 0
    assert json.loads(row["metadata"])["worker_execution_id"] == stored_execution_id


def test_move_route_classifies_profile_actor_as_operator(
    api_client, default_board, monkeypatch
):
    import uuid
    from unittest.mock import MagicMock

    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-profile-operator-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    transition = MagicMock()
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "blocked", "actor": "ro"},
    )

    assert response.status_code == 200, response.text
    transition.assert_called_once()
    assert transition.call_args.kwargs["actor"] == "ro"
    assert transition.call_args.kwargs["operator_action"] is True


@pytest.mark.parametrize("actor", ["system", "dispatcher"])
def test_move_route_keeps_reserved_actor_on_automated_legality_path(
    api_client, default_board, monkeypatch, actor
):
    import uuid
    from unittest.mock import MagicMock

    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-reserved-actor-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, uuid.uuid4().hex)
    transition = MagicMock()
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "blocked", "actor": actor},
    )

    assert response.status_code == 200, response.text
    transition.assert_called_once()
    assert transition.call_args.kwargs["operator_action"] is False
    assert transition.call_args.kwargs["expected_assignee"] == "zf-builder"


def test_move_fallback_records_exact_block_reason_history(
    api_client, default_board, monkeypatch
):
    import json
    from types import SimpleNamespace

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    monkeypatch.setattr(tasks_routes, "transition_task", None)
    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    task_id = "task-fallback-block-history"
    move_url = f"/api/plugins/zerofactory/tasks/{task_id}/move"
    first_at = now = 1_800_000_000
    monkeypatch.setattr(tasks_routes, "time", SimpleNamespace(time=lambda: now))
    first_reason = "First reason\nwith trailing space "
    changes = (
        ("operator-a", first_reason),
        ("operator-b", None),
        ("zf-orchestrator", ""),
        ("zf-orchestrator", first_reason),
        ("operator-b", first_reason),
    )
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, created_at, updated_at) "
            "VALUES (?, ?, 'Fallback history', 'todo', 'zf-builder', 1, 1)",
            (task_id, default_board),
        )
        conn.commit()
        task_query = "SELECT * FROM tasks WHERE id = ?"

        for actor, reason in changes:
            payload = {"status": "blocked", "actor": actor}
            if reason is not None:
                payload["reason"] = reason
            response = api_client.post(move_url, json=payload)
            assert response.status_code == 200, response.text
            assert response.json()["outcome"] == "blocked"
            row = conn.execute(task_query, (task_id,)).fetchone()
            assert (row["status"], row["blocked_reason"]) == ("blocked", first_reason)
            metadata = json.loads(row["metadata"])
            assert metadata["blocked_reason"] == first_reason
            assert metadata["blocked_reason_type"] == "human-gate"
            if reason:
                assert row["updated_at"] == now
            now += 1

        response = api_client.post(
            move_url, json={"status": "todo", "actor": "operator-a", "reason": None}
        )
        assert response.status_code == 200, response.text
        row = conn.execute(task_query, (task_id,)).fetchone()
        assert (row["status"], row["blocked_reason"]) == ("todo", None)
        metadata = json.loads(row["metadata"])
        assert not {"blocked_reason", "blocked_reason_type"} & metadata.keys()

        history = conn.execute(
            "SELECT actor, details, created_at FROM task_activity "
            "WHERE task_id = ? AND action = 'blocked' ORDER BY id",
            (task_id,),
        ).fetchall()
    assert [tuple(row) for row in history] == [
        ("operator-a", first_reason, first_at),
        ("zf-orchestrator", first_reason, first_at + 3),
        ("operator-b", first_reason, first_at + 4),
    ]


def test_move_passes_original_row_snapshot_to_stop_helper(
    api_client, default_board, monkeypatch
):
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-stop-snapshot-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, uuid.uuid4().hex)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    expected_snapshot = {
        key: row[key]
        for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
    }
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    stop_worker.assert_called_once()
    assert stop_worker.call_args.kwargs["worker_teardown_snapshot"] == expected_snapshot
    transition.assert_called_once()
    assert transition.call_args.kwargs["worker_teardown_snapshot"] == expected_snapshot
    assert transition.call_args.kwargs["expected_assignee"] == "zf-builder"


def test_move_does_not_use_unrelated_quarantine_for_unconfirmed_stop(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes

    task_id = f"task-unconfirmed-stop-quarantine-{uuid.uuid4().hex}"
    _seed_running_worker_task(default_board, task_id, "worker-execution")
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata.pop("worker_execution_id", None)
        metadata.update(
            {
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
                "pr_number": 314,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', metadata = ?, pr_url = ? "
            "WHERE id = ?",
            (
                json.dumps(metadata),
                "https://github.com/example/repo/pull/314",
                task_id,
            ),
        )
        conn.execute(
            "CREATE TABLE superseded_worker_stops ("
            "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
            "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
            "created_at INTEGER NOT NULL, board_slug TEXT, "
            "state TEXT NOT NULL DEFAULT 'quarantined', "
            "PRIMARY KEY (task_id, worker_execution_id))"
        )
        conn.execute(
            "INSERT INTO superseded_worker_stops "
            "(task_id, worker_execution_id, pid, identity, created_at) "
            "VALUES (?, ?, ?, ?, 1)",
            (task_id, "unrelated-execution", 4243, json.dumps({"pid": 4243})),
        )
        conn.commit()

    stop_worker = MagicMock(return_value=True)
    resolve_quarantine = MagicMock(
        return_value=(4243, {"pid": 4243}, "unrelated-execution")
    )
    transition = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(
        process_manager, "resolve_quarantined_worker_stop", resolve_quarantine
    )
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", MagicMock())
    monkeypatch.setattr(tasks_routes, "transition_task", transition)
    # Done now verifies the linked PR before reaching the worker stop guard.
    # Keep that verification offline and successful to exercise the guard.
    read_pr = MagicMock(
        return_value={
            "url": "https://github.com/example/repo/pull/314",
            "id": "PR_314",
            "state": "OPEN",
        }
    )
    monkeypatch.setattr("dispatcher.scheduler._read_pr_for_branch_cleanup", read_pr)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "user"},
    )

    assert response.status_code == 409, response.text
    read_pr.assert_called_once_with("https://github.com/example/repo/pull/314", None)
    result = response.json()
    assert result["ok"] is False
    assert result["outcome"] == "unconfirmed"
    stop_worker.assert_not_called()
    resolve_quarantine.assert_not_called()
    transition.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, pr_url FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        quarantine_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row["metadata"])
    assert row["status"] == "blocked"
    assert row["pr_url"] == "https://github.com/example/repo/pull/314"
    assert saved["reviewer_handoff_pending"] is True
    assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
    assert saved["worker_teardown_unconfirmed"] is True
    assert quarantine_count == 1


@pytest.mark.parametrize("route", ["stop", "move"])
@pytest.mark.parametrize("quarantine_conflict", ["exact", "pid", "identity"])
def test_pending_stop_requires_exact_quarantine_identity(
    api_client, default_board, monkeypatch, route, quarantine_conflict
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn

    task_id = f"task-pending-stop-identity-{uuid.uuid4().hex}"
    execution_id = f"execution-{uuid.uuid4().hex}"
    pending_pid = 4242
    pending_identity = {"pid": pending_pid, "start_time": 10}
    quarantine_pid = pending_pid
    quarantine_identity = dict(pending_identity)
    if quarantine_conflict == "pid":
        quarantine_pid += 1
        quarantine_identity["pid"] = quarantine_pid
    elif quarantine_conflict == "identity":
        quarantine_identity["start_time"] += 1

    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.pop("worker_pid", None)
        metadata.pop("worker_process_identity", None)
        metadata.pop("worker_execution_id", None)
        metadata.update(
            {
                "superseded_worker_stop_pending": {
                    "pid": pending_pid,
                    "identity": pending_identity,
                    "worker_execution_id": execution_id,
                    "assignee": "zf-builder",
                },
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', worker_pid = NULL, metadata = ? "
            "WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS superseded_worker_stops ("
            "task_id TEXT NOT NULL, worker_execution_id TEXT NOT NULL, "
            "pid INTEGER NOT NULL, identity TEXT, assignee TEXT, "
            "created_at INTEGER NOT NULL, board_slug TEXT, "
            "state TEXT NOT NULL DEFAULT 'quarantined', "
            "PRIMARY KEY (task_id, worker_execution_id))"
        )
        conn.execute(
            "INSERT INTO superseded_worker_stops "
            "(task_id, worker_execution_id, pid, identity, assignee, "
            "created_at, board_slug, state) "
            "VALUES (?, ?, ?, ?, 'zf-builder', 1, ?, 'quarantined')",
            (
                task_id,
                execution_id,
                quarantine_pid,
                json.dumps(quarantine_identity),
                default_board,
            ),
        )
        conn.commit()

    stop_worker = MagicMock(return_value=True)
    cleanup_worker = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(
        process_manager,
        "resolve_quarantined_worker_stop",
        MagicMock(return_value=(quarantine_pid, quarantine_identity, execution_id)),
    )
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup_worker)

    if route == "stop":
        response = api_client.post(f"/api/plugins/zerofactory/tasks/{task_id}/stop")
    else:
        response = api_client.post(
            f"/api/plugins/zerofactory/tasks/{task_id}/move",
            json={"status": "todo", "actor": "user"},
        )

    exact_match = quarantine_conflict == "exact"
    if route == "move" and not exact_match:
        assert response.status_code == 409, response.text
    else:
        assert response.status_code == 200, response.text
    result = response.json()
    assert result["ok"] is exact_match
    if exact_match:
        stop_worker.assert_called_once()
        assert stop_worker.call_args.kwargs["pid"] == pending_pid
        assert stop_worker.call_args.kwargs["identity"] == pending_identity
    else:
        assert result["outcome"] == "unconfirmed"
        stop_worker.assert_not_called()
        cleanup_worker.assert_not_called()

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        quarantine_count = conn.execute(
            "SELECT COUNT(*) FROM superseded_worker_stops WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    saved = json.loads(row["metadata"])
    if exact_match:
        assert row["status"] == ("blocked" if route == "stop" else "todo")
        assert "superseded_worker_stop_pending" not in saved
        assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
        assert "worker_teardown_unconfirmed" not in saved
        assert quarantine_count == 0
    else:
        assert row["status"] == "blocked"
        assert saved["superseded_worker_stop_pending"] == {
            "pid": pending_pid,
            "identity": pending_identity,
            "worker_execution_id": execution_id,
            "assignee": "zf-builder",
        }
        assert saved["reviewer_handoff_worker_stop_unconfirmed"] is True
        assert saved["worker_teardown_unconfirmed"] is True
        assert quarantine_count == 1


def test_manual_move_to_todo_confirms_pending_worker_outcomes(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import state_machine

    task_id = f"task-stop-pending-outcome-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "pending_worker_transition": {
                    "status": "blocked",
                    "worker_execution_id": execution_id,
                },
                "pending_worker_timeout": {
                    "worker_execution_id": execution_id,
                },
                "unrelated_worker_evidence": {"keep": True},
            }
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), task_id),
        )
        conn.commit()
        original = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        expected_snapshot = {
            key: original[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }

    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock(wraps=state_machine.transition_task)
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "todo"
    stop_worker.assert_called_once()
    transition.assert_called_once()
    transition_kwargs = transition.call_args.kwargs
    assert transition_kwargs["worker_execution_id"] == execution_id
    assert transition_kwargs["worker_teardown_done"] is True
    assert transition_kwargs["worker_teardown_snapshot"] == expected_snapshot

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "todo"
    assert saved["unrelated_worker_evidence"] == {"keep": True}
    assert "pending_worker_transition" not in saved
    assert "pending_worker_timeout" not in saved


def test_manual_move_to_todo_clears_confirmed_handoff_stop_flags(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    import dispatcher
    import dispatcher.process_manager as process_manager
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import state_machine

    task_id = f"task-confirmed-handoff-stop-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        metadata = json.loads(row["metadata"])
        metadata.update(
            {
                "worker_process_identity": {"pid": 4242},
                "reviewer_handoff_pending": True,
                "reviewer_handoff_worker_stop_unconfirmed": True,
                "worker_teardown_unconfirmed": True,
                "pr_number": 314,
            }
        )
        conn.execute(
            "UPDATE tasks SET status = 'blocked', metadata = ?, pr_url = ? "
            "WHERE id = ?",
            (
                json.dumps(metadata),
                "https://github.com/example/repo/pull/314",
                task_id,
            ),
        )
        conn.commit()
        original = conn.execute(
            "SELECT status, assignee, metadata, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        expected_snapshot = {
            key: original[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }

    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    stop_worker = MagicMock(return_value=True)
    transition = MagicMock(wraps=state_machine.transition_task)
    cleanup = MagicMock()
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)
    monkeypatch.setattr(tasks_routes, "transition_task", transition)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "todo"
    stop_worker.assert_called_once()
    transition.assert_called_once()
    transition_kwargs = transition.call_args.kwargs
    assert transition_kwargs["worker_teardown_done"] is True
    assert transition_kwargs["worker_teardown_snapshot"] == expected_snapshot

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata, pr_url FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    saved = json.loads(row["metadata"])
    assert row["status"] == "todo"
    assert "reviewer_handoff_worker_stop_unconfirmed" not in saved
    assert "worker_teardown_unconfirmed" not in saved
    assert saved["reviewer_handoff_pending"] is True
    assert saved["pr_number"] == 314
    assert row["pr_url"] == "https://github.com/example/repo/pull/314"
    cleanup.assert_called_once()


def test_builder_done_route_keeps_execution_token_until_worker_detaches(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-builder-done-attached-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert metadata["awaiting_pr"] is True
    assert metadata["worker_pid"] == 4242
    assert metadata["worker_execution_id"] == execution_id


def test_block_route_reports_pending_worker_teardown(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-pending-block-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    endpoint = f"/api/plugins/zerofactory/tasks/{task_id}/move"
    report = {
        "status": "blocked",
        "actor": "zf-builder",
        "reason": "changes-requested",
        "worker_execution_id": execution_id,
    }
    response = api_client.post(endpoint, json=report)
    repeated_response = api_client.post(endpoint, json=report)

    for pending_response in (response, repeated_response):
        assert pending_response.status_code == 200, pending_response.text
        body = pending_response.json()
        assert body["status"] == "running"
        assert body["prev_status"] == "running"
        assert body["outcome"] == "pending"
        assert body["pending_transition"] is True

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert metadata["pending_worker_transition"]["worker_execution_id"] == execution_id


def test_block_route_ignores_worker_report_without_execution_id(
    api_client, default_board, monkeypatch
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-missing-block-execution-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(default_board, task_id, execution_id)
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-builder",
            "reason": "changes-requested",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ignored"] is True
    assert body["outcome"] == "ignored"
    assert body["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert row["status"] == "running"
    assert json.loads(row["metadata"])["worker_execution_id"] == execution_id


def test_orchestrator_triage_route_persists_execution_bound_pending_transition(
    api_client, default_board, monkeypatch
):
    import json
    import uuid
    from unittest.mock import MagicMock

    from dashboard.db import get_db_conn
    from dispatcher import state_machine

    task_id = f"task-orchestrator-triage-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(
        default_board,
        task_id,
        execution_id,
        assignee="zf-orchestrator",
        triage_phase="elephant_drafting",
    )
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    terminate = MagicMock()
    monkeypatch.setattr(state_machine, "terminate_task_worker", terminate)

    rejected = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "triage", "actor": "user", "assignee": "human"},
    )
    assert rejected.status_code == 409, rejected.text

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "triage",
            "actor": "zf-orchestrator",
            "assignee": "human",
            "worker_execution_id": execution_id,
        },
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "running"
    assert result["prev_status"] == "running"
    assert result["outcome"] == "pending"
    assert result["pending_transition"] is True
    terminate.assert_not_called()
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["assignee"] == "zf-orchestrator"
    assert metadata["worker_pid"] == 4242
    assert metadata["worker_execution_id"] == execution_id
    assert metadata["triage_phase"] == "elephant_drafting"
    assert "awaiting_interview" not in metadata
    assert metadata["pending_worker_transition"] == {
        "status": "triage",
        "blocked_reason": None,
        "target_assignee": "human",
        "metadata_patch": {},
        "actor": "zf-orchestrator",
        "comment": None,
        "worker_execution_id": execution_id,
    }


@pytest.mark.parametrize(
    ("reported_execution_id", "target_assignee"),
    [(None, "human"), ("stale", "human"), ("current", "zf-builder")],
)
def test_orchestrator_triage_route_ignores_unmatched_execution_or_assignee(
    api_client,
    default_board,
    monkeypatch,
    reported_execution_id,
    target_assignee,
):
    import json
    import uuid

    from dashboard.db import get_db_conn

    task_id = f"task-invalid-orchestrator-triage-{uuid.uuid4().hex}"
    execution_id = uuid.uuid4().hex
    _seed_running_worker_task(
        default_board, task_id, execution_id, assignee="zf-orchestrator"
    )
    monkeypatch.delenv("ZEROFACTORY_WORKER_EXECUTION_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    report = {
        "status": "triage",
        "actor": "zf-orchestrator",
        "assignee": target_assignee,
    }
    if reported_execution_id is not None:
        report["worker_execution_id"] = (
            execution_id
            if reported_execution_id == "current"
            else reported_execution_id
        )

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move", json=report
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["ignored"] is True
    assert result["outcome"] == "ignored"
    assert result["status"] == "running"
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    metadata = json.loads(row["metadata"])
    assert row["status"] == "running"
    assert row["assignee"] == "zf-orchestrator"
    assert metadata["worker_execution_id"] == execution_id
    assert "pending_worker_transition" not in metadata


@pytest.mark.parametrize(
    ("status", "outcome_key", "ledger_state", "ledger_pid", "conflict"),
    [
        ("running", "pending_worker_transition", None, None, True),
        ("triage", "pending_worker_timeout", None, None, True),
        ("running", None, "reserved", 0, False),
        ("running", None, "reserved", 4242, True),
        ("running", None, "quarantined", 4242, True),
        ("running", None, "stopped", 4242, True),
        ("blocked", None, None, None, False),
        ("blocked", "pending_worker_transition", "reserved", 0, False),
    ],
)
def test_recover_serializes_with_current_worker_ownership(
    api_client,
    default_board,
    initialized_db,
    monkeypatch,
    status,
    outcome_key,
    ledger_state,
    ledger_pid,
    conflict,
):
    import json
    import sqlite3
    from contextlib import closing

    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    task_id = "zf-recover-pre-attach"
    execution_id = "current-execution"
    evidence_execution_id = (
        execution_id if status != "blocked" else "superseded-execution"
    )
    metadata = {"worker_execution_id": execution_id, "precommit_retries": 1}
    if status == "running":
        metadata["spawning_at"] = 1
    if outcome_key:
        metadata[outcome_key] = {
            "worker_execution_id": evidence_execution_id,
            **(
                {"status": "blocked"}
                if outcome_key == "pending_worker_transition"
                else {"pid": 4242}
            ),
        }

    def snapshot(conn):
        return (
            tuple(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            ),
            [
                tuple(row)
                for row in conn.execute("SELECT * FROM superseded_worker_stops")
            ],
            conn.execute(
                "SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchone()[0],
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ?", (task_id,)
            ).fetchone()[0],
        )

    with get_db_conn() as conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at) VALUES (?, ?, 'Recover task', ?, ?, ?, 1, 1)",
            (
                task_id,
                default_board,
                status,
                "zf-orchestrator" if status == "triage" else "zf-builder",
                json.dumps(metadata),
            ),
        )
        if ledger_state:
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, created_at, state) "
                "VALUES (?, ?, ?, 1, ?)",
                (
                    task_id,
                    evidence_execution_id,
                    ledger_pid,
                    ledger_state,
                ),
            )
        conn.commit()
        before = snapshot(conn)

    original_row_to_dict = tasks_routes.row_to_dict
    locks_checked = []

    def assert_ownership_read_locked(row):
        with closing(sqlite3.connect(initialized_db, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN IMMEDIATE")
        locks_checked.append(row["id"])
        return original_row_to_dict(row)

    dispatches = []
    monkeypatch.setattr(tasks_routes, "row_to_dict", assert_ownership_read_locked)
    monkeypatch.delenv("ZEROFACTORY_SKIP_DISPATCHER", raising=False)
    monkeypatch.delenv("ZEROFACTORY_DISABLE_DISPATCHER", raising=False)
    monkeypatch.setattr(tasks_routes, "_trigger_async_dispatch", dispatches.append)

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/recover",
        json={"actor": "zf-orchestrator", "guidance": "Operator retry"},
    )

    assert locks_checked == [task_id]
    with get_db_conn() as conn:
        if conflict:
            assert response.status_code == 409, response.text
            assert (
                "worker's outcome or teardown is pending" in response.json()["detail"]
            )
            assert snapshot(conn) == before
            assert dispatches == []
        else:
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "todo"
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            saved = json.loads(row["metadata"])
            assert row["status"] == "todo"
            assert saved["orchestrator_guidance"] == "Operator retry"
            assert saved["orchestrator_recovery_count"] == 1
            assert "precommit_retries" not in saved
            if status == "running":
                assert saved["recovered_worker_execution_id"] == execution_id
                assert "worker_execution_id" not in saved
                assert "spawning_at" not in saved
            assert dispatches == ["task_recovered"]
            assert snapshot(conn)[1] == before[1]


@pytest.mark.parametrize(
    ("departure", "payload", "status"),
    [
        ("recover", {"actor": "user"}, "todo"),
        ("move", {"status": "todo", "actor": "user"}, "todo"),
        ("move", {"status": "done", "actor": "user"}, "done"),
        ("move", {"status": "blocked", "reason": "Different human gate"}, "blocked"),
        ("triage", {"actor": "user"}, "triage"),
        ("approve", {"actor": "user"}, "todo"),
    ],
)
def test_review_park_departure_retires_checkout_intent(
    api_client,
    default_board,
    tmp_path,
    departure,
    payload,
    status,
    monkeypatch,
):
    import json

    from dashboard.db import get_db_conn

    task_id = "zf-reopen-review-park"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    pr_url = "https://github.com/example/repo/pull/1"
    if status == "done":
        monkeypatch.setattr(
            "dispatcher.scheduler._read_pr_for_branch_cleanup",
            lambda url, _cwd: {
                "url": url,
                "id": "PR_1",
                "state": "OPEN",
            },
        )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tracked_file = checkout / "tracked.txt"
    tracked_file.write_text("before recovery")
    checkout_revision = checkout.stat().st_ctime_ns
    reason = "Review cap reached; escalating to human review."
    intent = {"pr_url": pr_url, "checkout_revision": checkout_revision}
    metadata = {
        "blocked_reason": reason,
        "blocked_reason_type": "human-gate",
        "review_cap_reached": True,
        "review_park_cleanup": intent,
        "unrelated": {"keep": True},
    }

    def read_task():
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, pr_url, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        return (
            row["status"],
            row["pr_url"],
            row["workspace_path"],
            json.loads(row["metadata"]),
        )

    def retirement_events():
        with get_db_conn() as conn:
            return [
                row["actor"]
                for row in conn.execute(
                    "SELECT actor FROM task_activity WHERE task_id = ? "
                    "AND action = 'review_park_cleanup_retired' ORDER BY id",
                    (task_id,),
                )
            ]

    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url, "
            "workspace_path, blocked_reason, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Review park', 'blocked', 'human', ?, ?, ?, ?, 1, 1)",
            (
                task_id,
                default_board,
                pr_url,
                str(checkout),
                reason,
                json.dumps(metadata),
            ),
        )
        conn.commit()

    # Staying at the same human gate is not a departure.
    response = api_client.post(
        f"{task_url}/move",
        json={"status": "blocked", "reason": reason, "actor": "user"},
    )
    assert response.status_code == 200, response.text
    assert read_task()[3] == metadata
    assert retirement_events() == []

    # A spec revision is not a way to leave a PR review park.
    rejected = api_client.post(
        f"{task_url}/reject", json={"feedback": "Revise", "actor": "user"}
    )
    assert rejected.status_code == 409, rejected.text
    assert read_task() == ("blocked", pr_url, str(checkout), metadata)
    assert retirement_events() == []

    response = api_client.post(f"{task_url}/{departure}", json=payload)
    assert response.status_code == 200, response.text
    current_status, current_pr, current_path, saved = read_task()
    assert (current_status, current_pr, current_path) == (status, pr_url, str(checkout))
    if status == "blocked":
        assert saved["blocked_reason"] == payload["reason"]
    assert "review_park_cleanup" not in saved
    assert saved["terminal_pr_cleanup"] is False
    assert saved["unrelated"] == metadata["unrelated"]

    tracked_file.write_text("edited after leaving the park")
    assert checkout.stat().st_ctime_ns == checkout_revision
    response = api_client.post(
        f"{task_url}/move",
        json={"status": "blocked", "reason": reason, "actor": "user"},
    )
    assert response.status_code == 200, response.text
    current_status, current_pr, current_path, saved = read_task()
    assert (current_status, current_pr, current_path) == (
        "blocked",
        pr_url,
        str(checkout),
    )
    assert "review_park_cleanup" not in saved
    assert saved["terminal_pr_cleanup"] is False
    assert tracked_file.read_text() == "edited after leaving the park"
    assert retirement_events() == ["user"]

    stale = api_client.patch(
        task_url, json={"metadata": {"review_park_cleanup": intent}}
    )
    assert stale.status_code == 400, stale.text
    assert read_task()[3] == saved
    assert retirement_events() == ["user"]


@pytest.mark.parametrize(
    ("departure", "legacy_cutoff"),
    [
        ("reason", False),
        ("pr-url", False),
        ("report-bug", False),
        ("move", False),
        ("move", True),
        ("recover", False),
        ("recover", True),
    ],
)
def test_replacing_review_park_voids_accepted_fix(
    api_client,
    default_board,
    departure,
    legacy_cutoff,
):
    import json

    from dashboard.db import get_db_conn

    task_id = "zf-deferred-fix"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    pr_url = "https://github.com/example/repo/pull/1"
    reason = "Review cap reached; arbitration accepted FIX."
    fix = {
        "status": "fix-requested",
        "decision_pr_url": pr_url,
        "decision_builder": "zf-builder",
        "decision_checkout_source": {"workspace": "/checkout"},
        "attempts": 1,
    }
    metadata = {
        "blocked_reason": reason,
        "blocked_reason_type": "human-gate",
        "review_cap_reached": True,
        "review_cap_arbitration": fix,
        "review_fix_checkout_journal": {"id": 1},
    }
    legacy_retirement = {"legacy": True, "at": 1}
    if legacy_cutoff:
        metadata["review_checkout_journal_retired_at"] = legacy_retirement
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url, "
            "blocked_reason, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Deferred FIX', 'blocked', 'human', ?, ?, ?, 1, 1)",
            (task_id, default_board, pr_url, reason, json.dumps(metadata)),
        )
        conn.commit()

    def snapshot():
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return row["status"], json.loads(row["metadata"])

    replay = api_client.post(
        f"{task_url}/move", json={"status": "blocked", "reason": reason}
    )
    assert replay.status_code == 200, replay.text
    assert snapshot() == ("blocked", metadata)
    if departure in ("move", "recover"):
        payload = {"actor": "user"}
        if departure == "move":
            payload["status"] = "todo"
        pending = {
            **metadata,
            "pending_checkout_add": {"purpose": "fresh_checkout", "phase": "published"},
        }
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(pending), task_id),
            )
        refused = api_client.post(f"{task_url}/{departure}", json=payload)
        assert refused.status_code == 409, refused.text
        assert "pending checkout provisioning" in refused.json()["detail"]
        assert snapshot() == ("blocked", pending)
        with get_db_conn() as conn, conn:
            # Provisioning has settled. Recover must also revoke any earlier
            # authorization to close the PR, even when FIX owned its journal.
            settled = dict(metadata, close_pr={"manual_pr_id": "PR_1"})
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(settled), task_id),
            )
    if departure == "reason":
        response = api_client.post(
            f"{task_url}/move", json={"status": "blocked", "reason": "Operator hold"}
        )
    elif departure == "pr-url":
        response = api_client.patch(
            task_url, json={"pr_url": "https://github.com/example/repo/pull/2"}
        )
    elif departure == "report-bug":
        response = api_client.post(
            f"{task_url}/report-bug",
            json={"title": "Factory defect", "create_issue": False, "actor": "user"},
        )
    else:
        response = api_client.post(f"{task_url}/{departure}", json=payload)
    assert response.status_code == 200, response.text
    status, saved = snapshot()
    assert "review_cap_reached" not in saved
    assert saved["terminal_pr_cleanup"] is False
    state = saved["review_cap_arbitration"]
    assert (state["status"], state["void_reason"], state["attempts"]) == (
        "void",
        "fix-park-replaced",
        1,
    )
    assert "review_fix_checkout_journal" not in saved
    assert saved["review_checkout_journal_retired_at"] == (
        legacy_retirement if legacy_cutoff else state["voided_at"]
    )
    assert (
        not {"decision_pr_url", "decision_builder", "decision_checkout_source"}
        & state.keys()
    )
    if departure in ("move", "recover"):
        assert status == "todo"
        assert "operator_pr_hold" not in saved
        assert "close_pr" not in saved
    else:
        assert status == "blocked"
        assert saved["operator_pr_hold"] is True
    if departure == "report-bug":
        assert saved["blocked_reason"] == "Internal Zero Factory defect: Factory defect"


@pytest.mark.parametrize(
    "key",
    [
        "close_pr",
        "conflict_review_feedback",
        "legacy_review_park_pr",
        "manual_close_renewal_pr",
        "operator_pr_hold",
        "pending_review_builder_route",
        "pending_review_park_cleanup",
        "pr_conflict_checkout_journal",
        "recovered_worker_execution_id",
        "review_approval_requires_head",
        "review_cap_arbitration",
        "review_cap_checkout",
        "review_checkout_journal_retired_at",
        "review_fix_checkout_journal",
        "review_park_cleanup",
        "terminal_pr_cleanup",
        "worker_execution_id",
        "worker_pid",
        "worker_process_identity",
    ],
)
def test_generic_task_writes_reject_intent_metadata(api_client, default_board, key):
    import json

    from dashboard.db import get_db_conn

    tasks_url = "/api/plugins/zerofactory/tasks"
    task_id = "zf-server-intent"
    create = {"title": "Server intent", "board_slug": default_board, "task_id": task_id}
    for value in ({"owner": "stale snapshot"}, None):
        rejected = api_client.post(tasks_url, json={**create, "metadata": {key: value}})
        assert rejected.status_code == 400, rejected.text

    created = api_client.post(tasks_url, json=create)
    assert created.status_code == 200, created.text
    with get_db_conn() as conn:
        meta = {key: {"owner": "persisted snapshot"}}
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?", (json.dumps(meta), task_id)
        )
        conn.commit()
    task_url = f"{tasks_url}/{task_id}"
    for value in ({"owner": "stale snapshot"}, None):
        rejected = api_client.patch(task_url, json={"metadata": {key: value}})
        assert rejected.status_code == 400, rejected.text

    updated = api_client.patch(task_url, json={"metadata": {"note": "ordinary edit"}})
    assert updated.status_code == 200, updated.text
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert json.loads(row["metadata"]) == {**meta, "note": "ordinary edit"}


@pytest.mark.parametrize("change", ["pr-url", "workspace-path", "recover", "move"])
@pytest.mark.parametrize("already_retained", [False, True])
def test_dispatcher_done_cleanup_cannot_be_rearmed(
    api_client, default_board, change, already_retained
):
    import json

    from dashboard.db import get_db_conn

    task_id = "zf-deferred-done-cleanup"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    original_pr = "https://github.com/example/repo/pull/1"
    workspace = "/original/checkout"
    pr_url = original_pr if change in ("pr-url", "workspace-path") else None
    intent = {"owner": {"pr_url": pr_url, "workspace_path": workspace}}
    metadata = {
        "terminal_pr_cleanup": False if already_retained else intent,
        "unrelated": {"keep": True},
    }
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url, "
            "workspace_path, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Deferred Done', 'done', 'zf-builder', ?, ?, ?, 1, 1)",
            (task_id, default_board, pr_url, workspace, json.dumps(metadata)),
        )
        conn.commit()

    def saved_task():
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, pr_url, workspace_path, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        return (
            row["status"],
            row["pr_url"],
            row["workspace_path"],
            json.loads(row["metadata"]),
        )

    def retirement_actors():
        with get_db_conn() as conn:
            return [
                row["actor"]
                for row in conn.execute(
                    "SELECT actor FROM task_activity WHERE task_id = ? "
                    "AND action = 'terminal_checkout_cleanup_retired' ORDER BY id",
                    (task_id,),
                )
            ]

    ordinary = api_client.patch(task_url, json={"title": "Renamed", "pr_url": pr_url})
    assert ordinary.status_code == 200, ordinary.text
    assert saved_task() == ("done", pr_url, workspace, metadata)
    assert retirement_actors() == []
    retired = {**metadata, "terminal_pr_cleanup": False}

    if change in ("recover", "move"):
        payload = {"actor": "user"}
        if change == "move":
            payload["status"] = "todo"
        reopened = api_client.post(f"{task_url}/{change}", json=payload)
        assert reopened.status_code == 200, reopened.text
        status, saved_pr, path, saved = saved_task()
        assert (status, saved_pr, path) == ("todo", pr_url, workspace)
        assert saved["terminal_pr_cleanup"] is False
        assert retirement_actors() == ["user"]
        finished = api_client.post(
            f"{task_url}/move", json={"status": "done", "actor": "user", "no_pr": True}
        )
        assert finished.status_code == 200, finished.text
        status, saved_pr, path, saved = saved_task()
        assert (status, saved_pr, path) == ("done", pr_url, workspace)
        assert saved["terminal_pr_cleanup"] is False
        assert saved["unrelated"] == metadata["unrelated"]
    else:
        field, replacement, original = (
            ("pr_url", "https://github.com/example/repo/pull/2", original_pr)
            if change == "pr-url"
            else ("workspace_path", "/other/checkout", workspace)
        )
        replaced = api_client.patch(task_url, json={field: replacement})
        assert replaced.status_code == 200, replaced.text
        assert saved_task()[3] == retired
        assert retirement_actors() == ["user"]
        restored = api_client.patch(task_url, json={field: original})
        assert restored.status_code == 200, restored.text
        assert saved_task() == ("done", pr_url, workspace, retired)

    stale = api_client.patch(
        task_url, json={"metadata": {"terminal_pr_cleanup": intent}}
    )
    assert stale.status_code == 400, stale.text
    assert saved_task()[3]["terminal_pr_cleanup"] is False
    assert retirement_actors() == (
        ["user"] if change in ("recover", "move") else ["user", "user"]
    )


@pytest.mark.parametrize("pending", ["new", "legacy", "deferred"])
def test_manual_done_does_not_follow_pr_url_edits(
    api_client, default_board, pending, monkeypatch
):
    import json

    from dashboard.db import get_db_conn

    task_id = "zf-manual-done-close-target"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    original_pr = "https://github.com/example/repo/pull/1"
    replacement_pr = "https://github.com/example/repo/pull/2"
    metadata = {"unrelated": {"keep": True}}
    authorization = {
        "pr_url": original_pr,
        "manual_pr_id": "PR_1",
        "branch_lease": None,
    }
    monkeypatch.setattr(
        "dispatcher.scheduler._read_pr_for_branch_cleanup",
        lambda url, _cwd: {
            "url": url,
            "id": "PR_1",
            "state": "OPEN",
        },
    )

    def read_task():
        with get_db_conn() as conn:
            row = conn.execute(
                "SELECT status, pr_url, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return row["status"], row["pr_url"], json.loads(row["metadata"])

    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url, "
            "metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Manual close', 'todo', 'zf-builder', ?, ?, 1, 1)",
            (task_id, default_board, original_pr, json.dumps(metadata)),
        )
        conn.commit()

    done = {"status": "done", "actor": "user"}
    response = api_client.post(f"{task_url}/move", json=done)
    assert response.status_code == 200, response.text
    status, pr_url, saved = read_task()
    assert (status, pr_url) == ("done", original_pr)
    assert saved["close_pr"] == authorization

    if pending != "new":
        if pending == "legacy":
            saved["close_pr"] = True
        else:
            saved["terminal_pr_cleanup"] = {
                "manual": True,
                "owner": {"pr_url": original_pr},
            }
        with get_db_conn() as conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (json.dumps(saved), task_id),
            )
            conn.commit()

    response = api_client.patch(task_url, json={"pr_url": original_pr})
    assert response.status_code == 200, response.text
    assert read_task()[2] == saved

    for pr_url in (replacement_pr, original_pr):
        response = api_client.patch(task_url, json={"pr_url": pr_url})
        assert response.status_code == 200, response.text
        status, saved_url, saved = read_task()
        assert (status, saved_url) == ("done", pr_url)
        assert "close_pr" not in saved
        assert saved["terminal_pr_cleanup"] is False
        assert saved["unrelated"] == metadata["unrelated"]
    with get_db_conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id = ? "
            "AND action = 'manual_close_retired'",
            (task_id,),
        ).fetchone()[0]
    assert count == 1

    response = api_client.patch(
        task_url, json={"metadata": {"close_pr": {"pr_url": original_pr}}}
    )
    assert response.status_code == 400, response.text

    response = api_client.post(f"{task_url}/move", json=done)
    assert response.status_code == 200, response.text
    assert "close_pr" not in read_task()[2]

    response = api_client.post(
        f"{task_url}/move", json={"status": "todo", "actor": "user"}
    )
    assert response.status_code == 200, response.text
    response = api_client.post(f"{task_url}/move", json=done)
    assert response.status_code == 200, response.text
    assert read_task()[2]["close_pr"] == authorization


@pytest.mark.parametrize(
    "case",
    [
        "unavailable",
        "relinked",
        "legacy",
        "retired",
        "retired-aged",
        "retired-relinked",
        "retired-reopened",
        "old-audit-relinked",
        "automated",
        "retired-system-done",
        "retired-triage-system-done",
        "retired-defect-system-done",
    ],
)
def test_done_authorizes_the_pr_only_at_an_explicit_verified_move(
    api_client, default_board, monkeypatch, case
):
    import json
    import time

    from dashboard.db import get_db_conn, prune_old_activity

    task_id = "zf-done-authorization"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    pr_url = "https://github.com/example/repo/pull/1"
    replacement_url = "https://github.com/example/repo/pull/2"
    reopened_before_system_done = {
        "retired-system-done",
        "retired-triage-system-done",
        "retired-defect-system-done",
    }
    already_done = {
        "legacy",
        "retired",
        "retired-aged",
        "retired-relinked",
        "retired-reopened",
        "old-audit-relinked",
    } | reopened_before_system_done
    initial_status = (
        "done" if case in already_done else "running" if case == "automated" else "todo"
    )
    initial_metadata = {}
    if case == "legacy":
        initial_metadata = {
            "close_pr": {"pr_url": pr_url},
            "terminal_pr_cleanup": {"manual": True, "manual_pr_id": None},
        }
    elif case in already_done:
        initial_metadata = {"terminal_pr_cleanup": False}
        if (
            case
            in {"retired-aged", "retired-relinked", "retired-reopened"}
            | reopened_before_system_done
        ):
            initial_metadata["manual_close_renewal_pr"] = pr_url

    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, pr_url, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Manual close', ?, 'human', ?, ?, 1, 1)",
            (
                task_id,
                default_board,
                initial_status,
                pr_url,
                json.dumps(initial_metadata),
            ),
        )
        if case in already_done - {"legacy"}:
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'dispatcher', 'manual_close_unverified', 'Renew authorization', ?)",
                (task_id, 1 if case == "retired-aged" else int(time.time())),
            )
        conn.commit()
        if case == "retired-aged":
            assert prune_old_activity(conn, retention_days=1, vacuum=False) >= 1
            assert not conn.execute(
                "SELECT 1 FROM task_activity WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            conn.commit()

    reads = []

    def read_pr(url, cwd):
        reads.append((url, cwd))
        if case == "unavailable":
            return {}
        if case == "relinked":
            with get_db_conn() as conn:
                conn.execute("PRAGMA busy_timeout = 1")
                conn.execute("BEGIN IMMEDIATE")  # The move must not hold the writer.
                conn.execute(
                    "UPDATE tasks SET pr_url = ? WHERE id = ?",
                    (replacement_url, task_id),
                )
                conn.commit()
        return {
            "url": url,
            "id": "PR_verified",
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "headRefName": f"task/{task_id}",
            "isCrossRepository": False,
            "headRepository": {"id": "R_verified"},
        }

    monkeypatch.setattr("dispatcher.scheduler._read_pr_for_branch_cleanup", read_pr)
    if case in already_done:
        automated = api_client.post(
            f"{task_url}/move", json={"status": "done", "actor": "system"}
        )
        assert automated.status_code == 200, automated.text
        assert reads == []
    if case in {"retired-relinked", "old-audit-relinked"}:
        for link in (replacement_url, pr_url):
            relinked = api_client.patch(task_url, json={"pr_url": link})
            assert relinked.status_code == 200, relinked.text
    if case == "retired-aged":
        edited = api_client.patch(task_url, json={"title": "Renamed while Done"})
        assert edited.status_code == 200, edited.text
    if case in reopened_before_system_done:
        if case == "retired-defect-system-done":
            reopened = api_client.post(
                f"{task_url}/report-bug",
                json={
                    "title": "Report a defect",
                    "actor": "user",
                    "create_issue": False,
                },
            )
            expected_status = "blocked"
            assert reopened.status_code == 200, reopened.text
            assert reopened.json()["issue_created"] is False
        else:
            endpoint = "triage" if case == "retired-triage-system-done" else "move"
            reopened = api_client.post(
                f"{task_url}/{endpoint}", json={"status": "triage", "actor": "user"}
            )
            assert reopened.status_code == 200, reopened.text
            expected_status = "triage"
        with get_db_conn() as conn:
            status, raw_metadata = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert status == expected_status
        assert "manual_close_renewal_pr" not in json.loads(raw_metadata)
        completed = api_client.post(
            f"{task_url}/move", json={"status": "done", "actor": "system"}
        )
        assert completed.status_code == 200, completed.text
        assert completed.json()["status"] == "done"
    if case == "retired-reopened":
        reopened = api_client.post(
            f"{task_url}/move", json={"status": "todo", "actor": "user"}
        )
        assert reopened.status_code == 200, reopened.text
    actor = "system" if case == "automated" else "user"
    response = api_client.post(
        f"{task_url}/move", json={"status": "done", "actor": actor}
    )
    with get_db_conn() as conn:
        status, saved_pr, raw_metadata = conn.execute(
            "SELECT status, pr_url, metadata FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    metadata = json.loads(raw_metadata)
    no_renewal = (
        case
        in {"automated", "retired-relinked", "old-audit-relinked"}
        | reopened_before_system_done
    )
    assert reads == ([] if no_renewal else [(pr_url, None)])
    assert "manual_close_renewal_pr" not in metadata
    if case == "automated":
        # The execution conflict is scoped to the row, not the actor: an
        # automated Done move of a running row with no current worker
        # execution is refused before any GitHub verification, and the row
        # is unchanged. The dispatcher marks a merged task Done through its
        # own persistence, not through this route.
        assert response.status_code == 409, response.text
        assert "no current worker execution" in response.json()["detail"]
        assert status == "running" and saved_pr == pr_url
        assert metadata == {}
        return
    if case in ("unavailable", "relinked"):
        assert response.status_code == 409, response.text
        assert "move to Done again" in response.json()["detail"]
        assert status == "todo" and "close_pr" not in metadata
        assert saved_pr == (replacement_url if case == "relinked" else pr_url)
    else:
        assert response.status_code == 200, response.text
        assert status == "done" and saved_pr == pr_url
        if no_renewal:
            assert "close_pr" not in metadata
        else:
            assert metadata["terminal_pr_cleanup"] is False
            assert metadata["close_pr"] == {
                "pr_url": pr_url,
                "manual_pr_id": "PR_verified",
                "branch_lease": {
                    "remote": "https://github.com/example/repo.git",
                    "head": "a" * 40,
                    "repo_id": "R_verified",
                },
            }


@pytest.mark.parametrize(
    "intent_key",
    ["review_park_cleanup", "pending_review_park_cleanup", "review_cap_checkout"],
)
def test_review_park_recover_cuts_off_provisioning_before_retirement(
    api_client, default_board, git_repo, tmp_path, intent_key
):
    import json
    import subprocess

    from dashboard.db import get_db_conn
    from dispatcher.worktree import (
        _provisioned_terminal_inventory,
        _record_review_checkout_provision,
        _terminal_worktree_identity,
    )

    task_id = "zf-provision-after-review-park"
    checkout = str((tmp_path / "checkout").resolve())
    pr_url = "https://github.com/example/repo/pull/1"
    branch = f"task/{task_id}"
    metadata = {
        "review_cap_reached": True,
        "blocked_reason_type": "human-gate",
        intent_key: {"pr_url": "https://github.com/example/repo/pull/1"},
    }

    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    def provision(conn, now):
        identity = _terminal_worktree_identity(checkout)
        assert identity is not None
        inventory = {checkout: identity}
        _record_review_checkout_provision(
            conn.cursor(), {"id": task_id}, checkout, inventory, now
        )
        return inventory

    git("worktree", "add", "-b", branch, checkout)
    if intent_key == "review_cap_checkout":
        from dispatcher.scheduler import _checkout_revision

        metadata[intent_key] = {
            "path": checkout,
            "pr_url": pr_url,
            "revision": list(_checkout_revision(checkout)),
        }
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, "
            "workspace_path, pr_url, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Review park', 'blocked', 'human', ?, ?, ?, 1, 1)",
            (task_id, default_board, checkout, pr_url, json.dumps(metadata)),
        )
        old_inventory = provision(conn, 1)
        conn.commit()

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/recover", json={"actor": "user"}
    )
    assert response.status_code == 200, response.text
    with get_db_conn() as conn:
        task = conn.execute(
            "SELECT status, metadata, updated_at FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert task["status"] == "todo"
        saved = json.loads(task["metadata"])
        assert saved["terminal_pr_cleanup"] is False
        assert intent_key not in saved
        assert _provisioned_terminal_inventory(conn.cursor(), task_id, checkout) is None
        assert _terminal_worktree_identity(checkout) == old_inventory[checkout]

        git("worktree", "remove", checkout)
        git("worktree", "add", checkout, branch)
        # The event order, not second-resolution timestamps, defines the cutoff.
        new_inventory = provision(conn, task["updated_at"])
        assert new_inventory != old_inventory
        assert (
            _provisioned_terminal_inventory(conn.cursor(), task_id, checkout)
            == new_inventory
        )


@pytest.mark.parametrize("action", ["relink", "reopen"])
def test_operator_checkout_ownership_change_retires_legacy_cap_fact(
    api_client,
    default_board,
    action,
):
    import json

    from dashboard.db import get_db_conn

    task_id = "zf-legacy-cap-ownership-change"
    pr_url = "https://github.com/example/repo/pull/1"
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    fact = {"path": "/legacy/checkout", "pr_url": pr_url, "revision": None}
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, workspace_path, "
            "pr_url, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Cutover', 'done', 'human', ?, ?, ?, 1, 1)",
            (
                task_id,
                default_board,
                fact["path"],
                pr_url,
                json.dumps({"review_cap_checkout": fact}),
            ),
        )
        conn.commit()

    assert (
        api_client.patch(task_url, json={"title": "No ownership change"}).status_code
        == 200
    )
    with get_db_conn() as conn:
        saved = conn.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert json.loads(saved["metadata"])["review_cap_checkout"] == fact
    if action == "relink":
        response = api_client.patch(
            task_url, json={"pr_url": "https://github.com/example/repo/pull/2"}
        )
    else:
        response = api_client.post(
            f"{task_url}/move", json={"status": "todo", "actor": "user"}
        )
    assert response.status_code == 200, response.text
    with get_db_conn() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        saved = json.loads(task["metadata"])
        assert "review_cap_checkout" not in saved
        assert saved["terminal_pr_cleanup"] is False
        assert task["workspace_path"] == fact["path"]
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM task_activity WHERE task_id = ? AND action = "
                "'terminal_checkout_cleanup_retired'",
                (task_id,),
            ).fetchone()[0]
            == 1
        )


def test_recovered_legacy_cap_packages_and_routes_fresh_review_without_replacing_checkout(
    api_client,
    default_board,
    git_repo,
    tmp_path,
    monkeypatch,
):
    import json
    import subprocess
    from datetime import datetime, timezone
    from unittest.mock import Mock

    import dispatcher
    from dashboard.db import get_db_conn, prune_old_activity, row_to_dict
    from dashboard.pipeline_status import apply_status, read_facts
    from dispatcher import scheduler
    from dispatcher.worktree import _terminal_worktree_identity

    task_id = "zf-cutover-packaging"
    pr_url = "https://github.com/example/repo/pull/1"
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(tmp_path / "workspaces"))
    _, task_root = scheduler._task_worktree_boundary(default_board, task_id, git_repo)
    task_root.mkdir(parents=True)
    checkout = task_root / git_repo.name
    subprocess.run(
        ["git", "worktree", "add", "-b", f"task/{task_id}", str(checkout)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    original = _terminal_worktree_identity(str(checkout), strict=True)
    assert original is not None
    metadata = {
        "review_cap_checkout": {
            "path": str(checkout),
            "pr_url": pr_url,
            "revision": list(scheduler._checkout_revision(str(checkout))),
        }
    }
    with get_db_conn() as conn:
        db_path = scheduler.database_path_for_connection(conn)
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, workspace_path, "
            "pr_url, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'Cutover', 'blocked', 'human', ?, ?, ?, 1, 1)",
            (task_id, default_board, str(checkout), pr_url, json.dumps(metadata)),
        )
        conn.commit()

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/recover",
        json={"actor": "user"},
    )
    assert response.status_code == 200, response.text
    with get_db_conn() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert (task["status"], task["assignee"]) == ("todo", "zf-builder")
        saved = json.loads(task["metadata"])
        assert "review_cap_checkout" not in saved
        assert saved["terminal_pr_cleanup"] is False
        # Model an accepted Done report after this builder detached.
        conn.execute(
            "UPDATE tasks SET status = 'running', metadata = ? WHERE id = ?",
            (
                json.dumps(
                    dict(saved, awaiting_pr=True, legacy_packaging_worker_detached=True)
                ),
                task_id,
            ),
        )
        conn.commit()

    feedback = {
        "comment_id": "fresh-review",
        "author": "trusted-reviewer",
        "body": "Please handle missing configuration.",
        "state": "CHANGES_REQUESTED",
        "created_at": datetime.fromtimestamp(
            saved["review_checkout_journal_retired_at"]["at"] + 1,
            tz=timezone.utc,
        ).isoformat(),
    }
    pending_feedback = []
    real_run = subprocess.run

    def observe(args, *rest, **kwargs):
        if args[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps(
                    {
                        "state": "OPEN",
                        "url": pr_url,
                        "id": "PR_cutover",
                        "headRefOid": "a" * 40,
                        "mergeable": "MERGEABLE",
                        "reviewDecision": "CHANGES_REQUESTED"
                        if pending_feedback
                        else "",
                        "reviews": [],
                        "comments": [],
                    }
                ),
            )
        return real_run(args, *rest, **kwargs)

    def deliver_packaged_pr(
        conn, cursor, row, _meta, workspace, repo, board, tenant, db, now
    ):
        return scheduler._route_pr_to_reviewer(
            conn,
            cursor,
            row,
            workspace,
            repo,
            board,
            tenant,
            db,
            now,
            pr_url,
            False,
            scheduler.StepTracker(task_id),
        )

    package = Mock(side_effect=deliver_packaged_pr)
    remove = Mock()
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    monkeypatch.setenv("ZEROFACTORY_MAX_REVIEW_ROUNDS", "3")
    monkeypatch.setattr(
        dispatcher, "get_dispatcher_lock_path", lambda: tmp_path / "cycle.lock"
    )
    monkeypatch.setattr(dispatcher, "reap_active_workers", lambda *a, **kw: 0)
    monkeypatch.setattr(dispatcher, "reap_active_scanners", lambda *a, **kw: 0)
    monkeypatch.setattr(dispatcher, "clean_stale_git_locks", lambda *a, **kw: None)
    monkeypatch.setattr(dispatcher, "resolve_task_repo_path", lambda *a, **kw: git_repo)
    monkeypatch.setattr(dispatcher, "_remove_worktree", remove)
    monkeypatch.setattr(dispatcher, "setup_worktree", Mock(return_value=str(checkout)))
    monkeypatch.setattr(
        dispatcher, "fetch_pr_review_comments", lambda **kw: pending_feedback
    )
    monkeypatch.setattr(scheduler.subprocess, "run", observe)
    monkeypatch.setattr(scheduler, "_package_candidate_safely", package)

    assert scheduler.run_dispatch_cycle(db_path)["ok"] is True
    package.assert_called_once()
    assert package.call_args.args[2]["id"] == task_id
    assert package.call_args.args[3]["awaiting_pr"] is True
    assert package.call_args.args[4] == str(checkout)
    with get_db_conn() as conn:
        reviewer = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert (reviewer["status"], reviewer["assignee"]) == ("todo", "zf-reviewer")
        assert reviewer["workspace_path"] == str(checkout)
        # The review worker parks after review. Preserve work left unpublished.
        conn.execute(
            "UPDATE tasks SET status = 'blocked', blocked_reason = 'changes-requested' WHERE id = ?",
            (task_id,),
        )
        conn.commit()
    unpublished = checkout / "unpublished.txt"
    unpublished.write_text("local work to keep")
    pending_feedback.append(feedback)
    stopped = Mock(side_effect=[False, True])
    monkeypatch.setattr(scheduler, "_stop_polled_review_worker", stopped)

    assert scheduler.run_dispatch_cycle(db_path)["ok"] is True
    with get_db_conn() as conn:
        parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert parked["status"] == "blocked"
        assert "processed_review_comment_ids" not in json.loads(parked["metadata"])
        assert not conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id = ? AND body LIKE '%missing configuration%'",
            (task_id,),
        ).fetchone()

    assert scheduler.run_dispatch_cycle(db_path)["ok"] is True
    assert stopped.call_count == 2
    with get_db_conn() as conn:
        rebuilt = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        assert (rebuilt["status"], rebuilt["assignee"]) == ("todo", "zf-builder")
        assert rebuilt["blocked_reason"] is None
        assert rebuilt["workspace_path"] == str(checkout)
        routed_meta = json.loads(rebuilt["metadata"])
        assert routed_meta["terminal_pr_cleanup"] is False
        assert routed_meta["processed_review_comment_ids"] == [feedback["comment_id"]]
        assert "pending_review_builder_route" not in routed_meta
        audit_sql = (
            "SELECT action, details, created_at FROM task_activity "
            "WHERE task_id = ? AND action IN ('changes_requested', 'update') ORDER BY id"
        )
        before_relink = [tuple(row) for row in conn.execute(audit_sql, (task_id,))]
        (feedback_at,) = [
            at for action, _, at in before_relink if action == "changes_requested"
        ]
        assert not conn.execute(
            "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'review_refresh_checkout_captured'",
            (task_id,),
        ).fetchone()
    assert unpublished.read_text() == "local work to keep"
    remove.assert_not_called()
    assert _terminal_worktree_identity(str(checkout), strict=True) == original

    endpoint = f"/api/plugins/zerofactory/tasks/{task_id}"
    replacement_pr = "https://github.com/example/repo/pull/2"
    rolled_back_at = feedback_at - 2 * 86400
    with monkeypatch.context() as rollback:
        rollback.setattr("dashboard.routes.tasks.time.time", lambda: rolled_back_at)
        relinked = api_client.patch(endpoint, json={"pr_url": replacement_pr})
    assert relinked.status_code == 200, relinked.text

    def assert_ordinary_build():
        with get_db_conn() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            task = row_to_dict(row)
            tasks = [task]
            apply_status(tasks, read_facts(cursor, tasks, db_path), db_path)
        assert task["pr_url"] == replacement_pr
        status = task["pipeline_status"]
        assert (status["key"], status["label"], status["reason"]) == (
            "building_queued",
            "Queued for implementation",
            None,
        )

    assert_ordinary_build()
    with get_db_conn() as conn:
        after_relink = [tuple(row) for row in conn.execute(audit_sql, (task_id,))]
        ((action, details, at),) = after_relink[len(before_relink) :]
        assert action == "update"
        assert "checkout ownership changed" in details
        assert at == rolled_back_at
        with monkeypatch.context() as retention:
            retention.setattr("dashboard.db.time.time", lambda: feedback_at + 1)
            assert prune_old_activity(conn, retention_days=1, vacuum=False) >= 1
        conn.commit()
        assert [
            tuple(row) for row in conn.execute(audit_sql, (task_id,))
        ] == before_relink
    assert_ordinary_build()


@pytest.mark.parametrize(
    ("route", "starting_status", "evidence"),
    [
        ("recover", "running", "exact"),
        ("recover", "running", "missing_proof"),
        ("recover", "running", "worker_pid"),
        ("recover", "running", "new_claim"),
        ("recover", "running", "ongoing"),
        ("recover", "running", "unconfirmed"),
        ("recover", "running", "ledger"),
        ("recover", "todo", "exact"),
        ("move", "running", "exact"),
        ("move", "running", "missing_proof"),
        ("move", "running", "ongoing"),
        ("move", "running", "unconfirmed"),
        ("move", "todo", "exact"),
        ("move", "todo", "missing_proof"),
        ("move", "todo", "aborted"),
    ],
)
def test_requeue_clears_only_the_reaper_proven_legacy_handoff(
    api_client, default_board, monkeypatch, route, starting_status, evidence
):
    import json
    from unittest.mock import Mock

    import dispatcher
    from dashboard.db import get_db_conn
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    stop_worker = Mock(side_effect=AssertionError("No worker stop expected"))
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop_worker)

    task_id = "zf-requeue-legacy-handoff"
    pr_url = "https://github.com/justr0/zerofactory/pull/164"
    metadata = {
        "awaiting_pr": True,
        "legacy_packaging_worker_detached": True,
        "reviewer_handoff_pending": True,
        "last_reviewer_handoff_error": "Previously unable to complete the handoff.",
    }
    if starting_status == "todo":
        metadata.pop("awaiting_pr")
    worker_pid = None
    if evidence == "missing_proof":
        metadata.pop("legacy_packaging_worker_detached")
    elif evidence == "worker_pid":
        worker_pid = 4242
    elif evidence == "new_claim":
        metadata.update(worker_execution_id="new-execution", spawning_at=2)
    elif evidence in {"ongoing", "aborted"}:
        metadata["sessions"] = [{"status": evidence, "pid": 4242}]
    elif evidence == "unconfirmed":
        metadata["reviewer_handoff_worker_stop_unconfirmed"] = True

    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at, pr_url, worker_pid) "
            "VALUES (?, ?, 'Legacy packaging', ?, 'zf-builder', ?, 1, 1, ?, ?)",
            (
                task_id,
                default_board,
                starting_status,
                json.dumps(metadata),
                pr_url,
                worker_pid,
            ),
        )
        if evidence == "ledger":
            _ensure_superseded_worker_stop_table(conn.cursor())
            conn.execute(
                "INSERT INTO superseded_worker_stops "
                "(task_id, worker_execution_id, pid, created_at, state) "
                "VALUES (?, 'unresolved-execution', 4242, 1, 'quarantined')",
                (task_id,),
            )
        conn.commit()

    payload = {"actor": "user"}
    if route == "move":
        payload["status"] = "todo"
    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/{route}", json=payload
    )
    stop_worker.assert_not_called()
    refused_move = route == "move" and starting_status == "running"
    if refused_move:
        # A running row without a current worker execution answers 409
        # through the move route and stays unchanged; only Recover requeues.
        assert response.status_code == 409, response.text
        assert "no current worker execution" in response.json()["detail"]
        expected_status = starting_status
    else:
        assert response.status_code == 200, response.text
        expected_status = "todo"
        assert response.json()["status"] == expected_status

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT status, assignee, metadata, pr_url, worker_pid, started_at "
            "FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        assert (row["status"], row["assignee"]) == (expected_status, "zf-builder")
        assert (row["pr_url"], row["worker_pid"], row["started_at"]) == (
            pr_url,
            worker_pid,
            None,
        )
        saved = json.loads(row["metadata"])
        if refused_move:
            assert saved == metadata
            return
        assert "awaiting_pr" not in saved
        if evidence == "exact":
            for key in (
                "legacy_packaging_worker_detached",
                "reviewer_handoff_pending",
                "last_reviewer_handoff_error",
                "reviewer_handoff_worker_stop_unconfirmed",
                "sessions",
            ):
                assert key not in saved
        else:
            retained_keys = set(metadata) - {"awaiting_pr"}
            if route == "recover":
                retired = {
                    "reviewer_handoff_pending",
                    "last_reviewer_handoff_error",
                    "reviewer_handoff_worker_stop_unconfirmed",
                }
                if evidence == "new_claim":
                    assert saved["recovered_worker_execution_id"] == "new-execution"
                    retired.update(("worker_execution_id", "spawning_at"))
                assert retired.isdisjoint(saved)
                retained_keys -= retired
            if route == "move" and evidence == "ongoing":
                # Ordinary requeue may close a session record; it must not
                # mistake that change for prior evidence of detachment.
                assert saved["sessions"][0]["status"] == "aborted"
                retained_keys.remove("sessions")
            assert {key: saved[key] for key in retained_keys} == {
                key: metadata[key] for key in retained_keys
            }
        if evidence == "ledger":
            assert (
                conn.execute(
                    "SELECT state FROM superseded_worker_stops WHERE task_id = ?",
                    (task_id,),
                ).fetchone()[0]
                == "quarantined"
            )


@pytest.mark.parametrize(
    ("next_step", "linked_matches"),
    [
        ("move", True),
        ("recover", True),
        ("move", False),
        ("stop-fails", True),
        ("missing-identity", True),
        ("transition-refuses", True),
    ],
)
def test_human_hold_of_unconfirmed_accepted_pr_handoff(
    api_client, default_board, initialized_db, monkeypatch, next_step, linked_matches
):
    import json
    import sqlite3
    from unittest.mock import Mock

    import dispatcher
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks as tasks_routes
    from dispatcher import process_manager
    from dispatcher.worker_handoff import with_execution_token

    monkeypatch.setenv("ZEROFACTORY_SKIP_DISPATCHER", "1")
    task_id = "zf-hold-accepted-pr"
    pr_url = "https://github.com/justr0/zerofactory/pull/164"
    pid, started_at = 4242, 20
    execution_id = "1" * 32
    identity = {
        "version": 2,
        "pid": pid,
        "pgid": pid,
        "pid_namespace": [4, 9],
        "start_time": 10,
        "boot_id": "test-boot",
        "token": "a" * 32,
        "db_path": str(initialized_db),
    }
    active = {
        "status": "ongoing",
        "agent": "zf-builder",
        "pid": pid,
        "started_at": started_at,
        "ended_at": None,
        "session_id": "active-session",
    }
    earlier = {
        **active,
        "status": "finished",
        "started_at": 2,
        "ended_at": 8,
        "session_id": "earlier-session",
    }
    metadata = {
        "awaiting_pr": True,
        "reviewer_handoff_pending": True,
        "reviewer_handoff_worker_stop_unconfirmed": True,
        "last_reviewer_handoff_error": "Could not stop the builder.",
        "blocked_reason_type": "changes-requested",
        "pr_number": 164,
        "worker_pid": pid,
        "worker_execution_id": execution_id,
        "started_at": started_at,
        "session_id": active["session_id"],
        "sessions": [earlier, active],
    }
    if next_step != "missing-identity":
        metadata["worker_process_identity"] = identity
    if next_step == "transition-refuses":
        # A pending outcome that no longer belongs to the current execution:
        # the stop confirms, and the transition's pending-outcome guard
        # refuses the hold instead.
        metadata["pending_worker_transition"] = {
            "status": "blocked",
            "blocked_reason": None,
            "target_assignee": "human",
            "metadata_patch": {},
            "actor": "zf-builder",
            "comment": None,
            "worker_execution_id": "execution-stale",
        }
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, "
            "created_at, updated_at, pr_url, worker_pid, started_at) "
            "VALUES (?, ?, 'Accepted PR', 'running', 'zf-builder', ?, 1, 1, ?, ?, ?)",
            (task_id, default_board, json.dumps(metadata), pr_url, pid, started_at),
        )
        conn.commit()

    def snapshot():
        with get_db_conn() as conn:
            return dict(
                conn.execute(
                    "SELECT status, assignee, metadata, worker_pid, started_at, pr_url "
                    "FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            )

    profile_paths = {
        profile: initialized_db.parent / f"{profile}-state.db"
        for profile in ("zf-builder", "zf-reviewer")
    }
    linked_id = active["session_id"]
    exact_id = linked_id if linked_matches else "actual-builder-session"
    for path in profile_paths.values():
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, ended_at INTEGER)"
            )
            conn.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT)"
            )
            prompts = {linked_id: execution_id if linked_matches else "2" * 32}
            prompts[exact_id] = execution_id
            for session_id, token in prompts.items():
                conn.execute("INSERT INTO sessions (id) VALUES (?)", (session_id,))
                conn.execute(
                    "INSERT INTO messages VALUES (?, 'user', ?)",
                    (session_id, with_execution_token("Accepted PR", token)),
                )

    def resolve_profile(profile):
        assert snapshot()["status"] == "blocked"
        return profile_paths.get(profile)

    def ended_ids(profile):
        with sqlite3.connect(profile_paths[profile]) as conn:
            return {
                session_id
                for (session_id,) in conn.execute(
                    "SELECT id FROM sessions WHERE ended_at IS NOT NULL"
                )
            }

    monkeypatch.setattr(tasks_routes, "resolve_profile_state_db", resolve_profile)

    before = snapshot()
    terminate = Mock(return_value=next_step != "stop-fails")
    saved_at_cleanup = []
    cleanup = Mock(side_effect=lambda *_a, **_kw: saved_at_cleanup.append(snapshot()))
    stop = Mock(wraps=dispatcher.stop_task_worker)
    monkeypatch.setattr(process_manager, "terminate_worker_process", terminate)
    monkeypatch.setattr(process_manager, "cleanup_stopped_task_worker", cleanup)
    monkeypatch.setattr(dispatcher, "stop_task_worker", stop)
    task_url = f"/api/plugins/zerofactory/tasks/{task_id}"
    hold = api_client.post(
        f"{task_url}/move", json={"status": "human", "actor": "user"}
    )
    if next_step == "missing-identity":
        stop.assert_not_called()
        terminate.assert_not_called()
    else:
        stop.assert_called_once()
        stop_args = stop.call_args.kwargs
        assert stop_args["pid"] == pid
        assert stop_args["identity"] == identity
        assert stop_args["execution_id"] == execution_id
        assert stop_args["defer_cleanup"] is True
        assert stop_args["worker_teardown_snapshot"] == {
            key: value for key, value in before.items() if key != "pr_url"
        }
        terminate.assert_called_once()

    if next_step in {"stop-fails", "missing-identity"}:
        assert hold.status_code == 409, hold.text
        assert hold.json()["outcome"] == "unconfirmed"
        if next_step == "stop-fails":
            # The unconfirmed shape carries the typed refusal's own message
            # instead of the generic replaced reason.
            assert (
                hold.json()["reason"]
                == f"Could not confirm worker process-group teardown for task {task_id}"
            )
        else:
            assert hold.json()["reason"] == (
                "Worker stop remains unconfirmed; task state and occupancy "
                "evidence were preserved."
            )
        assert snapshot() == before
        cleanup.assert_not_called()
        assert ended_ids("zf-builder") == set()
        assert ended_ids("zf-reviewer") == set()
        return

    if next_step == "transition-refuses":
        # The stop confirmed, but the transition's pending-outcome guard
        # refused: the hold keeps the unconfirmed shape from the transition
        # boundary too, with the typed refusal as its reason.
        assert hold.status_code == 409, hold.text
        assert hold.json()["outcome"] == "unconfirmed"
        assert "requires confirmed teardown" in hold.json()["reason"]
        assert snapshot() == before
        cleanup.assert_not_called()
        return

    assert hold.status_code == 200, hold.text
    assert hold.json()["status"] == "blocked"
    held = snapshot()
    assert (held["status"], held["assignee"]) == ("blocked", "human")
    assert (held["worker_pid"], held["started_at"], held["pr_url"]) == (
        None,
        None,
        pr_url,
    )
    held_meta = json.loads(held["metadata"])
    just_stopped = held_meta["sessions"][1]
    assert just_stopped["ended_at"] >= started_at
    assert ended_ids("zf-builder") == {exact_id}
    assert ended_ids("zf-reviewer") == set()
    assert held_meta == {
        "pr_number": 164,
        "operator_pr_hold": True,
        "blocked_reason_type": "human-gate",
        "sessions": [
            earlier,
            {**active, "status": "aborted", "ended_at": just_stopped["ended_at"]},
        ],
    }
    cleanup.assert_called_once()
    assert saved_at_cleanup == [held]

    patch_hold = api_client.patch(
        task_url, json={"metadata": {"operator_pr_hold": False}}
    )
    assert patch_hold.status_code == 400, patch_hold.text
    assert snapshot() == held

    payload = {"actor": "user"}
    if next_step == "move":
        payload["status"] = "todo"
    automated = api_client.post(
        f"{task_url}/{next_step}", json={**payload, "actor": "zf-orchestrator"}
    )
    assert automated.status_code == 409, automated.text
    assert snapshot() == held
    requeue = api_client.post(f"{task_url}/{next_step}", json=payload)
    assert requeue.status_code == 200, requeue.text
    queued = snapshot()
    assert (queued["status"], queued["assignee"]) == ("todo", "zf-builder")
    assert (queued["worker_pid"], queued["started_at"], queued["pr_url"]) == (
        None,
        None,
        pr_url,
    )
    queued_meta = json.loads(queued["metadata"])
    assert queued_meta["sessions"] == held_meta["sessions"]
    assert queued_meta["pr_number"] == 164
    for key in (
        "awaiting_pr",
        "reviewer_handoff_pending",
        "reviewer_handoff_worker_stop_unconfirmed",
        "last_reviewer_handoff_error",
        "operator_pr_hold",
    ):
        assert key not in queued_meta
    terminate.assert_called_once()
    cleanup.assert_called_once()
