from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.e2e.parity import fixtures, hosts, runner, scenarios
from tests.e2e.parity.guards import (
    GuardRefused,
    allocate_free_ports,
    assert_permitted_command,
    native_hermes_root,
)
from tests.e2e.parity.hosts import SECOND_PROFILE, WebappDriver


# A foreground gateway double with the mounted Webapp's credential and ticket
# endpoints. Test behavior is embedded in the executable, not leaked through
# the child environment that the driver must keep clean.
FAKE_GATEWAY = r"""import http.server, json, os, signal, sqlite3, sys, threading, time
from pathlib import Path
assert sys.argv[1:] == ["gateway", "run"], sys.argv
home = Path(os.environ["HERMES_HOME"])
port = int(
    next(
        line.split(":", 1)[1].strip()
        for line in (home / "config.yaml").read_text().splitlines()
        if line.strip().startswith("port:")
    )
)
assert not any(key.startswith("PARITY_FAKE_GATEWAY_") for key in os.environ)
assert (Path(os.environ["HERMES_WEBAPP_DIST"]) / "index.html").is_file()
if behavior == "exit":
    raise SystemExit(3)
token = "t" * 43
if behavior != "missing-credential":
    token_dir = home / "webapp"
    token_dir.mkdir(mode=0o700)
    (token_dir / "session-token").write_text(token + "\n", encoding="utf-8")
    (token_dir / "session-token").chmod(0o600)

reviewer = home / "profiles" / "zf-reviewer"
assert (reviewer / "config.yaml").is_file()
db = reviewer / "state.db"
assert not db.exists()
with sqlite3.connect(db) as conn:
    conn.executescript('''
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT,
            started_at REAL NOT NULL, ended_at REAL, last_activity_at REAL,
            last_activity_description TEXT, message_count INTEGER, tool_call_count INTEGER,
            cwd TEXT, title TEXT, profile_name TEXT, hidden INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT, timestamp REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
    ''')

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/" else 404)
        self.end_headers()

    def do_POST(self):
        if self.path != "/api/webapp/window-ticket":
            self.send_error(404)
        elif self.headers.get("X-Hermes-Session-Token") != token:
            self.send_error(401)
        else:
            body = json.dumps({"ticket": "w" * 43}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

stopping = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stopping.set())
with http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
    if behavior == "cold-mount":
        while not (home / "first-connection").exists():
            if stopping.wait(0.01):
                raise SystemExit(0)
        time.sleep(2.25)  # reserve the socket before registering accept, like Hermes
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stopping.wait(300)
"""


