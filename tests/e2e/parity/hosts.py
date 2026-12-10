"""Host drivers for the parity harness.

Each driver starts one ZeroFactory board host on a pre-allocated free
loopback port against the throwaway Hermes home and board database, waits
for readiness and reports its browser base URL. Adding a host means adding a
driver class to ``HOST_DRIVERS`` — no existing driver or scenario changes.

Processes are only ever spawned through the runner's guarded spawner, which
refuses the forbidden commands (:mod:`.guards`) and tracks every child so
teardown terminates them, including on SIGINT.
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
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


class DriverUnavailable(RuntimeError):
    """The host is declared but its driver cannot run yet."""


class DriverStartError(RuntimeError):
    """The host process failed to become ready."""


@dataclass
class HostRuntime:
    """Everything a driver needs; owned by the runner."""

    name: str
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
    #: Server root the plugin REST API is mounted under
    # (``/api/plugins/zerofactory``); the SPA route in ``base_url`` is not
    # part of it on hosts that serve the board below a path prefix.
    api_base: str = ""
    api_token: str | None = None
    process: subprocess.Popen | None = None
    metadata: dict = field(default_factory=dict)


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
    return env


def wait_for_http(
    url: str, process: subprocess.Popen, deadline_s: float, log_path: Path
) -> None:
    """Poll until ``url`` answers 2xx/3xx, or fail with the host log tail."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise DriverStartError(
                f"{log_path.parent.parent.name} host process exited early "
                f"(code {process.returncode}); log tail:\n{_tail(log_path)}"
            )
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 400:
                    return
        except (urllib.error.URLError, OSError, TimeoutError):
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
    """A real ``hermes dashboard`` process for the throwaway home.

    The plugin is made available by linking the worktree plugin into the
    throwaway home's ``plugins/`` directory and enabling it in that home's
    ``config.yaml``; the page token is minted by the harness and handed to the
    process through its shell environment (``HERMES_DASHBOARD_SESSION_TOKEN``).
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
        (home / "plugins").mkdir(parents=True, exist_ok=True)
        link = home / "plugins" / "zerofactory"
        if not link.exists():
            link.symlink_to(runtime.repo_root)
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - zerofactory\n", encoding="utf-8"
        )
        token = secrets.token_urlsafe(32)
        env = _scrubbed_env()
        env.update(
            {
                "HERMES_HOME": str(home),
                "HERMES_DASHBOARD_SESSION_TOKEN": token,
                "ZEROFACTORY_DB": str(runtime.db_path),
                "ZEROFACTORY_DISABLE_DISPATCHER": "1",
            }
        )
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
            "--isolated",
        ]
        process = runtime.spawn(
            argv,
            env=env,
            cwd=str(runtime.repo_root),
            log_path=log_path,
        )
        base = f"http://127.0.0.1:{runtime.port}"
        wait_for_http(
            f"{base}/dashboard-plugins/zerofactory/dist/index.js",
            process,
            deadline_s=150,
            log_path=log_path,
        )
        return HostHandle(
            name=self.name,
            base_url=f"{base}/zerofactory",
            api_base=base,
            api_token=token,
            process=process,
            metadata={"log_path": str(log_path)},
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
        env.update(
            {
                "HERMES_HOME": str(runtime.hermes_home),
                "ZEROFACTORY_DB": str(runtime.db_path),
                "ZEROFACTORY_DISABLE_DISPATCHER": "1",
            }
        )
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
        wait_for_http(base, process, deadline_s=60, log_path=log_path)
        return HostHandle(
            name=self.name,
            base_url=f"{base}/",
            api_base=base,
            api_token=None,
            process=process,
            metadata={"log_path": str(log_path)},
        )

    def stop(self, handle: HostHandle) -> None:
        _terminate(handle.process)


class WebappDriver:
    """Declared placeholder; reports "not available" until its task lands.

    Implementing this driver is the separate Webapp host driver task
    (zf-jz-0d980a57); this stub only reserves the interface so the matrix can
    already render the column.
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


def _terminate(process: subprocess.Popen | None) -> None:
    """Terminate a harness child and its whole process group.

    Every harness child is spawned with ``start_new_session=True`` (the child
    is its own session and group leader), so the group signal also reaches any
    grandchild the host spawned — nothing survives teardown.
    """
    if process is None or process.poll() is not None:
        return

    def _signal_group(number: int) -> bool:
        try:
            os.killpg(process.pid, number)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    if not _signal_group(signal.SIGTERM):
        try:
            process.terminate()
        except (ProcessLookupError, OSError):
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if not _signal_group(signal.SIGKILL):
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def api_request_json(
    base_url: str,
    path: str,
    *,
    token: str | None = None,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    """Direct API read used by scenarios that assert server-side state."""
    headers = {}
    if token:
        headers["X-Hermes-Session-Token"] = token
    data = json.dumps(payload).encode() if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base_url.rstrip("/") + path, data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read().decode() or "{}")
