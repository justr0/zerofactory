"""Integration tests for Task API endpoints (/api/plugins/zerofactory/tasks)."""

import json
import subprocess
from collections.abc import Mapping

from fastapi.testclient import TestClient
import pytest

from dashboard.db import get_db_conn


def test_task_lifecycle_crud(api_client: TestClient, default_board: str):
    """Verify task creation, details fetch, updating, moving, and listing."""
    # 1. Create task
    create_res = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Build Integration Test Suite",
            "description": "Create modular pytest suites",
            "board_slug": default_board,
            "status": "triage",
            "priority": "P1",
            "assignee": "zf-builder",
        },
    )
    assert create_res.status_code == 200
    task_id = create_res.json()["id"]
    assert task_id.startswith("zf-")

    # 2. Get task
    get_res = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}")
    assert get_res.status_code == 200
    task = get_res.json()["task"]
    assert task["title"] == "Build Integration Test Suite"
    assert task["status"] == "triage"
    assert task["priority"] == "P1"

    # 3. Move task
    move_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )
    assert move_res.status_code == 200
    assert move_res.json()["status"] == "todo"

    # 4. Update task
    update_res = api_client.patch(
        f"/api/plugins/zerofactory/tasks/{task_id}",
        json={"title": "Build Integration Test Suite (Updated)", "priority": "P0"},
    )
    assert update_res.status_code == 200
    assert update_res.json()["ok"] is True

    # 5. Add comment
    comment_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/comments",
        json={"author": "zf-reviewer", "body": "Looking good so far!"},
    )
    assert comment_res.status_code == 200

    # 6. Verify comments & activities in details
    task_updated = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
        "task"
    ]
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
        assert response.json()["detail"] == "Checkout provisioning metadata is reserved."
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
            "board_slug": default_board,
            "workspace_path": before["workspace_path"],
            "metadata": {"note": "updated"},
        },
    )
    assert edited.status_code == 200
    after = _task_row(task_id)
    assert after is not None
    assert after["title"] == "Edited title"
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
    api_client: TestClient, default_board: str, metadata: str, expected_progress: bool
):
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={"title": "Metadata listing regression", "board_slug": default_board},
    ).json()["id"]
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
    api_client: TestClient,
    default_board: str,
    turn_count: object,
    message_count: object,
    expected_turns: int,
    expected_messages: int,
):
    created = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Malformed session counter listing",
            "board_slug": default_board,
            "metadata": {
                "sessions": [{"turn_count": turn_count, "message_count": message_count}]
            },
        },
    )
    assert created.status_code == 200
    task_id = created.json()["id"]

    response = api_client.get("/api/plugins/zerofactory/tasks")

    assert response.status_code == 200
    task = next(task for task in response.json()["tasks"] if task["id"] == task_id)
    assert task["session_progress"]["turn_count"] == expected_turns
    assert task["session_progress"]["message_count"] == expected_messages


@pytest.mark.parametrize("route", ["session", "sessions"])
def test_task_session_routes_share_response_and_not_found_behavior(
    api_client: TestClient, default_board: str, route: str
):
    created = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Session endpoint compatibility",
            "board_slug": default_board,
            "metadata": {
                "session_id": "session-1",
                "sessions": [{"session_id": "session-1", "status": "ongoing"}],
            },
        },
    )
    assert created.status_code == 200
    task_id = created.json()["id"]

    response = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}/{route}")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["session_progress"]["has_session"] is True
    assert body["sessions"] == body["session_progress"]["sessions"]
    assert body["sessions"][0]["session_id"] == "session-1"

    missing = api_client.get(f"/api/plugins/zerofactory/tasks/missing-task/{route}")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Task 'missing-task' not found"


