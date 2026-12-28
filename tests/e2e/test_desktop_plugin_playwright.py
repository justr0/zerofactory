"""Playwright E2E: desktop/plugin.js loads through the Desktop runtime loader model.

The host page below replicates the Hermes Desktop loader contract (read-only
reference, never imported by tests): ``apps/desktop/src/sdk/runtime.ts`` builds
shim modules that re-export ``globalThis.__HERMES_*__`` namespaces, and
``apps/desktop/src/contrib/runtime-loader.ts`` rewrites bare specifiers inside
code ranges onto those shims, then evaluates one blob ``import()``. The fake
``ctx.rest`` door records calls and forwards them to the real
``/api/plugins/zerofactory`` backend behind the shared HTTP bridge.

A second host copy loads from a ``file://`` URL — the shape of the Hermes
Desktop Electron renderer — with the plugin source injected by the test, and
proves the bundle's inline stylesheet styles the board where the absolute
link href cannot resolve.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.responses import FileResponse, HTMLResponse, Response

from tests.e2e.test_dashboard_ui_playwright import (
    _build_test_app,
    _find_chromium_executable,
    _start_http_bridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_JS = REPO_ROOT / "desktop" / "plugin.js"

ALLOWED_BARE_SPECIFIERS = {"react", "react/jsx-runtime", "@hermes/plugin-sdk"}
STYLESHEET_SELECTOR = (
    'link[rel="stylesheet"][href="/dashboard-plugins/zerofactory/dist/style.css"]'
)

INLINE_STYLE_SELECTOR = "style[data-zerofactory-stylesheet]"

# Static imports as Rollup emits them into the single-file ES module: hoisted
# to the top, one after another, and never inside a dynamic import() (asserted
# below), so a header reader returns the same bare-specifier set as the
# loader's full string/comment-aware scanner.
_STATIC_IMPORT_RE = re.compile(
    r'\s*import\s*(?:[^;]*?\bfrom\s*)?(["\'])([^"\']+)\1\s*;?'
)


def _bare_import_specifiers(source: str) -> set[str]:
    """Bare specifiers of the hoisted static import header."""
    found, pos = set(), 0
    while match := _STATIC_IMPORT_RE.match(source, pos):
        found.add(match.group(2))
        pos = match.end()
    return found


HOST_HTML = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Zero Factory Desktop Host</title>
</head>
<body class="bg-slate-950 text-slate-100">
  <div id="root"></div>
  <script src="__BRIDGE_ORIGIN__/assets/react.js"></script>
  <script src="__BRIDGE_ORIGIN__/assets/react-dom.js"></script>
  <script>
    // Host globals, laid out like apps/desktop/src/sdk/runtime.ts pluginNamespaces().
    window.__HERMES_REACT__ = window.React;
    // Minimal react/jsx-runtime namespace: unused by this classic-runtime build,
    // but part of the loader's shim map.
    const jsxFactory = (type, config, key) => {
      if (key !== undefined) config = Object.assign({ key: String(key) }, config);
      return window.React.createElement(type, config);
    };
    window.__HERMES_REACT_JSX__ = {
      Fragment: window.React.Fragment,
      jsx: jsxFactory,
      jsxs: jsxFactory,
    };
    window.__HERMES_REACT_JSX_DEV__ = window.__HERMES_REACT_JSX__;
    window.__HERMES_PLUGIN_SDK__ = {
      ROUTES_AREA: "routes",
      SIDEBAR_NAV_AREA: "sidebar.nav",
      host: {
        activeConnectionId: () => window.__ZF_TEST__.connections.active,
        state: {
          focusedSessionOwner: { get: () => window.__ZF_TEST__.connections.focused },
        },
        navigate(path) {
          window.__ZF_TEST__.navigations.push(path);
        },
      },
    };
    window.__ZF_TEST__ = {
      restCalls: [],
      navigations: [],
      connections: window.__ZF_TEST_CONNECTIONS__ ?? { active: "local", focused: null },
      contributions: [],
      disposers: [],
      plugin: null,
      errors: [],
    };

    // Shim builder, ported from apps/desktop/src/sdk/runtime.ts:43-70.
    function shimUrl(globalKey) {
      const m = globalThis[globalKey];
      const names = Object.keys(m).filter(
        (name) => name !== "default" && /^[A-Za-z_$][\w$]*$/.test(name)
      );
      const source =
        `const m = globalThis.${globalKey};\n` +
        `export default m.default ?? m;\n` +
        (names.length ? `export const { ${names.join(", ")} } = m;\n` : "");
      return URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
    }

    const IMPORT_MAP = {
      "@hermes/plugin-sdk": shimUrl("__HERMES_PLUGIN_SDK__"),
      "react/jsx-dev-runtime": shimUrl("__HERMES_REACT_JSX_DEV__"),
      "react/jsx-runtime": shimUrl("__HERMES_REACT_JSX__"),
      "react": shimUrl("__HERMES_REACT__"),
    };

    // runtime-loader.ts replica: codeRanges + inCode + specifier rewrite.
    const importSpecifierRe = () => /(from\s*|import\s*\(\s*|import\s+)(['"])([^'"]+)\2/g;
    const regexKeywordRe = /^(?:await|case|delete|do|else|in|instanceof|new|of|return|throw|typeof|void|yield)$/;

    function isRegexStart(source, slash) {
      let j = slash - 1;
      while (j >= 0 && /\s/.test(source[j])) j -= 1;
      if (j < 0) return true;
      const prev = source[j];
      if (prev === "+" || prev === "-") return source[j - 1] !== prev;
      if (prev === ")" || prev === "]" || prev === "'" || prev === '"' || prev === "`") return false;
      if (prev === "}") return true;
      if (/[A-Za-z0-9_$]/.test(prev)) {
        let k = j;
        while (k >= 0 && /[A-Za-z0-9_$]/.test(source[k])) k -= 1;
        if (source[k] === ".") return false;
        return regexKeywordRe.test(source.slice(k + 1, j + 1));
      }
      return true;
    }

    function regexEnd(source, slash) {
      let j = slash + 1;
      let inClass = false;
      while (j < source.length) {
        const c = source[j];
        if (c === "\\") j += 2;
        else if (c === "\n") return -1;
        else if (c === "[") { inClass = true; j += 1; }
        else if (c === "]") { inClass = false; j += 1; }
        else if (c === "/" && !inClass) {
          j += 1;
          while (j < source.length && /[A-Za-z]/.test(source[j])) j += 1;
          return j;
        } else j += 1;
      }
      return -1;
    }

    function codeRanges(source) {
      const ranges = [];
      const stack = [];
      let state = "code";
      let codeStart = 0;
      let i = 0;
      const closeCode = (end) => { if (end > codeStart) ranges.push([codeStart, end]); };

      while (i < source.length) {
        const ch = source[i];
        const next = i + 1 < source.length ? source[i + 1] : "";

        if (state === "code") {
          if (ch === "/" && next === "/") { closeCode(i); state = "line-comment"; i += 2; }
          else if (ch === "/" && next === "*") { closeCode(i); state = "block-comment"; i += 2; }
          else if (ch === "'" || ch === '"') {
            closeCode(i); state = ch === "'" ? "single" : "double"; i += 1;
          } else if (ch === "`") { closeCode(i); stack.push("template"); state = "template"; i += 1; }
          else if (ch === "/") {
            const end = isRegexStart(source, i) ? regexEnd(source, i) : -1;
            if (end > 0) { closeCode(i); i = end; codeStart = i; } else i += 1;
          } else if (ch === "}" && stack[stack.length - 1] === "expr") {
            closeCode(i); stack.pop(); state = "template"; i += 1;
          } else i += 1;
          continue;
        }
        if (state === "line-comment") {
          if (ch === "\n") { state = "code"; codeStart = i; }
          i += 1;
          continue;
        }
        if (state === "block-comment") {
          if (ch === "*" && next === "/") { i += 2; state = "code"; codeStart = i; } else i += 1;
          continue;
        }
        if (state === "single" || state === "double") {
          if (ch === "\\") i += 2;
          else if (ch === (state === "single" ? "'" : '"')) { i += 1; state = "code"; codeStart = i; }
          else if (ch === "\n") { i += 1; state = "code"; codeStart = i; }
          else i += 1;
          continue;
        }
        if (ch === "\\") i += 2;
        else if (ch === "$" && next === "{") { stack.push("expr"); state = "code"; i += 2; codeStart = i; }
        else if (ch === "`") { stack.pop(); state = "code"; i += 1; codeStart = i; }
        else i += 1;
      }
      closeCode(source.length);
      return ranges;
    }

    function inCode(ranges, at) {
      for (const [start, end] of ranges) {
        if (at < start) return false;
        if (at < end) return true;
      }
      return false;
    }

    function unsupportedImports(source) {
      const ranges = codeRanges(source);
      const unsupported = new Set();
      for (const m of source.matchAll(importSpecifierRe())) {
        if (m[3] && inCode(ranges, m.index) && !IMPORT_MAP[m[3]]) unsupported.add(m[3]);
      }
      return [...unsupported];
    }

    function rewriteSpecifiers(source) {
      const ranges = codeRanges(source);
      return source.replace(importSpecifierRe(), (whole, pre, quote, spec, offset) =>
        IMPORT_MAP[spec] && inCode(ranges, Number(offset))
          ? `${pre}${quote}${IMPORT_MAP[spec]}${quote}`
          : whole
      );
    }

    class BrowserApiError extends Error {
      constructor(response, body) {
        super(response.status + ": " + body);
        this.name = "BrowserApiError";
        this.body = body;
        this.status = response.status;
        this.statusText = response.statusText;
      }
    }

    // Recording PluginContext (contrib/plugin.ts shape) whose rest door
    // forwards to the real backend.
    function makePluginContext() {
      const record = window.__ZF_TEST__;
      const ipcError = (message) =>
        new Error("Error invoking remote method 'hermes:api': Error: " + message);
      return {
        source: "plugin:zerofactory",
        register(contribution) {
          record.contributions.push(contribution);
          return () => {};
        },
        onDispose(fn) {
          record.disposers.push(fn);
          return () => {};
        },
        async rest(path, opts = {}) {
          const method = (opts.method || "GET").toUpperCase();
          const connectionId = record.connections.focused?.connectionId ?? record.connections.active;
          record.restCalls.push({ path, method, connectionId, body: opts.body, timeoutMs: opts.timeoutMs });
          // Model the host deadline without delaying the browser or bridge.
          const elapsedMs = record.restElapsedMs?.[`${method} ${path}`] ?? 0;
          if (elapsedMs > (opts.timeoutMs ?? 30_000)) {
            throw new Error(`REST deadline exceeded for ${method} ${path}`);
          }
          // Mirror the real transports: ctx.rest receives the plugin's plain
          // object and both of them JSON.stringify it for the wire.
          const wireBody =
            opts.body === undefined ? undefined : JSON.stringify(opts.body);
          let response;
          try {
            response = await fetch("__BRIDGE_ORIGIN__/api/plugins/zerofactory" + path, {
              method,
              headers:
                wireBody !== undefined ? { "Content-Type": "application/json" } : undefined,
              body: wireBody,
            });
          } catch (error) {
            throw record.ipcWrapped ? ipcError(error.message) : error;
          }
          const text = await response.text();
          if (!response.ok) {
            // ipcRenderer retains the message, not the custom properties.
            throw record.ipcWrapped
              ? ipcError(response.status + ": " + text)
              : new BrowserApiError(response, text);
          }
          return text ? JSON.parse(text) : {};
        },
      };
    }

    // loadRuntimePlugin: rewrite onto shim blob URLs, then one blob import().
    async function loadDesktopPlugin(source) {
      const unsupported = unsupportedImports(source);
      if (unsupported.length > 0) {
        throw new Error("unsupported imports: " + unsupported.join(", "));
      }
      const url = URL.createObjectURL(
        new Blob([rewriteSpecifiers(source)], { type: "text/javascript" })
      );
      return import(url);
    }

    window.__ZF_TEST__.boot = async function (injectedSource) {
      const record = window.__ZF_TEST__;
      let source = injectedSource;
      if (source === undefined) {
        const response = await fetch("__BRIDGE_ORIGIN__/desktop/plugin.js");
        if (!response.ok) throw new Error("plugin.js fetch failed: " + response.status);
        source = await response.text();
      }
      const mod = await loadDesktopPlugin(source);
      record.plugin = mod.default;
      record.plugin.register(makePluginContext());
      const route = record.contributions.find((c) => c.area === "routes");
      if (!route || route.data.path !== "/zerofactory") {
        throw new Error("routes contribution missing");
      }
      window.ReactDOM.createRoot(document.getElementById("root")).render(route.render());
    };

    window.__ZF_TEST__.reRegister = function () {
      window.__ZF_TEST__.plugin.register(makePluginContext());
    };

    window.addEventListener("error", (event) =>
      window.__ZF_TEST__.errors.push(String(event.message))
    );
    window.addEventListener("unhandledrejection", (event) =>
      window.__ZF_TEST__.errors.push(String(event.reason))
    );
    window.__ZF_TEST__.boot();
  </script>
</body>
</html>"""


