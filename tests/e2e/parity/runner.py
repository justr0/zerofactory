"""Parity run orchestration: guards, isolation, hosts, scenarios, teardown."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from tests.e2e.parity import fixtures
from tests.e2e.parity.guards import (
    GuardRefused,
    RunRefused,
    allocate_free_port,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
    guard_report_path,
    native_hermes_root,
    resolve_default_home,
)
from tests.e2e.parity.hosts import (
    DriverStartError,
    DriverUnavailable,
    HostHandle,
    HostRuntime,
    _signal_group,
    _terminate,
    driver_for,
)
from tests.e2e.parity.matrix import (
    FAIL,
    PASS,
    UNSUPPORTED,
    build_matrix,
    format_matrix,
)
from tests.e2e.parity.scenarios import (
    SCENARIOS,
    ScenarioContext,
    ScenarioUnsupported,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

#: Environment problems refuse the whole run instead of failing host cells.
RUN_REFUSAL_EXIT = 2


def _live_factory_db() -> Path:
    """The live factory database path this environment would resolve to."""
    from paths import get_zerofactory_db_path

    return Path(get_zerofactory_db_path()).expanduser().resolve()


def _make_run_dir(bases: list[Path] | None = None) -> Path:
    """Create the run dir, never below the native Hermes root (no base = refuse)."""
    native = native_hermes_root()
    if bases is None:
        bases = [Path(tempfile.gettempdir()), Path("/tmp")]
    for base in bases:
        resolved = Path(base).expanduser().resolve()
        if not resolved.is_relative_to(native):
            return Path(tempfile.mkdtemp(prefix="zf-parity-", dir=str(resolved)))
    raise RunRefused(
        f"Refusing to run: no candidate temp directory lies outside the native Hermes root ({native}); the throwaway home would resolve to the real Hermes home. Point TMPDIR outside ~/.hermes."
    )


def _require_tooling():
    """The Playwright API and a Chromium executable, or refuse the run."""
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError as exc:
        raise RunRefused(
            "Playwright is not installed; see tests/e2e/parity/README.md."
        ) from exc
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return sync_playwright, expect, found
    raise RunRefused(
        "Chromium was not found (e.g. /usr/bin/chromium); the harness never skips browser scenarios."
    )


def _run_dir_straggler_pids(run_dir: Path) -> list[int]:
    """PIDs of stray processes still attached to the run dir (environ, cwd,
    exe) — the legacy host can detach helpers into fresh process groups."""
    pid = os.getpid()
    marker = str(run_dir).encode()
    matches: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == pid:
            continue
        try:
            if marker in (entry / "environ").read_bytes():
                matches.append(int(entry.name))
                continue
        except OSError:
            pass
        for attr in ("cwd", "exe"):
            try:
                if marker in os.readlink(entry / attr).encode():
                    matches.append(int(entry.name))
                    break
            except OSError:
                continue
    return matches


def _gateway_blamed_hosts(
    run_dir: Path, started: list[tuple[object, "HostHandle"]]
) -> list[str]:
    """Started hosts owning a run-dir ``gateway run`` process (by ppid);
    an unattributable gateway fails closed on every started host."""
    marker = str(run_dir).encode()
    host_of_pid = {h.process.pid: h.name for _, h in started if h.process is not None}
    blamed: set[str] = set()
    found = False
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if marker not in (entry / "environ").read_bytes():
                continue
            if b"gateway" not in (entry / "cmdline").read_bytes().split(b"\0"):
                continue
            stat = (entry / "stat").read_text(encoding="utf-8")
            ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        found = True
        if ppid in host_of_pid:
            blamed.add(host_of_pid[ppid])
    if found and not blamed:
        blamed = {handle.name for _, handle in started}
    return sorted(blamed)


def _reap_run_dir_processes(run_dir: Path) -> list[int]:
    """One bounded TERM -> KILL pass over run-dir-attached processes:
    detached helpers escape the hosts' group signal, so already-signalled
    pids stay in the scan and escalate; own-group pids are skipped (the
    group signal would hit us). Survivors are returned as a failure."""

    def strays() -> list[int]:
        found = []
        for pid in _run_dir_straggler_pids(run_dir):
            try:
                if os.getpgid(pid) != os.getpgrp():
                    found.append(pid)
            except OSError:
                continue
        return found

    signalled: dict[int, int] = {}
    deadline = time.monotonic() + 15.0
    while True:
        stragglers = strays()
        if not stragglers:
            return []
        for pid in stragglers:
            number = (
                signal.SIGKILL
                if signalled.get(pid) == signal.SIGTERM
                else signal.SIGTERM
            )
            _signal_group(pid, number)
            signalled[pid] = number
        if time.monotonic() >= deadline:
            return strays()
        time.sleep(0.5)


class _ProcessTracker:
    """Every harness child process, terminated on exit — including SIGINT."""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []

    def spawn(
        self, argv: list[str], *, env: dict, cwd: str, log_path: Path
    ) -> subprocess.Popen:
        assert_permitted_command(argv)
        with open(log_path, "wb") as log:
            process = subprocess.Popen(
                argv,
                env=env,
                cwd=cwd,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        self.processes.append(process)
        return process

    def terminate_all(self) -> None:
        for process in self.processes:
            _terminate(process)


def _install_signal_teardown() -> None:
    def _raise_exit(signum, _frame):  # noqa: ANN001 - signal handler signature
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(signum, _raise_exit)
        except (OSError, ValueError):
            pass  # SIGINT keeps its KeyboardInterrupt default: finally runs teardown


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    json_path: Path | None = None,
    keep_temp: bool = False,
) -> int:
    """Run the matrix and return the process exit code."""
    # No bytecode outside the run dir: this process + scrubbed-env children.
    sys.dont_write_bytecode = True
    _install_signal_teardown()
    sync_playwright, expect, chromium = _require_tooling()

    run_dir = _make_run_dir()
    report_path = json_path or (run_dir / "parity-matrix.json")
    tracker = _ProcessTracker()
    (run_dir / "logs").mkdir(parents=True)
    exit_code = RUN_REFUSAL_EXIT
    survivors: list[int] = []
    started: list[tuple[object, HostHandle]] = []
    unavailable: dict[str, str] = {}
    failed: dict[str, str] = {}
    cell_errors: dict[str, dict[str, str]] = {}
    contexts: dict[str, object] = {}
    try:
        live_db = _live_factory_db()
        home = guard_hermes_home(run_dir / "home", resolve_default_home())
        home.mkdir()
        db_path = guard_database_path(run_dir / "board.db", live_db)
        if json_path is not None:
            guard_report_path(json_path, live_db)
        ports = {name: guard_port_free(allocate_free_port()) for name in host_names}

        fixtures.seed_database(db_path)
        worker_state: dict = {}

        def refresh_worker() -> None:
            old = worker_state.get("worker")
            if old is not None:
                fixtures.kill_fake_worker(old)
            fresh = fixtures.spawn_fake_worker(
                db_path, home, execution_id=f"zf-parity-{int(time.time())}"
            )
            tracker.processes.append(fresh.process)
            fixtures.track_running_task(db_path, fresh)
            worker_state["worker"] = fresh

        refresh_worker()

        runtime_by_host = {
            name: HostRuntime(
                ports[name], db_path, home, REPO_ROOT, tracker.spawn, run_dir
            )
            for name in host_names
        }
        for name in host_names:
            driver = driver_for(name)
            reason = driver.available()
            if reason:
                unavailable[name] = reason
                continue
            try:
                handle = driver.start(runtime_by_host[name])
            except DriverUnavailable as exc:
                unavailable[name] = str(exc)
                continue
            except (
                DriverStartError,
                GuardRefused,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                failed[name] = f"host failed to start: {exc}"
                continue
            started.append((driver, handle))
        # Isolation contract: no gateway (dashboard.sessions=legacy must hold).
        for name in _gateway_blamed_hosts(run_dir, started):
            failed[name] = (
                "spawned a gateway process (dashboard.sessions must be legacy)"
            )

        # Browser temp paths must land in the run dir too.
        (run_dir / "tmp").mkdir(parents=True, exist_ok=True)
        os.environ["TMPDIR"] = str(run_dir / "tmp")

        def run_cell(host: str, scenario: str) -> str:
            if host in failed:
                return FAIL
            if host in unavailable or host not in contexts:
                return UNSUPPORTED
            context = contexts[host]
            try:
                SCENARIOS[scenario](context)
                return PASS
            except Exception as exc:  # noqa: BLE001 - the cell records it
                if isinstance(exc, ScenarioUnsupported):
                    return UNSUPPORTED
                cell_errors.setdefault(host, {})[scenario] = (
                    f"{type(exc).__name__}: {exc}"[:500]
                )
                return FAIL

        if started:
            # Context manager: the driver stops even when the launch raises.
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=chromium, headless=True)
                try:
                    expect.set_options(timeout=15_000)
                    for _, handle in started:
                        page = browser.new_page()
                        contexts[handle.name] = ScenarioContext(
                            handle.name,
                            handle.base_url,
                            page,
                            expect,
                            db_path,
                            handle.api_token,
                            worker_state,
                            refresh_worker,
                            handle.api_base,
                        )
                    matrix = build_matrix(host_names, scenario_names, run_cell)
                finally:
                    browser.close()
        else:
            matrix = build_matrix(host_names, scenario_names, run_cell)
        matrix.errors = cell_errors

        notes = {}
        for name in host_names:
            if name in failed:
                notes[name] = f"FAILED — {failed[name]}"
            else:
                handle = next((h for _, h in started if h.name == name), None)
                notes[name] = handle.base_url if handle else unavailable.get(name, "")
        table = format_matrix(matrix)
        report = {
            "hosts": host_names,
            "scenarios": scenario_names,
            "required_hosts": required_hosts,
            "cells": matrix.cells,
            "errors": matrix.errors,
            "host_notes": notes,
        }
        report_json = json.dumps(report, indent=2)
        report_path.write_text(report_json, encoding="utf-8")
        print(table)
        print()
        for name in host_names:
            if notes.get(name):
                print(f"{name}: {notes[name]}")
        if not keep_temp and json_path is None:
            # The report lives inside the removed run dir: emit the JSON too.
            print("--- parity matrix JSON ---")
            print(report_json)
        else:
            print(f"JSON report: {report_path}")
        exit_code = matrix.exit_code(required_hosts)
    finally:
        # Mask teardown signals: a second interrupt mid-teardown would leak
        # the hosts, helpers and run directory.
        masked: dict[int, Any] = {}
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                masked[signum] = signal.getsignal(signum)
                signal.signal(signum, signal.SIG_IGN)
            except (OSError, ValueError):
                masked.pop(signum, None)
        try:
            for driver, handle in started:
                try:
                    driver.stop(handle)
                except Exception:  # noqa: BLE001 - teardown never raises
                    pass
            tracker.terminate_all()
            # Cleanup is separate from retention: --keep still reaps.
            survivors = _reap_run_dir_processes(run_dir)
            if survivors:
                print(
                    f"cleanup failed: {len(survivors)} harness process(es) still attached to {run_dir}: {survivors}",
                    file=sys.stderr,
                )
            if not keep_temp:
                shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            for signum, handler in masked.items():
                try:
                    signal.signal(signum, handler)
                except (OSError, ValueError):
                    pass
    if survivors:
        return 1
    return exit_code


def main(argv: list[str] | None = None) -> int:
    import argparse

    from tests.e2e.parity.hosts import HOST_DRIVERS
    from tests.e2e.parity.scenarios import SCENARIOS

    def refuse(message: str) -> int:
        print(message, file=sys.stderr)
        return RUN_REFUSAL_EXIT

    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.parity",
        description="Run the parity matrix: named board scenarios on each dashboard host.",
        epilog=(
            "Documented invocation (pins mirror the precommit test stack):\n"
            "  uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 --with uvicorn==0.40.0 --with playwright \\\n"
            '  python -B -m tests.e2e.parity --hosts legacy,standalone --json "$PWD/parity-matrix.json"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--hosts",
        default="legacy,standalone",
        help="comma-separated host drivers (available: "
        + ", ".join(sorted(HOST_DRIVERS))
        + ")",
    )
    parser.add_argument(
        "--scenarios", default=None, help="comma-separated subset (default: all)"
    )
    parser.add_argument(
        "--required",
        default="legacy,standalone",
        help="hosts that must pass every cell (any non-pass or missing cell exits non-zero)",
    )
    parser.add_argument(
        "--json",
        default=None,
        help="JSON report path (never overwrites an existing file)",
    )
    parser.add_argument("--keep", action="store_true", help="keep throwaway state")
    args = parser.parse_args(argv)

    host_names = [name.strip() for name in args.hosts.split(",") if name.strip()]
    unknown = [name for name in host_names if name not in HOST_DRIVERS]
    if unknown:
        return refuse(
            f"Unknown host(s): {', '.join(unknown)}; available: {', '.join(sorted(HOST_DRIVERS))}"
        )
    scenario_names = (
        [name.strip() for name in args.scenarios.split(",") if name.strip()]
        if args.scenarios
        else list(SCENARIOS)
    )
    missing = [name for name in scenario_names if name not in SCENARIOS]
    if missing:
        return refuse(
            f"Unknown scenario(s): {', '.join(missing)}; available: {', '.join(SCENARIOS)}"
        )
    required_hosts = [name.strip() for name in args.required.split(",") if name.strip()]
    if not host_names or not scenario_names or not required_hosts:
        return refuse(
            "an empty --hosts/--scenarios/--required selection runs nothing; "
            "name at least one of each."
        )
    absent = [name for name in required_hosts if name not in host_names]
    if absent:
        print(
            f"Required host(s) not in --hosts: {', '.join(absent)}; they fail the exit code without ever running.",
            file=sys.stderr,
        )

    try:
        return run_parity(
            host_names,
            scenario_names,
            required_hosts,
            json_path=Path(args.json) if args.json else None,
            keep_temp=args.keep,
        )
    except (GuardRefused, RunRefused) as exc:
        print(f"Parity run refused: {exc}", file=sys.stderr)
        return RUN_REFUSAL_EXIT
