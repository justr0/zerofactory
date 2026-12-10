"""Playwright E2E: desktop/plugin.js loads through the Desktop runtime loader model.

The host page below replicates the Hermes Desktop loader contract (read-only
reference, never imported by tests): ``apps/desktop/src/sdk/runtime.ts`` builds
shim modules that re-export ``globalThis.__HERMES_*__`` namespaces, and
``apps/desktop/src/contrib/runtime-loader.ts`` rewrites bare specifiers inside
code ranges onto those shims, then evaluates one blob ``import()``. The fake
``ctx.rest`` door records calls and forwards them to the real
``/api/plugins/zerofactory`` backend behind the shared HTTP bridge.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.responses import FileResponse, HTMLResponse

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

# importSpecifierRe() from apps/desktop/src/contrib/runtime-loader.ts.
BARE_SPECIFIER_RE = re.compile(r"(from\s*|import\s*\(\s*|import\s+)(['\"])([^'\"]+)\2")
_REGEX_KEYWORD_RE = re.compile(
    r"^(?:await|case|delete|do|else|in|instanceof|new|of|return|throw|typeof|void|yield)$"
)
_WORD_RE = re.compile(r"[A-Za-z0-9_$]")


def _is_regex_start(source: str, slash: int) -> bool:
    """Port of the loader's isRegexStart (division vs regex-literal heuristic)."""
    j = slash - 1
    while j >= 0 and source[j].isspace():
        j -= 1
    if j < 0:
        return True
    prev = source[j]
    if prev in ("+", "-"):
        return j == 0 or source[j - 1] != prev
    if prev in (")", "]", "'", '"', "`"):
        return False
    if prev == "}":
        return True
    if _WORD_RE.match(prev):
        k = j
        while k >= 0 and _WORD_RE.match(source[k]):
            k -= 1
        if k >= 0 and source[k] == ".":
            return False
        return bool(_REGEX_KEYWORD_RE.match(source[k + 1 : j + 1]))
    return True


def _regex_end(source: str, slash: int) -> int:
    """Port of the loader's regexEnd (end offset of a regex literal, or -1)."""
    j = slash + 1
    in_class = False
    while j < len(source):
        char = source[j]
        if char == "\\":
            j += 2
        elif char == "\n":
            return -1
        elif char == "[":
            in_class = True
            j += 1
        elif char == "]":
            in_class = False
            j += 1
        elif char == "/" and not in_class:
            j += 1
            while j < len(source) and re.match(r"[A-Za-z]", source[j]):
                j += 1
            return j
        else:
            j += 1
    return -1


def _code_ranges(source: str) -> list[tuple[int, int]]:
    """Port of the loader's codeRanges (code offsets, string/comment text excluded)."""
    ranges: list[tuple[int, int]] = []
    stack: list[str] = []
    state = "code"
    code_start = 0
    i = 0

    def close_code(end: int) -> None:
        if end > code_start:
            ranges.append((code_start, end))

    while i < len(source):
        char = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""

        if state == "code":
            if char == "/" and nxt == "/":
                close_code(i)
                state = "line-comment"
                i += 2
            elif char == "/" and nxt == "*":
                close_code(i)
                state = "block-comment"
                i += 2
            elif char in ("'", '"'):
                close_code(i)
                state = "single" if char == "'" else "double"
                i += 1
            elif char == "`":
                close_code(i)
                stack.append("template")
                state = "template"
                i += 1
            elif char == "/":
                end = _regex_end(source, i) if _is_regex_start(source, i) else -1
                if end > 0:
                    close_code(i)
                    i = end
                    code_start = i
                else:
                    i += 1
            elif char == "}" and stack and stack[-1] == "expr":
                close_code(i)
                stack.pop()
                state = "template"
                i += 1
            else:
                i += 1
            continue

        if state == "line-comment":
            if char == "\n":
                state = "code"
                code_start = i
            i += 1
            continue

        if state == "block-comment":
            if char == "*" and nxt == "/":
                i += 2
                state = "code"
                code_start = i
            else:
                i += 1
            continue

        if state in ("single", "double"):
            if char == "\\":
                i += 2
            elif char == ("'" if state == "single" else '"'):
                i += 1
                state = "code"
                code_start = i
            elif char == "\n":
                i += 1
                state = "code"
                code_start = i
            else:
                i += 1
            continue

        # Template-literal text.
        if char == "\\":
            i += 2
        elif char == "$" and nxt == "{":
            stack.append("expr")
            state = "code"
            i += 2
            code_start = i
        elif char == "`":
            stack.pop()
            state = "code"
            i += 1
            code_start = i
        else:
            i += 1

    close_code(len(source))
    return ranges


