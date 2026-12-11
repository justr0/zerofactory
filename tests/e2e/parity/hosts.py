"""Host drivers for the parity harness.

Each driver starts one board host on a free loopback port against the
throwaway home and database, waits for readiness and reports its base URL.
Adding a host means adding a driver class to ``HOST_DRIVERS``. Processes
only spawn through the runner's guarded spawner, which refuses forbidden
commands (``.guards``) and tracks every child for teardown.
"""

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
    logs_dir: Path


@dataclass
class HostHandle:
    """What the runner and scenarios need once the host is up."""

    name: str
    base_url: str
    #: Server root the REST API mounts under; base_url may carry a SPA prefix.
    api_base: str = ""
    api_token: str | None = None
    process: subprocess.Popen | None = None


def _scrubbed_env() -> dict[str, str]:
    """Drop worker/profile identity and path redirects that must not leak."""
    env = os.environ.copy()
    for key in (
        "HERMES_PROFILE",
        "HERMES_KANBAN_TASK",
        "ZEROFACTORY_WORKER_EXECUTION_ID",
        "ZEROFACTORY_DB",
        "ZEROFACTORY_LOCK_PATH",
        "HERMES_WEB_DIST",
        "HERMES_ENABLE_PROJECT_PLUGINS",
        "ZEROFACTORY_WORKER_GROUP_TOKEN",
    ):
        env.pop(key, None)
    # Host children import the plugin tree under test; bytecode writes would
    # litter it with __pycache__ dirs.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def wait_for_http(
    url: str,
    process: subprocess.Popen,
    deadline_s: float,
    log_path: Path,
    host_name: str,
) -> None:
    """Poll until ``url`` answers 2xx/3xx, or fail with the host log tail."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise DriverStartError(
                f"{host_name} host process exited early (code {process.returncode}); log tail:\n{_tail(log_path)}"
            )
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 400:
                    return
        except OSError:  # URLError and TimeoutError are OSError subclasses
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
    plugin linked from a byte-identical worktree mirror and the page token
    passed through its shell environment.
    """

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
        # can stop its bytecode writes. Its plugin imports therefore run from
        # a byte-identical mirror inside the run dir — writes vanish with it.
        mirror = home.parent / "plugin-mirror"
        ignore = shutil.ignore_patterns(".git", "node_modules", "__pycache__", "*.pyc")
        shutil.copytree(runtime.repo_root, mirror, ignore=ignore, symlinks=True)
        (home / "plugins").mkdir(parents=True, exist_ok=True)
        link = home / "plugins" / "zerofactory"
        if not link.exists():
            link.symlink_to(mirror)
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - zerofactory\n", encoding="utf-8"
        )
        token = secrets.token_urlsafe(32)
        env = _scrubbed_env()
        env["HERMES_HOME"] = str(home)
        env["HERMES_DASHBOARD_SESSION_TOKEN"] = token
        env["ZEROFACTORY_DB"] = str(runtime.db_path)
        env["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
        # Sandbox the host rendezvous away from the machine's real
        # dashboard server (lock, record, orphan-reap ladder).
        env["HERMES_GATEWAY_LOCK_DIR"] = str(home / "gateway-locks")
        log_path = runtime.logs_dir / "legacy.log"
        argv = [
            hermes,
            "dashboard",
            "--host",
            "127.0.0.1",
            "--port",
            str(runtime.port),
            "--skip-build",
            "--no-open",
            # Mandatory: without it Hermes routes a named-profile launch into
            # the ONE machine-level dashboard server (HERMES_HOME pinned to
            # the real root) instead of this throwaway-home server.
            "--isolated",
        ]
        process = runtime.spawn(
            argv,
            env=env,
            # cwd on the mirror: the launcher puts the cwd on sys.path
            # (`python -I -c ...` keeps an empty-string entry), so even a
            # cwd-relative import never reads the worktree.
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
        env = _scrubbed_env()
        env["HERMES_HOME"] = str(runtime.hermes_home)
        env["ZEROFACTORY_DB"] = str(runtime.db_path)
        env["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
        log_path = runtime.logs_dir / "standalone.log"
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
            base, process, deadline_s=60, log_path=log_path, host_name=self.name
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
    """Declared placeholder; "not available" until the Webapp driver task
    (zf-jz-0d980a57) lands.
    """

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
    try:
        return HOST_DRIVERS[name]()
    except KeyError as exc:
        raise KeyError(
            f"unknown host {name!r}; known hosts: {', '.join(sorted(HOST_DRIVERS))}"
        ) from exc


def _signal_group(pid: int, number: int) -> None:
    """Signal a spawned child's process group, ignoring an already-dead one."""
    try:
        os.killpg(pid, number)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate(process: subprocess.Popen | None) -> None:
    """Terminate a harness child and its whole process group.

    Children spawn with ``start_new_session=True`` (each is its own group
    leader), so the group signal also reaches grandchildren; it goes out
    unconditionally, because skipping it once the leader exited would leave
    exactly those grandchildren alive.
    """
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
