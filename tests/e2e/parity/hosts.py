"""Host drivers: each starts one board host on a free loopback port against
the throwaway home and database. Adding a host means one driver class in
``HOST_DRIVERS``; children spawn only through the runner's guarded spawner."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class DriverUnavailable(RuntimeError):
    """The host is declared but its driver cannot run yet."""


class DriverStartError(RuntimeError):
    """The host process failed to become ready."""


@dataclass
class HostRuntime:
    """Everything a driver needs; owned by the runner."""

    port: int
    db_path: Path
    hermes_home: Path
    repo_root: Path
    spawn: Callable[..., subprocess.Popen]
    run_dir: Path  # every child state path must stay inside it


@dataclass
class HostHandle:
    """What the runner and scenarios need once the host is up."""

    name: str
    base_url: str
    api_base: str = ""  # server root; base_url may carry a SPA prefix
    api_token: str | None = None
    process: subprocess.Popen | None = None


#: State paths the plugin reads from the environment (paths.py, dashboard/db.py):
#: redirected into the run dir, never a default that can live outside it.
_XDG_SUBS = ("config", "cache", "data", "state")
_STATE_KEYS = (
    "ZEROFACTORY_DB",
    "ZEROFACTORY_LOCK_PATH",
    "ZEROFACTORY_SCANNER_STATE",
    "ZEROFACTORY_WORKSPACES_DIR",
)
_IDENTITY_KEYS = (
    "HERMES_PROFILE",
    "HERMES_KANBAN_TASK",
    "ZEROFACTORY_WORKER_EXECUTION_ID",
    "HERMES_WEB_DIST",
    "HERMES_ENABLE_PROJECT_PLUGINS",
    "ZEROFACTORY_WORKER_GROUP_TOKEN",
)


def _scrubbed_env(run_dir: Path) -> dict[str, str]:
    """Child env: identity dropped; HOME/XDG/tmp and the plugin state paths
    (``ZEROFACTORY_LOCK_PATH``/`_SCANNER_STATE`/`_WORKSPACES_DIR`) inside it."""
    env = os.environ.copy()
    for key in (*_IDENTITY_KEYS, *_STATE_KEYS):
        env.pop(key, None)
    state = run_dir / "state"
    for sub in ("home", "state", "tmp", *(f"xdg/{name}" for name in _XDG_SUBS)):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(run_dir / "home")
    env["TMPDIR"] = str(run_dir / "tmp")
    for name in _XDG_SUBS:
        env[f"XDG_{name.upper()}_HOME"] = str(run_dir / "xdg" / name)
    env["ZEROFACTORY_LOCK_PATH"] = str(state / "lock")
    env["ZEROFACTORY_SCANNER_STATE"] = str(state / "scanner-state.json")
    env["ZEROFACTORY_WORKSPACES_DIR"] = str(state / "workspaces")
    # Host children import the plugin tree under test; bytecode writes would
    # litter it with __pycache__ dirs.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _child_listens_on(port: int, process: subprocess.Popen) -> bool:
    """True when the child itself owns a LISTEN socket on ``port``: a bind
    race must not let another process answer; its fd table holds it."""
    try:
        fd_dir = Path(f"/proc/{process.pid}/fd")
        # A transient fd can vanish between listdir and readlink; skip it.
        links = []
        for name in os.listdir(fd_dir):
            try:
                links.append(os.readlink(fd_dir / name))
            except OSError:
                continue
        rows = Path("/proc/net/tcp").read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return False
    inodes: set[str] = set()
    for row in rows:
        fields = row.split()
        try:
            listening = (
                int(fields[1].rsplit(":", 1)[1], 16) == port and fields[3] == "0A"
            )
        except (IndexError, ValueError):
            continue
        if listening:
            inodes.add(fields[9])
    return any(link[8:-1] in inodes for link in links if link.startswith("socket:["))


def wait_for_http(
    url: str,
    process: subprocess.Popen,
    deadline_s: float,
    log_path: Path,
    host_name: str,
    port: int,
) -> None:
    """Poll until ``url`` answers 2xx/3xx and the listener is the child's."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise DriverStartError(
                f"{host_name} host process exited early (code {process.returncode}); log tail:\n{_tail(log_path)}"
            )
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 400:
                    # A vanished fd must not fail a live child; a bind race never resolves.
                    if _child_listens_on(port, process) or _child_listens_on(
                        port, process
                    ):
                        return
                    raise DriverStartError(
                        f"{host_name}: port {port} is not served by the host process (bind race or stale listener); log tail:\n{_tail(log_path)}"
                    )
        except OSError:
            pass
        time.sleep(0.5)
    raise DriverStartError(
        f"host did not become ready within {deadline_s:.0f}s; log tail:\n{_tail(log_path)}"
    )


def _tail(log_path: Path, lines: int = 25) -> str:
    try:
        return "\n".join(
            log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        )
    except OSError:
        return "(log unavailable)"


