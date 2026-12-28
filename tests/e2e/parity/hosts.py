from __future__ import annotations

import json
import os
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from tests.e2e.parity.fixtures import (
    SESSION_PROFILE,
    seed_webapp_profile_board,
    seed_webapp_session,
)
from tests.e2e.parity.guards import native_hermes_root


class DriverUnavailable(RuntimeError):
    pass


class OwnershipLost(RuntimeError):
    pass


@dataclass
class HostRuntime:
    port: int
    db_path: Path
    hermes_home: Path
    repo_root: Path
    spawn: Callable[..., subprocess.Popen]
    run_dir: Path  # every child state path must stay inside it


@dataclass
class HostHandle:
    name: str
    base_url: str
    process: subprocess.Popen
    _session_token: str | None = field(default=None, repr=False)
    profile: str | None = None  # second scratch-home profile the host serves, if any
    traffic_failed: bool = field(default=False, init=False)

    def open_page(self, browser, stack: ExitStack):
        target = urlsplit(self.base_url)
        assert target.port is not None
        proxy = stack.enter_context(_OwnedProxy(self, target.port))
        stack.callback(proxy.stop)
        proxy.start()
        origin = f"{target.scheme}://{target.netloc}"
        options = {}
        if self.name == "webapp":
            # Unified desktop halves need explicit opt-in. This is the only
            # preference seeded, in a fresh context for the scratch origin.
            options["storage_state"] = {
                "cookies": [],
                "origins": [
                    {
                        "origin": origin,
                        "localStorage": [
                            {
                                "name": "hermes.desktop.pluginDecisions.v2",
                                "value": json.dumps({"zerofactory": True}),
                            }
                        ],
                    }
                ],
            }
            options["locale"] = "en-US"
        page = browser.new_context(
            proxy={
                "server": f"socks5://127.0.0.1:{proxy.server_address[1]}",
                "bypass": "<-loopback>",
            },
            service_workers="block",
            **options,
        ).new_page()
        if self.name == "webapp":
            assert self._session_token is not None
            ticket = _webapp_window_ticket(
                target.port, self.process, self._session_token
            )
            try:
                page.goto(f"{origin}/webapp/launch#{urlencode({'ticket': ticket})}")
                page.wait_for_url(f"{origin}/", timeout=10_000)
            except Exception:
                # Playwright includes navigation URLs in its error; never report the ticket.
                raise RuntimeError(
                    "the scratch Webapp browser handoff did not complete"
                ) from None

            # A fresh Webapp profile has no provider. Use the normal first-run
            # exit so the board remains clickable across scenario navigations.
            page.get_by_role(
                "button", name="I'll choose a provider later", exact=True
            ).click()
            page.get_by_role(
                "heading", name="Let's set up your agent", exact=True
            ).wait_for(state="hidden")
        elif self._session_token is not None:
            encoded_origin = json.dumps(origin)
            token = json.dumps(self._session_token)
            page.add_init_script(
                f"""(() => {{
                    if (location.origin === {encoded_origin}) {{
                        sessionStorage.setItem(
                            `hermes.webapp.session.v1:${{JSON.stringify([location.origin,''])}}`,
                            {token}
                        );
                    }}
                }})();"""
            )
        return page


def open_webapp_board(page, url: str) -> None:
    # A cold load at /zerofactory can be redirected before the plugin has
    # registered its route. Boot at the root with the scenario's profile query,
    # then drive Hermes's own navigation once the contribution is available.
    page.goto(urlsplit(url)._replace(path="/").geturl())
    board = page.get_by_role("button", name="Zero Factory", exact=True)
    nav = (
        page.get_by_role("navigation", name="Hermes", exact=True)
        .get_by_role("button", name="Zero Factory", exact=True)
        .or_(board.and_(page.locator('[data-sidebar="menu-button"]')))
        .filter(visible=True)
    )
    later = page.get_by_role(
        "button", name="I'll choose a provider later", exact=True
    ).filter(visible=True)
    later.or_(nav).first.wait_for(timeout=15_000)
    if later.is_visible():
        later.click(timeout=5_000)
        later.wait_for(state="hidden", timeout=5_000)
    # The leading Hermes shell can intercept pointer input over this button.
    nav.focus(timeout=15_000)
    page.keyboard.press("Enter")


