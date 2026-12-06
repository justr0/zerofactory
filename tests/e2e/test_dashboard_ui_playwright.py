"""Playwright browser E2E tests for the Zero Factory React dashboard UI."""

from __future__ import annotations

from collections import Counter
import json
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.testclient import TestClient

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
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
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


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_task_discussion_pages_playwright(api_client, default_board, bundle):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    from dashboard.db import get_db_conn

    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    title = "Task with long discussion"
    task_id = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={"title": title, "board_slug": default_board},
    ).json()["id"]
    insert = "INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)"
    question = "Grill-with-Docs: Decision Required\n**Question:** Which strategy?"
    reply = "[Grill-with-Docs Human Response] Option A: Stable keys"
    with get_db_conn() as conn:
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
        conn.executemany(
            insert,
            [
                (1, task_id, "zf-orchestrator", question, 100),
                (2, task_id, "human", reply, 100),
            ]
            + [
                (i, task_id, "zf-builder", "Repeated note", 100 + i // 4)
                for i in range(3, 221)
            ],
        )
        conn.commit()

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/")
            card = page.locator(f'[role="button"][aria-label$="{title}"]')
            card.click()
            dialog = page.get_by_role("dialog")
            text = dialog.get_by_text
            older = dialog.get_by_role("button", name="Load older comments")
            rows = dialog.locator("[data-comment-id]")

            def assert_ids(expected):
                expect(rows).to_have_count(len(expected))
                ids = rows.evaluate_all(
                    "rows => rows.map(row => +row.dataset.commentId)"
                )
                assert ids == expected

            expect(text("Discussion & Activity (220)")).to_be_visible()
            expect(text("Which strategy?", exact=True)).to_be_visible()
            expect(text("Decision Recorded", exact=True)).to_be_visible()
            expect(text(reply)).to_be_visible()
            assert_ids(list(range(122, 221)))

            with get_db_conn() as conn:
                conn.executemany(
                    insert,
                    [
                        (221, task_id, "user", "Newest insert", 156),
                        (222, task_id, "user", "Tied insert", 130),
                    ],
                )
                conn.commit()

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
            spec = "Retain stable keys across imports."
            with get_db_conn() as conn, conn:
                conn.execute(
                    "UPDATE tasks SET status = 'triage', assignee = 'human', metadata = ? WHERE id = ?",
                    (
                        json.dumps(
                            {
                                "triage_phase": "human_approval",
                                "awaiting_approval": True,
                                "specification": spec,
                            }
                        ),
                        task_id,
                    ),
                )
            expect(approve).to_be_visible()
            expect(dialog.get_by_role("button", name="Request Revision")).to_be_visible()
            expect(text(spec, exact=True)).to_be_visible()
            expect(text("Discussion & Activity (222)")).to_be_visible()
            expect(older).to_have_count(0)
            assert_ids(list(range(1, 221)))

            dialog.get_by_role("button", name="Close dialog").click()
            card.click()
            expect(text("Discussion & Activity (222)")).to_be_visible()
            assert_ids([222, *range(124, 222)])

            # Hold an older response across closing and reopening the modal.
            held = []
            page.route(older_route, lambda route: held.append(route), times=1)
            with page.expect_request(
                lambda req: "/comments?before_created_at=" in req.url
            ):
                older.click()
            expect(older).to_be_disabled()
            # Reopen on a newly pending interview, then answer it in the modal.
            with get_db_conn() as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'triage', assignee = 'human', metadata = ? WHERE id = ?",
                    (json.dumps({"awaiting_interview": True}), task_id),
                )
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
                conn.commit()
            dialog.get_by_role("button", name="Close dialog").click()
            card.click()
            expect(text("Discussion & Activity (223)")).to_be_visible()
            with page.expect_event(
                "requestfinished", lambda req: req.url == held[0].request.url
            ):
                held[0].continue_()
            expect(text("Awaiting Human Input", exact=True)).to_be_visible()
            assert_ids([*range(124, 222), 223])

            # Hold another page during the reply-triggered detail reload.
            page.route(older_route, lambda route: held.append(route), times=1)
            with page.expect_request(
                lambda req: "/comments?before_created_at=" in req.url
            ):
                older.click()
            expect(older).to_be_disabled()
            dialog.get_by_role("button", name="Choose Option A").click()
            expect(text("Discussion & Activity (224)")).to_be_visible()
            expect(text("Decision Recorded", exact=True)).to_be_visible()
            expect(older).to_be_enabled()
            with page.expect_event(
                "requestfinished", lambda req: req.url == held[1].request.url
            ):
                held[1].continue_()
            assert_ids([*range(125, 222), 223, 224])
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_task_pr_url_poll_preserves_draft_playwright(api_client, default_board, bundle):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    base = "/api/plugins/zerofactory/tasks"
    pr_base = "https://github.com/example/repo/pull/"
    initial, unedited, concurrent, draft, other = (
        pr_base + str(number) for number in range(1, 6)
    )
    title, other_title = "Task with editable PR", "Task with a different PR"

    def create_task(name, pr_url):
        return (
            api_client.post(
                base,
                json={"title": name, "board_slug": default_board, "pr_url": pr_url},
            )
            .raise_for_status()
            .json()["id"]
        )

    task_id = create_task(title, initial)
    create_task(other_title, other)
    task_path = f"{base}/{task_id}"

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            page.clock.install()
            page.goto(f"http://127.0.0.1:{port}/")
            dialog = page.get_by_role("dialog")
            field = dialog.get_by_placeholder(
                "e.g. https://github.com/owner/repo/pull/123"
            )
            server_link = dialog.get_by_role("link", name="Open Link")

            def open_task(name):
                page.locator(f'[role="button"][aria-label$="{name}"]').click()

            def update_server_url(pr_url):
                api_client.patch(task_path, json={"pr_url": pr_url}).raise_for_status()
                page.clock.fast_forward(8_000)
                expect(server_link).to_have_attribute("href", pr_url)

            open_task(title)
            expect(field).to_have_value(initial)
            update_server_url(unedited)
            expect(field).to_have_value(unedited)

            field.fill(draft)
            update_server_url(concurrent)
            expect(field).to_be_focused()
            expect(field).to_have_value(draft)
            with page.expect_response(
                lambda res: res.url.endswith(task_path) and res.request.method == "PATCH"
            ) as saved:
                field.press("Enter")
            assert saved.value.ok
            expect(server_link).to_have_attribute("href", draft)

            field.fill(initial)
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            open_task(other_title)
            expect(field).to_have_value(other)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_open_task_polls_linked_blockers_playwright(api_client, default_board, bundle):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    from dashboard.db import get_db_conn

    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    base = "/api/plugins/zerofactory/tasks"
    child_title, parent_title = "Queued dependent task", "Prerequisite task"

    def create_task(title):
        return (
            api_client.post(
                base,
                json={
                    "title": title,
                    "board_slug": default_board,
                    "status": "todo",
                    "assignee": "zf-builder",
                },
            )
            .raise_for_status()
            .json()["id"]
        )

    child_id, parent_id = create_task(child_title), create_task(parent_title)
    dependency_path = f"{base}/{child_id}/dependencies"
    with get_db_conn() as conn, conn:
        conn.executemany(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            [(child_id, "human", f"Discussion note {i}", i) for i in range(100)],
        )

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            browser_now = datetime.now(timezone.utc)
            page.clock.install(time=browser_now - timedelta(seconds=1))
            page.clock.pause_at(browser_now)
            page.goto(f"http://127.0.0.1:{port}/")
            page.get_by_role("button", name=f"Open task {child_id}:").click()

            dialog = page.get_by_role("dialog")
            status = dialog.locator("[data-pipeline-status]")
            upstream_heading = dialog.get_by_text("Upstream Dependencies:", exact=True)
            upstream = upstream_heading.locator("..")
            parent = upstream.get_by_text(parent_title, exact=True)
            oldest_comment = dialog.get_by_text("Discussion note 0", exact=True)
            draft = dialog.get_by_placeholder("Write a note or comment...")
            draft_text = "Keep this discussion draft while links change."

            expect(status).to_contain_text("Queued for implementation")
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
                f"{base}/{parent_id}/move", json={"status": "done", "actor": "user"}
            ).raise_for_status()
            page.clock.fast_forward(8_000)
            expect(status).to_contain_text("Queued for implementation")
            expect(parent).to_be_visible()
            expect(upstream.get_by_text("done", exact=True)).to_be_visible()

            api_client.delete(f"{dependency_path}/{parent_id}").raise_for_status()
            page.clock.fast_forward(8_000)
            expect(upstream_heading).to_have_count(0)
            expect(status).to_contain_text("Queued for implementation")
            expect(oldest_comment).to_be_visible()
            expect(draft).to_have_value(draft_text)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_pipeline_status_on_cards_and_details(
    api_client, default_board, initialized_db, bundle, monkeypatch, request
):
    from dashboard import pipeline_status
    from dashboard.db import get_db_conn
    from dashboard.routes import tasks
    from dispatcher import pipeline_observation
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    now = int(time.time())
    server_now = now
    monkeypatch.setattr(pipeline_status, "time", lambda: server_now)
    base = "/api/plugins/zerofactory/tasks"

    def create(title):
        return (
            api_client.post(base, json={"title": title, "board_slug": default_board})
            .raise_for_status()
            .json()["id"]
        )

    worker = create("Verified worker")
    stale = create("Unverified worker")
    parked = create("Approved PR")
    packaging = create("Dispatcher packaging")
    session = {
        "session_id": "session-1",
        "status": "ongoing",
        "pid": 12345,
        "started_at": now,
    }
    with get_db_conn() as conn, conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.executemany(
            "UPDATE tasks SET status='running', assignee='zf-builder', worker_pid=12345, started_at=?, metadata=? WHERE id=?",
            [
                (now, json.dumps({"sessions": [session]}), task)
                for task in (worker, stale)
            ],
        )
        conn.execute(
            "UPDATE tasks SET status='blocked', assignee='human', pr_url=?, metadata=? WHERE id=?",
            (
                "https://github.com/example/repo/pull/1",
                json.dumps({"blocked_reason_type": "approved"}),
                parked,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (parked,)).fetchone()
        conn.execute(
            "UPDATE tasks SET status='running', assignee='zf-builder', metadata=? WHERE id=?",
            (json.dumps({"awaiting_pr": True}), packaging),
        )
    with get_db_conn() as conn:
        packaging_row = conn.execute(
            "SELECT * FROM tasks WHERE id=?", (packaging,)
        ).fetchone()
        finish = pipeline_observation.begin_packaging(
            packaging_row, initialized_db, conn
        )
        assert finish is not None
        request.addfinalizer(finish)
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
        pipeline_status, "worker_active", lambda task, db: task["id"] == worker
    )
    monkeypatch.setattr(
        tasks,
        "resolve_task_session_progress",
        lambda task, **_: {
            "has_session": True,
            "is_alive": True,
            "sessions": [session],
        },
    )

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            browser_now = now - 300
            page.clock.install(
                time=datetime.fromtimestamp(browser_now - 1, timezone.utc)
            )
            page.clock.pause_at(datetime.fromtimestamp(browser_now, timezone.utc))
            page.goto(f"http://127.0.0.1:{port}/")
            assert page.evaluate("Date.now()") == browser_now * 1000
            dialog = page.get_by_role("dialog")

            def card(task):
                return page.get_by_role(
                    "button", name=f"Open task {task}:", exact=False
                )

            def stop(scope):
                return scope.get_by_role("button", name="Stop current task worker")

            def fail_refreshes(*paths):
                page.route(
                    lambda url: urlparse(url).path in paths,
                    lambda route: route.fulfill(status=503),
                )

            def failed_refresh(path):
                return page.expect_response(
                    lambda response: urlparse(response.url).path == path
                    and response.status == 503
                )

            status = "[data-pipeline-status]"
            expect(card(parked).locator(status)).to_contain_text("Waiting for Merge")
            card(parked).click()
            expect(dialog.locator(status)).to_contain_text("Verify the PR on GitHub")
            parked_path = f"{base}/{parked}"
            parked_session = f"{parked_path}/session"
            fail_refreshes(base, parked_path, parked_session)
            # Polls fail before the observation expires; the cached projection
            # must age out without a fresh server response.
            with (
                failed_refresh(base),
                failed_refresh(parked_session),
                failed_refresh(parked_path),
            ):
                page.clock.fast_forward(8000)
            expect(card(parked).locator(status)).to_contain_text("Waiting for Merge")
            expect(dialog.locator(status)).to_contain_text("Verify the PR on GitHub")
            page.clock.fast_forward(2000)
            server_now += 10
            expect(dialog.locator(status)).to_contain_text("Check the PR on GitHub.")
            expect(card(parked).locator(status)).to_contain_text("Check PR")
            dialog.get_by_role("button", name="Close dialog").click()

            expect(card(stale).locator(status)).to_contain_text(
                "No active worker confirmed"
            )
            expect(stop(card(stale))).to_have_count(0)
            card(stale).click()
            expect(dialog.locator(status)).to_contain_text("Inspect the task activity.")
            expect(dialog.get_by_text("Ongoing Execution", exact=False)).to_have_count(
                0
            )
            expect(stop(dialog)).to_have_count(0)
            dialog.get_by_role("button", name="Close dialog").click()

            expect(card(packaging).locator(status)).to_contain_text(
                "Packaging in progress"
            )
            expect(stop(card(packaging))).to_have_count(0)
            card(packaging).click()
            expect(dialog.locator(status)).to_contain_text("Packaging in progress")
            expect(stop(dialog)).to_have_count(0)
            dialog.get_by_role("button", name="Close dialog").click()

            expect(stop(card(worker))).to_be_visible()
            card(worker).get_by_role("heading", name="Verified worker").click()
            expect(stop(dialog)).to_be_visible()
            expect(dialog.get_by_text("Ongoing Execution", exact=False)).to_be_visible()
            worker_path = f"{base}/{worker}"
            worker_session = f"{worker_path}/session"
            fail_refreshes(worker_path, worker_session)
            with failed_refresh(worker_session), failed_refresh(worker_path):
                page.clock.fast_forward(3500)
            expect(stop(dialog)).to_be_visible()
            page.clock.fast_forward(pipeline_status.RUNTIME_TTL * 1000 - 2500)
            expect(dialog.locator(status)).to_contain_text("Status unconfirmed")
            expect(dialog.get_by_text("Ongoing Execution", exact=False)).to_have_count(
                0
            )
            expect(stop(dialog)).to_have_count(0)
            dialog.get_by_role("button", name="Close dialog").click()
            expect(card(worker).locator(status)).to_contain_text("Status unconfirmed")
            expect(stop(card(worker))).to_have_count(0)
            expect(card(packaging).locator(status)).to_contain_text(
                "Status unconfirmed"
            )
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_interview_read_failure_retries_without_dispatching_playwright(
    api_client, default_board, bundle
):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    tasks_path = "/api/plugins/zerofactory/tasks"
    pending_title = "Triage with a pending design decision"
    empty_title = "Triage with no interview"
    approval_title = "Specification approval with an answered interview"
    triage = {"board_slug": default_board, "status": "triage", "assignee": "human"}
    pending = api_client.post(
        tasks_path,
        json={
            **triage,
            "title": pending_title,
            "metadata": {"awaiting_interview": True},
        },
    ).raise_for_status()
    empty = api_client.post(tasks_path, json={**triage, "title": empty_title})
    empty.raise_for_status()
    approval = api_client.post(
        tasks_path,
        json={
            **triage,
            "title": approval_title,
            "metadata": {
                "triage_phase": "human_approval",
                "specification": "Use stable keys in the public API.",
            },
        },
    ).raise_for_status()
    task_path = f"{tasks_path}/{pending.json()['id']}"
    interview_path = f"{task_path}/interview"
    approval_path = f"{tasks_path}/{approval.json()['id']}"
    question = "Which key format should we use?"
    body = (
        "Grill-with-Docs: Decision Required\n"
        f"**Question:** {question}\n"
        "- **Option A:** Stable keys\n"
        "- **Option B:** Generated keys"
    )
    api_client.post(
        f"{task_path}/comments", json={"author": "zf-orchestrator", "body": body}
    ).raise_for_status()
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
        api_client.post(
            f"{task_path}/comments", json={"author": "user", "body": comment}
        ).raise_for_status()
    historical_answer = "Prior interview answer: choose stable keys."
    for author, comment in (("zf-orchestrator", body), ("human", historical_answer)):
        api_client.post(
            f"{approval_path}/comments", json={"author": author, "body": comment}
        ).raise_for_status()

    def is_interview_read(response):
        return (
            response.request.method == "GET"
            and urlparse(response.url).path == interview_path
        )

    writes = []

    def record_task_write(request):
        path = urlparse(request.url).path
        if request.method not in ("GET", "HEAD", "OPTIONS") and any(
            path == base or path.startswith(f"{base}/")
            for base in (task_path, approval_path)
        ):
            writes.append((request.method, path))

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            page.on("request", record_task_write)
            page.route(
                f"**{interview_path}", lambda route: route.fulfill(status=503), times=1
            )
            page.goto(f"http://127.0.0.1:{port}/")
            with page.expect_response(is_interview_read) as failed:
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
            expect(alert).to_be_visible()
            expect(alert).to_contain_text("Could not load the interview.")
            expect(retry).to_be_visible()
            expect(grill).to_have_count(0)
            expect(egm).to_have_count(0)
            expect(rerun).to_have_count(0)
            expect(option_a).to_have_count(0)
            assert not writes

            with page.expect_response(is_interview_read) as recovered:
                retry.click()
            assert recovered.value.status == 200
            pair = recovered.value.json()
            assert pair["question"]["body"] == body
            assert pair["reply"] is None
            expect(
                dialog.get_by_text("Awaiting Human Input", exact=True)
            ).to_be_visible()
            expect(dialog.get_by_text(question, exact=True)).to_be_visible()
            expect(dialog.get_by_text(discussion_note, exact=True)).to_be_visible()
            expect(dialog.get_by_text("Decision Recorded", exact=True)).to_have_count(0)
            expect(option_a).to_be_visible()
            expect(option_a).to_be_enabled()
            expect(option_b).to_be_visible()
            expect(option_b).to_be_enabled()
            expect(alert).to_have_count(0)
            expect(retry).to_have_count(0)
            expect(grill).to_have_count(0)
            expect(egm).to_have_count(0)
            expect(rerun).to_have_count(0)
            assert not writes

            dialog.get_by_role("button", name="Close dialog").click()
            page.locator(f'[role="button"][aria-label$="{empty_title}"]').click()
            expect(dialog.get_by_text("Triage Action Required")).to_be_visible()
            expect(grill).to_be_enabled()
            expect(egm).to_be_enabled()
            expect(alert).to_have_count(0)

            dialog.get_by_role("button", name="Close dialog").click()
            page.locator(f'[role="button"][aria-label$="{approval_title}"]').click()
            expect(dialog.get_by_role("button", name="Approve Spec")).to_be_enabled()
            expect(dialog.get_by_text("Decision Recorded", exact=True)).to_be_visible()
            answer = dialog.get_by_text(historical_answer, exact=True)
            expect(answer).to_have_count(2)  # Interview panel and original discussion.
            expect(answer.first).to_be_visible()
            expect(grill).to_have_count(0)
            expect(egm).to_have_count(0)
            expect(rerun).to_have_count(0)
            assert not writes
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("bundle", ["embedded", "standalone"])
def test_open_task_refreshes_interview_playwright(api_client, default_board, bundle):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if bundle == "embedded" and not (REACT_UMD.is_file() and REACT_DOM_UMD.is_file()):
        pytest.skip("React UMD assets not found in node_modules")
    if bundle == "standalone":
        from dashboard.standalone import app
    else:
        app = _build_test_app()

    tasks_path = "/api/plugins/zerofactory/tasks"
    title = "Task with a live design interview"
    task_id = (
        api_client.post(
            tasks_path,
            json={
                "title": title,
                "board_slug": default_board,
                "status": "triage",
                "assignee": "human",
            },
        )
        .raise_for_status()
        .json()["id"]
    )
    task_path = f"{tasks_path}/{task_id}"
    reply_path = f"{task_path}/interview-reply"
    discussion_note = "Keep existing integrations working."
    api_client.post(
        f"{task_path}/comments", json={"author": "user", "body": discussion_note}
    ).raise_for_status()

    def publish_question(question, option_a, option_b):
        body = (
            "Grill-with-Docs: Decision Required\n"
            f"**Question:** {question}\n"
            f"- **Option A:** {option_a}\n"
            f"- **Option B:** {option_b}"
        )
        response = api_client.post(
            f"{task_path}/comments", json={"author": "zf-orchestrator", "body": body}
        )
        return response.raise_for_status().json()["id"]

    def mark_interview_pending():
        api_client.patch(
            task_path,
            json={"assignee": "human", "metadata": {"awaiting_interview": True}},
        ).raise_for_status()

    def read_task():
        return api_client.get(task_path).raise_for_status().json()["task"]

    httpd, thread, port = _start_http_bridge(app)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=_find_chromium_executable())
            page = browser.new_page()
            now = datetime.now(timezone.utc)
            page.clock.install(time=now)
            page.clock.pause_at(now + timedelta(seconds=1))
            page.goto(f"http://127.0.0.1:{port}/")
            page.locator(f'[role="button"][aria-label$="{title}"]').click()
            dialog = page.get_by_role("dialog")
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
                reply_path,
                json={"selection": "Option A: Stable keys", "advance": False},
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
            assert before_replacement["stage"] == "interview"
            assert after_replacement["stage"] == "interview"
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
            with page.expect_response(
                lambda response: response.request.method == "POST"
                and urlparse(response.url).path == reply_path
            ) as rejected:
                choose_a.click()
            conflict = rejected.value
            assert conflict.status == 409
            assert conflict.request.post_data_json["question_id"] == replacement_id
            assert (
                conflict.request.post_data_json["selection"]
                == "Option A: Active keys first"
            )
            expect(dialog.get_by_text(latest_question, exact=True)).to_be_visible()
            expect(dialog.get_by_text("On Monday", exact=True)).to_be_visible()
            expect(dialog.get_by_text("Active keys first", exact=True)).to_have_count(0)
            expect(choose_a).to_be_enabled()
            after_click = read_task()
            for key in ("comments", "stage", "assignee", "metadata"):
                assert after_click[key] == before_click[key]
            expect(dialog.get_by_text(discussion_note, exact=True)).to_be_visible()
            expect(draft).to_have_value(draft_text)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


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
