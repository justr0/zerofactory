"""Parity run orchestration: guards, isolation, hosts, scenarios, teardown.

The runner refuses unsafe runs before any process starts (guards), starts
each selected host on a free loopback port against the throwaway home and
database, runs the shared scenario set per host in Chromium, and tears every
process and the temporary directory down — including on SIGINT/SIGTERM.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tests.e2e.parity import fixtures
from tests.e2e.parity.guards import (
    GuardRefused,
    RunRefused,
    allocate_free_port,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
    resolve_default_home,
)
from tests.e2e.parity.hosts import (
    DriverStartError,
    DriverUnavailable,
    HostHandle,
    HostRuntime,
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

REPO_ROOT = Path(__file__).resolve().parents[3]

#: Environment problems refuse the whole run instead of failing host cells.
RUN_REFUSAL_EXIT = 2


def _live_factory_db() -> Path:
    """The live factory database path this environment would resolve to."""
    from paths import get_zerofactory_db_path

    return Path(get_zerofactory_db_path()).expanduser().resolve()


def _find_chromium() -> str:
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found
    raise RunRefused(
        "Chromium was not found; install it (e.g. /usr/bin/chromium) — the "
        "parity harness runs browser scenarios, it never skips them."
    )


def _require_playwright():
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError as exc:
        raise RunRefused(
            "Playwright is not installed in this environment. Run the harness "
            "with the documented uv command (see tests/e2e/parity/README.md)."
        ) from exc
    return sync_playwright, expect


class _ProcessTracker:
    """Every harness child process, terminated on exit — including SIGINT."""

    def __init__(self, logs_dir: Path) -> None:
        self.processes: list[subprocess.Popen] = []
        self.logs_dir = logs_dir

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
            pass
    # SIGINT keeps its default KeyboardInterrupt: the finally blocks in
    # run_parity() run the teardown on either exception path.


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    json_path: Path | None = None,
    keep_temp: bool = False,
) -> int:
    """Run the matrix and return the process exit code."""
    _install_signal_teardown()
    sync_playwright, expect = _require_playwright()
    chromium = _find_chromium()

    run_dir = Path(tempfile.mkdtemp(prefix="zf-parity-"))
    report_path = json_path or (run_dir / "parity-matrix.json")
    tracker = _ProcessTracker(run_dir / "logs")
    (run_dir / "logs").mkdir(parents=True)
    started: list[tuple[object, HostHandle]] = []
    unavailable: dict[str, str] = {}
    failed: dict[str, str] = {}
    cell_errors: dict[str, dict[str, str]] = {}
    contexts: dict[str, object] = {}
    try:
        # Guards run before anything spawns: no process exists yet here.
        home = guard_hermes_home(run_dir / "home", resolve_default_home())
        home.mkdir()
        db_path = guard_database_path(run_dir / "board.db", _live_factory_db())
        ports = {name: guard_port_free(allocate_free_port()) for name in host_names}

        fixtures.seed_database(db_path)
        worker_state: dict = {}

        def refresh_worker() -> None:
            """Replace the fake worker and re-track the stop-scenario task."""
            old = worker_state.get("worker")
            if old is not None:
                fixtures.kill_fake_worker(old)
            fresh = fixtures.spawn_fake_worker(
                db_path,
                home,
                execution_id=f"zf-parity-{int(time.time())}",
            )
            tracker.processes.append(fresh.process)
            fixtures.track_running_task(db_path, fresh)
            worker_state["worker"] = fresh

        refresh_worker()

        runtime_by_host = {
            name: HostRuntime(
                name=name,
                port=ports[name],
                db_path=db_path,
                hermes_home=home,
                repo_root=REPO_ROOT,
                spawn=tracker.spawn,
                logs_dir=run_dir / "logs",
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

        browser = (
            sync_playwright()
            .start()
            .chromium.launch(executable_path=chromium, headless=True)
        )
        try:
            expect.set_options(timeout=15_000)
            from tests.e2e.parity.scenarios import (
                SCENARIOS,
                ScenarioContext,
                ScenarioUnsupported,
            )

            for driver, handle in started:
                page = browser.new_page()
                contexts[handle.name] = ScenarioContext(
                    host=handle.name,
                    base_url=handle.base_url,
                    api_base=handle.api_base,
                    page=page,
                    expect=expect,
                    db_path=db_path,
                    api_token=handle.api_token,
                    worker_state=worker_state,
                    refresh_worker=refresh_worker,
                )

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
                    message = f"{type(exc).__name__}: {exc}"[:500]
                    cell_errors.setdefault(host, {})[scenario] = message
                    return FAIL

            matrix = build_matrix(host_names, scenario_names, run_cell)
            matrix.errors = cell_errors
        finally:
            browser.close()

        notes = {}
        for name in host_names:
            handle = next((h for _, h in started if h.name == name), None)
            if handle is not None:
                notes[name] = handle.base_url
            elif name in failed:
                notes[name] = f"FAILED TO START — {failed[name]}"
            else:
                notes[name] = unavailable.get(name, "")
        table = format_matrix(matrix)
        report = {
            "hosts": host_names,
            "scenarios": scenario_names,
            "required_hosts": required_hosts,
            "cells": matrix.cells,
            "errors": matrix.errors,
            "host_notes": notes,
            "run_dir": str(run_dir),
        }
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(table)
        print()
        for name in host_names:
            note = notes.get(name)
            if note:
                print(f"{name}: {note}")
        if not keep_temp and json_path is None:
            # The default report lives inside the run directory, which is
            # removed below: emit the JSON document itself so the default
            # invocation still delivers the machine-readable matrix without
            # writing outside the temporary directory.
            print("JSON report: (inside the removed run directory; JSON follows)")
            print("--- parity matrix JSON ---")
            print(json.dumps(report, indent=2))
        else:
            print(f"JSON report: {report_path}")
            if keep_temp:
                print(f"(run directory {run_dir} is retained (--keep))")
            else:
                print(
                    f"(run directory {run_dir} is removed on exit; the JSON "
                    "report above survives; pass --keep to retain it)"
                )
        return matrix.exit_code(required_hosts)
    finally:
        for driver, handle in started:
            try:
                driver.stop(handle)
            except Exception:  # noqa: BLE001 - teardown never raises
                pass
        tracker.terminate_all()
        if not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    import argparse

    from tests.e2e.parity.hosts import HOST_DRIVERS
    from tests.e2e.parity.scenarios import SCENARIOS

    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.parity",
        description=(
            "Run the named ZeroFactory board scenarios against each dashboard "
            "host and print the parity matrix (scenario x host)."
        ),
    )
    parser.add_argument(
        "--hosts",
        default="legacy,standalone",
        help="comma-separated host drivers (available: "
        + ", ".join(sorted(HOST_DRIVERS))
        + ")",
    )
    parser.add_argument(
        "--scenarios",
        default=None,
        help="comma-separated scenario subset (default: every named scenario)",
    )
    parser.add_argument(
        "--required",
        default="legacy,standalone",
        help="comma-separated hosts whose failure exits non-zero",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="write the JSON matrix report to this path (default: inside the run directory)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the throwaway home, database and logs for debugging",
    )
    args = parser.parse_args(argv)

    host_names = [name.strip() for name in args.hosts.split(",") if name.strip()]
    unknown_hosts = [name for name in host_names if name not in HOST_DRIVERS]
    if unknown_hosts:
        print(
            f"Unknown host(s): {', '.join(unknown_hosts)}; "
            f"available: {', '.join(sorted(HOST_DRIVERS))}",
            file=sys.stderr,
        )
        return RUN_REFUSAL_EXIT
    scenario_names = (
        [name.strip() for name in args.scenarios.split(",") if name.strip()]
        if args.scenarios
        else list(SCENARIOS)
    )
    missing = [name for name in scenario_names if name not in SCENARIOS]
    if missing:
        print(
            f"Unknown scenario(s): {', '.join(missing)}; "
            f"available: {', '.join(SCENARIOS)}",
            file=sys.stderr,
        )
        return RUN_REFUSAL_EXIT
    required_hosts = [name.strip() for name in args.required.split(",") if name.strip()]

    try:
        return run_parity(
            host_names,
            scenario_names,
            required_hosts,
            json_path=Path(args.json_path) if args.json_path else None,
            keep_temp=args.keep,
        )
    except (GuardRefused, RunRefused) as exc:
        print(f"Parity run refused: {exc}", file=sys.stderr)
        return RUN_REFUSAL_EXIT