def _host_page(
    bridge_origin: str = "", auto_boot: bool = True, *, constrained_route: bool = False
) -> str:
    """The synthetic Desktop host page.

    ``bridge_origin`` points the page's classic script tags and rest door at
    an absolute origin (the file:// host copy cannot use relative URLs), and
    ``auto_boot=False`` leaves booting to the test, which injects the plugin
    source (a file:// document cannot fetch the bridge).
    """
    html = HOST_HTML.replace("__BRIDGE_ORIGIN__", bridge_origin.rstrip("/"))
    if not auto_boot:
        html = html.replace("    window.__ZF_TEST__.boot();\n", "")
    if constrained_route:
        # Match the host's scroll pane below its chrome, absolute route frame,
        # and transparent mount wrapper.
        html = html.replace(
            '<div id="root"></div>',
            """
  <main id="route-pane" style="position:absolute;inset:48px 0 0;overflow:auto">
    <div style="position:absolute;inset:0">
      <div id="root" style="display:contents"></div>
    </div>
  </main>""",
        )
    return html


def _build_desktop_host_app(*, constrained_route: bool = False):
    app = _build_test_app()

    # The file:// host copy fetches the bridge cross-origin with an opaque
    # ("null") origin, so make the test door permissive like the Webapp's
    # plugin asset serving.
    @app.middleware("http")
    async def _permissive_cors(request, call_next):
        response = await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    @app.options("/{rest:path}")
    def _cors_preflight(rest: str):
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "*",
                "Access-Control-Allow-Headers": "*",
            },
        )

    @app.get("/dashboard-plugins/zerofactory/dist/style.css")
    def _stylesheet():
        return FileResponse(
            REPO_ROOT / "dashboard" / "dist" / "style.css", media_type="text/css"
        )

    @app.get("/desktop/plugin.js")
    def _plugin():
        return FileResponse(PLUGIN_JS, media_type="text/javascript")

    @app.get("/desktop", response_class=HTMLResponse)
    def _host():
        return _host_page(constrained_route=constrained_route)

    return app