def test_task_dependencies(api_client: TestClient, default_board: str):
    """Verify linking and unlinking task dependencies with repo_alias and link_type."""
    with get_db_conn() as conn:
        for alias in ("common-lib", "order-service", "api-gateway"):
            conn.execute(
                "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
                (default_board, alias, f"https://example.com/{alias}.git"),
            )
        conn.commit()

    t1_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Parent Task",
            "board_slug": default_board,
            "repo_alias": "common-lib",
        },
    ).json()["id"]
    t2_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Child Task",
            "board_slug": default_board,
            "repo_alias": "order-service",
        },
    ).json()["id"]

    # Verify repo_alias was set
    t1_data = api_client.get(f"/api/plugins/zerofactory/tasks/{t1_id}").json()["task"]
    assert t1_data["repo_alias"] == "common-lib"

    # Link t1 as blocking parent of t2
    link_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{t2_id}/dependencies",
        json={"parent_id": t1_id, "link_type": "blocks"},
    )
    assert link_res.status_code == 200
    assert link_res.json()["ok"] is True
    assert link_res.json()["link_type"] == "blocks"

    # Check child task shows parent dependency with link_type and repo_alias
    child_details = api_client.get(f"/api/plugins/zerofactory/tasks/{t2_id}").json()[
        "task"
    ]
    matching_parent = next(
        (p for p in child_details.get("parents", []) if p["id"] == t1_id), None
    )
    assert matching_parent is not None
    assert matching_parent["link_type"] == "blocks"
    assert matching_parent["repo_alias"] == "common-lib"

    # Test peer link relates_to
    t3_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Peer Task",
            "board_slug": default_board,
            "repo_alias": "api-gateway",
        },
    ).json()["id"]
    peer_link_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{t3_id}/dependencies",
        json={"parent_id": t2_id, "link_type": "relates_to"},
    )
    assert peer_link_res.status_code == 200
    assert peer_link_res.json()["link_type"] == "relates_to"

    # Delete link
    del_res = api_client.delete(
        f"/api/plugins/zerofactory/tasks/{t2_id}/dependencies/{t1_id}"
    )
    assert del_res.status_code == 200
    assert del_res.json()["ok"] is True

    # Check child task no longer has parent
    child_after = api_client.get(f"/api/plugins/zerofactory/tasks/{t2_id}").json()[
        "task"
    ]
    assert not any(parent["id"] == t1_id for parent in child_after.get("parents", []))


def test_task_grill_with_docs_triage_and_interview_reply(
    api_client: TestClient, default_board: str
):
    """Verify Grill-with-Docs triage dispatch and human interview reply workflow."""
    # 1. Create a task in blocked awaiting input
    create_res = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Add Database Sharding",
            "description": "Partition tenant database across nodes",
            "board_slug": default_board,
            "status": "blocked",
            "assignee": "zf-builder",
        },
    )
    assert create_res.status_code == 200
    task_id = create_res.json()["id"]

    # 2. Trigger Grill-with-Docs triage dispatch
    triage_res = api_client.post(f"/api/plugins/zerofactory/tasks/{task_id}/triage")
    assert triage_res.status_code == 200
    assert triage_res.json()["status"] == "triage"
    assert triage_res.json()["assignee"] == "zf-orchestrator"

    # Verify task state in database
    task_details = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
        "task"
    ]
    assert task_details["status"] == "triage"
    assert task_details["assignee"] == "zf-orchestrator"

    # 3. Simulate zf-orchestrator posting a Grill-with-Docs question
    question_body = (
        "### 🎯 Grill-with-Docs: Decision Required\n"
        "**Question:** Which partitioning key should be used for sharding?\n"
        "- [ ] **Option A:** Tenant ID hash (even distribution)\n"
        "- [ ] **Option B:** Geographic Region (latency optimized)\n"
        "**Documentation Context:** openwiki/architecture.md recommends tenant isolation."
    )
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/comments",
        json={"author": "zf-orchestrator", "body": question_body},
    )
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "awaiting_interview": True,
                        "blocked_reason": "stale",
                        "blocked_reason_type": "human-gate",
                    }
                ),
                task_id,
            ),
        )
        conn.commit()

    # 4. Human replies via interactive interview endpoint
    reply_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/interview-reply",
        json={
            "selection": "Option A: Tenant ID hash (even distribution)",
            "notes": "Ensure consistent hashing is used with 128 virtual nodes.",
            "advance": False,
        },
    )
    assert reply_res.status_code == 200
    assert reply_res.json()["ok"] is True
    assert reply_res.json()["status"] == "triage"

    # 5. Verify the comment and metadata were recorded
    task_after = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
        "task"
    ]
    comments = task_after.get("comments", [])
    assert any("[Grill-with-Docs Human Response]" in c["body"] for c in comments)
    assert any("Option A" in c["body"] for c in comments)
    assert any("consistent hashing" in c["body"] for c in comments)
    assert "awaiting_interview" not in task_after["metadata"]
    assert "blocked_reason" not in task_after["metadata"]
    assert "blocked_reason_type" not in task_after["metadata"]