@pytest.fixture
def fake_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake native Hermes root and a fake `hermes` executable inside an install."""
    native = tmp_path / "fake-native-hermes"
    native.mkdir()
    monkeypatch.setattr(hosts, "native_hermes_root", lambda: native)
    monkeypatch.setattr(hosts, "_HERMES_SYSTEM_SCOPE", tmp_path / "etc" / "hermes")
    install = tmp_path / "install"
    hermes = install / "bin" / "hermes"
    hermes.parent.mkdir(parents=True)
    hermes.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hermes.chmod(0o755)
    (install / "hermes_bootstrap.py").touch()
    monkeypatch.setattr(hosts.shutil, "which", lambda _: str(hermes))
    monkeypatch.delenv("HERMES_WEBAPP_DIST", raising=False)
    return install


def make_fake_mirror(tmp_path: Path) -> Path:
    mirror = tmp_path / "plugin-mirror" / "src" / "plugins" / "zerofactory"
    (mirror / "desktop").mkdir(parents=True)
    (mirror / "desktop" / "plugin.js").write_text(
        "export default {id: 'zerofactory'};\n", encoding="utf-8"
    )
    return mirror


def make_runtime(tmp_path: Path, port: int, spawn=None, repo_root: Path | None = None):
    run_dir = tmp_path / "run"
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    if spawn is None:
        spawn = runner._ProcessTracker().spawn
    return hosts.HostRuntime(
        port,
        run_dir / "board.db",
        run_dir / "home",
        repo_root if repo_root is not None else tmp_path / "checkout",
        spawn,
        run_dir,
    )


@pytest.fixture
def seed_runtime_board(monkeypatch: pytest.MonkeyPatch):
    def seed(runtime: hosts.HostRuntime) -> None:
        monkeypatch.setenv("ZEROFACTORY_DB", str(runtime.db_path))
        fixtures.seed_database(runtime.db_path)

    return seed


def build_fake_dist(dist: Path) -> None:
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")


@pytest.fixture
def fake_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_install: Path):
    monkeypatch.setattr(hosts, "_plugin_mirror", lambda _: make_fake_mirror(tmp_path))
    build_fake_dist(fake_install / "apps" / "desktop" / "dist-webapp")

    def write(behavior: str = "serve") -> None:
        hermes = fake_install / "bin" / "hermes"
        hermes.write_text(
            f"#!{sys.executable}\nbehavior = {behavior!r}\n{FAKE_GATEWAY}",
            encoding="utf-8",
        )

    return write


def test_guard_permits_gateway_run_and_refuses_the_rest() -> None:
    for hermes in ("hermes", "/usr/local/bin/hermes"):
        allowed = [hermes, "gateway", "run"]
        assert assert_permitted_command(allowed) == allowed
    for command in (
        "hermes gateway run --verbose",
        "hermes gateway run --replace",
        "hermes gateway install",
        "hermes gateway migrate --backends --apply",
        "hermes gateway stop",
        "hermes gateway start",
        "hermes gateway restart",
        "hermes webapp",
        "hermes -p zf-orchestrator gateway run",
    ):
        with pytest.raises(GuardRefused):
            assert_permitted_command(command.split())


def test_webapp_bundle_override_is_checked_and_passed_to_child(
    fake_install: Path, monkeypatch: pytest.MonkeyPatch, seed_runtime_board
) -> None:
    tmp_path = fake_install.parent
    caller_home = tmp_path / "caller"
    native = caller_home / ".hermes"
    native.mkdir(parents=True)
    monkeypatch.setattr(hosts, "native_hermes_root", native_hermes_root)
    monkeypatch.setenv("HOME", str(caller_home))
    override = caller_home / "packaged-dist"
    build_fake_dist(override)
    monkeypatch.setenv("HERMES_WEBAPP_DIST", "~/packaged-dist")

    def inspect_spawn(argv, *, env, **_kwargs):
        assert argv == [str(fake_install / "bin" / "hermes"), "gateway", "run"]
        assert env["HERMES_WEBAPP_DIST"] == str(override)
        raise InterruptedError("intercepted gateway spawn")

    repo = tmp_path / "checkout"
    (repo / "desktop").mkdir(parents=True)
    (repo / "desktop" / "plugin.js").write_text("export default {};")
    runtime = make_runtime(tmp_path, 9120, spawn=inspect_spawn, repo_root=repo)
    seed_runtime_board(runtime)
    home = runtime.run_dir / "webapp-home"
    home.symlink_to(native, target_is_directory=True)
    with patch.dict(os.environ):
        driver = WebappDriver()
        hosts._apply_scrub(os.environ, runtime.run_dir)
        assert "HERMES_WEBAPP_DIST" not in os.environ
        assert driver.available() is None
        with pytest.raises(RuntimeError, match="outside the native Hermes root"):
            driver.start(runtime)
        home.unlink()
        with pytest.raises(InterruptedError, match="intercepted gateway spawn"):
            driver.start(runtime)

    (override / "index.html").unlink()
    (native / "index.html").write_text("<html></html>", encoding="utf-8")
    (override / "index.html").symlink_to(native / "index.html")
    assert "bundle must be outside the native Hermes root" in WebappDriver().available()


def test_webapp_refuses_native_launchers_and_global_shims(
    fake_install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim = fake_install.parent / "hermes"
    shim.touch()
    monkeypatch.setattr(hosts.shutil, "which", lambda _: str(shim))
    assert "global Hermes shim" in WebappDriver().available()
    shim.unlink()
    native = hosts.native_hermes_root() / "hermes"
    native.touch()
    shim.symlink_to(native)
    assert (
        "launcher must be outside the native Hermes root" in WebappDriver().available()
    )


def test_webapp_scratch_home_refuses_a_native_root(tmp_path: Path) -> None:
    native = tmp_path / "fake-native-hermes"
    native.mkdir()
    inside = hosts.HostRuntime(
        9120,
        tmp_path / "db",
        tmp_path / "home",
        tmp_path,
        lambda **_: None,
        native / "scratch" / "run",
    )
    with pytest.raises(RuntimeError, match="outside the native Hermes root"):
        hosts.webapp_scratch_home(inside, native)
    outside_run = tmp_path / "run"
    outside_run.mkdir()
    runtime = hosts.HostRuntime(
        9120,
        tmp_path / "db",
        tmp_path / "home",
        tmp_path,
        lambda **_: None,
        outside_run,
    )
    home = hosts.webapp_scratch_home(runtime, native)
    assert home == outside_run / "webapp-home"
    home.symlink_to(native, target_is_directory=True)
    with pytest.raises(RuntimeError, match="outside the native Hermes root"):
        hosts.webapp_scratch_home(runtime, native)


def test_webapp_provisions_the_scratch_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_runtime_board
) -> None:
    monkeypatch.setattr(
        hosts, "native_hermes_root", lambda: tmp_path / "fake-native-hermes"
    )
    mirror = make_fake_mirror(tmp_path)
    runtime = make_runtime(tmp_path, 9120)
    home = runtime.run_dir / "webapp-home"
    seed_runtime_board(runtime)

    profile = hosts._provision_webapp_home(home, mirror, 9120, runtime.db_path)

    assert profile == SECOND_PROFILE
    config = (home / "config.yaml").read_text(encoding="utf-8")
    assert "enabled: true" in config and "port: 9120" in config
    assert "host: 127.0.0.1" in config
    assert "multiplex_profiles: true" in config
    assert "- zerofactory" in config
    assert "messaging" not in config
    assert (home / "plugins" / "zerofactory").resolve() == mirror.resolve()
    entry = home / "desktop-plugins" / "zerofactory" / "plugin.js"
    assert entry.is_file() and not entry.is_symlink()
    assert entry.read_text(encoding="utf-8") == (
        mirror / "desktop" / "plugin.js"
    ).read_text(encoding="utf-8")
    reviewer = home / "profiles" / fixtures.SESSION_PROFILE
    assert (reviewer / "config.yaml").is_file()
    assert not (reviewer / "state.db").exists()
    profile_home = home / "profiles" / SECOND_PROFILE
    assert (profile_home / "config.yaml").is_file()
    assert (profile_home / "plugins" / "zerofactory").resolve() == mirror.resolve()

    default_db = home / "zerofactory.db"
    profile_db = profile_home / "zerofactory.db"
    assert default_db.resolve() == runtime.db_path
    with (
        closing(sqlite3.connect(default_db)) as default,
        closing(sqlite3.connect(profile_db)) as scoped,
    ):
        query = "SELECT id, title FROM tasks WHERE board_slug = ?"
        default_tasks = dict(default.execute(query, (fixtures.BOARD,)))
        scoped_tasks = dict(scoped.execute(query, (fixtures.BOARD,)))
        assert default_tasks[fixtures.TODO_ID] == fixtures.QUEUED_TITLE
        assert fixtures.PROFILE_MARKER_ID not in default_tasks
        assert scoped_tasks == {
            **default_tasks,
            fixtures.PROFILE_MARKER_ID: fixtures.PROFILE_MARKER_TITLE,
        }
        with default:
            default.execute("DELETE FROM tasks WHERE id = ?", (fixtures.TODO_ID,))
        assert fixtures.TODO_ID in dict(scoped.execute(query, (fixtures.BOARD,)))

    credential = home / "webapp" / "session-token"
    credential.parent.mkdir()
    credential.write_text("previous credential")
    with pytest.raises(FileExistsError):
        hosts._provision_webapp_home(home, mirror, 9120, runtime.db_path)
    assert credential.read_text() == "previous credential"


def test_webapp_gateway_env_scopes_every_state_path_to_the_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hosts, "native_hermes_root", lambda: tmp_path / "fake-native-hermes"
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    runtime = hosts.HostRuntime(
        9120,
        run_dir / "board.db",
        run_dir / "home",
        tmp_path,
        lambda **_: None,
        run_dir,
    )
    home = hosts.webapp_scratch_home(runtime, hosts.native_hermes_root())
    for variable in (
        "HERMES_HOME",
        "HERMES_GATEWAY_LOCK_DIR",
        "HERMES_INSTALL_STATE_DIR",
        "HERMES_WEBAPP_DIST",
        "HERMES_DASHBOARD_SESSION_TOKEN",
        "ZEROFACTORY_DB",
        "OPENAI_API_KEY",
        "HTTPS_PROXY",
    ):
        monkeypatch.setenv(variable, "not for the scratch gateway")
    dist = tmp_path / "dist"
    env = hosts._gateway_env(runtime, home, dist)
    assert env["HERMES_HOME"] == str(home)
    lock_dir = Path(env["HERMES_GATEWAY_LOCK_DIR"])
    assert lock_dir == run_dir / "webapp-locks"
    assert lock_dir.is_relative_to(run_dir.resolve())
    assert env["HERMES_INSTALL_STATE_DIR"] == str(run_dir / "install-state")
    assert env["ZEROFACTORY_SKIP_DISPATCHER"] == "1"
    assert env["ZEROFACTORY_DISABLE_DISPATCHER"] == "1"
    assert "ZEROFACTORY_DB" not in env
    assert env["HERMES_WEBAPP_DIST"] == str(dist)
    assert env["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
    assert (
        not {"HERMES_DASHBOARD_SESSION_TOKEN", "OPENAI_API_KEY", "HTTPS_PROXY"}
        & env.keys()
    )


@pytest.mark.parametrize("dangling", [False, True], ids=["file", "dangling-symlink"])
def test_webapp_refuses_project_dotenv_in_resolved_hermes_checkout(
    fake_install: Path, monkeypatch: pytest.MonkeyPatch, dangling: bool
) -> None:
    tmp_path = fake_install.parent
    launcher = tmp_path / "hermes"
    launcher.symlink_to(fake_install / "bin" / "hermes")
    monkeypatch.setattr(hosts.shutil, "which", lambda _: str(launcher))
    override = tmp_path / "packaged-dist"
    build_fake_dist(override)
    monkeypatch.setenv("HERMES_WEBAPP_DIST", str(override))
    dotenv = fake_install / ".env"
    if dangling:
        dotenv.symlink_to(tmp_path / "missing-credentials")
    else:
        dotenv.write_text("OPENAI_API_KEY=secret-value\n")

    def refuse_spawn(*_args, **_kwargs):
        pytest.fail("spawned Hermes with a project .env")

    runtime = make_runtime(tmp_path, 9120, spawn=refuse_spawn)
    driver = WebappDriver()
    with patch.dict(os.environ):
        hosts._apply_scrub(os.environ, runtime.run_dir)
        assert (
            driver.available()
            == "the scratch Hermes checkout must not include a project .env"
        )
        with pytest.raises(
            hosts.DriverUnavailable, match=r"must not include a project \.env$"
        ):
            driver.start(runtime)


@pytest.mark.parametrize(
    "scope_kind", ["directory", "alias", "dangling-alias", "denied"]
)
def test_webapp_refuses_managed_scope_before_spawn_after_scrub(
    fake_install: Path, monkeypatch: pytest.MonkeyPatch, scope_kind: str
) -> None:
    build_fake_dist(fake_install / "apps" / "desktop" / "dist-webapp")
    tmp_path = fake_install.parent
    system_scope = tmp_path / "etc" / "hermes"
    system_scope.parent.mkdir()

    def refuse_spawn(*_args, **_kwargs):
        pytest.fail("spawned Hermes without proving the managed scope was absent")

    runtime = make_runtime(tmp_path, 9120, spawn=refuse_spawn)
    driver = WebappDriver()
    with patch.dict(os.environ):
        hosts._apply_scrub(os.environ, runtime.run_dir)
        assert "PYTEST_CURRENT_TEST" not in os.environ
        assert driver.available() is None

        if scope_kind == "denied":
            original_lstat = Path.lstat

            def lstat(path, *args, **kwargs):
                if path == system_scope:
                    raise PermissionError("simulated metadata denial")
                return original_lstat(path, *args, **kwargs)

            monkeypatch.setattr(Path, "lstat", lstat)
            expected_reason = "could not verify"
        else:
            if scope_kind == "directory":
                system_scope.mkdir()
            else:
                target = tmp_path / "managed-hermes"
                if scope_kind == "alias":
                    target.mkdir()
                system_scope.symlink_to(target, target_is_directory=True)
            expected_reason = "cannot run with a managed Hermes scope entry"

        reason = driver.available()
        assert reason and expected_reason in reason and "/etc/hermes" in reason
        with pytest.raises(hosts.DriverUnavailable) as exc:
            driver.start(runtime)
        assert str(exc.value) == reason


def test_webapp_driver_available_reports_each_gap(
    fake_install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = fake_install / "apps" / "desktop" / "dist-webapp"
    assert "not built" in WebappDriver().available()
    build_fake_dist(dist)
    assert WebappDriver().available() is None
    stale = dist / ".hermes-stale"
    stale.touch()
    assert "marked stale" in WebappDriver().available()
    stale.unlink()
    git_state = fake_install / ".git"
    git_state.touch()
    assert "must not include .git state" in WebappDriver().available()
    git_state.unlink()
    monkeypatch.setattr(hosts, "_REPO_ROOT", fake_install)  # no desktop/plugin.js
    assert "build:desktop" in WebappDriver().available()
    monkeypatch.setattr(hosts.shutil, "which", lambda _: None)
    assert "PATH" in WebappDriver().available()


def test_webapp_driver_lifecycle_starts_waits_and_terminates(
    tmp_path: Path, fake_gateway, monkeypatch: pytest.MonkeyPatch, seed_runtime_board
) -> None:
    fake_gateway("cold-mount")
    (port,) = allocate_free_ports(1)
    origin = f"http://127.0.0.1:{port}"
    runtime = make_runtime(tmp_path, port)
    seed_runtime_board(runtime)
    home = hosts.webapp_scratch_home(runtime, hosts.native_hermes_root())
    connect = hosts.HTTPConnection.connect

    def first_connection(conn):
        connect(conn)
        (home / "first-connection").touch()

    monkeypatch.setattr(hosts.HTTPConnection, "connect", first_connection)
    driver = WebappDriver()
    handle = driver.start(runtime)

    class Browser:
        urls: list[str] = []
        deferred_provider = False
        onboarding_hidden = False

        def new_context(self, *, storage_state, **_kwargs):
            assert storage_state["cookies"] == []
            (stored,) = storage_state["origins"]
            assert stored["origin"] == origin
            (decisions,) = stored["localStorage"]
            assert decisions["name"] == "hermes.desktop.pluginDecisions.v2"
            assert json.loads(decisions["value"]) == {"zerofactory": True}
            return self

        def new_page(self):
            return self

        def goto(self, url):
            self.urls.append(url)

        def wait_for_url(self, url, **_kwargs):
            assert self.urls == [f"{origin}/webapp/launch#ticket={'w' * 43}"]
            assert url == f"{origin}/"

        def get_by_role(self, role, *, name, exact):
            assert exact
            if role == "button":
                assert name == "I'll choose a provider later"
                return SimpleNamespace(click=self.defer_provider)
            assert (role, name) == ("heading", "Let's set up your agent")
            return SimpleNamespace(wait_for=self.wait_for_onboarding)

        def defer_provider(self):
            assert self.urls == [f"{origin}/webapp/launch#ticket={'w' * 43}"]
            self.deferred_provider = True

        def wait_for_onboarding(self, *, state):
            assert state == "hidden"
            assert self.deferred_provider
            self.onboarding_hidden = True

    try:
        assert handle.name == "webapp"
        assert handle.base_url == f"{origin}/zerofactory"
        assert handle.profile == SECOND_PROFILE
        assert handle.process.poll() is None
        state_db = home / "profiles" / fixtures.SESSION_PROFILE / "state.db"
        with closing(sqlite3.connect(state_db)) as conn:
            assert conn.execute(
                "SELECT id, source, title, hidden FROM sessions"
            ).fetchall() == [
                (fixtures.SESSION_ID, "cli", fixtures.SESSION_TITLE, 0),
            ]
            assert conn.execute(
                "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id",
                (fixtures.SESSION_ID,),
            ).fetchall() == [
                ("user", "Review the sample changes."),
                ("assistant", "Reviewed the sample changes."),
            ]
        with ExitStack() as traffic:
            browser = Browser()
            handle.open_page(browser, traffic)
            assert browser.urls == [f"{origin}/webapp/launch#ticket={'w' * 43}"]
            assert browser.onboarding_hidden
    finally:
        driver.stop(handle)
    assert handle.process.poll() == 0


def test_webapp_scenario_boots_selected_profile_then_uses_hermes_navigation(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        pytest.skip("no Chromium executable")

    origin = "http://127.0.0.1:9120"
    visited = []
    pages = {
        "/": """<form action="/ready"><button>I'll choose a provider later</button></form>""",
        "/ready": """
            <section><h2>Share usage stats?</h2>
                <form action="/unexpected"><button>No thanks</button></form>
            </section>
            <form action="/unexpected"><button>Zero Factory</button></form>
            <nav aria-label="Hermes">
                <form action="/zerofactory"><button>Zero Factory</button></form>
            </nav>
        """,
        "/zerofactory": "<h1>Board reached through Hermes navigation</h1>",
    }

    def serve(route):
        url = urlsplit(route.request.url)
        if route.request.resource_type == "document":
            visited.append((url.path, parse_qs(url.query)))
        route.fulfill(
            status=200, content_type="text/html", body=pages.get(url.path, "")
        )

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium)
        try:
            page = browser.new_page()
            page.route(f"{origin}/**", serve)
            ctx = scenarios.ScenarioContext(
                "webapp",
                f"{origin}/zerofactory",
                page,
                playwright.expect,
                tmp_path / "unused.db",
                {},
                lambda: None,
            )
            ctx.open(f"?profile={SECOND_PROFILE}")
            playwright.expect(page.get_by_role("heading")).to_have_text(
                "Board reached through Hermes navigation"
            )
            assert visited == [
                ("/", {"profile": [SECOND_PROFILE]}),
                ("/ready", {}),
                ("/zerofactory", {}),
            ]
        finally:
            browser.close()