def _test_record(page):
    return page.evaluate(
        """() => ({
            restCalls: window.__ZF_TEST__.restCalls,
            navigations: window.__ZF_TEST__.navigations,
            contributions: window.__ZF_TEST__.contributions.map((c) => ({
                id: c.id,
                area: c.area,
                data: c.data,
                hasRender: typeof c.render === "function",
            })),
            plugin: { id: window.__ZF_TEST__.plugin.id, name: window.__ZF_TEST__.plugin.name },
            errors: window.__ZF_TEST__.errors,
        })"""
    )


def test_desktop_plugin_bundle_contract():
    """The committed ESM bundle stays single-file with host-resolvable imports."""
    assert PLUGIN_JS.is_file()
    assert [path.name for path in PLUGIN_JS.parent.iterdir()] == ["plugin.js"]
    source = PLUGIN_JS.read_text(encoding="utf-8")

    specifiers = _bare_import_specifiers(source)
    assert specifiers <= ALLOWED_BARE_SPECIFIERS, specifiers
    assert {"react", "@hermes/plugin-sdk"} <= specifiers
    # Single-file: every dynamic import is inlined, so the one-blob loader
    # never sees an import() call to rewrite.
    assert "import(" not in source

    # The default export contract survives minification (quote style varies
    # by minifier: oxc emits backtick strings).
    assert re.search(r'id:\s*["\'`]zerofactory["\'`]', source)
    assert re.search(r'name:\s*["\'`]Zero Factory["\'`]', source)
    assert "register(" in source
    # The Desktop SDK binding is compiled in, not read off window.* globals.
    assert "not bound yet" in source