@pytest.mark.parametrize("status", ["done", "running", "triage"])
def test_interview_reply_rejects_non_pending_task_without_mutation(
    api_client: TestClient, default_board: str, status: str
):
    """Replies are accepted only while a triage task explicitly awaits input."""
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Not awaiting interview",
            "board_slug": default_board,
            "status": status,
            "assignee": "zf-builder",
        },
    ).json()["id"]
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (
                json.dumps(
                    {"blocked_reason": "keep", "blocked_reason_type": "human-gate"}
                ),
                task_id,
            ),
        )
        conn.commit()

    before = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    reply_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/interview-reply",
        json={"selection": "Option A", "advance": False},
    )
    assert reply_res.status_code == 400
    after = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert after["status"] == before["status"]
    assert after["assignee"] == before["assignee"]
    assert after["metadata"] == before["metadata"]
    assert after["comments"] == before["comments"]
    assert after["activity"] == before["activity"]


def test_move_done_semantics_human_terminal_vs_agent_awaiting_pr(
    api_client: TestClient, default_board: str
):
    """A human move to 'done' is terminal (task is never re-dispatched), while an
    agent (zf-builder) move to 'done' flags the task for dispatcher PR packaging."""

    def _metadata(task_id: str) -> dict:
        task = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
            "task"
        ]
        meta = task.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta or "{}")
        return meta

    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Done Semantics Task",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-builder",
        },
    ).json()["id"]

    # Human closes the task -> terminal: no awaiting_pr flag set
    res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "user"},
    )
    assert res.status_code == 200
    assert _metadata(task_id).get("awaiting_pr") is None

    # Revive, then let the builder report completion -> PR packaging may proceed
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )
    assert _metadata(task_id).get("awaiting_pr") is None

    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', metadata = ? WHERE id = ?",
            (json.dumps({"worker_execution_id": "execution-current"}), task_id),
        )
        conn.commit()
    completion = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": "execution-current",
        },
    )
    assert completion.status_code == 200
    assert completion.json().get("ignored") is not True
    assert _metadata(task_id).get("awaiting_pr") is True
    assert _metadata(task_id).get("worker_execution_id") is None

    # Reviving clears the flag again so the task dispatches normally
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "zf-builder"},
    )
    assert _metadata(task_id).get("awaiting_pr") is None

    # A human close with an open PR additionally marks it for archival
    # (dispatcher closes the PR and deletes the remote branch)
    api_client.patch(
        f"/api/plugins/zerofactory/tasks/{task_id}",
        json={"pr_url": "https://github.com/example/repo/pull/42"},
    )
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "user"},
    )
    meta = _metadata(task_id)
    assert meta.get("close_pr") is True
    assert meta.get("awaiting_pr") is None

    # Reviving the task drops the archival marker as well
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )
    assert _metadata(task_id).get("close_pr") is None


def test_blocked_assigns_human_except_changes_requested(
    api_client: TestClient, default_board: str
):
    """'blocked' parks the task on the human queue (assignee=human); the sole
    exception is 'changes-requested', which is builder-bound feedback."""

    def _assignee(task_id: str) -> str:
        return api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
            "task"
        ]["assignee"]

    def _new_task(title: str) -> str:
        return api_client.post(
            "/api/plugins/zerofactory/tasks",
            json={
                "title": title,
                "board_slug": default_board,
                "status": "todo",
                "assignee": "zf-reviewer",
            },
        ).json()["id"]

    # 1. Reviewer verdict prose (classifies as human-gate) -> human queue
    t1 = _new_task("Approved Merge Gate")
    res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{t1}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "Human Review & Merge",
        },
    )
    assert res.status_code == 200
    assert _assignee(t1) == "human"

    # 2. Canonical 'approved' code -> human queue
    t2 = _new_task("Approved Canonical Code")
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{t2}/move",
        json={"status": "blocked", "actor": "zf-reviewer", "reason": "approved"},
    )
    assert _assignee(t2) == "human"

    # 3. 'changes-requested' is builder-bound feedback -> the handler leaves the
    #    assignee alone (the dispatcher routes the task to the builder)
    t3 = _new_task("Changes Requested Feedback")
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{t3}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "changes-requested",
        },
    )
    assert _assignee(t3) == "zf-reviewer"