_INHERITED_KEYS = ("PATH", "LANG", "LC_ALL")
_XDG_SUBS = ("config", "cache", "data", "state")


def _apply_scrub(env: dict[str, str], run_dir: Path) -> None:
    keep = {key: env[key] for key in _INHERITED_KEYS if key in env}
    env.clear()
    env.update(keep)
    subs = ("home", "state", "tmp", "xdg/runtime", *(f"xdg/{n}" for n in _XDG_SUBS))
    for sub in subs:
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    state = run_dir / "state"
    env["HOME"] = str(run_dir / "home")
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(run_dir / "tmp")
    env["XDG_RUNTIME_DIR"] = str(run_dir / "xdg" / "runtime")
    for name in _XDG_SUBS:
        env[f"XDG_{name.upper()}_HOME"] = str(run_dir / "xdg" / name)
    env["ZEROFACTORY_LOCK_PATH"] = str(state / "lock")
    env["ZEROFACTORY_SCANNER_STATE"] = str(state / "scanner-state.json")
    env["ZEROFACTORY_WORKSPACES_DIR"] = str(state / "workspaces")
    env["PYTHONDONTWRITEBYTECODE"] = "1"


def _host_env(runtime: HostRuntime) -> dict[str, str]:
    env = dict(os.environ)
    _apply_scrub(env, runtime.run_dir)
    env["HERMES_HOME"] = str(runtime.hermes_home)
    env["ZEROFACTORY_DB"] = str(runtime.db_path)
    env["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
    return env


def _listener_identity(pid: int) -> tuple[int, int]:
    # comm (field 2) can contain spaces and closing parentheses.
    _, sep, tail = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b") ")
    fields = tail.split()
    if not sep or len(fields) < 20:
        raise ValueError(f"incomplete /proc/{pid}/stat")
    return int(fields[1]), int(fields[19])  # PPID (4), starttime (22)


def _owns_tcp(
    process: subprocess.Popen, matches: Callable, *, legacy: bool = False
) -> bool:
    if process.poll() is not None:
        return False
    pid_file = getattr(process, "_parity_listener_pid_file", None)
    pid = process.pid
    expected = None
    try:
        if pid_file is not None:
            pid, starttime = map(int, pid_file.read_text().split())
            expected = (process.pid, starttime)
            if pid <= 0 or starttime < 0 or _listener_identity(pid) != expected:
                return False
        elif legacy:
            return False

        inodes = set()
        for row in Path("/proc/net/tcp").read_text().splitlines()[1:]:
            fields = row.split()
            if len(fields) > 9 and matches(fields):
                inodes.add(f"socket:[{fields[9]}]")
        if inodes:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target in inodes:
                    return (
                        expected is None or _listener_identity(pid) == expected
                    ) and process.poll() is None
    except (OSError, ValueError):
        return False
    return False


def _child_listens_on(
    port: int, process: subprocess.Popen, *, legacy: bool = False
) -> bool:
    suffix = f":{port:04X}"
    return _owns_tcp(
        process, lambda r: r[3] == "0A" and r[1].endswith(suffix), legacy=legacy
    )


def _tcp_endpoint(address: tuple[str, int]) -> str:
    host, port = address
    return f"{int.from_bytes(socket.inet_aton(host), sys.byteorder):08X}:{port:04X}"


def _await_owned_peer(
    conn: socket.socket,
    process: subprocess.Popen,
    deadline: float,
    *,
    legacy: bool = False,
) -> bool:
    peer, local = map(_tcp_endpoint, (conn.getpeername(), conn.getsockname()))
    while time.monotonic() < deadline and process.poll() is None:
        if _owns_tcp(process, lambda r: r[1:4] == [peer, local, "01"], legacy=legacy):
            return True
        time.sleep(0.01)  # the accepted fd may appear after connect() returns
    return False


_PROXY_TIMEOUT = 2
_PROXY_POLL = 0.05


