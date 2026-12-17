from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from tests.e2e.parity import fixtures
from tests.e2e.parity.hosts import open_webapp_board


class ScenarioUnsupported(RuntimeError):
    pass


def _posted_to(response, path_suffix: str) -> bool:
    return response.request.method == "POST" and urlparse(response.url).path.endswith(
        path_suffix
    )


def _view_payload(response) -> dict:
    assert response.status == 200, f"GET {response.url}: HTTP {response.status}"
    payload = response.json()
    assert isinstance(payload, dict) and payload.get("ok") is True, (
        f"GET {response.url} did not report success: {payload!r}"
    )
    return payload


@dataclass
class ScenarioContext:
    host: str
    base_url: str
    page: object  # playwright.sync_api.Page
    expect: object  # playwright.sync_api.expect
    db_path: Path
    worker_state: dict  # {"worker": FakeWorker | None}
    refresh_worker: object  # re-seeds a live fake worker for stop_task
    profile: str | None = None  # second scratch-home profile the host serves, if any

    def open(self, query: str = "") -> None:
        url = f"{self.base_url}{query}"
        if self.host == "webapp":
            open_webapp_board(self.page, url)
        else:
            self.page.goto(url)

    def expect_view_response(
        self, path_suffix: str, *, profile: str | None = None, search: str | None = None
    ):
        def matches(response) -> bool:
            if response.request.method != "GET":
                return False
            url = urlparse(response.url)
            if not url.path.endswith(f"/api/plugins/zerofactory{path_suffix}"):
                return False
            query = (
                parse_qs(url.query) if profile is not None or search is not None else {}
            )
            return (profile is None or query.get("profile") == [profile]) and (
                search is None or query.get("search") == [search]
            )

        return self.page.expect_response(matches)

    def reset_queued_task(self) -> None:
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'todo', worker_pid = NULL, "
                "started_at = NULL, metadata = '{}' WHERE id = ?",
                (fixtures.TODO_ID,),
            )
            conn.commit()

    def card(self, task_id: str, title: str):
        return self.page.locator(
            f'[role="button"][aria-label="Open task {task_id}: {title}"]'
        )

    def lane(self, name: str):
        return self.page.get_by_role("heading", name=name).locator("xpath=../../..")

    def assert_worker_dead(self, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.worker_state["worker"].process.poll() is not None:
                return
            time.sleep(0.2)
        raise AssertionError("the fake worker process survived the stop request")


def board_renders_status_badges(ctx: ScenarioContext) -> None:
    ctx.refresh_worker()  # re-seed: an earlier host's stop_task parked it
    ctx.reset_queued_task()
    ctx.open()
    for lane in ("human", "todo", "running", "done"):
        ctx.expect(ctx.page.get_by_role("heading", name=lane)).to_be_visible()
    queued = ctx.card(fixtures.TODO_ID, fixtures.QUEUED_TITLE)
    ctx.expect(queued).to_be_visible()
    ctx.expect(queued.get_by_text("P2", exact=True)).to_be_visible()
    ctx.expect(queued.get_by_text("zf-builder", exact=True)).to_be_visible()
    ctx.expect(queued.locator("[data-pipeline-status]")).to_contain_text(
        "Queued for implementation"
    )
    ctx.expect(ctx.lane("running").get_by_text(fixtures.STOP_TITLE)).to_be_visible()
    ctx.expect(ctx.lane("human").get_by_text("Parity blocked task")).to_be_visible()


def task_detail_opens(ctx: ScenarioContext) -> None:
    ctx.reset_queued_task()
    ctx.open()
    card = ctx.card(fixtures.TODO_ID, fixtures.QUEUED_TITLE)
    ctx.expect(card).to_be_visible()
    card.click()
    dialog = ctx.page.get_by_role("dialog")
    ctx.expect(
        dialog.get_by_role("heading", name=fixtures.QUEUED_TITLE)
    ).to_be_visible()
    ctx.expect(dialog.locator("[data-pipeline-status]")).to_be_visible()
    dialog.get_by_role("button", name="Close dialog").click()
    ctx.expect(dialog).to_have_count(0)


def create_task(ctx: ScenarioContext) -> None:
    ctx.open()
    ctx.page.get_by_role("button", name="+ New Task").click()
    title = f"Parity created task {ctx.host} {secrets.token_hex(4)}"
    ctx.page.get_by_placeholder("e.g. Implement caching layer for Redis").fill(title)
    with ctx.page.expect_response(
        lambda response: _posted_to(response, "/tasks")
    ) as created:
        ctx.page.get_by_role("button", name="Create Task").click()
    assert created.value.status == 200, created.value.status
    task_id = created.value.json()["id"]
    ctx.expect(ctx.card(task_id, title)).to_be_visible()


def move_task_between_columns(ctx: ScenarioContext) -> None:
    ctx.reset_queued_task()
    ctx.open()
    card = ctx.card(fixtures.TODO_ID, fixtures.QUEUED_TITLE)
    ctx.expect(ctx.lane("todo").get_by_text(fixtures.QUEUED_TITLE)).to_be_visible(
        timeout=20_000
    )
    with ctx.page.expect_response(
        lambda response: _posted_to(response, f"/tasks/{fixtures.TODO_ID}/move")
    ) as moved:
        card.get_by_role(
            "button", name=f"Advance task {fixtures.TODO_ID} to next column"
        ).click()
    assert moved.value.status == 200, moved.value.status
    ctx.expect(ctx.lane("running").get_by_text(fixtures.QUEUED_TITLE)).to_be_visible()
    ctx.reset_queued_task()


def stop_task(ctx: ScenarioContext) -> None:
    ctx.refresh_worker()
    ctx.open()
    card = ctx.card(fixtures.STOP_ID, fixtures.STOP_TITLE)
    ctx.expect(card).to_be_visible(timeout=20_000)
    stop_button = card.get_by_role("button", name="Stop current task worker")
    ctx.expect(stop_button).to_be_visible(timeout=25_000)
    stop_button.click()
    dialog = ctx.page.get_by_role("dialog", name="Stop AI Session")
    ctx.expect(dialog).to_be_visible()
    with ctx.page.expect_response(
        lambda response: _posted_to(response, f"/tasks/{fixtures.STOP_ID}/stop")
    ) as stopped:
        dialog.get_by_role("button", name="Stop Session", exact=True).click()
    assert stopped.value.status == 200, stopped.value.status
    ctx.assert_worker_dead()


def settings_view(ctx: ScenarioContext) -> None:
    with ctx.expect_view_response("/settings") as settings:
        ctx.open()
        ctx.page.get_by_role("button", name="⚙️ Settings").click()
    max_active_tasks = _view_payload(settings.value)["settings"]["max_active_tasks"]
    assert max_active_tasks == 17, (
        f"Expected seeded WIP limit, got {max_active_tasks!r}"
    )
    ctx.expect(ctx.page.get_by_text("Zero Factory Global Settings")).to_be_visible()
    wip_limit = ctx.page.get_by_text("Max Active Tasks (WIP Limit)", exact=True)
    ctx.expect(wip_limit.locator("xpath=following-sibling::input")).to_have_value(
        str(max_active_tasks)
    )
    ctx.page.keyboard.press("Escape")
    ctx.expect(ctx.page.get_by_text("Zero Factory Global Settings")).to_have_count(0)


def sessions_view(ctx: ScenarioContext) -> None:
    ctx.open()
    ctx.page.get_by_role("button", name="🤖 Agents").click()
    sessions_tab = ctx.page.get_by_role("button", name="💬 AI Sessions")
    ctx.expect(sessions_tab).to_be_visible()
    with ctx.expect_view_response("/sessions") as loaded:
        sessions_tab.click()
    payload = _view_payload(loaded.value)
    sessions = payload.get("sessions")
    assert (
        isinstance(sessions, list)
        and len(sessions) == 1
        and isinstance(sessions[0], dict)
    ), f"Expected only the seeded session, got {payload!r}"
    (session,) = sessions
    expected = {
        "session_id": fixtures.SESSION_ID,
        "title": fixtures.SESSION_TITLE,
        "agent": fixtures.SESSION_PROFILE,
        "status": "finished",
        "task_id": fixtures.BLOCKED_ID,
        "board_slug": fixtures.BOARD,
    }
    observed = {key: session[key] for key in expected if key in session}
    assert observed == expected, (
        f"Session {fixtures.SESSION_ID!r}: expected {expected!r}, got {observed!r}"
    )
    title = ctx.page.get_by_title(fixtures.SESSION_TITLE, exact=True)
    ctx.expect(title).to_be_visible()
    ctx.expect(title).to_have_text(fixtures.SESSION_TITLE, use_inner_text=True)
    ctx.expect(ctx.page.get_by_text(fixtures.SESSION_ID, exact=True)).to_be_visible()
    total = ctx.page.get_by_text("Total AI Sessions", exact=True)
    ctx.expect(total).to_be_visible()
    ctx.expect(total.locator("xpath=preceding-sibling::span[1]")).to_have_text("1")


def instructions_view(ctx: ScenarioContext) -> None:
    ctx.open()
    ctx.page.get_by_role("button", name="📖 Instructions").click()
    ctx.expect(
        ctx.page.get_by_role("heading", name="Zero Factory Architecture & User Guide")
    ).to_be_visible()


def activities_view(ctx: ScenarioContext) -> None:
    ctx.open()
    ctx.page.get_by_role("button", name="⚡ Activities").click()
    ctx.expect(ctx.page.get_by_role("button", name="📋 Timeline")).to_be_visible()
    ctx.expect(ctx.page.get_by_text("🤖 By Agent")).to_be_visible()
    details = "Parity fixture activity"
    search = ctx.page.get_by_placeholder("Search details, task ID, title...")
    with ctx.expect_view_response("/activities", search=details) as loaded:
        search.fill(details)
    activities = _view_payload(loaded.value)["activities"]
    assert any(item["details"] == details for item in activities), (
        f"Expected {details!r} in the filtered activities response"
    )
    ctx.expect(ctx.page.get_by_text(details, exact=True)).to_be_visible()


#: Matrix row that verifies the Webapp routes the board to the selected profile.
PROFILE_SCOPE = "profile-scope"


def profile_scope(ctx: ScenarioContext) -> None:
    if not ctx.profile:
        raise ScenarioUnsupported("the webapp scratch home has no second profile")
    marker = fixtures.PROFILE_MARKER_ID
    with ctx.expect_view_response("/tasks") as default:
        ctx.open()
    default_ids = {task["id"] for task in _view_payload(default.value)["tasks"]}
    assert fixtures.TODO_ID in default_ids, (
        "the default board omitted the shared fixture"
    )
    assert marker not in default_ids, (
        f"the default board exposed profile-only task {marker}"
    )

    with ctx.expect_view_response("/tasks", profile=ctx.profile) as scoped:
        ctx.open(f"?{urlencode({'profile': ctx.profile})}")
    scoped_ids = {task["id"] for task in _view_payload(scoped.value)["tasks"]}
    assert marker in scoped_ids, (
        f"the scoped board response omitted profile-only task {marker}"
    )
    ctx.expect(ctx.card(marker, fixtures.PROFILE_MARKER_TITLE)).to_be_visible()


SCENARIOS: dict[str, object] = {
    "board_renders_status_badges": board_renders_status_badges,
    "task_detail_opens": task_detail_opens,
    "create_task": create_task,
    "move_task_between_columns": move_task_between_columns,
    "stop_task": stop_task,
    "settings_view": settings_view,
    "sessions_view": sessions_view,
    "instructions_view": instructions_view,
    "activities_view": activities_view,
    PROFILE_SCOPE: profile_scope,
}
