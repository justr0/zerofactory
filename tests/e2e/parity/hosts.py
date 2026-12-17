from __future__ import annotations

import json
import os
import secrets
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit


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
    traffic_failed: bool = field(default=False, init=False)

    def open_page(self, browser, stack: ExitStack):
        target = urlsplit(self.base_url)
        assert target.port is not None
        proxy = stack.enter_context(_OwnedProxy(self, target.port))
        stack.callback(proxy.stop)
        proxy.start()
        page = browser.new_context(
            proxy={
                "server": f"socks5://127.0.0.1:{proxy.server_address[1]}",
                "bypass": "<-loopback>",
            },
            service_workers="block",
        ).new_page()
        if self._session_token is not None:
            origin = json.dumps(f"{target.scheme}://{target.netloc}")
            token = json.dumps(self._session_token)
            page.add_init_script(
                f"""(() => {{
                    if (location.origin === {origin}) {{
                        sessionStorage.setItem(
                            `hermes.webapp.session.v1:${{JSON.stringify([location.origin,''])}}`,
                            {token}
                        );
                    }}
                }})();"""
            )
        return page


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
                    peer_deadline = min(deadline, time.monotonic() + 2)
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


class WebappDriver:
    name = "webapp"

    def available(self) -> str | None:
        return (
            "not available: the Webapp host driver task (zf-jz-0d980a57) has not landed"
        )

    def start(self, runtime: HostRuntime) -> HostHandle:
        raise DriverUnavailable(self.available() or "not available")


HOST_DRIVERS: dict[str, type] = {
    LegacyDriver.name: LegacyDriver,
    StandaloneDriver.name: StandaloneDriver,
    WebappDriver.name: WebappDriver,
}


def driver_for(name: str):
    return HOST_DRIVERS[name]()