def test_webapp_opens_board_when_sidebar_button_is_covered():
    playwright = pytest.importorskip("playwright.sync_api")
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        pytest.skip("no Chromium executable")

    origin = "http://127.0.0.1:9120"
    sidebar = """
        <nav aria-label="Hermes" style="position: relative; width: max-content">
            <button type="button" class="portal-nav-row"
                    onclick="document.querySelector('h1').hidden = false">
                Zero Factory
            </button>
            <div aria-hidden="true" style="position: absolute; inset: 0; z-index: 1"></div>
        </nav>
        <h1 hidden>Zero Factory board</h1>
    """

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium)
        try:
            page = browser.new_page()
            page.route(
                f"{origin}/",
                lambda route: route.fulfill(content_type="text/html", body=sidebar),
            )
            page.goto(f"{origin}/")
            button = page.get_by_role("button", name="Zero Factory", exact=True)
            board = page.get_by_role("heading", name="Zero Factory board")
            playwright.expect(button).to_be_visible()
            with pytest.raises(playwright.TimeoutError):
                button.click(timeout=250)
            playwright.expect(board).to_be_hidden()

            hosts.open_webapp_board(page, f"{origin}/zerofactory")

            playwright.expect(board).to_be_visible()
        finally:
            browser.close()


@pytest.fixture
def tracked_gateway(tmp_path: Path, seed_runtime_board):
    tracker = runner._ProcessTracker()
    started: list[subprocess.Popen] = []

    def spawn(*args, **kwargs):
        process = tracker.spawn(*args, **kwargs)
        started.append(process)
        return process

    (port,) = allocate_free_ports(1)
    runtime = make_runtime(tmp_path, port, spawn=spawn)
    seed_runtime_board(runtime)
    try:
        yield runtime, started
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def test_webapp_driver_terminates_on_early_gateway_exit(fake_gateway, tracked_gateway):
    fake_gateway("exit")
    runtime, started = tracked_gateway
    with pytest.raises(RuntimeError, match=r"exited early \(3\)"):
        WebappDriver().start(runtime)
    (process,) = started
    assert process.poll() == 3