def test_unknown_status_rejected(api_client: TestClient, default_board: str):
    """Unknown status values are rejected by the move endpoint."""
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Status validation",
            "board_slug": default_board,
            "status": "todo",
        },
    ).json()["id"]

    res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "bogus-status", "actor": "user"},
    )
    # Rejected by model validation (422) or status validation (400)
    assert res.status_code in (400, 422)


def test_patch_cannot_change_status(api_client: TestClient, default_board: str):
    """Status is a lifecycle transition owned by /move — PATCH must reject it."""
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Patch status guard",
            "board_slug": default_board,
            "status": "todo",
        },
    ).json()["id"]

    res = api_client.patch(
        f"/api/plugins/zerofactory/tasks/{task_id}",
        json={"status": "running"},
    )
    assert res.status_code == 400
    assert (
        api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"][
            "status"
        ]
        == "todo"
    )


def test_stale_agent_completion_cannot_clobber_parked_state(
    api_client: TestClient, default_board: str
):
    """Regression (zf-hdz-4dc03cee): a zombie builder's `move done` flipped an
    approved-for-merge task back to running and wiped its blocked_reason.

    'done' is strictly terminal and 'blocked' is a human/reviewer gate — stale
    worker completions must be ignored for both, except the builder-bound
    'changes-requested' park where finishing the fix is the desired outcome.
    (The reviewer parks its own task; a reviewer report on a builder-owned task
    is stale and covered by the re-route test below.)
    """
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Stale completion guard",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-reviewer",
        },
    ).json()["id"]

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
        check = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
            "task"
        ]
        assert check["status"] == "blocked"
        assert check["metadata"]["blocked_reason_type"] == parked_reason

    # Changes-requested remains builder-bound, but an untracked report is rejected.
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "changes-requested",
        },
    )
    stale_fix = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "zf-builder"},
    )
    assert stale_fix.json()["ignored"] is True

    # The next dispatcher-tracked builder execution can complete the fix.
    with get_db_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', metadata = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "blocked_reason_type": "changes-requested",
                        "worker_execution_id": "execution-fix",
                    }
                ),
                task_id,
            ),
        )
        conn.commit()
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
    api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "user"},
    )
    late_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "zf-builder"},
    )
    assert late_res.status_code == 200
    assert late_res.json()["ignored"] is True
    assert (
        api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"][
            "status"
        ]
        == "done"
    )


def test_late_builder_completion_rejected_after_reviewer_handoff(
    api_client: TestClient, default_board: str
):
    """A builder report from an untracked worker cannot reclaim reviewer work."""
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Reviewer handoff late completion",
            "board_slug": default_board,
            "status": "running",
            "assignee": "zf-reviewer",
            "metadata": {"review_round": 1},
        },
    ).json()["id"]

    before = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "zf-builder"},
    )

    assert response.status_code == 200
    assert response.json()["ignored"] is True
    after = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert after["status"] == before["status"] == "running"
    assert after["assignee"] == before["assignee"] == "zf-reviewer"
    assert after["metadata"] == before["metadata"]
    assert any(item["action"] == "move_rejected" for item in after["activity"])