def _read_exact(conn: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        conn.settimeout(remaining)
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


class _SocksConnection(socketserver.BaseRequestHandler):
    def _reply(self, status: int) -> None:
        self.request.sendall(bytes((5, status)) + b"\0\x01" + b"\0" * 6)

    def handle(self) -> None:
        client = self.request
        proxy = self.server
        deadline = time.monotonic() + _PROXY_TIMEOUT

        def read(size: int) -> bytes:
            return _read_exact(client, size, deadline)

        with suppress(OSError, EOFError):
            version, count = read(2)
            if version != 5:
                return
            if 0 not in read(count):
                client.sendall(b"\x05\xff")
                return
            client.sendall(b"\x05\x00")
            version, command, reserved, address_type = read(4)
            if version != 5 or reserved:
                return
            if command != 1:  # CONNECT only; never listen or associate UDP.
                self._reply(7)
                return
            if address_type == 1:
                loopback = read(4) == b"\x7f\0\0\x01"
            elif address_type == 3:
                loopback = read(read(1)[0]) == b"127.0.0.1"
            else:
                self._reply(8)
                return
            port = int.from_bytes(read(2), "big")
            if not loopback or port != proxy.port:
                self._reply(2)
                return
            upstream = proxy.connect_owned()
            if upstream is None:
                self._reply(5)
                return
            with upstream:
                if proxy.stopped.is_set():
                    return
                client.settimeout(_PROXY_TIMEOUT)
                self._reply(0)
                peers = {client: upstream, upstream: client}
                while peers and not proxy.stopped.is_set():
                    readable, _, _ = select.select(peers, [], [], _PROXY_POLL)
                    for source in readable:
                        dest = peers[source]
                        chunk = source.recv(65536)
                        if chunk:
                            dest.sendall(chunk)
                        else:
                            dest.shutdown(socket.SHUT_WR)
                            del peers[source]


class _OwnedProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    timeout = _PROXY_POLL

    def __init__(self, host: HostHandle, port: int):
        self.host = host
        self.port = port
        self.stopped = threading.Event()
        self._handling = threading.Condition()
        self._clients: set[socket.socket] = set()
        self._connecting = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        super().__init__(("127.0.0.1", 0), _SocksConnection)

    def start(self) -> None:
        self._thread.start()

    def _serve(self) -> None:
        while not self.stopped.is_set():
            self.handle_request()

    def process_request_thread(self, request, client_address):
        with self._handling:
            if self.stopped.is_set():
                self.shutdown_request(request)
                return
            self._clients.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._handling:
                self._clients.remove(request)

    def connect_owned(self) -> socket.socket | None:
        with self._handling:
            if self.stopped.is_set():
                return None
            self._connecting += 1
        upstream = None
        owned = False
        try:
            upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            upstream.settimeout(_PROXY_TIMEOUT)
            deadline = time.monotonic() + _PROXY_TIMEOUT
            upstream.connect(("127.0.0.1", self.port))
            owned = _await_owned_peer(
                upstream, self.host.process, deadline, legacy=self.host.name == "legacy"
            )
            return upstream if owned else None
        except OSError:
            return None
        finally:
            with self._handling:
                if not owned:
                    self.host.traffic_failed = True
                self._connecting -= 1
                self._handling.notify_all()
            if upstream is not None and not owned:
                upstream.close()

    def stop(self) -> None:
        with self._handling:
            self.stopped.set()
            for client in self._clients:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)
        if self._thread.ident is not None:
            self._thread.join(_PROXY_TIMEOUT)
        with self._handling:
            # Only unresolved ownership checks can affect the report.
            if not self._handling.wait_for(
                lambda: self._connecting == 0, _PROXY_TIMEOUT
            ):
                self.host.traffic_failed = True