def _bare_import_specifiers(source: str) -> set[str]:
    """Bare specifiers the loader would see (matches inside strings excluded)."""
    ranges = _code_ranges(source)

    def in_code(at: int) -> bool:
        for start, end in ranges:
            if at < start:
                return False
            if at < end:
                return True
        return False

    return {
        match.group(3)
        for match in BARE_SPECIFIER_RE.finditer(source)
        if match.group(3) and in_code(match.start())
    }


HOST_HTML = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Zero Factory Desktop Host</title>
</head>
<body class="bg-slate-950 text-slate-100">
  <div id="root"></div>
  <script src="/assets/react.js"></script>
  <script src="/assets/react-dom.js"></script>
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
    };
    window.__ZF_TEST__ = {
      restCalls: [],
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

    // Recording PluginContext (contrib/plugin.ts shape) whose rest door
    // forwards to the real backend and throws the httpStatusError shape.
    function makePluginContext() {
      const record = window.__ZF_TEST__;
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
          record.restCalls.push({
            path,
            method: (opts.method || "GET").toUpperCase(),
            body: opts.body,
          });
          const response = await fetch("/api/plugins/zerofactory" + path, {
            method: (opts.method || "GET").toUpperCase(),
            headers:
              opts.body !== undefined ? { "Content-Type": "application/json" } : undefined,
            body: opts.body,
          });
          const text = await response.text();
          if (!response.ok) {
            const error = new Error(response.status + ": " + text);
            error.statusCode = response.status;
            throw error;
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

    window.__ZF_TEST__.boot = async function () {
      const record = window.__ZF_TEST__;
      const response = await fetch("/desktop/plugin.js");
      if (!response.ok) throw new Error("plugin.js fetch failed: " + response.status);
      const mod = await loadDesktopPlugin(await response.text());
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


def _build_desktop_host_app():
    app = _build_test_app()

    @app.get("/desktop/plugin.js")
    def _plugin():
        return FileResponse(PLUGIN_JS, media_type="text/javascript")

    @app.get("/desktop", response_class=HTMLResponse)
    def _host():
        return HOST_HTML

    return app


def _test_record(page):
    return page.evaluate(
        """() => ({
            restCalls: window.__ZF_TEST__.restCalls,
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

    # The default export contract survives minification (quote style varies
    # by minifier: oxc emits backtick strings).
    assert re.search(r'id:\s*["\'`]zerofactory["\'`]', source)
    assert re.search(r'name:\s*["\'`]Zero Factory["\'`]', source)
    assert "register(" in source
    # The Desktop SDK binding is compiled in, not read off window.* globals.
    assert "not bound yet" in source


def test_desktop_plugin_host_loads_board_playwright(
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

            # Creating a task keeps the POST method and the call site's JSON body.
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
            assert (
                created
                and json.loads(created[-1]["body"])["title"] == "Desktop SDK task"
            )

            # A non-OK result rejects with the server's message (detail, then
            # error), surfaced by the UI through the shared error contract.
            def reject_with(payload):
                def handler(route):
                    if route.request.method != "POST":
                        return route.fallback()
                    route.fulfill(status=409, json=payload)

                return handler

            def tasks_matcher(url):
                return url.endswith("/api/plugins/zerofactory/tasks")

            for field, message in (
                ("detail", "Desktop rest contract: detail wins"),
                ("error", "Desktop rest contract: error fallback"),
            ):
                page.get_by_role("button", name="+ New Task").click()
                handler = reject_with({field: message})
                page.route(tasks_matcher, handler)
                page.get_by_placeholder("e.g. Implement caching layer for Redis").fill(
                    f"{field} contract task"
                )
                page.get_by_role("button", name="Create Task").click()
                expect(
                    page.get_by_text("Failed to create task: " + message)
                ).to_be_visible()
                page.unroute(tasks_matcher, handler)
                page.get_by_role("button", name="Cancel").click()

            # Stylesheet lifecycle: exactly one link, one more after a hot
            # reload re-register, gone after the recorded dispose hooks run.
            stylesheet = page.locator(STYLESHEET_SELECTOR)
            expect(stylesheet).to_have_count(1)
            contributions_before = len(_test_record(page)["contributions"])
            page.evaluate("() => window.__ZF_TEST__.reRegister()")
            expect(stylesheet).to_have_count(1)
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
            page.evaluate("() => window.__ZF_TEST__.reRegister()")
            expect(stylesheet).to_have_count(1)

            assert _test_record(page)["errors"] == []
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