def test_agent_running_or_done_report_requires_current_worker_execution(
    api_client: TestClient, default_board: str
):
    """Only the execution currently tracked for a running assignee can report completion."""
    endpoint = "/api/plugins/zerofactory/tasks"

    # No tracked execution: a workerless todo task cannot be claimed by an agent report.
    no_worker = api_client.post(
        endpoint,
        json={
            "title": "Workerless completion report",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-builder",
        },
    ).json()["id"]
    response = api_client.post(
        f"{endpoint}/{no_worker}/move",
        json={"status": "running", "actor": "zf-builder"},
    )
    assert response.status_code == 200
    assert response.json()["ignored"] is True
    task = api_client.get(f"{endpoint}/{no_worker}").json()["task"]
    assert task["status"] == "todo"
    assert task["metadata"].get("worker_execution_id") is None
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # Matching assignee is not enough when a running row has no tracked execution.
    workerless_running = api_client.post(
        endpoint,
        json={
            "title": "Workerless running completion report",
            "board_slug": default_board,
            "status": "running",
            "assignee": "zf-builder",
            "metadata": {"review_round": 1},
        },
    ).json()["id"]
    original_metadata = api_client.get(f"{endpoint}/{workerless_running}").json()[
        "task"
    ]["metadata"]
    response = api_client.post(
        f"{endpoint}/{workerless_running}/move",
        json={"status": "done", "actor": "zf-builder"},
    )
    assert response.status_code == 200
    assert response.json()["ignored"] is True
    task = api_client.get(f"{endpoint}/{workerless_running}").json()["task"]
    assert task["status"] == "running"
    assert task["metadata"] == original_metadata
    assert any(item["action"] == "move_rejected" for item in task["activity"])

    # A replacement builder has the same role but a different dispatcher execution id.
    replaced = api_client.post(
        endpoint,
        json={
            "title": "Replaced worker completion report",
            "board_slug": default_board,
            "status": "running",
            "assignee": "zf-builder",
            "metadata": {"worker_execution_id": "execution-new"},
        },
    ).json()["id"]
    response = api_client.post(
        f"{endpoint}/{replaced}/move",
        json={
            "status": "done",
            "actor": "zf-builder",
            "worker_execution_id": "execution-old",
        },
    )
    assert response.json()["ignored"] is True
    task = api_client.get(f"{endpoint}/{replaced}").json()["task"]
    assert task["status"] == "running"
    assert task["metadata"]["worker_execution_id"] == "execution-new"
    assert any(item["action"] == "move_rejected" for item in task["activity"])


def test_recovered_reviewer_marker_clears_when_task_ownership_changes(
    api_client: TestClient, default_board: str
):
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Recovered reviewer ownership change",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-reviewer",
            "metadata": {"reviewer_orphan_recovered": True},
        },
    ).json()["id"]

    response = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "assignee": "zf-builder", "actor": "user"},
    )

    assert response.status_code == 200
    task = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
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
    task_res = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "[Triage] [Bug] Session token serialization mismatch",
            "description": "Token signature mismatch across gateway and service",
            "board_slug": board_slug,
            "status": "triage",
            "priority": "P0",
            "target_repos": ["frontend", "backend"],
        },
    )
    assert task_res.status_code == 200
    parent_id = task_res.json()["id"]

    # Verify task details expose target_repos
    detail_res = api_client.get(f"/api/plugins/zerofactory/tasks/{parent_id}")
    assert detail_res.status_code == 200
    parent_task = detail_res.json()["task"]
    assert parent_task["status"] == "triage"
    assert parent_task.get("target_repos") == ["frontend", "backend"]

    # 3. Call split endpoint
    split_res = api_client.post(f"/api/plugins/zerofactory/tasks/{parent_id}/split")
    assert split_res.status_code == 200
    split_data = split_res.json()
    assert split_data["ok"] is True
    assert split_data["parent_task_id"] == parent_id
    created = split_data["created_tasks"]
    assert len(created) == 2

    front_task = next(c for c in created if c["repo_alias"] == "frontend")
    back_task = next(c for c in created if c["repo_alias"] == "backend")
    assert front_task["status"] == "todo"
    assert front_task["assignee"] == "zf-builder"
    assert back_task["status"] == "todo"
    assert back_task["assignee"] == "zf-builder"

    # 4. Verify parent task moved to done and has task_links and summary comments
    parent_after = api_client.get(f"/api/plugins/zerofactory/tasks/{parent_id}").json()[
        "task"
    ]
    assert parent_after["status"] == "done"
    assert parent_after["assignee"] == "zf-orchestrator"
    children = parent_after.get("children", [])
    assert len(children) == 2
    assert all(c["link_type"] == "relates_to" for c in children)
    comments = parent_after.get("comments", [])
    assert any("Triage Decomposition Complete" in c["body"] for c in comments)