def wait_for_http(
    url: str,
    process: subprocess.Popen,
    deadline_s: float,
    log_path: Path,
    host_name: str,
    port: int,
) -> None:
    deadline = time.monotonic() + deadline_s
    legacy = host_name == "legacy"
    # Hermes reserves the Webapp port before loading the ASGI mount and
    # registering accept. Until the accepted descriptor is proven, send nothing.
    accept_timeout = _WEBAPP_ACCEPT_TIMEOUT_S if host_name == "webapp" else 2
    request = urlsplit(url)
    target = (request.path or "/") + (f"?{request.query}" if request.query else "")
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"{host_name} exited early ({process.returncode}); log tail:\n{_tail(log_path)}"
            )
        if _child_listens_on(port, process, legacy=legacy):
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    conn.connect()
                    peer_deadline = min(deadline, time.monotonic() + accept_timeout)
                    assert conn.sock is not None
                    if not _await_owned_peer(
                        conn.sock, process, peer_deadline, legacy=legacy
                    ):
                        break
                    conn.request("GET", target)
                    with conn.getresponse() as response:
                        if response.status < 400:
                            if any(
                                _child_listens_on(port, process, legacy=legacy)
                                for _ in range(2)
                            ):
                                return
                            break
            except OSError:
                pass
        time.sleep(0.5)
    else:
        message = f"host did not become ready within {deadline_s:.0f}s; log tail:"
        raise RuntimeError(f"{message}\n{_tail(log_path)}")
    raise OwnershipLost(f"{host_name} port {port} mismatch; {_tail(log_path)}")


def _tail(log_path: Path, lines: int = 25) -> str:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError:
        return "(log unavailable)"


def _plugin_mirror(runtime: HostRuntime) -> Path:
    run_dir = runtime.run_dir.resolve()
    repo_root = runtime.repo_root.resolve()
    if run_dir.is_relative_to(repo_root):
        raise RuntimeError("parity run directory must be outside the source repository")

    # Match the installed layout so paths.py's resolved parents[4] is run_dir.
    mirror = run_dir / "plugin-mirror" / "src" / "plugins" / "zerofactory"
    if not mirror.is_dir():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        staging = mirror.with_name(".zerofactory-copy")
        ignore = shutil.ignore_patterns(".git", "node_modules", "__pycache__", "*.pyc")
        # Publish only a completed copy. The run directory cleanup owns any failed staging tree.
        shutil.copytree(repo_root, staging, ignore=ignore, symlinks=True)
        staging.rename(mirror)
    return mirror


class LegacyDriver:
    name = "legacy"

    def available(self) -> str | None:
        if shutil.which("hermes") is None:
            return "the `hermes` executable is not on PATH"
        return None

    def start(self, runtime: HostRuntime) -> HostHandle:
        hermes = shutil.which("hermes")
        assert hermes is not None  # available() checked
        home = runtime.hermes_home
        mirror = _plugin_mirror(runtime)
        (home / "plugins").mkdir(parents=True, exist_ok=True)
        (home / "plugins" / "zerofactory").symlink_to(mirror)
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - zerofactory\ndashboard:\n  sessions: legacy\n",
            encoding="utf-8",
        )
        token = secrets.token_urlsafe(32)
        env = _host_env(runtime)
        env["HERMES_DASHBOARD_SESSION_TOKEN"] = token
        env["HERMES_GATEWAY_LOCK_DIR"] = str(home / "gateway-locks")
        log_path = runtime.run_dir / "logs" / "legacy.log"
        argv = [
            hermes,
            "dashboard",
            "--host",
            "127.0.0.1",
            "--port",
            str(runtime.port),
            "--skip-build",
            "--no-open",
            # Mandatory: a named-profile re-exec would pin HERMES_HOME to the real root.
            "--isolated",
        ]
        process = runtime.spawn(
            argv,
            env=env,
            cwd=str(mirror),
            log_path=log_path,  # cwd on the mirror: the launcher puts it on sys.path
        )
        base = f"http://127.0.0.1:{runtime.port}"
        url = f"{base}/dashboard-plugins/zerofactory/dist/index.js"
        wait_for_http(url, process, 150, log_path, self.name, runtime.port)
        return HostHandle(self.name, f"{base}/zerofactory", process, token)


class StandaloneDriver:
    name = "standalone"

    def available(self) -> str | None:
        return None

    def start(self, runtime: HostRuntime) -> HostHandle:
        env = _host_env(runtime)
        log_path = runtime.run_dir / "logs" / "standalone.log"
        process = runtime.spawn(
            [
                sys.executable,
                "-m",
                "dashboard.standalone",
                "--host",
                "127.0.0.1",
                "--port",
                str(runtime.port),
            ],
            env=env,
            cwd=str(_plugin_mirror(runtime)),
            log_path=log_path,
        )
        base = f"http://127.0.0.1:{runtime.port}"
        wait_for_http(base, process, 60, log_path, self.name, runtime.port)
        return HostHandle(self.name, f"{base}/", process)