def test_desktop_plugin_board_uses_host_scroll_playwright(
    api_client, default_board, monkeypatch
):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if not PLUGIN_JS.is_file():
        pytest.skip("desktop/plugin.js not built (run npm run build:desktop)")

    chromium_bin = _find_chromium_executable()
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")
    import profile_manager

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    for number in range(1, 5):
        api_client.post(
            "/api/plugins/zerofactory/tasks",
            json={
                "title": f"Desktop layout task {number}",
                "board_slug": default_board,
                "status": "todo",
                "assignee": "zf-builder",
            },
        ).raise_for_status()

    httpd, thread, port = _start_http_bridge(
        _build_desktop_host_app(constrained_route=True)
    )
    try:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=chromium_bin
            )
            page = browser.new_page(viewport={"width": 1440, "height": 1800})
            page.goto(f"http://127.0.0.1:{port}/desktop")
            pane = page.locator("#route-pane")
            board = page.locator(".zerofactory-root")
            cards = page.get_by_role(
                "button", name=re.compile(r"^Open task .+: Desktop layout task \d+$")
            )
            expect(cards).to_have_count(4, timeout=15000)
            last_card = cards.last

            expect(last_card).to_be_in_viewport(ratio=1)
            pane_height = pane.evaluate("el => el.clientHeight")
            assert pane.evaluate("el => el.scrollHeight") == pane_height
            assert (
                board.evaluate("el => el.getBoundingClientRect().height") <= pane_height
            )

            page.set_viewport_size({"width": 1440, "height": 480})
            expect(last_card).not_to_be_in_viewport()
            max_scroll = pane.evaluate("el => el.scrollHeight - el.clientHeight")
            assert max_scroll > 0
            pane.evaluate("el => { el.scrollTop = el.scrollHeight; }")
            assert pane.evaluate("el => el.scrollTop") == max_scroll
            expect(last_card).to_be_in_viewport(ratio=1)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.usefixtures("default_board")
