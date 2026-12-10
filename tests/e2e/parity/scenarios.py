"""The named, shared parity scenario set.

Each scenario is written once and takes the host through
:class:`ScenarioContext`; the same selectors drive the legacy dashboard tab
and the standalone page because both hosts render the same ZeroFactory React
board. Adding a scenario means adding one function and one registry entry —
no driver changes.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from tests.e2e.parity import fixtures
from tests.e2e.parity.hosts import api_request_json


class ScenarioUnsupported(RuntimeError):
    """The host cannot run this scenario (renders as an unsupported cell)."""


def _posted_to(response, path_suffix: str) -> bool:
    """True for a POST whose URL path (query string ignored) ends in the suffix."""
    from urllib.parse import urlparse

    return response.request.method == "POST" and urlparse(response.url).path.endswith(
        path_suffix
    )


@dataclass
class ScenarioContext:
    """Per-host runtime handed to every scenario."""

    host: str
    base_url: str
    page: object  # playwright.sync_api.Page
    expect: object  # playwright.sync_api.expect
    db_path: Path
    api_token: str | None
    worker_state: dict  # {"worker": FakeWorker | None}; refresh_worker swaps it
    refresh_worker: object  # callable: re-seeds a live fake worker for stop_task
    #: Server root the plugin REST API is mounted under (see HostHandle).
    api_base: str = ""

    def __post_init__(self) -> None:
        if not self.api_base:
            parts = urlsplit(self.base_url)
            self.api_base = f"{parts.scheme}://{parts.netloc}"

    @property
    def fake_worker(self) -> fixtures.FakeWorker:
        return self.worker_state["worker"]

    def open(self) -> None:
        """Load the host's board fresh for a scenario."""
        self.page.goto(self.base_url)

    def reset_queued_task(self) -> None:
        """Return the move-scenario fixture task to the Todo lane.

        Scenarios share one throwaway database across hosts, so every
        scenario restores the fixtures it mutates and re-fixtures itself
        before acting; no host's run depends on a previous host's leftovers.
        """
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
            if not self.fake_worker.alive():
                return
            time.sleep(0.2)
        raise AssertionError("the fake worker process survived the stop request")


def board_renders_status_badges(ctx: ScenarioContext) -> None:
    """Lanes render with stage headings and task cards carry status badges."""
    # Restore the canonical fixture state first: an earlier host's stop_task
    # parks the stoppable task and moves on, so every host's first scenario
    # re-seeds instead of inheriting leftovers.
    ctx.refresh_worker()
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
    """Clicking a card opens the task detail dialog."""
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
    """The + New Task modal creates a task that renders on the board."""
    ctx.open()
    ctx.page.get_by_role("button", name="+ New Task").click()
    title = "Parity created task"
    ctx.page.get_by_placeholder("e.g. Implement caching layer for Redis").fill(title)
    ctx.page.get_by_role("button", name="Create Task").click()
    ctx.expect(ctx.page.get_by_text(title, exact=True).first).to_be_visible()


def move_task_between_columns(ctx: ScenarioContext) -> None:
    """Advancing the queued card moves it from Todo into Running."""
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
    status, payload = api_request_json(
        ctx.api_base,
        f"/api/plugins/zerofactory/tasks/{fixtures.TODO_ID}",
        token=ctx.api_token,
    )
    assert status == 200, status
    assert payload["task"]["status"] == "running", payload["task"]["status"]
    ctx.reset_queued_task()


def stop_task(ctx: ScenarioContext) -> None:
    """Stopping the live-worker task confirms and terminates its process."""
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
    """The settings modal renders the global settings surface."""
    ctx.open()
    ctx.page.get_by_role("button", name="⚙️ Settings").click()
    ctx.expect(ctx.page.get_by_text("Zero Factory Global Settings")).to_be_visible()
    ctx.page.keyboard.press("Escape")
    ctx.expect(ctx.page.get_by_text("Zero Factory Global Settings")).to_have_count(0)


def sessions_view(ctx: ScenarioContext) -> None:
    """The agents view exposes the AI Sessions sub-tab."""
    ctx.open()
    ctx.page.get_by_role("button", name="🤖 Agents").click()
    sessions_tab = ctx.page.get_by_role("button", name="💬 AI Sessions")
    ctx.expect(sessions_tab).to_be_visible()
    sessions_tab.click()
    ctx.expect(ctx.page.get_by_text("Total AI Sessions")).to_be_visible()


def instructions_view(ctx: ScenarioContext) -> None:
    """The instructions view renders the architecture guide."""
    ctx.open()
    ctx.page.get_by_role("button", name="📖 Instructions").click()
    ctx.expect(
        ctx.page.get_by_role("heading", name="Zero Factory Architecture & User Guide")
    ).to_be_visible()


def activities_view(ctx: ScenarioContext) -> None:
    """The activities view renders the timeline feed."""
    ctx.open()
    ctx.page.get_by_role("button", name="⚡ Activities").click()
    timeline = ctx.page.get_by_role("button", name="📋 Timeline")
    ctx.expect(timeline).to_be_visible()
    ctx.expect(ctx.page.get_by_text("🤖 By Agent")).to_be_visible()
    ctx.expect(
        ctx.page.get_by_placeholder("Search details, task ID, title...")
    ).to_be_visible()


#: Registry order is the matrix row order.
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
}