#: The Webapp bundle path inside a Hermes install, and the stale mark
#: ``hermes_cli.webapp`` writes when ``hermes update`` could not rebuild it.
_WEBAPP_DIST_PARTS = ("apps", "desktop", "dist-webapp")
_WEBAPP_STALE_MARKER = ".hermes-stale"
# gateway.webapp_listener keeps the browser credential in the serving home.
_WEBAPP_TOKEN_PARTS = ("webapp", "session-token")
_WEBAPP_CREDENTIAL = re.compile(r"[A-Za-z0-9_-]{43}")
_WEBAPP_READY_TIMEOUT_S = 150
_WEBAPP_ACCEPT_TIMEOUT_S = 15
_WEBAPP_TOKEN_TIMEOUT_S = 20.0
#: A second scratch-home profile for the ``profile-scope`` matrix row. The name
#: matches Hermes' ``PROFILE_ID_RE`` so the Webapp serves the profile's scope.
SECOND_PROFILE = "parity-second"

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HERMES_SYSTEM_SCOPE = Path("/etc/hermes")


def _webapp_launch(native: Path) -> tuple[Path, Path]:
    """Select a trusted scratch-install launcher and the exact bundle it will serve."""
    executable = shutil.which("hermes")
    if executable is None:
        raise DriverUnavailable("the scratch `hermes` executable is not on PATH")
    launcher = Path(executable).absolute()
    resolved = launcher.resolve()
    if launcher.is_relative_to(native) or resolved.is_relative_to(native):
        raise DriverUnavailable(
            "the Webapp launcher must be outside the native Hermes root"
        )
    install = next(
        (
            folder
            for folder in resolved.parents
            if (folder / "hermes_bootstrap.py").is_file()
        ),
        None,
    )
    if install is None:
        raise DriverUnavailable(
            "put a dependency-complete `hermes` launcher inside a private Hermes checkout "
            "on PATH; a global Hermes shim is not a scratch launcher"
        )
    # An installed launcher can replay an interrupted checkout update before processing argv.
    if (install / ".git").exists() or (install / ".git").is_symlink():
        raise DriverUnavailable(
            "the scratch Hermes checkout must not include .git state"
        )
    # Hermes loads the project's .env from its source checkout, not our cwd.
    # lstat checks the entry itself (including dangling links); unreadable
    # metadata must not be treated as proof that the entry is absent.
    try:
        (install / ".env").lstat()
    except FileNotFoundError:
        pass
    except OSError:
        raise DriverUnavailable(
            "could not verify that the scratch Hermes checkout has no .env"
        ) from None
    else:
        raise DriverUnavailable(
            "the scratch Hermes checkout must not include a project .env"
        )
    override = os.environ.get("HERMES_WEBAPP_DIST")
    dist = (
        Path(override).expanduser()
        if override
        else install.joinpath(*_WEBAPP_DIST_PARTS)
    )
    if not dist.is_absolute():
        raise DriverUnavailable("HERMES_WEBAPP_DIST must be an absolute path")
    dist = dist.resolve()
    index = dist / "index.html"
    if dist.is_relative_to(native) or index.resolve().is_relative_to(native):
        raise DriverUnavailable(
            "the Webapp bundle must be outside the native Hermes root"
        )
    if not index.is_file():
        raise DriverUnavailable(
            "the Webapp bundle is not built (index.html is missing)"
        )
    if (dist / _WEBAPP_STALE_MARKER).is_file():
        raise DriverUnavailable("the Webapp bundle is marked stale; rebuild it")
    if not (_REPO_ROOT / "desktop" / "plugin.js").is_file():
        raise DriverUnavailable(
            "the desktop plugin entry is missing from the checkout; "
            "build it with `npm run build:desktop`"
        )
    return launcher, dist