def test_move_task_preserves_title_without_mutating(
    api_client: TestClient, default_board: str
):
    """Moving a task from triage to todo/running preserves the title intact as-is."""
    raw_title = "[Triage] [Bug] Invalid name in npm comman in readme.md"
    create_res = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": raw_title,
            "board_slug": default_board,
            "status": "triage",
            "assignee": "zf-orchestrator",
        },
    )
    assert create_res.status_code == 200
    task_id = create_res.json()["id"]

    # Orchestrator promotes single-repo task to todo
    move_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "todo",
            "assignee": "zf-builder",
            "actor": "zf-orchestrator",
        },
    )
    assert move_res.status_code == 200

    task = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert task["status"] == "todo"
    assert task["assignee"] == "zf-builder"
    assert task["title"] == raw_title


def test_4_column_move_human_and_stage_derivation(
    api_client: TestClient, default_board: str
):
    """Verify 4-column UI drop ('human' / 'todo'), stage derivation, and assignee auto-normalization."""
    create_res = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Stage Derivation Test",
            "board_slug": default_board,
            "status": "triage",
        },
    )
    assert create_res.status_code == 200
    task_id = create_res.json()["id"]

    t0 = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert t0["assignee"] == "human"
    assert t0["stage"] == "triage"
    assert t0["ui_column"] == "human"

    # Move from triage(human) -> todo without assignee auto-assigns zf-builder
    m1 = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )
    assert m1.status_code == 200
    t1 = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert t1["status"] == "todo"
    assert t1["assignee"] == "zf-builder"
    assert t1["stage"] == "building"
    assert t1["ui_column"] == "todo"

    # Drop onto 'human' column from todo maps to blocked(human)
    m2 = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "human", "actor": "user"},
    )
    assert m2.status_code == 200
    t2 = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert t2["status"] == "blocked"
    assert t2["assignee"] == "human"
    assert t2["stage"] == "blocked"
    assert t2["ui_column"] == "human"

    # Drop from blocked(human) back onto 'todo' auto-assigns zf-builder
    m3 = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "actor": "user"},
    )
    assert m3.status_code == 200
    t3 = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert t3["status"] == "todo"
    assert t3["assignee"] == "zf-builder"
    assert t3["stage"] == "building"
    assert t3["ui_column"] == "todo"


def test_late_report_from_earlier_stage_cannot_pull_rerouted_task_back(
    api_client: TestClient, default_board: str
):
    """Regression (zf-jae-035201b6): a task re-routed builder -> reviewer was pulled
    back to running/packaging by the builder whose terminate had been skipped, and
    later gated a second time by a reviewer that outlived its own re-route. A `done`
    or reviewer `blocked` report from the profile that no longer owns the task is
    stale and changes nothing."""
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Stale stage report guard",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-builder",
        },
    ).json()["id"]

    # builder's stage: a reviewer's block belongs to a later stage
    late_block = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "changes-requested",
        },
    )
    assert late_block.status_code == 200
    assert late_block.json()["ignored"] is True
    assert late_block.json()["status"] == "todo"

    # handed to the reviewer: the builder's late completion is stale
    move_res = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "todo", "assignee": "zf-reviewer", "actor": "user"},
    )
    assert move_res.status_code == 200
    late_done = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={"status": "done", "actor": "zf-builder"},
    )
    assert late_done.status_code == 200
    assert late_done.json()["ignored"] is True
    assert late_done.json()["status"] == "todo"

    detail = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()["task"]
    assert detail["status"] == "todo"
    assert detail["assignee"] == "zf-reviewer"
    assert "awaiting_pr" not in str(detail.get("metadata"))

    # the owner's own report still applies
    own = api_client.post(
        f"/api/plugins/zerofactory/tasks/{task_id}/move",
        json={
            "status": "blocked",
            "actor": "zf-reviewer",
            "reason": "changes-requested",
        },
    )
    assert own.status_code == 200
    assert not own.json().get("ignored")
    assert own.json()["status"] == "blocked"
    own_detail = api_client.get(f"/api/plugins/zerofactory/tasks/{task_id}").json()[
        "task"
    ]
    # the handler parks it; routing to the builder is the dispatcher's job
    assert own_detail["assignee"] == "zf-reviewer"
