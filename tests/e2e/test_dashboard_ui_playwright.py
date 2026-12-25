"""Playwright browser E2E tests for the Zero Factory React dashboard UI."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlparse

import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.testclient import TestClient

from tests.unit.dispatcher.test_native_lane import native_reservations
from tests.unit.test_native_worker import disposable_cgroup as _native_dashboard_cgroup
from tests.unit.test_native_worker import native_broker_pins as native_broker_pins

native_dashboard_cgroup = _native_dashboard_cgroup
native_dashboard_reservations = native_reservations

REPO_ROOT = Path(__file__).resolve().parents[2]
DIST_DIR = REPO_ROOT / "dashboard" / "dist"
REACT_UMD = REPO_ROOT / "node_modules" / "react" / "umd" / "react.production.min.js"
REACT_DOM_UMD = (
    REPO_ROOT / "node_modules" / "react-dom" / "umd" / "react-dom.production.min.js"
)


def _find_chromium_executable() -> str | None:
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _start_http_bridge(
    app: FastAPI,
) -> tuple[ThreadingHTTPServer, threading.Thread, int]:
    client = TestClient(app)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            headers = {
                k: v for k, v in self.headers.items() if k.lower() != "content-length"
            }
            resp = client.request(
                self.command, self.path, content=body, headers=headers
            )
            self.send_response(resp.status_code)
            for k, v in resp.headers.items():
                if k.lower() not in (
                    "content-length",
                    "transfer-encoding",
                    "content-encoding",
                ):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)

        def do_GET(self) -> None:
            self._forward()

        def do_POST(self) -> None:
            self._forward()

        def do_PUT(self) -> None:
            self._forward()

        def do_PATCH(self) -> None:
            self._forward()

        def do_DELETE(self) -> None:
            self._forward()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread, port


def _build_test_app() -> FastAPI:
    from dashboard.plugin_api import router

    app = FastAPI()
    app.include_router(router, prefix="/api/plugins/zerofactory")

    @app.get("/assets/react.js")
    def _react():
        return FileResponse(REACT_UMD, media_type="application/javascript")

    @app.get("/assets/react-dom.js")
    def _react_dom():
        return FileResponse(REACT_DOM_UMD, media_type="application/javascript")

    @app.get("/dist/index.js")
    def _bundle():
        return FileResponse(DIST_DIR / "index.js", media_type="application/javascript")

    @app.get("/dist/style.css")
    def _css():
        return FileResponse(DIST_DIR / "style.css", media_type="text/css")

    @app.get("/", response_class=HTMLResponse)
    def _index():
        return """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Zero Factory UI E2E</title>
  <link rel="stylesheet" href="/dist/style.css" />
</head>
<body class="bg-slate-950 text-slate-100">
  <div id="root"></div>
  <script src="/assets/react.js"></script>
  <script src="/assets/react-dom.js"></script>
  <script>
    window.__HERMES_PLUGIN_SDK__ = {
      React: window.React,
      hooks: window.React,
      fetchJSON: async function(url, opts) {
        const res = await fetch(url, opts || {});
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || data.error || "HTTP " + res.status);
        return data;
      },
      utils: {}
    };
    window.__HERMES_PLUGINS__ = {
      _reg: {},
      register: function(name, Comp) { this._reg[name] = Comp; }
    };
  </script>
  <script src="/dist/index.js"></script>
  <script>
    const Comp = window.__HERMES_PLUGINS__._reg["zerofactory"];
    const root = window.ReactDOM.createRoot(document.getElementById("root"));
    root.render(window.React.createElement(Comp));
  </script>