def _webapp_managed_scope_refusal() -> str | None:
    # A scrubbed Hermes child can discover managed config and .env despite its
    # scratch home. Check only the entry, without following aliases.
    try:
        _HERMES_SYSTEM_SCOPE.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return "could not verify that the managed Hermes scope /etc/hermes is absent"
    return "the Webapp cannot run with a managed Hermes scope entry at /etc/hermes"


def webapp_scratch_home(runtime: HostRuntime, native: Path) -> Path:
    """The Webapp host's own scratch home, under the run directory.

    Refuses a home whose resolved path lies inside the native Hermes root:
    ``hermes_constants._hermes_root_of`` maps any ``HERMES_HOME`` under it back
    onto the real root, so a nested scratch home would silently serve the live
    home and its live gateway.
    """
    run_dir = runtime.run_dir.resolve()
    home = run_dir / "webapp-home"
    if run_dir.is_relative_to(native) or home.resolve().is_relative_to(native):
        raise RuntimeError(
            "the webapp scratch home must live outside the native Hermes root"
        )
    if home.is_symlink():
        raise RuntimeError("the webapp scratch home must not be a symlink")
    return home


def _provision_webapp_home(home: Path, mirror: Path, port: int, db_path: Path) -> str:
    """Write a fresh scratch home; never reuse a previous gateway's credential."""
    home.mkdir(mode=0o700)
    # The default mount canonicalizes the DB path, keeping both its SQLite
    # state and the fake worker's database identity shared with the runner.
    (home / "zerofactory.db").symlink_to(db_path.resolve())
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - zerofactory\n"
        "gateway:\n"
        "  multiplex_profiles: true\n"
        "webapp:\n"
        "  enabled: true\n"
        "  host: 127.0.0.1\n"
        f"  port: {port}\n",
        encoding="utf-8",
    )
    (home / "plugins").mkdir(parents=True, exist_ok=True)
    (home / "plugins" / "zerofactory").symlink_to(mirror)
    # The Webapp's desktop-plugin loader reads the entry over HTTP, and the read
    # route refuses a linked entry file: the folder gets a real copy.
    entry = home / "desktop-plugins" / "zerofactory" / "plugin.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(mirror / "desktop" / "plugin.js", entry)
    # A config file is needed for Hermes to recognize and initialize this
    # profile. Let the real gateway create its state.db before adding rows.
    reviewer = home / "profiles" / SESSION_PROFILE
    reviewer.mkdir(parents=True)
    (reviewer / "config.yaml").write_text("{}\n", encoding="utf-8")
    # A second profile for the profile-scope row: its own config gate and its
    # own plugin tree, so the Webapp serves the board from the profile's scope.
    profile_home = home / "profiles" / SECOND_PROFILE
    profile_home.mkdir(parents=True, exist_ok=True)
    (profile_home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - zerofactory\n", encoding="utf-8"
    )
    (profile_home / "plugins").mkdir(parents=True, exist_ok=True)
    (profile_home / "plugins" / "zerofactory").symlink_to(mirror)
    seed_webapp_profile_board(db_path, profile_home / "zerofactory.db")
    return SECOND_PROFILE


def _gateway_env(runtime: HostRuntime, home: Path, dist: Path) -> dict[str, str]:
    env = _host_env(runtime)
    del env["ZEROFACTORY_DB"]  # resolve the board from each mount's active profile
    env["HERMES_HOME"] = str(home)  # the scratch home, not the harness home
    env["HERMES_WEBAPP_DIST"] = str(dist)
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    # The host lock, record and reap ladder stay inside the run directory, away
    # from the live dashboard and gateway (gateway/status.py lock-dir override).
    env["HERMES_GATEWAY_LOCK_DIR"] = str(runtime.run_dir / "webapp-locks")
    env["HERMES_INSTALL_STATE_DIR"] = str(runtime.run_dir / "install-state")
    env["ZEROFACTORY_SKIP_DISPATCHER"] = "1"
    return env


def _terminate_process(process: subprocess.Popen, timeout_s: float = 10.0) -> None:
    """SIGTERM the spawn's process group, then SIGKILL a group that ignores it."""
    if process.poll() is not None:
        return
    with suppress(OSError, ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)  # spawn uses start_new_session
    try:
        process.wait(timeout_s)
    except subprocess.TimeoutExpired:
        with suppress(OSError, ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout_s)