class LegacyDriver:
    """A real ``hermes dashboard`` process for the throwaway home, with the
    plugin linked from a worktree mirror inside the run dir."""

    name = "legacy"

    def available(self) -> str | None:
        if shutil.which("hermes") is None:
            return "the `hermes` executable is not on PATH"
        return None

    def start(self, runtime: HostRuntime) -> HostHandle:
        hermes = shutil.which("hermes")
        assert hermes is not None  # available() checked
        home = runtime.hermes_home
        # The `hermes` launcher execs `python -I` (implying -E): no env var
        # stops bytecode, so its plugin imports run from a byte-identical
        # mirror inside the run dir — writes vanish with it.
        mirror = home.parent / "plugin-mirror"
        ignore = shutil.ignore_patterns(".git", "node_modules", "__pycache__", "*.pyc")
        shutil.copytree(runtime.repo_root, mirror, ignore=ignore, symlinks=True)
        (home / "plugins").mkdir(parents=True, exist_ok=True)
        link = home / "plugins" / "zerofactory"
        if not link.exists():
            link.symlink_to(mirror)
        (home / "config.yaml").write_text(
            # dashboard.sessions=legacy is mandatory: the default relays
            # sessions through a gateway child, which the contract forbids.
            "plugins:\n  enabled:\n    - zerofactory\ndashboard:\n  sessions: legacy\n",
            encoding="utf-8",
        )
        token = secrets.token_urlsafe(32)
        env = _scrubbed_env(runtime.run_dir)
        env["HERMES_HOME"] = str(home)
        env["HERMES_DASHBOARD_SESSION_TOKEN"] = token
        env["ZEROFACTORY_DB"] = str(runtime.db_path)
        env["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
        # Sandbox the host lock, record and orphan-reap ladder.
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
            # Mandatory: without it Hermes routes the launch into the ONE
            # machine-level dashboard server (real HERMES_HOME) instead.
            "--isolated",
        ]
        process = runtime.spawn(
            argv,
            env=env,
            # cwd on the mirror: the launcher puts it on sys.path, so even
            # a cwd-relative import never reads the worktree.
            cwd=str(mirror),
            log_path=log_path,
        )
        base = f"http://127.0.0.1:{runtime.port}"
        wait_for_http(
            f"{base}/dashboard-plugins/zerofactory/dist/index.js",
            process,
            deadline_s=150,
            log_path=log_path,
            host_name=self.name,
            port=runtime.port,
        )
        return HostHandle(
            name=self.name,
            base_url=f"{base}/zerofactory",
            api_base=base,
            api_token=token,
            process=process,
        )

    def stop(self, handle: HostHandle) -> None:
        _terminate(handle.process)


class StandaloneDriver:
    """``python -m dashboard.standalone`` from the worktree under test."""

    name = "standalone"

    def available(self) -> str | None:
        return None

    def start(self, runtime: HostRuntime) -> HostHandle:
        env = _scrubbed_env(runtime.run_dir)
        env["HERMES_HOME"] = str(runtime.hermes_home)
        env["ZEROFACTORY_DB"] = str(runtime.db_path)
        env["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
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
        wait_for_http(
            base,
            process,
            deadline_s=60,
            log_path=log_path,
            host_name=self.name,
            port=runtime.port,
        )
        return HostHandle(
            name=self.name,
            base_url=f"{base}/",
            api_base=base,
            api_token=None,
            process=process,
        )

    def stop(self, handle: HostHandle) -> None:
        _terminate(handle.process)


class WebappDriver:
    """Declared placeholder; "not available" until zf-jz-0d980a57 lands."""

    name = "webapp"

    def available(self) -> str | None:
        return (
            "not available: the Webapp host driver task (zf-jz-0d980a57) has not landed"
        )

    def start(self, runtime: HostRuntime) -> HostHandle:
        raise DriverUnavailable(self.available() or "not available")

    def stop(self, handle: HostHandle) -> None:
        return None


HOST_DRIVERS: dict[str, type] = {
    LegacyDriver.name: LegacyDriver,
    StandaloneDriver.name: StandaloneDriver,
    WebappDriver.name: WebappDriver,
}


def driver_for(name: str):
    """Instantiate a driver by name (main() validates names pre-spawn)."""
    return HOST_DRIVERS[name]()


def _signal_group(pid: int, number: int) -> None:
    """Signal a spawned child's process group, ignoring an already-dead one."""
    try:
        os.killpg(pid, number)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate(process: subprocess.Popen | None) -> None:
    """Terminate a harness child and its whole process group: children
    spawn with ``start_new_session=True`` so the group signal reaches
    grandchildren; it goes out unconditionally — skipping it once the
    leader exited would leave exactly those grandchildren alive."""
    if process is None:
        return
    _signal_group(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _signal_group(process.pid, signal.SIGKILL)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def api_request_json(
    base_url: str,
    path: str,
    *,
    token: str | None = None,
) -> tuple[int, dict]:
    """Direct API read used by scenarios that assert server-side state."""
    headers = {}
    if token:
        headers["X-Hermes-Session-Token"] = token
    request = urllib.request.Request(base_url.rstrip("/") + path, headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read().decode() or "{}")