def test_desktop_plugin_slow_actions_use_scoped_deadlines_playwright(monkeypatch):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if not PLUGIN_JS.is_file():
        pytest.skip("desktop/plugin.js not built (run npm run build:desktop)")

    chromium_bin = _find_chromium_executable()
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")
    import profile_manager

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )

    clone_path = "/boards/test-clone"
    dispatch_path = "/dispatch/run"
    cron_id = "zero-factory-task-queue-check"
    cron_path = f"/cron/{cron_id}/run"
    clone_result = "Verified the scratch repository"
    dispatch_result = "Scratch dispatch cycle finished"
    cron_result = "Scratch queue check finished"
    action_replies = {
        clone_path: {"ok": True, "message": clone_result},
        dispatch_path: {"ok": True, "message": dispatch_result},
        cron_path: {"ok": True, "message": cron_result, "returncode": 0},
    }

    httpd, thread, port = _start_http_bridge(_build_desktop_host_app())
    origin = f"http://127.0.0.1:{port}"
    api_prefix = f"{origin}/api/plugins/zerofactory"

    def stub_api(route):
        path = route.request.url.removeprefix(api_prefix).split("?", 1)[0]
        if route.request.method == "GET":
            if path == "/cron":
                route.fulfill(
                    json={
                        "jobs": [
                            {"id": cron_id, "name": "Queue check", "enabled": True}
                        ]
                    }
                )
            else:
                route.fallback()
        elif route.request.method == "POST" and path in action_replies:
            route.fulfill(json=action_replies[path])
        else:
            # No write from this test should reach the scratch backend.
            route.abort()

    try:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=chromium_bin
            )
            page = browser.new_page()
            page.route(f"{origin}/api/**", stub_api)
            page.goto(f"{origin}/desktop")
            page.evaluate(
                "(elapsed) => { window.__ZF_TEST__.restElapsedMs = elapsed; }",
                {
                    f"POST {clone_path}": 135_000,
                    f"POST {dispatch_path}": 900_000,
                    f"POST {cron_path}": 900_000,
                },
            )

            page.locator('button[aria-haspopup="listbox"]').click()
            page.get_by_role("button", name="Create New Board").click()
            page.get_by_placeholder(
                "git@github.com:org/repo.git or https://github.com/org/repo.git"
            ).fill("https://example.invalid/scratch.git")
            page.get_by_role("button", name="Test Clone").click()
            expect(page.get_by_text(clone_result, exact=True)).to_be_visible()
            page.get_by_role("button", name="Close dialog").click()

            page.get_by_role("button", name="Activities").click()
            page.get_by_role("button", name="Run Dispatcher").click()
            expect(page.get_by_text(dispatch_result, exact=True)).to_be_visible()

            page.get_by_role("button", name="Cron Config").click()
            page.get_by_role("button", name="Run Now").click()
            cron_toast = f"Job completed successfully ({cron_result})"
            expect(page.get_by_text(cron_toast, exact=True)).to_be_visible()

            calls = _test_record(page)["restCalls"]
            assert [
                (call["path"], call.get("timeoutMs"))
                for call in calls
                if call["method"] == "POST"
            ] == [
                (clone_path, 150_000),
                (dispatch_path, 1_200_000),
                (cron_path, 1_200_000),
            ]
            ordinary_reads = [call for call in calls if call["method"] == "GET"]
            assert any(call["path"] == "/boards" for call in ordinary_reads)
            assert all(call.get("timeoutMs") is None for call in ordinary_reads)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("entry", ["sessions-view", "task-modal"])