def _await_browser_token(home: Path, process: subprocess.Popen, log_path: Path) -> str:
    """Wait for the credential generated by the mounted scratch Webapp."""
    token_path = home.joinpath(*_WEBAPP_TOKEN_PARTS)
    deadline = time.monotonic() + _WEBAPP_TOKEN_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"webapp gateway exited early ({process.returncode}); "
                f"log tail:\n{_tail(log_path)}"
            )
        try:
            token = token_path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            token = ""
        if _WEBAPP_CREDENTIAL.fullmatch(token):
            return token
        time.sleep(0.1)
    raise RuntimeError(
        f"the gateway wrote no Webapp browser credential to {token_path}; "
        f"log tail:\n{_tail(log_path)}"
    )


def _webapp_window_ticket(port: int, process: subprocess.Popen, token: str) -> str:
    """Use the loopback Webapp's real handoff without giving Playwright the bearer token."""
    deadline = time.monotonic() + _PROXY_TIMEOUT
    status = None
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=_PROXY_TIMEOUT)) as conn:
            conn.connect()
            assert conn.sock is not None
            if not _await_owned_peer(conn.sock, process, deadline, legacy=False):
                raise OwnershipLost(
                    f"webapp port {port} mismatch before browser handoff"
                )
            conn.request(
                "POST",
                "/api/webapp/window-ticket",
                headers={"X-Hermes-Session-Token": token},
            )
            with conn.getresponse() as response:
                status = response.status
                ticket = (
                    json.loads(response.read(512))["ticket"] if status == 200 else None
                )
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        ticket = None
    if not isinstance(ticket, str) or not _WEBAPP_CREDENTIAL.fullmatch(ticket):
        raise RuntimeError(
            f"the scratch Webapp did not issue a browser window ticket (HTTP {status})"
        )
    return ticket


class WebappDriver:
    name = "webapp"

    def __init__(self) -> None:
        # The runner constructs drivers while HOME and the bundle override
        # still describe the caller's environment, before scrubbing it.
        self._launch: tuple[Path, Path] | str
        try:
            self._native_root = native_hermes_root()
            self._launch = _webapp_launch(self._native_root)
        except DriverUnavailable as exc:
            self._launch = str(exc)
        except (OSError, RuntimeError):
            self._launch = "could not resolve the native Hermes root, scratch launcher or Webapp bundle"

    def available(self) -> str | None:
        if isinstance(self._launch, str):
            return self._launch
        return _webapp_managed_scope_refusal()

    def start(self, runtime: HostRuntime) -> HostHandle:
        if isinstance(self._launch, str):
            raise DriverUnavailable(self._launch)
        if reason := _webapp_managed_scope_refusal():
            raise DriverUnavailable(reason)
        hermes, dist = self._launch
        home = webapp_scratch_home(runtime, self._native_root)
        mirror = _plugin_mirror(runtime)
        profile = _provision_webapp_home(home, mirror, runtime.port, runtime.db_path)
        env = _gateway_env(runtime, home, dist)
        log_path = runtime.run_dir / "logs" / "webapp.log"
        process = runtime.spawn(
            [str(hermes), "gateway", "run"],
            env=env,
            cwd=str(mirror),
            log_path=log_path,
        )
        try:
            base = f"http://127.0.0.1:{runtime.port}"
            wait_for_http(
                f"{base}/",
                process,
                _WEBAPP_READY_TIMEOUT_S,
                log_path,
                self.name,
                runtime.port,
            )
            token = _await_browser_token(home, process, log_path)
            seed_webapp_session(home, runtime.run_dir)
        except BaseException:  # error, cancel or SIGINT: the driver owns its gateway
            _terminate_process(process)
            raise
        return HostHandle(self.name, f"{base}/zerofactory", process, token, profile)

    def stop(self, handle: HostHandle) -> None:
        _terminate_process(handle.process)


HOST_DRIVERS: dict[str, type] = {
    LegacyDriver.name: LegacyDriver,
    StandaloneDriver.name: StandaloneDriver,
    WebappDriver.name: WebappDriver,
}


def driver_for(name: str):
    return HOST_DRIVERS[name]()