def test_webapp_driver_terminates_on_a_missing_browser_credential(
    fake_gateway, tracked_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_gateway("missing-credential")
    monkeypatch.setattr(hosts, "_WEBAPP_TOKEN_TIMEOUT_S", 0.5)
    runtime, started = tracked_gateway
    with pytest.raises(RuntimeError, match="browser credential"):
        WebappDriver().start(runtime)
    (process,) = started
    assert process.poll() == 0
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", runtime.port), timeout=1).close()


def test_webapp_driver_terminates_on_sigint(
    fake_gateway, tracked_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_gateway()
    runtime, started = tracked_gateway
    wait_for_http = hosts.wait_for_http

    def interrupt(*args, **kwargs):
        wait_for_http(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(hosts, "wait_for_http", interrupt)
    with pytest.raises(KeyboardInterrupt):
        WebappDriver().start(runtime)
    (process,) = started
    assert process.poll() == 0
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", runtime.port), timeout=1).close()


def test_main_default_scenarios_ride_with_webapp_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    def fake_run_parity(host_names, scenario_names, required_hosts, keep_temp=False):
        captured.update(
            hosts=host_names, scenarios=scenario_names, required=required_hosts
        )
        return 0

    monkeypatch.setattr(runner, "run_parity", fake_run_parity)
    runner.main(["--hosts", "legacy"])
    assert "profile-scope" not in captured["scenarios"]
    runner.main(["--hosts", "legacy,webapp"])
    assert "profile-scope" in captured["scenarios"]
    runner.main(["--hosts", "webapp", "--scenarios", "profile-scope"])
    assert captured["scenarios"] == ["profile-scope"]
