from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit


class DriverUnavailable(RuntimeError):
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


def _owns_tcp(process: subprocess.Popen, matches: Callable) -> bool:
    pid_file = getattr(process, "_parity_listener_pid_file", None)
    try:
        pid = int(pid_file.read_text()) if pid_file is not None else process.pid
    except (OSError, ValueError):
        pid = process.pid
    with suppress(OSError):
        inodes = set()
        for row in Path("/proc/net/tcp").read_text().splitlines()[1:]:
            fields = row.split()
            if len(fields) > 9 and matches(fields):
                inodes.add(f"socket:[{fields[9]}]")
        if inodes:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                with suppress(OSError):
                    if os.readlink(fd) in inodes:
                        return True
    return False


def _child_listens_on(port: int, process: subprocess.Popen) -> bool:
    suffix = f":{port:04X}"
    return _owns_tcp(process, lambda r: r[3] == "0A" and r[1].endswith(suffix))


def _tcp_endpoint(address: tuple[str, int]) -> str:
    host, port = address
    return f"{int.from_bytes(socket.inet_aton(host), sys.byteorder):08X}:{port:04X}"


def _await_owned_peer(conn: HTTPConnection, process: subprocess.Popen, deadline: float):
    peer, local = map(_tcp_endpoint, (conn.sock.getpeername(), conn.sock.getsockname()))
    while time.monotonic() < deadline:
        if _owns_tcp(process, lambda r: r[1:4] == [peer, local, "01"]):
            return True
        time.sleep(0.01)  # the accepted fd may appear after connect() returns
    return False


def wait_for_http(
    url: str,
    process: subprocess.Popen,
    deadline_s: float,
    log_path: Path,
    host_name: str,
    port: int,
) -> None:
    deadline = time.monotonic() + deadline_s
    request = urlsplit(url)
    target = (request.path or "/") + (f"?{request.query}" if request.query else "")
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"{host_name} exited early ({process.returncode}); log tail:\n{_tail(log_path)}"
            )
        if _child_listens_on(port, process):
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    conn.connect()
                    peer_deadline = min(deadline, time.monotonic() + 2)
                    if not _await_owned_peer(conn, process, peer_deadline):
                        break
                    conn.request("GET", target)
                    with conn.getresponse() as response:
                        if response.status < 400:
                            if any(_child_listens_on(port, process) for _ in range(2)):
                                return
                            break
            except OSError:
                pass
        time.sleep(0.5)
    else:
        message = f"host did not become ready within {deadline_s:.0f}s; log tail:"
        raise RuntimeError(f"{message}\n{_tail(log_path)}")
    raise RuntimeError(f"{host_name} port {port} mismatch; {_tail(log_path)}")


def _tail(log_path: Path, lines: int = 25) -> str:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError:
        return "(log unavailable)"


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
        mirror = home.parent / "plugin-mirror"
        ignore = shutil.ignore_patterns(".git", "node_modules", "__pycache__", "*.pyc")
        shutil.copytree(runtime.repo_root, mirror, ignore=ignore, symlinks=True)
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
        return HostHandle(name=self.name, base_url=f"{base}/zerofactory")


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
            cwd=str(runtime.repo_root),
            log_path=log_path,
        )
        base = f"http://127.0.0.1:{runtime.port}"
        wait_for_http(base, process, 60, log_path, self.name, runtime.port)
        return HostHandle(name=self.name, base_url=f"{base}/")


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