def test_desktop_open_chat_retains_session_gateway_playwright(
    api_client, default_board, monkeypatch, entry
):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if not PLUGIN_JS.is_file():
        pytest.skip("desktop/plugin.js not built (run npm run build:desktop)")

    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")
    import profile_manager

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )
    session = {
        "session_id": "desktop/review +42",
        "agent": "zf-reviewer",
        "board_slug": default_board,
        "status": "finished",
    }
    title = "Desktop session link"
    if entry == "task-modal":
        from dashboard.routes import tasks

        task_id = (
            api_client.post(
                "/api/plugins/zerofactory/tasks",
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
        monkeypatch.setattr(
            tasks,
            "resolve_task_session_progress",
            lambda *args, **kwargs: {"has_session": True, "sessions": [session]},
        )
        initial_path = f"/tasks/{task_id}"
        refresh_path = f"{initial_path}/session"
        connections = {"active": "lab-gateway", "focused": None}
    else:
        initial_path = refresh_path = "/sessions"
        connections = {
            "active": "other-gateway",
            "focused": {"connectionId": "lab-gateway", "profile": "default"},
        }

    local_destination = "/desktop%2Freview%20%2B42?profile=zf-reviewer"
    remote_destination = (
        "/desktop%2Freview%20%2B42?connection=lab-gateway&profile=zf-reviewer"
    )

    httpd, thread, port = _start_http_bridge(_build_desktop_host_app())
    url = f"http://127.0.0.1:{port}/desktop"
    try:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=_find_chromium_executable()
            )
            page = browser.new_page()
            page.add_init_script(
                f"window.__ZF_TEST_CONNECTIONS__ = {json.dumps(connections)};"
            )
            if entry == "sessions-view":
                page.route(
                    lambda candidate: (
                        urlparse(candidate).path == "/api/plugins/zerofactory/sessions"
                    ),
                    lambda route: route.fulfill(
                        json={"ok": True, "sessions": [session]}
                    ),
                )

            # Keep background polling from replacing the data before the click.
            at = datetime.now(timezone.utc) + timedelta(seconds=1)
            page.clock.install(time=at - timedelta(seconds=1))
            page.clock.pause_at(at)
            page.goto(url)

            if entry == "task-modal":
                page.get_by_role("button", name=f"Open task {task_id}: {title}").click()
                scope = page.get_by_role("dialog")
                refresh = scope.get_by_title("Refresh session status", exact=True)
            else:
                page.get_by_role("button", name="🤖 Agents").click()
                scope = page
                refresh = scope.get_by_role("button", name="🔄 Refresh", exact=True)

            link = scope.get_by_role("link", name="Open Chat", exact=True)
            expect(link).to_have_attribute("href", f"#{remote_destination}")
            expect(refresh).to_be_enabled()
            reads = _test_record(page)["restCalls"]
            assert any(
                call["path"].partition("?")[0] == initial_path
                and call["connectionId"] == "lab-gateway"
                for call in reads
            )

            page.evaluate(
                "(connections) => { window.__ZF_TEST__.connections = connections; }",
                {"active": "local", "focused": None},
            )
            if entry == "task-modal":
                scope.get_by_placeholder("Write a note or comment...").fill("Draft")
            else:
                scope.get_by_placeholder("Search sessions, models, tasks...").fill(
                    session["session_id"]
                )
            expect(link).to_have_attribute("href", f"#{remote_destination}")

            page.evaluate(
                """() => window.addEventListener('click', event => {
                    window.__zfModifiedClick = event;
                }, { capture: true, once: true })"""
            )
            link.click(modifiers=["ControlOrMeta"])
            assert page.evaluate(
                """() => ({
                    modified: window.__zfModifiedClick.ctrlKey || window.__zfModifiedClick.metaKey,
                    prevented: window.__zfModifiedClick.defaultPrevented,
                })"""
            ) == {
                "modified": True,
                "prevented": False,
            }
            expect(page).to_have_url(url)
            assert _test_record(page)["navigations"] == []

            link.click()
            assert _test_record(page)["navigations"] == [remote_destination]
            expect(page).to_have_url(url)

            refresh.click()
            expect(link).to_have_attribute("href", f"#{local_destination}")
            reads = _test_record(page)["restCalls"]
            assert any(
                call["path"].partition("?")[0] == refresh_path
                and call["connectionId"] == "local"
                for call in reads
            )
            link.click()
            assert _test_record(page)["navigations"] == [
                remote_destination,
                local_destination,
            ]
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_desktop_plugin_host_loads_board_playwright(
    api_client, default_board, monkeypatch, tmp_path
):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    if not PLUGIN_JS.is_file():
        pytest.skip("desktop/plugin.js not built (run npm run build:desktop)")

    chromium_bin = _find_chromium_executable()
    monkeypatch.setenv("ZEROFACTORY_DISABLE_DISPATCHER", "1")
    import profile_manager

    monkeypatch.setattr(
        profile_manager, "check_gh_auth_status", lambda use_cache=True: True
    )

    api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={
            "title": "Desktop host kanban task",
            "board_slug": default_board,
            "status": "todo",
            "assignee": "zf-builder",
        },
    ).raise_for_status()

    httpd, thread, port = _start_http_bridge(_build_desktop_host_app())
    try:
        with sync_api.sync_playwright() as playwright:
            launch_kwargs: dict[str, object] = {"headless": True}
            if chromium_bin:
                launch_kwargs["executable_path"] = chromium_bin
            browser = playwright.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{port}/desktop")
            # The board renders tasks served through the fake ctx.rest door.
            page.get_by_text("Desktop host kanban task", exact=True).wait_for(
                timeout=15000
            )

            record = _test_record(page)
            assert record["plugin"] == {"id": "zerofactory", "name": "Zero Factory"}
            assert [(c["area"], c["id"]) for c in record["contributions"]] == [
                ("routes", "board-page"),
                ("sidebar.nav", "board-nav"),
            ]
            route_contribution, nav_contribution = record["contributions"]
            assert route_contribution["data"]["path"] == "/zerofactory"
            assert route_contribution["hasRender"] is True
            assert nav_contribution["data"] == {
                "path": "/zerofactory",
                "label": "Zero Factory",
                "codicon": "kanban",
            }

            # Every request lands on the plugin namespace, relative and
            # method-faithful; GETs carry no body.
            rest_calls = record["restCalls"]
            assert rest_calls, "fake ctx.rest recorded no calls"
            assert all(
                call["path"].startswith("/") and not call["path"].startswith("/api/")
                for call in rest_calls
            )
            assert not any(
                call["method"] == "GET" and call["body"] is not None
                for call in rest_calls
            )
            assert any(
                call["method"] == "GET" and call["path"].split("?")[0] == "/tasks"
                for call in rest_calls
            )
            assert any(
                call["method"] == "GET" and call["path"] == "/boards"
                for call in rest_calls
            )

            # Creating a task keeps the POST method and the call site's JSON
            # body, handed to ctx.rest as the plain object the real transports
            # serialize themselves — a pre-serialized string recorded here
            # would be double-encoded on the wire.
            page.get_by_role("button", name="+ New Task").click()
            page.get_by_placeholder("e.g. Implement caching layer for Redis").fill(
                "Desktop SDK task"
            )
            page.get_by_role("button", name="Create Task").click()
            page.get_by_text("Desktop SDK task", exact=True).wait_for(timeout=10000)
            record = _test_record(page)
            created = [
                call
                for call in record["restCalls"]
                if call["method"] == "POST" and call["path"] == "/tasks"
            ]
            assert created and isinstance(created[-1]["body"], dict)
            assert created[-1]["body"]["title"] == "Desktop SDK task"

            # The same task-creation toast contract applies to Webapp's
            # structured BrowserApiError and Electron's IPC message alone.
            def reject_with(reply):
                def handler(route):
                    if route.request.method != "POST":
                        return route.fallback()
                    if reply is None:
                        return route.abort()
                    route.fulfill(**reply)

                return handler

            def tasks_matcher(url):
                return url.endswith("/api/plugins/zerofactory/tasks")

            for ipc_wrapped in (False, True):
                page.evaluate(
                    "(wrapped) => { window.__ZF_TEST__.ipcWrapped = wrapped; }",
                    ipc_wrapped,
                )
                for case, reply, message in (
                    (
                        "detail wins",
                        {
                            "status": 409,
                            "json": {
                                "detail": "Task already exists",
                                "error": "Conflict",
                            },
                        },
                        "Task already exists",
                    ),
                    (
                        "error fallback",
                        {
                            "status": 403,
                            "json": {"detail": "", "error": "Board is read-only"},
                        },
                        "Board is read-only",
                    ),
                    (
                        "non-JSON body",
                        {"status": 502, "body": "Internal proxy diagnostic"},
                        "Bad Gateway",
                    ),
                    (
                        "JSON without a message",
                        {"status": 500, "json": {"trace": "internal diagnostic"}},
                        "Internal Server Error",
                    ),
                    (
                        "empty body",
                        {"status": 503, "body": ""},
                        "Service Unavailable",
                    ),
                    (
                        "unknown status",
                        {"status": 599, "body": "Unrecognized upstream failure"},
                        # Playwright supplies "Unknown" as the response reason;
                        # Electron's serialized error carries no reason phrase.
                        "HTTP 599" if ipc_wrapped else "Unknown",
                    ),
                    (
                        "out-of-range status",
                        {"status": 600, "body": "Custom body text"},
                        "HTTP 600" if ipc_wrapped else "Unknown",
                    ),
                    ("transport failure", None, "Failed to fetch"),
                ):
                    page.get_by_role("button", name="+ New Task").click()
                    handler = reject_with(reply)
                    page.route(tasks_matcher, handler)
                    page.get_by_placeholder(
                        "e.g. Implement caching layer for Redis"
                    ).fill(f"{case} contract task")
                    page.get_by_role("button", name="Create Task").click()
                    expect(
                        page.get_by_text(
                            "Failed to create task: " + message, exact=True
                        ),
                        f"{'Electron' if ipc_wrapped else 'Webapp'}: {case}",
                    ).to_be_visible()
                    page.unroute(tasks_matcher, handler)
                    page.get_by_role("button", name="Cancel").click()
            page.evaluate("() => { window.__ZF_TEST__.ipcWrapped = false; }")

            # Stylesheet lifecycle: exactly one link and one inline style, one
            # more of each after a hot reload re-register, gone after the
            # recorded dispose hooks run.
            stylesheet = page.locator(STYLESHEET_SELECTOR)
            inline_style = page.locator(INLINE_STYLE_SELECTOR)
            expect(stylesheet).to_have_count(1)
            expect(inline_style).to_have_count(1)
            contributions_before = len(_test_record(page)["contributions"])
            page.evaluate("() => window.__ZF_TEST__.reRegister()")
            expect(stylesheet).to_have_count(1)
            expect(inline_style).to_have_count(1)
            record = _test_record(page)
            assert len(record["contributions"]) == contributions_before + 2
            assert record["contributions"][-2:] == [
                {
                    "id": "board-page",
                    "area": "routes",
                    "data": {"path": "/zerofactory"},
                    "hasRender": True,
                },
                {
                    "id": "board-nav",
                    "area": "sidebar.nav",
                    "data": {
                        "path": "/zerofactory",
                        "label": "Zero Factory",
                        "codicon": "kanban",
                    },
                    "hasRender": False,
                },
            ]
            page.evaluate(
                "() => window.__ZF_TEST__.disposers.splice(0).forEach((dispose) => dispose())"
            )
            expect(stylesheet).to_have_count(0)
            expect(inline_style).to_have_count(0)
            page.evaluate("() => window.__ZF_TEST__.reRegister()")
            expect(stylesheet).to_have_count(1)
            expect(inline_style).to_have_count(1)

            # The injected stylesheet text really styles the board (Tailwind
            # preflight box-sizing), not just a present-but-dead link element.
            # The stylesheet is @scope-wrapped around .zerofactory-root, whose
            # bare selectors match descendants only, so read a descendant.
            assert (
                page.locator(".zerofactory-root div").first.evaluate(
                    "el => getComputedStyle(el).boxSizing"
                )
                == "border-box"
            )

            # Hermes Desktop's renderer is a file:// document: the absolute
            # link href cannot resolve there, so the board must be styled by
            # the inline style the bundle carries. Load a second host copy
            # from a file:// URL, inject the plugin source (a file:// page
            # cannot fetch the bridge), and let its rest door run against the
            # bridge through the permissive-CORS test app.
            host_path = tmp_path / "desktop-host.html"
            host_path.write_text(
                _host_page(bridge_origin=f"http://127.0.0.1:{port}", auto_boot=False),
                encoding="utf-8",
            )
            file_page = browser.new_page()
            file_page.on("pageerror", lambda err: page_errors.append(str(err)))
            file_page.goto(host_path.as_uri())
            file_page.evaluate(
                "source => window.__ZF_TEST__.boot(source)",
                PLUGIN_JS.read_text(encoding="utf-8"),
            )
            file_page.get_by_text("Desktop host kanban task", exact=True).wait_for(
                timeout=15000
            )
            file_link = file_page.locator(STYLESHEET_SELECTOR)
            file_inline = file_page.locator(INLINE_STYLE_SELECTOR)
            expect(file_link).to_have_count(1)
            expect(file_inline).to_have_count(1)
            file_root = file_page.locator(".zerofactory-root")
            expect(file_root).to_have_count(1)
            board_div = file_page.locator(".zerofactory-root div").first
            assert (
                board_div.evaluate("el => getComputedStyle(el).boxSizing")
                == "border-box"
            )
            file_page.evaluate(
                "() => window.__ZF_TEST__.disposers.splice(0).forEach((dispose) => dispose())"
            )
            expect(file_link).to_have_count(0)
            expect(file_inline).to_have_count(0)
            assert (
                board_div.evaluate("el => getComputedStyle(el).boxSizing")
                == "content-box"
            )
            assert file_page.evaluate("() => window.__ZF_TEST__.errors") == []
            file_page.close()

            assert _test_record(page)["errors"] == []
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