</body>
</html>"""

    return app


def test_board_creation_git_slug_fallbacks_playwright(tmp_path, monkeypatch):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if not (DIST_DIR / "index.js").is_file():
        pytest.skip("dashboard/dist/index.js not built")

    chromium_bin = _find_chromium_executable()
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "zf_board_ui.db"))
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")

    import profile_manager
    from dashboard.db import init_db

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    init_db(force=True)

    submitted_payloads: list[dict] = []
    boards: list[dict] = []

    def handle_boards(route):
        if route.request.method == "POST":
            payload = route.request.post_data_json
            submitted_payloads.append(payload)
            boards.append(
                {
                    **payload,
                    "task_count": 0,
                    "running_count": 0,
                    "repositories": payload["repositories"],
                }
            )
            response = {"slug": payload["slug"]}
        else:
            response = {"boards": boards}
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(response),
        )

    httpd, thread, port = _start_http_bridge(_build_test_app())
    try:
        with sync_api.sync_playwright() as p:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chromium_bin:
                launch_kwargs["executable_path"] = chromium_bin
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page.route("**/api/plugins/zerofactory/boards", handle_boards)
            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
            page.get_by_placeholder(
                "git@github.com:org/repo.git or https://github.com/org/repo.git"
            ).wait_for(timeout=10000)

            cases = [
                (
                    "https://github.com/Acme/FirstRepo.git",
                    "acme-firstrepo",
                    "",
                    "",
                    "acme-firstrepo",
                    "acme-firstrepo",
                ),
                (
                    "git@github.com:Acme/SecondRepo.git",
                    "acme-secondrepo",
                    "",
                    "",
                    "acme-secondrepo",
                    "acme-secondrepo",
                ),
                (
                    "https://github.com/Acme/ThirdRepo.git",
                    "acme-thirdrepo",
                    "chosen-board",
                    "chosen-alias",
                    "chosen-board",
                    "chosen-alias",
                ),
                ("://", "", "", "fallback-alias", "fallback-alias", "fallback-alias"),
            ]

            for index, (
                git_url,
                suggested_slug,
                explicit_slug,
                explicit_alias,
                expected_slug,
                expected_alias,
            ) in enumerate(cases):
                if index:
                    page.locator('button[aria-haspopup="listbox"]').click()
                    page.get_by_role("button", name="Create New Board").click()

                form = page.locator("form")
                # Exercise blank-alias fallback despite the UI's required field.
                form.evaluate("form => { form.noValidate = true; }")
                page.get_by_placeholder(
                    "git@github.com:org/repo.git or https://github.com/org/repo.git"
                ).fill(git_url)

                slug_field = form.locator("input").first
                if suggested_slug:
                    slug_input = page.locator(f'input[placeholder="{suggested_slug}"]')
                    slug_input.fill(explicit_slug)
                page.get_by_placeholder("e.g. core-api").fill(explicit_alias)
                assert slug_field.input_value() == explicit_slug
                assert (
                    page.get_by_placeholder("e.g. core-api").input_value()
                    == explicit_alias
                )

                with page.expect_response(
                    lambda response: (
                        response.request.method == "POST"
                        and response.url.endswith("/api/plugins/zerofactory/boards")
                    )
                ):
                    page.locator('form button[type="submit"]').click()
                form.wait_for(state="detached", timeout=10000)

                payload = submitted_payloads[index]
                assert payload["slug"] == expected_slug
                assert payload["repositories"][0]["repo_alias"] == expected_alias

            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_spec_revision_dialog_rejects_superseded_gate_playwright(
    make_dashboard_task, playwright_dashboard
):
    from dashboard.db import get_db_conn

    page, expect, url = playwright_dashboard
    title = "Spec with an open revision dialog"
    task_id = make_dashboard_task(title, status="triage", assignee="human")
    metadata = {
        "triage_phase": "human_approval",
        "specification": "Audited draft",
        "revision_count": 2,
    }

    def open_gate(gate_id):
        with get_db_conn() as conn, conn:
            conn.execute(
                "UPDATE tasks SET metadata = ? WHERE id = ?",
                (
                    json.dumps(
                        {
                            **metadata,
                            "spec_approval_gate_id": gate_id,
                            "specification": f"Draft for {gate_id}",
                        }
                    ),
                    task_id,
                ),
            )

    open_gate("first-audit")
    task_path = f"/api/plugins/zerofactory/tasks/{task_id}"
    path = f"{task_path}/reject"
    interview_path = f"{task_path}/interview"
    page.goto(url)
    card = f'[role="button"][aria-label$="{title}"]'
    with _expect_response(page, interview_path):
        page.locator(card).click()
    revision = page.get_by_role("button", name="Request Revision")
    expect(page.get_by_text("Human revisions: 2", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Split into Todo")).to_have_count(0)
    revision.click()
    open_gate("second-audit")  # A rerun replaces the gate without incrementing history.
    feedback = page.get_by_placeholder(
        "Describe what needs to change in the specification..."
    )
    send = page.get_by_role("button", name="Send Revision Feedback")
    feedback.fill("Clarify the accepted input.")
    with (
        _expect_response(page, path, "POST") as stale,
        _expect_response(page, interview_path),
    ):
        send.click()
    assert stale.value.status == 409
    assert (
        stale.value.request.post_data_json["expected_spec_approval_gate_id"]
        == "first-audit"
    )
    expect(page.get_by_text("Revision request failed:", exact=False)).to_be_visible()
    expect(page.get_by_text("Draft for second-audit", exact=True)).to_be_visible()
    expect(page.get_by_text("Human revisions: 2", exact=True)).to_be_visible()
    revision.click()
    feedback.fill("Clarify the updated input.")
    with (
        _expect_response(page, path, "POST") as accepted,
        _expect_response(page, interview_path) as interview,
    ):
        send.click()
    assert accepted.value.status == 200
    assert (
        accepted.value.request.post_data_json["expected_spec_approval_gate_id"]
        == "second-audit"
    )
    expect(page.get_by_text("Human revisions: 3", exact=True)).to_be_visible()
    expect(page.get_by_text("Draft for second-audit", exact=True)).to_be_visible()
    # Give the interview panel a render after its refreshed read finishes.
    interview.value.finished()
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame("
        "() => requestAnimationFrame(resolve)))"
    )
    dialog = page.get_by_role("dialog")
    for action in ("Grill Me", "Run EGM Spec"):
        expect(dialog.get_by_role("button", name=action)).to_have_count(0)

    dialog.get_by_role("button", name="Close dialog").click()
    todo = page.get_by_role("heading", name="Todo", exact=True)
    todo_card = todo.locator("xpath=../../..").locator(card)
    human = page.get_by_role("heading", name="Human", exact=True)
    with _expect_response(page, f"{task_path}/move", "POST") as moved:
        todo_card.drag_to(human)
    assert moved.value.status == 409
    expect(page.get_by_text("Failed to move task:", exact=False)).to_be_visible()
    expect(todo_card).to_be_visible()
    task = page.request.get(urljoin(page.url, task_path)).json()["task"]
    assert task["metadata"] == accepted.value.json()["metadata"]
    feedback_id = task["metadata"]["spec_revision_comment_id"]
    comments = {row["id"]: row["body"] for row in task["comments"]}
    assert comments[feedback_id].endswith("Clarify the updated input.")


def test_drop_to_done_requires_no_pr_confirmation(
    make_dashboard_task, playwright_dashboard
):
    page, expect, url = playwright_dashboard
    title = "Close this task explicitly"
    task_id = make_dashboard_task(title)
    path = f"/api/plugins/zerofactory/tasks/{task_id}"
    page.goto(url)
    card = page.get_by_text(title, exact=True)
    done = page.get_by_role("heading", name="Done", exact=True)

    card.drag_to(done)
    dialog = page.get_by_role("dialog", name="Close without a PR?")
    dialog.get_by_role("button", name="Cancel").click()
    assert page.request.get(urljoin(page.url, path)).json()["task"]["status"] != "done"

    card.drag_to(done)
    with _expect_response(page, f"{path}/move", "POST") as moved:
        dialog.get_by_role("button", name="Close without PR").click()
    assert moved.value.status == 200
    assert moved.value.request.post_data_json["no_pr"] is True
    expect(
        done.locator("xpath=../../..").get_by_text(title, exact=True)
    ).to_be_visible()


def test_task_discussion_pages_playwright(make_dashboard_task, playwright_dashboard):
    from dashboard.db import get_db_conn

    page, expect, url = playwright_dashboard
    title = "Task with long discussion"
    task_id = make_dashboard_task(title)
    insert = "INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)"
    question = "Grill-with-Docs: Decision Required\n**Question:** Which strategy?"
    reply = "[Grill-with-Docs Human Response] Option A: Stable keys"
    with get_db_conn() as conn, conn:
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
        conn.executemany(
            insert,
            [
                (1, task_id, "zf-orchestrator", question, 100),
                (2, task_id, "human", reply, 100),
                *(
                    (i, task_id, "zf-builder", "Repeated note", 100 + i // 4)
                    for i in range(3, 221)
                ),
            ],
        )

    dialog = _open_paused_dashboard(page, url)
    card = page.locator(f'[role="button"][aria-label$="{title}"]')
    card.click()
    text = dialog.get_by_text
    close = dialog.get_by_role("button", name="Close dialog")
    older = dialog.get_by_role("button", name="Load older comments")
    rows = dialog.locator("[data-comment-id]")

    def assert_ids(expected):
        expect(rows).to_have_count(len(expected))
        ids = rows.evaluate_all("rows => rows.map(row => +row.dataset.commentId)")
        assert ids == expected

    expect(text("Discussion & Activity (220)")).to_be_visible()
    expect(text("Which strategy?", exact=True)).to_be_visible()
    expect(text("Decision Recorded", exact=True)).to_be_visible()
    expect(text(reply)).to_be_visible()
    assert_ids(list(range(122, 221)))

    with get_db_conn() as conn, conn:
        conn.executemany(
            insert,
            [
                (221, task_id, "user", "Newest insert", 156),
                (222, task_id, "user", "Tied insert", 130),
            ],
        )

    older_route = f"**/tasks/{task_id}/comments?before_created_at=*"
    page.route(older_route, lambda route: route.fulfill(status=503), times=1)
    older.click()
    expect(page.get_by_text("Failed to load older comments")).to_be_visible()
    expect(older).to_be_enabled()
    assert_ids(list(range(122, 221)))

    older.click()
    assert_ids(list(range(23, 221)))
    older.click()
    assert_ids(list(range(1, 221)))
    expect(older).to_have_count(0)
    expect(text("Discussion & Activity (222)")).to_be_visible()
    # The same poll must expose new lifecycle controls without reloading discussion.
    approve = dialog.get_by_role("button", name="Approve Spec")
    expect(approve).to_have_count(0)
    metadata = {
        "triage_phase": "human_approval",
        "awaiting_approval": True,
        "specification": "Retain stable keys across imports.",
    }
    triage_update = "UPDATE tasks SET status = 'triage', assignee = 'human', metadata = ? WHERE id = ?"
    with get_db_conn() as conn, conn:
        conn.execute(triage_update, (json.dumps(metadata), task_id))
    page.clock.fast_forward(8000)
    expect(approve).to_be_visible()
    expect(dialog.get_by_role("button", name="Request Revision")).to_be_visible()
    expect(text(metadata["specification"], exact=True)).to_be_visible()
    expect(text("Discussion & Activity (222)")).to_be_visible()
    expect(older).to_have_count(0)
    assert_ids(list(range(1, 221)))

    close.click()
    card.click()
    expect(text("Discussion & Activity (222)")).to_be_visible()
    assert_ids([222, *range(124, 222)])

    def hold_older_page():
        held = _hold_response(page, older_route, older.click)
        expect(older).to_be_disabled()
        return held

    # Hold an older response across closing and reopening the modal.
    held = hold_older_page()
    # Reopen on a newly pending interview, then answer it in the modal.
    with get_db_conn() as conn, conn:
        conn.execute(triage_update, (json.dumps({"awaiting_interview": True}), task_id))
        conn.execute(
            insert,
            (
                223,
                task_id,
                "zf-orchestrator",
                question + "\n- **Option A:** New keys",
                int(time.time()),
            ),
        )
    close.click()
    card.click()
    expect(text("Discussion & Activity (223)")).to_be_visible()
    _release_response(page, held)
    expect(text("Awaiting Human Input", exact=True)).to_be_visible()
    assert_ids([*range(124, 222), 223])

    # Hold another page during the reply-triggered detail reload.
    held = hold_older_page()
    dialog.get_by_role("button", name="Choose Option A").click()
    expect(text("Discussion & Activity (224)")).to_be_visible()
    expect(text("Decision Recorded", exact=True)).to_be_visible()
    expect(older).to_be_enabled()
    _release_response(page, held)
    assert_ids([*range(125, 222), 223, 224])


@pytest.fixture(params=["embedded", "standalone"])
def playwright_dashboard(request):
    sync_api = pytest.importorskip("playwright.sync_api")
    if request.param == "standalone":
        from dashboard.standalone import app

    else:
        if not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
            pytest.skip("React UMD assets not found in node_modules")
        app = _build_test_app()

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=_find_chromium_executable()
            )
            yield browser.new_page(), sync_api.expect, f"http://127.0.0.1:{port}/"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "playwright_dashboard,viewport",
    [
        ("standalone", {"width": 1440, "height": 900}),
        ("standalone", {"width": 390, "height": 844}),
    ],
    indirect=["playwright_dashboard"],
    ids=["standalone-desktop", "standalone-narrow"],
)
def test_nested_board_confirmation_escape_playwright(
    api_client, git_repo, playwright_dashboard, viewport
):
    slug = "modal-escape-fixture"
    api_client.post(
        "/api/plugins/zerofactory/boards",
        json={"slug": slug, "git_url": git_repo.as_uri()},
    ).raise_for_status()

    page, expect, url = playwright_dashboard
    page.set_viewport_size(viewport)
    mutations = []

    def allow_fixture_reads(route):
        request = route.request
        if request.method != "GET":
            mutations.append((request.method, request.url))
        if request.method == "GET" and request.url.startswith(url):
            route.continue_()
        else:
            route.abort()

    page.route("**/*", allow_fixture_reads)
    page.goto(url)
    body = page.locator("body")
    original_overflow = body.evaluate("(body) => body.style.overflow")
    page.locator('button[aria-haspopup="listbox"]').click()
    page.get_by_text(slug, exact=True).click()
    page.get_by_role("button", name="Edit Board").click()

    dialogs = page.get_by_role("dialog")
    edit = dialogs.get_by_role("heading", name=f"Edit Project Board: {slug}")
    confirmation = dialogs.get_by_role("heading", name="Delete Board", exact=True)
    expect(edit).to_be_visible()
    expect(body).to_have_css("overflow", "hidden")
    description = dialogs.get_by_placeholder("Short description of this board's scope")
    draft = "Unsaved board description"
    description.fill(draft)
    dialogs.get_by_role("button", name="Remove Board").click()
    expect(confirmation).to_be_visible()
    expect(dialogs).to_have_count(2)

    page.keyboard.press("Escape")
    expect(confirmation).to_have_count(0)
    expect(edit).to_be_visible()
    expect(description).to_have_value(draft)
    expect(dialogs).to_have_count(1)
    expect(body).to_have_css("overflow", "hidden")

    page.keyboard.press("Escape")
    expect(dialogs).to_have_count(0)
    assert body.evaluate("(body) => body.style.overflow") == original_overflow
    assert mutations == []


@pytest.mark.parametrize(
    "playwright_dashboard,dismissal",
    [
        pytest.param("standalone", "backdrop", id="standalone-backdrop"),
        pytest.param("standalone", "escape", id="standalone-escape"),
    ],
    indirect=["playwright_dashboard"],
)
def test_settings_stays_above_delayed_task_detail_playwright(
    make_dashboard_task, playwright_dashboard, dismissal
):
    title = "Delayed task detail"
    task_id = make_dashboard_task(title)
    page, expect, url = playwright_dashboard
    page.set_viewport_size({"width": 1440, "height": 900})

    def allow_fixture_reads(route):
        if route.request.method == "GET" and route.request.url.startswith(url):
            route.continue_()
        else:
            route.abort()

    page.route("**/*", allow_fixture_reads)
    dialogs = _open_paused_dashboard(page, url)
    body = page.locator("body")
    original_overflow = body.evaluate("(body) => body.style.overflow")
    task_card = page.get_by_role("button", name=f"Open task {task_id}: {title}")
    held = _hold_response(page, f"**/tasks/{task_id}", task_card.click)

    settings = page.get_by_role("dialog", name="Zero Factory Global Settings")
    task = dialogs.filter(has=page.get_by_role("heading", name=title, exact=True))
    page.get_by_role("button", name="Settings").click()
    expect(settings).to_be_visible()
    expect(task).to_have_count(0)
    expect(body).to_have_css("overflow", "hidden")

    _release_response(page, held)
    expect(task).to_be_visible()
    expect(dialogs).to_have_count(2)

    # Hit-test a corner outside both dialog panels, then use a real pointer press.
    assert settings.evaluate(
        "(dialog) => document.elementFromPoint(1, 1) === dialog.parentElement"
    )
    if dismissal == "backdrop":
        page.mouse.click(1, 1)
    else:
        page.keyboard.press("Escape")

    expect(settings).to_have_count(0)
    expect(task).to_be_visible()
    expect(dialogs).to_have_count(1)
    expect(body).to_have_css("overflow", "hidden")

    page.keyboard.press("Escape")
    expect(dialogs).to_have_count(0)
    assert body.evaluate("(body) => body.style.overflow") == original_overflow


@pytest.fixture
def make_dashboard_task(api_client, default_board):
    def create(title, **fields):
        response = api_client.post(
            "/api/plugins/zerofactory/tasks",
            json={"title": title, "board_slug": default_board, **fields},
        )
        return response.raise_for_status().json()["id"]

    return create


def _expect_response(page, path, method="GET", *, status=None):
    return page.expect_response(
        lambda response: (
            response.request.method == method
            and urlparse(response.url).path == path
            and (status is None or response.status == status)
        )
    )


def _hold_response(page, pattern, trigger):
    held = []
    page.route(pattern, lambda route: held.append(route), times=1)
    with page.expect_request(pattern):
        trigger()
    deadline = time.monotonic() + 5
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(10)
    assert held, f"No route intercepted for {pattern}"
    return held[0], held[0].fetch()


def _release_response(page, held):
    route, response = held
    with page.expect_event("requestfinished", lambda req: req == route.request):
        route.fulfill(response=response)
    page.clock.run_for(100)


def _post_comment(api_client, path, body, author="user"):
    return api_client.post(
        f"{path}/comments", json={"author": author, "body": body}
    ).raise_for_status()


def _open_paused_dashboard(page, url, at=None):
    at = at or datetime.now(timezone.utc) + timedelta(seconds=1)
    page.clock.install(time=at - timedelta(seconds=1))
    page.clock.pause_at(at)
    page.goto(url)
    return page.get_by_role("dialog")


@pytest.mark.parametrize(
    ("playwright_dashboard", "base_prefix"),
    [
        pytest.param("embedded", "/hermes/", id="embedded-prefixed"),
        pytest.param("embedded", "", id="embedded-root"),
        pytest.param("standalone", None, id="standalone"),
    ],
    indirect=["playwright_dashboard"],
)
@pytest.mark.parametrize("entry", ["task-modal", "sessions-view"])
def test_open_chat_preserves_dashboard_tab_playwright(
    default_board,
    make_dashboard_task,
    monkeypatch,
    playwright_dashboard,
    base_prefix,
    entry,
):
    page, expect, url = playwright_dashboard
    session = {
        "session_id": "review/42 +?#&=",
        "agent": "zf-reviewer",
        "board_slug": default_board,
        "status": "finished",
    }
    if entry == "task-modal":
        from dashboard.routes import tasks

        task_id = make_dashboard_task(
            "Reviewed task", status="todo", assignee="zf-builder"
        )
        monkeypatch.setattr(
            tasks,
            "resolve_task_session_progress",
            lambda *args, **kwargs: {"has_session": True, "sessions": [session]},
        )
    else:
        sessions_path = "/api/plugins/zerofactory/sessions"
        page.route(
            lambda candidate: urlparse(candidate).path == sessions_path,
            lambda route: route.fulfill(json={"ok": True, "sessions": [session]}),
        )

    context = page.context
    expected_url = None
    if base_prefix is not None:
        page.add_init_script(
            f"window.__HERMES_BASE_PATH__ = {json.dumps(base_prefix)};"
        )
        chat_path = f"{base_prefix.rstrip('/')}/chat"
        expected_url = urljoin(
            url,
            f"{chat_path}?resume=review%2F42%20%2B%3F%23%26%3D&profile=zf-reviewer",
        )
        context.route(
            lambda candidate: urlparse(candidate).path == chat_path,
            lambda route: route.fulfill(
                content_type="text/html", body="<h1>Hermes Chat</h1>"
            ),
        )

    page.goto(url)

    if entry == "task-modal":
        page.get_by_role("button", name=f"Open task {task_id}: Reviewed task").click()
        scope = page.get_by_role("dialog")
    else:
        page.get_by_role("button", name="🤖 Agents").click()
        scope = page
    session_label = f"Session ID: {session['session_id']}"
    expect(scope.get_by_title(session_label, exact=True)).to_be_visible()
    open_chat = scope.get_by_role("link", name="Open Chat", exact=True)
    if expected_url is None:
        expect(open_chat).to_have_count(0)
        expect(scope.locator("a[href*='/chat?']")).to_have_count(0)
        expect(page).to_have_url(url)
        return

    page.evaluate("sessionStorage.setItem('test-grant', 'dashboard-tab')")
    open_chat.click(timeout=5000)

    expect(page).to_have_url(expected_url)
    expect(page.get_by_role("heading", name="Hermes Chat")).to_be_visible()
    assert page.evaluate("sessionStorage.getItem('test-grant')") == "dashboard-tab"
    assert context.pages == [page]


@pytest.mark.parametrize("action", ["manual", "watchdog", "start"])
def test_dispatch_outcomes_playwright(default_board, playwright_dashboard, action):
    page, expect, url = playwright_dashboard
    if action == "start":
        page.route(
            "**/setup/status",
            lambda route: route.fulfill(json={"ok": True, "profiles_ready": True}),
        )
    dialog = _open_paused_dashboard(page, url)
    if action == "manual":
        endpoint = "dispatch/run"
        trigger = page.get_by_title(
            "Trigger a single Zero Factory Dispatcher Cycle now"
        )
        summary = success = (
            "Dispatch cycle complete: 0 unblocked, 0 promoted, 0 dispatched, "
            "0 reaped, 0 PRs, 0 scans."
        )
    elif action == "watchdog":
        job = "zero-factory-task-queue-check"
        endpoint = f"cron/{job}/run"
        page.get_by_title(
            "Configure built-in Cron schedules and periodic automation"
        ).click()
        dialog.get_by_placeholder("Search jobs by name or ID...").fill(job)
        trigger = dialog.get_by_title("Run this job immediately")
        summary = "Dispatched cycle: 0 reaped, 0 dispatched"
        success = "Job completed successfully (running)"
    else:
        endpoint = "dispatch/start"
        trigger = page.get_by_title(
            "Start the continuous background dispatcher loop (30s interval)"
        )

    path = f"/api/plugins/zerofactory/{endpoint}"
    toast = page.get_by_role("status")
    restart = "Hermes home changed; restart the process before dispatching."

    def respond(payload, status=200):
        page.route(
            f"**{path}",
            lambda route: route.fulfill(status=status, json=payload),
            times=1,
        )
        with _expect_response(page, path, "POST", status=status):
            trigger.click()
        expect(trigger).to_be_enabled()

    respond({"detail": restart}, 409)
    expect(page.get_by_role("alert")).to_contain_text(restart)
    expect(toast).not_to_be_visible()
    if action == "start":
        return

    for reason, message in {
        "dispatcher_disabled": "Dispatch skipped: use the default-profile dashboard to run the dispatcher.",
        "concurrent_cycle_active": "Dispatch skipped: another cycle is already running.",
        None: success,
    }.items():
        if reason:
            payload = {"ok": True, "skipped": True, "reason": reason}
            if action == "watchdog":
                payload["message"] = f"Dispatch skipped: {reason}"
        else:
            payload = {"ok": True, "message": summary}
        respond(payload)
        expect(toast).to_have_text(message)
        expect(toast).to_be_visible()
        if reason:
            expect(page.get_by_text(success, exact=True)).not_to_be_visible()


def test_task_pr_url_poll_preserves_draft_playwright(
    api_client, make_dashboard_task, playwright_dashboard
):
    page, expect, url = playwright_dashboard

    initial, unedited, concurrent, draft, other = (
        f"https://github.com/example/repo/pull/{number}" for number in range(1, 6)
    )

    task_id = make_dashboard_task("Task with editable PR", pr_url=initial)
    other_id = make_dashboard_task("Task with a different PR", pr_url=other)
    task_path = f"/api/plugins/zerofactory/tasks/{task_id}"

    dialog = _open_paused_dashboard(page, url)
    field = dialog.get_by_placeholder("e.g. https://github.com/owner/repo/pull/123")
    server_link = dialog.get_by_role("link", name="Open Link")

    def update_server_url(pr_url):
        api_client.patch(task_path, json={"pr_url": pr_url}).raise_for_status()
        page.clock.fast_forward(8_000)
        expect(server_link).to_have_attribute("href", pr_url)

    page.get_by_role("button", name=f"Open task {task_id}:").click()
    expect(field).to_have_value(initial)
    update_server_url(unedited)
    expect(field).to_have_value(unedited)

    field.fill(draft)
    update_server_url(concurrent)
    expect(field).to_be_focused()
    expect(field).to_have_value(draft)
    with _expect_response(page, task_path, "PATCH") as saved:
        field.press("Enter")
    assert saved.value.ok
    expect(server_link).to_have_attribute("href", draft)

    field.fill(initial)
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    page.get_by_role("button", name=f"Open task {other_id}:").click()
    expect(field).to_have_value(other)


def test_open_task_polls_linked_blockers_playwright(
    api_client, make_dashboard_task, playwright_dashboard
):
    from dashboard.db import get_db_conn

    page, expect, url = playwright_dashboard

    base = "/api/plugins/zerofactory/tasks"
    child_title, parent_title = "Queued dependent task", "Prerequisite task"

    queued = {"status": "todo", "assignee": "zf-builder"}
    child_id = make_dashboard_task(child_title, **queued)
    parent_id = make_dashboard_task(parent_title, **queued)
    dependency_path = f"{base}/{child_id}/dependencies"
    with get_db_conn() as conn, conn:
        conn.executemany(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            [(child_id, "human", f"Discussion note {i}", i) for i in range(100)],
        )

    dialog = _open_paused_dashboard(page, url)
    page.get_by_role("button", name=f"Open task {child_id}:").click()

    status = dialog.locator("[data-pipeline-status]")
    upstream_heading = dialog.get_by_text("Upstream Dependencies:", exact=True)
    upstream = upstream_heading.locator("..")
    parent = upstream.get_by_text(parent_title, exact=True)
    oldest_comment = dialog.get_by_text("Discussion note 0", exact=True)
    draft = dialog.get_by_placeholder("Write a note or comment...")
    draft_text = "Keep this discussion draft while links change."

    queued_label = "Queued for implementation"
    expect(status).to_contain_text(queued_label)
    expect(upstream_heading).to_have_count(0)
    expect(oldest_comment).to_have_count(0)
    dialog.get_by_role("button", name="Load older comments").click()
    expect(oldest_comment).to_be_visible()
    draft.fill(draft_text)

    api_client.post(
        dependency_path, json={"parent_id": parent_id, "link_type": "blocks"}
    ).raise_for_status()
    page.clock.fast_forward(8_000)
    expect(status).to_contain_text("Waiting on dependencies")
    expect(status).to_contain_text("Inspect the linked blocking tasks.")
    expect(parent).to_be_visible()
    expect(upstream.get_by_text(f"#{parent_id}", exact=True)).to_be_visible()
    expect(upstream.get_by_text("🔴 Blocks", exact=True)).to_be_visible()

    api_client.post(
        f"{base}/{parent_id}/move",
        json={"status": "done", "actor": "user", "no_pr": True},
    ).raise_for_status()
    page.clock.fast_forward(8_000)
    expect(status).to_contain_text(queued_label)
    expect(parent).to_be_visible()
    expect(upstream.get_by_text("done", exact=True)).to_be_visible()

    api_client.delete(f"{dependency_path}/{parent_id}").raise_for_status()
    page.clock.fast_forward(8_000)
    expect(upstream_heading).to_have_count(0)
    expect(status).to_contain_text(queued_label)
    expect(oldest_comment).to_be_visible()
    expect(draft).to_have_value(draft_text)


def test_enrolled_native_task_in_webapp(
    make_dashboard_task,
    initialized_db,
    playwright_dashboard,
    native_dashboard_reservations,
    native_dashboard_cgroup,
    native_broker_pins,
    tmp_path,
    monkeypatch,
    capsys,
):
    import native_pipeline
    from dispatcher import native_lane
    from dispatcher.scheduler import run_dispatch_cycle

    task_id = make_dashboard_task(
        "Native dashboard task",
        status="blocked",
        assignee="human",
        metadata={"blocked_reason_type": "human-gate"},
    )
    state = tmp_path / "native-state"
    workspace = tmp_path / "native-checkout"
    state.mkdir(mode=0o700)
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.name=Native Test",
            "-c",
            "user.email=native@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "Baseline",
        ],
        check=True,
    )
    binding = [
        "--state",
        str(state),
        "--workspace",
        str(workspace),
        "--cgroup",
        str(native_dashboard_cgroup),
    ]
    native_broker_pins(workspace, state, native_dashboard_cgroup, mode="pipeline")
    assert native_pipeline.main([*binding, "init"]) == 0
    db = initialized_db.resolve()
    db_identity = db.stat()
    checkout_identity = workspace.stat()
    incarnation = json.loads(capsys.readouterr().out)["incarnation"]
    native_dashboard_reservations[
        f"workspace-{checkout_identity.st_dev}-{checkout_identity.st_ino}.json"
    ] = [
        {
            "db": str(db),
            "device": db_identity.st_dev,
            "inode": db_identity.st_ino,
            "task": task_id,
            "incarnation": incarnation,
            "locations": [
                str(workspace.resolve()),
                str(state.resolve()),
                str(native_dashboard_cgroup.resolve()),
            ],
        }
    ]
    assert (
        native_lane.main(
            [
                "enroll",
                "--db",
                str(initialized_db),
                "--task",
                task_id,
                *binding,
                "--builder-argv",
                json.dumps(["/usr/bin/sh", "-ec", "printf ready > result.txt"]),
                "--check-argv",
                json.dumps(["/usr/bin/sh", "-ec", 'test "$(cat result.txt)" = ready']),
            ]
        )
        == 0
    )

    page, expect, url = playwright_dashboard
    page.goto(url)
    card = page.get_by_role("button", name=f"Open task {task_id}:")
    expect(card.locator("[data-pipeline-status]")).to_contain_text(
        "Native build queued"
    )
    card.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.locator("[data-pipeline-status]")).to_contain_text(
        "Native build queued"
    )
    expect(dialog.get_by_role("button", name="Stop current task worker")).to_have_count(
        0
    )

    monkeypatch.setenv("ZEROFACTORY_NATIVE_DISPATCH", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    assert run_dispatch_cycle(initialized_db)["native_claimed"] == 1
    expect(dialog.locator("[data-pipeline-status]")).to_contain_text(
        "Native package ready for review", timeout=15_000
    )
    expect(
        dialog.get_by_text("Local package only; no PR was published.")
    ).to_be_visible()

    different_boot = "81d50b0c-49ee-4763-b88a-3b3b7fb91294"
    assert native_lane.native_intake_systemd.boot_id() != different_boot
    monkeypatch.setattr(
        native_lane.native_intake_systemd, "boot_id", lambda: different_boot
    )
    reconciled = run_dispatch_cycle(initialized_db)
    assert reconciled["ok"] and not reconciled.get("native_claimed")
    status = dialog.locator("[data-pipeline-status]")
    expect(status).to_contain_text("Native execution held", timeout=15_000)
    expect(status.get_by_text("bound to a previous host boot")).to_be_visible()
    expect(status.get_by_text("Do not resume or retry this job.")).to_be_visible()
    expect(dialog.get_by_role("button", name="Stop current task worker")).to_have_count(
        0
    )


def test_pipeline_status_on_cards_and_details(
    api_client,
    default_board,
    make_dashboard_task,
    initialized_db,
    playwright_dashboard,
    monkeypatch,
    request,
):
    from dashboard import pipeline_status
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks
    from dispatcher import pipeline_observation
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    page, expect, url = playwright_dashboard

    now = int(time.time())
    server_now = now
    monkeypatch.setattr(pipeline_status, "time", lambda: server_now)
    base = "/api/plugins/zerofactory/tasks"
    first_pr, second_pr, third_pr = (
        f"https://github.com/example/repo/pull/{i}" for i in (1, 2, 3)
    )

    worker, stale, packaging, deferred = map(
        make_dashboard_task,
        (
            "Verified worker",
            "Unverified worker",
            "Dispatcher packaging",
            "Packaging retry awaiting teardown",
        ),
    )
    parked = make_dashboard_task(
        "Approved PR",
        status="blocked",
        assignee="human",
        priority="P3",
        pr_url=first_pr,
        metadata={"blocked_reason_type": "approved"},
    )
    human_gate = make_dashboard_task(
        "PR needs human attention",
        status="blocked",
        assignee="human",
        pr_url="https://github.com/example/repo/pull/4",
        metadata={"blocked_reason_type": "human-gate"},
    )
    linked_hold = make_dashboard_task(
        "Linked PR hold",
        status="blocked",
        assignee="human",
        priority="P0",
        pr_url="https://github.com/example/repo/pull/5",
    )
    execution = "execution-1"
    session = dict(session_id="session-1", status="ongoing", pid=12345, started_at=now)
    with get_db_conn() as conn, conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.executemany(
            "UPDATE tasks SET status='running', assignee='zf-builder', worker_pid=12345, started_at=?, metadata=? WHERE id=?",
            [
                (
                    now,
                    json.dumps({"sessions": [session], "worker_execution_id": token}),
                    task_id,
                )
                for task_id, token in (
                    (worker, execution),
                    (stale, "unconfirmed-execution"),
                )
            ],
        )
        conn.execute(
            "UPDATE tasks SET status='running', assignee='zf-builder', metadata=? WHERE id=?",
            (
                json.dumps({"awaiting_pr": True, "pending_precommit_failure": {}}),
                deferred,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (parked,)).fetchone()

    def begin_packaging(task_id):
        # Simulate dispatcher handoff after exit; the task API doesn't write
        # worker lifecycle columns or publish dispatcher packaging evidence.
        with get_db_conn() as conn:
            conn.execute(
                "UPDATE tasks SET status='running', assignee='zf-builder', worker_pid=NULL, started_at=NULL, metadata=? WHERE id=?",
                ('{"awaiting_pr": true}', task_id),
            )
            conn.commit()
            task_row = conn.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            finish = pipeline_observation.begin_packaging(
                task_row, initialized_db, conn
            )
        assert finish is not None
        request.addfinalizer(finish)

    begin_packaging(packaging)
    fence = pipeline_observation.begin_pr_observation(row, initialized_db)
    assert fence is not None
    pipeline_observation.publish_pr_observation(
        parked,
        initialized_db,
        fence,
        {
            "result": "manual",
            "pr": ["example", "repo", 1],
            "node": "PR_test",
            "head": "a" * 40,
            "observed": now - pipeline_status.PR_OBSERVATION_TTL + 9,
        },
    )
    # The legacy progress data claims both sessions are live, but only one has proof.
    monkeypatch.setattr(
        pipeline_status,
        "worker_active",
        lambda task, db: task["id"] == worker and task["worker_pid"] == session["pid"],
    )
    progress = {"has_session": True, "is_alive": True, "sessions": [session]}
    monkeypatch.setattr(
        tasks, "resolve_task_session_progress", lambda *a, **kw: progress
    )

    browser_now = datetime.fromtimestamp(now - 300, timezone.utc)
    dialog = _open_paused_dashboard(page, url, at=browser_now)
    assert page.evaluate("Date.now()") == (now - 300) * 1000

    def card(task):
        return page.get_by_role("button", name=f"Open task {task}:")

    def stop(scope):
        return scope.get_by_role("button", name="Stop current task worker")

    def fail_polls(ms, *paths):
        page.route(
            lambda url: urlparse(url).path in paths,
            lambda route: route.fulfill(status=503),
        )
        with ExitStack() as waits:
            for path in paths:
                waits.enter_context(_expect_response(page, path, status=503))
            page.clock.fast_forward(ms)

    status = "[data-pipeline-status]"
    detail_status = dialog.locator(status)
    close = dialog.get_by_role("button", name="Close dialog")
    ongoing = dialog.get_by_text("Ongoing Execution", exact=False)
    packaging_label = "Packaging in progress"
    card(deferred).click()
    for scope in (card(deferred), dialog):
        held = scope.locator("[data-pipeline-status='awaiting_packaging']")
        expect(held).to_contain_text("Awaiting packaging")
        expect(held).to_contain_text("The worker stop or transition is unconfirmed.")
        expect(held).to_contain_text("Inspect the task activity.")
        expect(stop(scope)).to_have_count(0)
    close.click()
    expect(card(human_gate).locator(status)).to_contain_text("🛑 Human action required")
    expect(card(linked_hold).locator(status)).to_contain_text(
        "🛑 Human action required"
    )
    parked_status = card(parked).locator(status)
    expect(parked_status).to_contain_text("🔎 Waiting for Merge")
    # Human lane urgency puts the approved PR ahead of even a P0 linked hold.
    expect(card(parked).or_(card(linked_hold)).get_by_role("heading")).to_have_text(
        ["Approved PR", "Linked PR hold"]
    )
    card(parked).click()
    expect(detail_status).to_contain_text("Verify the PR on GitHub")
    parked_path = f"{base}/{parked}"
    # Cached PR evidence must expire even while all refreshes fail.
    fail_polls(8000, base, parked_path, f"{parked_path}/session")
    expect(parked_status).to_contain_text("Waiting for Merge")
    expect(detail_status).to_contain_text("Verify the PR on GitHub")
    page.clock.fast_forward(2000)
    server_now += 10
    expect(detail_status).to_contain_text("Check the PR on GitHub.")
    expect(parked_status).to_contain_text("Check PR")
    close.click()

    card(linked_hold).click()
    expect(detail_status).to_contain_text("🛑 Human action required")
    expect(
        detail_status.get_by_text("Inspect the task activity.", exact=True)
    ).to_be_visible()
    close.click()

    for task, card_label, detail_label in (
        (stale, "No active worker confirmed", "Inspect the task activity."),
        (packaging, packaging_label, packaging_label),
    ):
        expect(card(task).locator(status)).to_contain_text(card_label)
        expect(stop(card(task))).to_have_count(0)
        card(task).click()
        expect(detail_status).to_contain_text(detail_label)
        expect(ongoing).to_have_count(0)
        expect(stop(dialog)).to_have_count(0)
        close.click()

    expect(stop(card(worker))).to_be_visible()
    expect(stop(card(worker)).get_by_text("⏹", exact=True)).to_be_visible()
    expect(stop(card(worker))).to_have_attribute("title", "Stop current task worker")
    card(worker).get_by_role("heading", name="Verified worker").click()
    expect(stop(dialog)).to_be_visible()
    expect(stop(dialog).get_by_text("⏹", exact=True)).to_be_visible()
    expect(stop(dialog)).to_have_attribute("title", "Stop current task worker")
    expect(ongoing).to_be_visible()
    worker_path = f"{base}/{worker}"
    fail_polls(3500, worker_path, f"{worker_path}/session")
    expect(stop(dialog)).to_be_visible()
    page.clock.fast_forward(pipeline_status.RUNTIME_TTL * 1000 - 2500)
    expect(detail_status).to_contain_text("Status unconfirmed")
    expect(ongoing).to_have_count(0)
    expect(stop(dialog)).to_have_count(0)
    expect(detail_status.get_by_text("⏹", exact=True)).to_have_count(0)
    close.click()
    for task in (worker, packaging):
        expect(card(task).locator(status)).to_contain_text("Status unconfirmed")
    expect(stop(card(worker))).to_have_count(0)
    expect(card(worker).locator(status).get_by_text("⏹", exact=True)).to_have_count(0)

    page.unroute_all()
    server_now = now
    page.reload()
    stop(card(worker)).click()
    confirm = page.get_by_role("dialog", name="Stop AI Session")
    expect(confirm).to_be_visible()
    begin_packaging(worker)
    before = api_client.get(worker_path).raise_for_status().json()["task"]
    unchanged = ("status", "stage", "worker_pid", "metadata", "activity")
    assert tuple(before[key] for key in unchanged[:3]) == ("running", "packaging", None)

    def hold_poll():
        return _hold_response(page, f"**{base}", lambda: page.clock.fast_forward(8000))

    def expect_pr(number, pr_url):
        expect(
            card(parked).get_by_role("link", name=f"PR #{number}")
        ).to_have_attribute("href", pr_url)
        expect(parked_status).to_contain_text("Check PR")

    # Hold the real PR #1 payload until after the next poll renders PR #2.
    expect(parked_status).to_contain_text("Waiting for Merge")
    old = hold_poll()
    api_client.patch(parked_path, json={"pr_url": second_pr}).raise_for_status()
    page.clock.fast_forward(8000)
    expect_pr(2, second_pr)
    _release_response(page, old)
    expect_pr(2, second_pr)

    # Confirmation must send the execution it opened for, not the refreshed projection.
    expect(card(worker).locator(status)).to_contain_text(packaging_label)
    with _expect_response(page, f"{worker_path}/stop", "POST") as rejected:
        confirm.get_by_role("button", name="Stop Session").click()
    conflict = rejected.value
    query = dict(parse_qsl(urlparse(conflict.url).query))
    assert query["expected_execution_id"] == execution
    assert conflict.status == 409
    after = api_client.get(worker_path).raise_for_status().json()["task"]
    assert all(after[key] == before[key] for key in unchanged)

    departed = hold_poll()
    api_client.patch(parked_path, json={"pr_url": third_pr}).raise_for_status()
    selector = page.locator('button[aria-haspopup="listbox"]')
    selector.click()
    page.get_by_text(default_board, exact=True).click()
    expect_pr(3, third_pr)
    selector.click()
    # Return to the same board scope without applying its fresh load yet.
    _hold_response(page, f"**{base}", page.get_by_text("All Boards", exact=True).click)
    _release_response(page, departed)
    expect_pr(3, third_pr)


def test_recover_pending_egm_only_when_parked_playwright(
    api_client, make_dashboard_task, playwright_dashboard
):
    from dashboard.db import get_db_conn

    page, expect, url = playwright_dashboard
    running = make_dashboard_task("Running EGM specification")
    parked = make_dashboard_task("Parked EGM specification")
    non_egm = make_dashboard_task("Running interview preparation")
    draft = json.dumps({"egm": True, "triage_phase": "elephant_drafting"})
    with get_db_conn() as conn, conn:
        conn.executemany(
            "UPDATE tasks SET status = ?, assignee = ?, metadata = ? WHERE id = ?",
            [
                ("running", "zf-orchestrator", draft, running),
                ("blocked", "human", draft, parked),
                ("running", "zf-orchestrator", "{}", non_egm),
            ],
        )

    base = "/api/plugins/zerofactory/tasks"
    dialog = _open_paused_dashboard(page, url)
    recover = dialog.get_by_role("button", name="Recover Task")
    close = dialog.get_by_role("button", name="Close dialog")

    def open_task(task_id, title, *, status, spec_required):
        with _expect_response(page, f"{base}/{task_id}", status=200) as loaded:
            page.get_by_role("button", name=f"Open task {task_id}:").click()
        task = loaded.value.json()["task"]
        assert task["status"] == status
        assert task["spec_approval_required"] is spec_required
        expect(dialog.get_by_role("heading", name=title, exact=True)).to_be_visible()

    open_task(
        running, "Running EGM specification", status="running", spec_required=True
    )
    expect(recover).to_have_count(0)
    close.click()

    open_task(
        non_egm, "Running interview preparation", status="running", spec_required=False
    )
    expect(recover).to_be_enabled()
    close.click()

    open_task(parked, "Parked EGM specification", status="blocked", spec_required=True)
    expect(recover).to_be_visible()
    parked_path = f"{base}/{parked}"
    with _expect_response(page, f"{parked_path}/recover", "POST") as recovered:
        recover.click()
    assert recovered.value.ok, recovered.value.text()
    expect(dialog.locator("[data-pipeline-status]")).to_contain_text(
        "Spec drafting queued"
    )

    task = api_client.get(parked_path).raise_for_status().json()["task"]
    assert (task["status"], task["assignee"], task["stage"]) == (
        "triage",
        "zf-orchestrator",
        "spec_draft",
    )
    assert task["spec_approval_required"] is True
    assert task["metadata"]["triage_phase"] == "elephant_drafting"


def test_interview_read_failure_retries_without_dispatching_playwright(
    api_client, make_dashboard_task, playwright_dashboard
):
    page, expect, url = playwright_dashboard

    tasks_path = "/api/plugins/zerofactory/tasks"
    pending_title = "Triage with a pending design decision"
    empty_title = "Triage with no interview"
    approval_title = "Specification approval with an answered interview"

    def create(title, **metadata):
        task_id = make_dashboard_task(
            title, status="triage", assignee="human", metadata=metadata
        )
        return f"{tasks_path}/{task_id}"

    task_path = create(pending_title, awaiting_interview=True)
    create(empty_title)
    from dashboard.db import get_db_conn

    approval_path = create(approval_title)
    with get_db_conn() as conn, conn:
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "triage_phase": "human_approval",
                        "specification": "Use stable keys in the public API.",
                    }
                ),
                approval_path.rsplit("/", 1)[1],
            ),
        )
    interview_path = f"{task_path}/interview"
    question = "Which key format should we use?"
    body = (
        "Grill-with-Docs: Decision Required\n"
        f"**Question:** {question}\n"
        "- **Option A:** Stable keys\n"
        "- **Option B:** Generated keys"
    )
    _post_comment(api_client, task_path, body, "zf-orchestrator")
    discussion_note = (
        "[Grill-with-Docs Human Response] is just the label; "
        "it does not mean Option A was selected."
    )
    for comment in (
        discussion_note,
        "🎯 **[Grill-with-Docs Human Response]**\n"
        "**Selection:** \u00a0\nUse stable keys as a note only.",
        "[Grill-with-Docs Human Response] Selection:\u2028Stable keys",
    ):
        _post_comment(api_client, task_path, comment)
    historical_answer = "Prior interview answer: choose stable keys."
    _post_comment(api_client, approval_path, body, "zf-orchestrator")
    _post_comment(api_client, approval_path, historical_answer, "human")

    writes = []

    def record_task_write(request):
        path = urlparse(request.url).path
        if request.method not in ("GET", "HEAD", "OPTIONS") and any(
            path == target or path.startswith(f"{target}/")
            for target in (task_path, approval_path)
        ):
            writes.append(path)

    page.on("request", record_task_write)
    page.route(f"**{interview_path}", lambda route: route.fulfill(status=503), times=1)
    page.goto(url)
    with _expect_response(page, interview_path) as failed:
        page.locator(f'[role="button"][aria-label$="{pending_title}"]').click()
    assert failed.value.status == 503

    dialog = page.get_by_role("dialog")
    alert = dialog.get_by_role("alert")
    retry = dialog.get_by_role("button", name="Retry", exact=True)
    grill = dialog.get_by_role("button", name="Grill Me")
    egm = dialog.get_by_role("button", name="Run EGM Spec")
    rerun = dialog.get_by_role("button", name="Re-run Triage")
    option_a = dialog.get_by_role("button", name="Choose Option A")
    option_b = dialog.get_by_role("button", name="Choose Option B")

    def expect_no_dispatch_actions():
        for button in (grill, egm, rerun):
            expect(button).to_have_count(0)
        assert not writes

    expect(alert).to_be_visible()
    expect(alert).to_contain_text("Could not load the interview.")
    expect(option_a).to_have_count(0)
    expect_no_dispatch_actions()

    with _expect_response(page, interview_path) as recovered:
        retry.click()
    assert recovered.value.status == 200
    pair = recovered.value.json()
    assert pair["question"]["body"] == body
    assert pair["reply"] is None
    expect(dialog.get_by_text("Awaiting Human Input", exact=True)).to_be_visible()
    expect(dialog.get_by_text(question, exact=True)).to_be_visible()
    expect(dialog.get_by_text(discussion_note, exact=True)).to_be_visible()
    expect(dialog.get_by_text("Decision Recorded", exact=True)).to_have_count(0)
    for option in (option_a, option_b):
        expect(option).to_be_visible()
        expect(option).to_be_enabled()
    expect(alert).to_have_count(0)
    expect_no_dispatch_actions()

    close = dialog.get_by_role("button", name="Close dialog")
    close.click()
    page.locator(f'[role="button"][aria-label$="{empty_title}"]').click()
    expect(dialog.get_by_text("Triage Action Required")).to_be_visible()
    expect(grill).to_be_enabled()
    expect(egm).to_be_enabled()
    expect(alert).to_have_count(0)

    close.click()
    page.locator(f'[role="button"][aria-label$="{approval_title}"]').click()
    expect(dialog.get_by_role("button", name="Approve Spec")).to_be_enabled()
    expect(dialog.get_by_text("Decision Recorded", exact=True)).to_be_visible()
    answer = dialog.get_by_text(historical_answer, exact=True)
    expect(answer).to_have_count(2)  # Interview panel and original discussion.
    expect(answer.first).to_be_visible()
    expect_no_dispatch_actions()


def test_open_task_refreshes_interview_playwright(
    api_client, make_dashboard_task, playwright_dashboard
):
    page, expect, url = playwright_dashboard
    title = "Task with a live design interview"
    task_id = make_dashboard_task(title, status="triage", assignee="human")
    task_path = f"/api/plugins/zerofactory/tasks/{task_id}"
    reply_path = f"{task_path}/interview-reply"
    discussion_note = "Keep existing integrations working."
    _post_comment(api_client, task_path, discussion_note)

    def publish_question(question, option_a, option_b):
        body = (
            "Grill-with-Docs: Decision Required\n"
            f"**Question:** {question}\n"
            f"- **Option A:** {option_a}\n"
            f"- **Option B:** {option_b}"
        )
        return _post_comment(api_client, task_path, body, "zf-orchestrator").json()[
            "id"
        ]

    def mark_interview_pending():
        api_client.patch(
            task_path,
            json={"assignee": "human", "metadata": {"awaiting_interview": True}},
        ).raise_for_status()

    def read_task():
        return api_client.get(task_path).raise_for_status().json()["task"]

    dialog = _open_paused_dashboard(page, url)
    page.locator(f'[role="button"][aria-label$="{title}"]').click()
    choose_a = dialog.get_by_role("button", name="Choose Option A")
    expect(dialog.get_by_text("Triage Action Required")).to_be_visible()
    expect(choose_a).to_have_count(0)
    draft = dialog.get_by_placeholder("Write a note or comment...")
    draft_text = "Check the migration plan with customers."
    draft.fill(draft_text)

    first_question = "Which key format should we use?"
    publish_question(first_question, "Stable keys", "Generated keys")
    mark_interview_pending()
    page.clock.fast_forward(9_000)
    expect(dialog.locator("[data-pipeline-status]")).to_contain_text(
        "Answer the interview."
    )
    expect(dialog.get_by_text(first_question, exact=True)).to_be_visible()
    expect(choose_a).to_be_visible()
    expect(choose_a).to_be_enabled()

    # Another operator can answer and the orchestrator can reach its next
    # interview before the open dashboard sees the intervening triage state.
    api_client.post(
        reply_path, json={"selection": "Option A: Stable keys", "advance": False}
    ).raise_for_status()
    next_question = "How should existing keys migrate?"
    publish_question(next_question, "Migrate on read", "Migrate in batches")
    mark_interview_pending()
    page.clock.fast_forward(9_000)
    expect(dialog.get_by_text(next_question, exact=True)).to_be_visible()
    expect(dialog.get_by_text(first_question, exact=True)).to_have_count(0)
    expect(choose_a).to_be_visible()
    expect(choose_a).to_be_enabled()

    # A clarification can replace an unanswered question without
    # changing the stage or the last recorded reply.
    before_replacement = read_task()
    replacement = "Which keys should we migrate first?"
    replacement_id = publish_question(
        replacement, "Active keys first", "Oldest keys first"
    )
    after_replacement = read_task()
    assert before_replacement["stage"] == after_replacement["stage"] == "interview"
    assert (
        before_replacement["metadata"]["last_interview_reply"]
        == after_replacement["metadata"]["last_interview_reply"]
    )
    page.clock.fast_forward(9_000)
    expect(dialog.get_by_text(replacement, exact=True)).to_be_visible()
    expect(dialog.get_by_text("Active keys first", exact=True)).to_be_visible()
    expect(dialog.get_by_text(next_question, exact=True)).to_have_count(0)
    expect(choose_a).to_be_enabled()
    expect(draft).to_have_value(draft_text)

    # Leave the clock paused: submit the rendered choice before the
    # next poll can learn about another replacement.
    latest_question = "When should the migration begin?"
    publish_question(latest_question, "On Monday", "After the release")
    before_click = read_task()
    with _expect_response(page, reply_path, "POST") as rejected:
        choose_a.click()
    assert rejected.value.status == 409
    data = rejected.value.request.post_data_json
    assert data["question_id"] == replacement_id
    assert data["selection"] == "Option A: Active keys first"
    expect(dialog.get_by_text(latest_question, exact=True)).to_be_visible()
    expect(dialog.get_by_text("On Monday", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Active keys first", exact=True)).to_have_count(0)
    expect(choose_a).to_be_enabled()
    after_click = read_task()
    for key in ("comments", "stage", "assignee", "metadata"):
        assert after_click[key] == before_click[key]
    expect(dialog.get_by_text(discussion_note, exact=True)).to_be_visible()
    expect(draft).to_have_value(draft_text)


@pytest.mark.parametrize("poll_sees_b", [False, True], ids=["skipped-B", "saw-B"])
def test_metadata_only_interview_accepts_custom_answer_playwright(
    api_client, make_dashboard_task, playwright_dashboard, poll_sees_b
):
    page, expect, url = playwright_dashboard
    question, replacement = "Choose a migration date", "Choose a rollback date"
    active_interview = {"question": question, "options": []}
    task_id = make_dashboard_task(
        "Metadata-only pending interview",
        status="triage",
        assignee="human",
        metadata={"awaiting_interview": True, "active_interview": active_interview},
    )
    task_path = f"/api/plugins/zerofactory/tasks/{task_id}"
    reply_path = f"{task_path}/interview-reply"
    posts = []

    def record_reply(request):
        if request.method == "POST" and urlparse(request.url).path == reply_path:
            posts.append(request.post_data_json.get("question_id"))

    page.on("request", record_reply)
    dialog = _open_paused_dashboard(page, url)
    with _expect_response(page, f"{task_path}/interview") as loaded:
        page.get_by_role("button", name=f"Open task {task_id}:").click()
    pair = loaded.value.json()
    assert (pair["question"], pair["active_interview"]) == (None, active_interview)
    question_id = pair["question_id"]
    assert isinstance(question_id, str) and question_id.startswith("metadata:")
    draft = dialog.get_by_placeholder("Type your custom decision")
    submit = dialog.get_by_role("button", name="Submit Custom Answer")
    link = dialog.get_by_role("link", name="Open Link")
    answer = "After the release"

    def replace_question(text, **fields):
        metadata = {"active_interview": {**active_interview, "question": text}}
        api_client.patch(
            task_path, json={"metadata": metadata, **fields}
        ).raise_for_status()

    expect(dialog.get_by_text(question, exact=True)).to_be_visible()
    draft.fill(answer)
    pr_url = "https://github.com/example/repo/pull/1"
    replace_question(replacement, pr_url=pr_url)
    with _expect_response(page, reply_path, "POST") as rejected:
        submit.click()
    assert rejected.value.status == 409
    replacement_text = dialog.get_by_text(replacement, exact=True)
    expect(replacement_text).to_be_visible()
    expect(link).to_have_count(0)
    expect(draft).to_have_value(answer)
    if poll_sees_b:
        page.clock.fast_forward(9_000)
        # Wait for the dialog to apply the poll, even if B is already visible.
        expect(link).to_have_attribute("href", pr_url)
        expect(replacement_text).to_be_visible()

    replace_question(question)
    page.clock.fast_forward(9_000)
    expect(dialog.get_by_text(question, exact=True)).to_be_visible()
    expect(draft).to_have_value(answer)
    with _expect_response(page, reply_path, "POST") as submitted:
        submit.click()
    assert submitted.value.status == 200
    assert posts == [question_id, question_id]
    recorded = api_client.get(task_path).raise_for_status().json()["task"]["metadata"]
    assert recorded["last_interview_reply"]["selection"] == f"Custom / Other: {answer}"


def test_task_detail_metadata_formats_and_fallbacks_playwright(tmp_path, monkeypatch):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if not (DIST_DIR / "index.js").is_file():
        pytest.skip("dashboard/dist/index.js not built")

    chromium_bin = _find_chromium_executable()
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    db_path = tmp_path / "zf_task_metadata_ui.db"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")

    import profile_manager
    from dashboard.db import init_db

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    init_db(force=True)

    task_id = "zf-meta-test"
    issue_metadata = {
        "external_issue": {"labels": ["automerge"]},
        "zf_bug_report": {
            "title": "Tracked metadata defect",
            "issue_url": "https://github.com/example/zerofactory/issues/1",
        },
    }
    cases = [
        ("object metadata", "demo-off", issue_metadata, True, True),
        ("JSON-string metadata", "demo-off", json.dumps(issue_metadata), True, True),
        (
            "manual-review opt-out",
            "demo-on",
            {
                "external_issue": {"labels": ["manual-review"]},
                "zf_bug_report": issue_metadata["zf_bug_report"],
            },
            False,
            True,
        ),
        (
            "HITL opt-out",
            "demo-on",
            {
                "external_issue": {"labels": ["hitl"]},
                "zf_bug_report": issue_metadata["zf_bug_report"],
            },
            False,
            True,
        ),
        ("malformed JSON metadata", "demo-on", "{not valid JSON", True, False),
    ]

    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        conn.executemany(
            "INSERT INTO boards (slug, automerge, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            [("demo-off", 0, now, now), ("demo-on", 1, now, now)],
        )
        conn.executemany(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES (?, 'main', 'https://example.com/demo.git', ?, ?)",
            [("demo-off", now, now), ("demo-on", now, now)],
        )
        conn.executemany(
            "INSERT INTO tasks (id, board_slug, repo_alias, title, status, assignee, "
            "priority, tags, metadata, created_at, updated_at) "
            "VALUES (?, ?, 'main', ?, 'todo', 'zf-builder', 'P3', '[]', '{}', ?, ?)",
            [
                (f"{task_id}-{index}", board_slug, case_name, now, now)
                for index, (case_name, board_slug, *_rest) in enumerate(cases)
            ],
        )
        conn.commit()

    httpd, thread, port = _start_http_bridge(_build_test_app())
    try:
        with sync_api.sync_playwright() as p:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chromium_bin:
                launch_kwargs["executable_path"] = chromium_bin
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            metadata_for_detail = issue_metadata

            def mock_task_detail(route):
                response = route.fetch()
                body = response.json()
                body["task"]["metadata"] = metadata_for_detail
                route.fulfill(response=response, body=json.dumps(body))

            page.route(f"**/tasks/{task_id}-*", mock_task_detail)
            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
            for (
                case_name,
                _board_slug,
                metadata,
                has_badge,
                has_defect_banner,
            ) in cases:
                metadata_for_detail = metadata
                task_card = page.locator(f'[role="button"][aria-label$="{case_name}"]')
                task_card.wait_for(timeout=10000)
                task_card.click()
                dialog = page.get_by_role("dialog")
                dialog.wait_for(timeout=10000)
                badge = dialog.get_by_title("Auto-merge policy (not merge readiness)")
                banner = dialog.get_by_text("Zero Factory Defect Tracked on GitHub")
                assert badge.count() == int(has_badge), case_name
                assert banner.count() == int(has_defect_banner), (
                    case_name,
                    dialog.inner_text(),
                )
                if has_defect_banner:
                    assert (
                        dialog.get_by_text(
                            "Tracked metadata defect", exact=True
                        ).count()
                        == 1
                    ), case_name
                page.keyboard.press("Escape")
                dialog.wait_for(state="detached")

            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_dashboard_setup_banner_new_task_and_settings_playwright(tmp_path, monkeypatch):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if not (DIST_DIR / "index.js").is_file():
        pytest.skip("dashboard/dist/index.js not built")

    chromium_bin = _find_chromium_executable()
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    db_path = tmp_path / "zf_ui.db"

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")

    import profile_manager
    from dashboard.db import init_db

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    init_db(force=True)

    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('demo', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('demo', 'main', 'https://example.com/demo.git', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('other', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('other', 'main', 'https://example.com/other.git', ?, ?)",
            (now, now),
        )
        conn.commit()

    httpd, thread, port = _start_http_bridge(_build_test_app())
    try:
        with sync_api.sync_playwright() as p:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chromium_bin:
                launch_kwargs["executable_path"] = chromium_bin
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            api_requests: list[str] = []
            api_prefix = "/api/plugins/zerofactory"
            page.on(
                "request",
                lambda request: (
                    api_requests.append(request.url)
                    if api_prefix + "/" in request.url
                    else None
                ),
            )
            page.clock.install()
            page.clock.pause_at(datetime.now() + timedelta(seconds=1))

            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")

            def assert_api_requests(
                expected: list[tuple[str, tuple[tuple[str, str], ...]]],
            ) -> None:
                actual = Counter(
                    (
                        parsed.path.removeprefix(api_prefix),
                        tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True))),
                    )
                    for url in api_requests
                    if (parsed := urlparse(url)).path.startswith(api_prefix + "/")
                )
                assert actual == Counter(expected), f"Unexpected API requests: {actual}"

            def request(
                path: str, **query: str
            ) -> tuple[str, tuple[tuple[str, str], ...]]:
                return path, tuple(sorted(query.items()))

            # Initial mount must load all-board data once, not repeat it on selection effects.
            assert_api_requests(
                [
                    request("/boards"),
                    request("/tasks"),
                    request("/stats"),
                    request("/cron"),
                    request("/settings"),
                    request("/activities", limit="15", offset="0"),
                    request("/sessions", limit="15"),
                    request("/agents"),
                    request("/boards/all/memories", limit="100"),
                    request("/setup/status"),
                ]
            )

            # 1. Setup Wizard banner renders CLI setup & start commands
            page.get_by_text("hermes zerofactory setup").wait_for(timeout=10000)
            page.get_by_text("hermes zerofactory start").wait_for(timeout=10000)

            # 2. Provision zf-* profiles and reload -> start command remains, setup completed
            profile_manager.ensure_zf_profiles()
            page.reload(wait_until="networkidle")
            page.get_by_text("hermes zerofactory start").wait_for(timeout=10000)

            # 3. Create a task via the + New Task modal
            page.get_by_role("button", name="+ New Task").click()
            page.get_by_placeholder("e.g. Implement caching layer for Redis").fill(
                "Playwright UI Task"
            )
            page.get_by_role("button", name="Create Task").click()
            page.get_by_text("Playwright UI Task").wait_for(timeout=10000)

            pr_url = "https://example.com/pull/1"
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    "UPDATE tasks SET pr_url = ? WHERE title = ?",
                    (pr_url, "Playwright UI Task"),
                )
            popup_requests: list[str] = []

            def mock_pr_popup(route):
                popup_requests.append(route.request.url)
                route.fulfill(body="Pull request")

            page.context.route(pr_url, mock_pr_popup)
            page.reload(wait_until="networkidle")

            # Card keyboard activation opens details, but child controls retain
            # their native keyboard activation without opening the card.
            task_card = page.locator(
                '[role="button"][aria-label$="Playwright UI Task"]'
            )
            task_card.wait_for(timeout=10000)
            task_id = (
                task_card.get_attribute("aria-label")
                .split(":", 1)[0]
                .replace("Open task ", "", 1)
            )
            for key in ("Enter", "Space"):
                with page.expect_request(
                    lambda request: (
                        request.method == "GET"
                        and request.url.endswith(f"/tasks/{task_id}")
                    )
                ):
                    task_card.focus()
                    page.keyboard.press(key)
                page.get_by_role("dialog").wait_for(timeout=10000)
                page.keyboard.press("Escape")
                page.get_by_role("dialog").wait_for(state="detached")

            task_detail_requests: list[str] = []

            def record_task_detail_request(request):
                if request.method == "GET" and request.url.endswith(
                    f"/tasks/{task_id}"
                ):
                    task_detail_requests.append(request.url)

            page.on("request", record_task_detail_request)
            pr_link = task_card.get_by_role("link")
            with page.expect_popup() as popup_info:
                pr_link.focus()
                page.keyboard.press("Enter")
            popup = popup_info.value
            popup.wait_for_load_state("load")
            assert popup.url == pr_url
            assert popup_requests == [pr_url]
            assert task_detail_requests == []
            assert page.get_by_role("dialog").count() == 0
            popup.close()

            triage_requests: list[dict] = []

            def mock_triage(route):
                triage_requests.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"ok": true}',
                )

            page.route(f"**/tasks/{task_id}/triage", mock_triage)
            grill_button = task_card.get_by_role("button", name="Grill Me")
            for key in ("Enter", "Space"):
                detail_request_count = len(task_detail_requests)
                with page.expect_response(
                    lambda response: (
                        response.request.method == "POST"
                        and response.url.endswith(f"/tasks/{task_id}/triage")
                    )
                ):
                    grill_button.focus()
                    page.keyboard.press(key)
                expected_requests = 1 if key == "Enter" else 2
                assert triage_requests == [{"mode": "grill"}] * expected_requests
                assert len(task_detail_requests) == detail_request_count
            assert page.get_by_role("dialog").count() == 0

            # 4. Toggle lane info ("i") panel open and closed
            info_btn = page.get_by_role("button", name="Toggle Human lane information")
            info_btn.click()
            lane_info = page.get_by_role("region", name="Human lane information")
            lane_info.wait_for(timeout=10000)
            assert "All Human Gates (0 Tokens)" in (lane_info.text_content() or "")
            info_btn.click()
            lane_info.wait_for(state="hidden", timeout=10000)

            def select_board(slug: str) -> None:
                api_requests.clear()

                def click_board_option() -> None:
                    page.locator('button[aria-haspopup="listbox"]').click()
                    if slug == "all":
                        page.get_by_role(
                            "button", name="All Boards", exact=False
                        ).last.click()
                    else:
                        page.get_by_text(slug, exact=True).last.click()

                if slug == "all":
                    click_board_option()
                else:
                    with page.expect_request(f"**/boards/{slug}/precommit-status"):
                        with page.expect_request(f"**/boards/{slug}/openwiki-status"):
                            with page.expect_request(
                                f"**/boards/{slug}/gh-issues-status"
                            ):
                                click_board_option()
                page.wait_for_load_state("networkidle")
                expected = (
                    [
                        request("/tasks"),
                        request("/stats"),
                        request("/boards/all/memories", limit="100"),
                        request("/sessions", limit="15"),
                        request("/agents"),
                    ]
                    if slug == "all"
                    else [
                        request("/tasks", board=slug),
                        request("/stats", board=slug),
                        request(f"/boards/{slug}/memories", limit="100"),
                        request(f"/boards/{slug}/precommit-status"),
                        request(f"/boards/{slug}/openwiki-status"),
                        request(f"/boards/{slug}/gh-issues-status"),
                        request("/sessions", limit="15", board_slug=slug),
                        request("/agents", board_slug=slug),
                    ]
                )
                assert_api_requests(expected)

            # Board-view changes and same-board selections each refresh once.
            select_board("demo")
            select_board("demo")
            select_board("all")

            # Sessions/Agents view must not add a second board-change refresh.
            page.get_by_role("button", name="🤖 Agents").click()
            page.wait_for_load_state("networkidle")
            select_board("other")

            # The active-view poll must follow the newly selected board, not its old closure.
            api_requests.clear()
            with page.expect_request(
                lambda request: request.url.endswith(
                    "/sessions?limit=15&board_slug=other"
                )
            ):
                with page.expect_request(
                    lambda request: request.url.endswith("/agents?board_slug=other")
                ):
                    page.clock.run_for(3501)
            page.wait_for_load_state("networkidle")
            assert_api_requests(
                [
                    request("/sessions", limit="15", board_slug="other"),
                    request("/agents", board_slug="other"),
                ]
            )

            # 5. Open Settings modal and verify it renders without errors
            page.get_by_role("button", name="⚙️ Settings").click()
            page.get_by_text("Zero Factory Global Settings").wait_for(timeout=10000)

            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_agents_view_exposes_concurrent_tasks_and_stops_explicit_target_playwright(
    tmp_path, monkeypatch
):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if not (DIST_DIR / "index.js").is_file():
        pytest.skip("dashboard/dist/index.js not built")

    chromium_bin = _find_chromium_executable()
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    db_path = tmp_path / "zf_ui.db"

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")

    import profile_manager
    from dashboard.db import init_db

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    init_db(force=True)

    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('demo', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('demo', 'main', 'https://example.com/demo.git', ?, ?)",
            (now, now),
        )
        conn.executemany(
            """
            INSERT INTO tasks (
                id, board_slug, title, status, assignee, workspace_path,
                created_at, updated_at
            ) VALUES (?, 'demo', ?, 'running', 'zf-builder', ?, ?, ?)
            """,
            [
                (
                    "task-ui-newest",
                    "Newest concurrent task",
                    "/work/newest",
                    now,
                    now,
                ),
                (
                    "task-ui-older",
                    "Older concurrent task",
                    "/work/older",
                    now - 1,
                    now - 1,
                ),
            ],
        )
        conn.commit()

    httpd, thread, port = _start_http_bridge(_build_test_app())
    stop_requests: list[tuple[str, str]] = []
    pending_stop_routes = []

    def add_session_for_other_task(route) -> None:
        response = route.fetch()
        payload = response.json()
        builder = next(
            agent for agent in payload["agents"] if agent["name"] == "zf-builder"
        )
        builder["active_session"] = {
            "session_id": "session-for-task-ui-older",
            "model": "test",
        }
        route.fulfill(
            status=response.status,
            content_type="application/json",
            body=json.dumps(payload),
        )

    def intercept_stop(route) -> None:
        stop_requests.append((route.request.method, route.request.url))
        pending_stop_routes.append(route)

    try:
        with sync_api.sync_playwright() as p:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chromium_bin:
                launch_kwargs["executable_path"] = chromium_bin
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.route("**/api/plugins/zerofactory/agents*", add_session_for_other_task)
            page.route("**/tasks/*/stop", intercept_stop)
            page.route("**/sessions/*/stop", intercept_stop)

            page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
            page.get_by_role("button", name="🤖 Agents").click()

            newest_task = page.get_by_role("button", name="📋 Newest concurrent task ↗")
            older_task = page.get_by_role("button", name="📋 Older concurrent task ↗")
            newest_task.wait_for(timeout=10000)
            older_task.wait_for(timeout=10000)

            newest_task.click()
            newest_dialog = page.get_by_role("dialog")
            newest_dialog.get_by_text("task-ui-newest", exact=True).wait_for()
            newest_dialog.get_by_role(
                "heading", name="Newest concurrent task"
            ).wait_for()
            page.get_by_role("button", name="Close dialog").click()
            page.get_by_role("button", name="🤖 Agents").click()

            older_task.click()
            older_dialog = page.get_by_role("dialog")
            older_dialog.get_by_text("task-ui-older", exact=True).wait_for()
            older_dialog.get_by_role("heading", name="Older concurrent task").wait_for()
            page.get_by_role("button", name="Close dialog").click()
            page.get_by_role("button", name="🤖 Agents").click()

            stop_button = page.get_by_role("button", name="Stop task task-ui-newest")
            stop_button.click()
            stop_dialog = page.get_by_role("dialog", name="Stop AI Session")
            assert "Task task-ui-newest" in (stop_dialog.inner_text() or "")
            with page.expect_request(
                lambda request: request.url.endswith("/stop")
            ) as stop_request_info:
                stop_dialog.get_by_role(
                    "button", name="Stop Session", exact=True
                ).click()
            stop_request = stop_request_info.value
            sync_api.expect(stop_button).to_be_disabled()
            sync_api.expect(stop_button).to_contain_text("Stopping...")
            assert stop_request.method == "POST"
            expected_stop_url = (
                f"http://127.0.0.1:{port}/api/plugins/zerofactory/"
                "tasks/task-ui-newest/stop"
            )
            assert stop_requests == [("POST", expected_stop_url)]
            assert len(pending_stop_routes) == 1
            assert stop_request.url == expected_stop_url
            pending_stop_routes[0].fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "message": "intercepted test stop"}),
            )
            stop_button.get_by_text("Stop", exact=True).wait_for(timeout=5000)
            assert stop_requests == [("POST", expected_stop_url)]
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
