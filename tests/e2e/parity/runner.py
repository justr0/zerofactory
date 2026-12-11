"""Parity run orchestration: guards, isolation, hosts, scenarios, teardown."""

from __future__ import annotations

import ctypes
import json
import os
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
    native_hermes_root,
    resolve_default_home,
)
from tests.e2e.parity.hosts import (
    DriverUnavailable,
    HostHandle,
    HostRuntime,
    _apply_scrub,
    driver_for,
)
from tests.e2e.parity.matrix import (
    FAIL,
    PASS,
    UNSUPPORTED,
    build_matrix,
    format_matrix,
)
from tests.e2e.parity.scenarios import SCENARIOS, ScenarioContext, ScenarioUnsupported

REPO_ROOT = Path(__file__).resolve().parents[3]

RUN_REFUSAL_EXIT = 2


def _live_factory_db() -> Path:
    """The live factory database path this environment would resolve to."""
    from paths import get_zerofactory_db_path

    return Path(get_zerofactory_db_path()).expanduser().resolve()


def _make_run_dir(real_home: Path, bases: list[Path] | None = None) -> Path:
    """Create the run dir in the first temp base outside both homes; bases are
    env candidates checked before any mkdir (never ``tempfile.gettempdir()``)."""
    native = native_hermes_root()
    if bases is None:
        bases = []
        tmps = [os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")]
        for raw in (*tmps, "/tmp"):
            if raw and (resolved := Path(raw).expanduser().resolve()) not in bases:
                bases.append(resolved)
    for base in bases:
        resolved = Path(base).expanduser().resolve()
        if resolved.is_relative_to(native) or resolved.is_relative_to(real_home):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="zf-parity-", dir=str(resolved)))
        except OSError:
            continue  # missing or unwritable base: the next candidate decides
    raise RunRefused(
        f"Refusing to run: no temp dir lies outside the native Hermes root "
        f"({native}) and the configured home ({real_home}); point TMPDIR outside both."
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
        if found := shutil.which(candidate):
            return sync_playwright, expect, found
    raise RunRefused(
        "Chromium was not found (e.g. /usr/bin/chromium); the harness never skips browser scenarios."
    )


def _set_child_subreaper(enable: bool) -> None:
    """Linux child subreaper: a descendant that outlives its parent reparents
    to this process, so teardown owns every helper however it detaches."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, int(enable), 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise RunRefused("this harness needs Linux prctl(PR_SET_CHILD_SUBREAPER)")


def _owned_pids(root_pid: int) -> list[int]:
    """Live non-zombie descendants of ``root_pid`` by PPid-chain descent."""
    parents: dict[int, tuple[int, str]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == root_pid:
            continue
        try:
            raw = (entry / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fields: dict[str, str] = {}
        for row in raw.splitlines():
            key, _, value = row.partition(":")
            if key in ("State", "PPid"):
                fields[key] = value.strip()
        try:
            ppid = int(fields["PPid"].split()[0])
            parents[int(entry.name)] = (ppid, fields.get("State", ""))
        except (KeyError, IndexError, ValueError):
            continue
    owned: list[int] = []
    for pid, (ppid, state) in parents.items():
        if state.startswith("Z"):
            continue
        cursor, seen = ppid, {pid}
        while cursor and cursor not in seen:
            if cursor == root_pid:
                owned.append(pid)
                break
            seen.add(cursor)
            parent = parents.get(cursor)
            cursor = parent[0] if parent else 0
    return owned


def _reap_owned_processes(deadline_s: float = 15.0) -> list[int]:
    """One bounded TERM -> KILL pass over owned descendants; already-signalled
    pids stay in the scan and escalate, and survivors fail the run."""
    me = os.getpid()
    signalled: dict[int, int] = {}
    deadline = time.monotonic() + deadline_s
    while True:
        stragglers = _owned_pids(me)
        if not stragglers:
            return []
        for pid in stragglers:
            was_term = signalled.get(pid) == signal.SIGTERM
            number = signal.SIGKILL if was_term else signal.SIGTERM
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None
            if pgid == os.getpgrp():
                try:
                    # Own group: a group signal would hit us; signal the pid.
                    os.kill(pid, number)
                except OSError:
                    pass
            elif pgid is not None:
                try:
                    # Its real group: killpg(pid) would miss a non-leader.
                    os.killpg(pgid, number)
                except OSError:
                    pass
            signalled[pid] = number
        if time.monotonic() >= deadline:
            return _owned_pids(me)
        time.sleep(0.5)


class _GatewayEvidence:
    """Durable gateway evidence: the throwaway home's spawn ledger records
    ``purpose: gateway`` even after exit; the baseline is the launch boundary."""

    def __init__(self, home: Path) -> None:
        self.path = home / "spawn-ledger.json"
        self.sightings: set[tuple] = self._entries()

    def _entries(self) -> set[tuple]:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return set()
        if not isinstance(rows, list):
            return set()
        return {
            (row.get("pid"), row.get("create_time"), row.get("registered_at"))
            for row in rows
            if isinstance(row, dict) and row.get("purpose") == "gateway"
        }

    def sample_new(self) -> bool:
        """True on a newly evidenced gateway start, which is remembered."""
        fresh = self._entries() - self.sightings
        self.sightings.update(fresh)
        return bool(fresh)


def _gateway_blamed_hosts(started_names: list[str]) -> set[str]:
    """The ledger lives in the legacy home; fail closed on every started host."""
    if "legacy" in started_names:
        return {"legacy"}
    return set(started_names)


class _ProcessTracker:
    """Spawns harness children through the command allowlist (descent owns them)."""

    def spawn(
        self, argv: list[str], *, env: dict, cwd: str, log_path: Path
    ) -> subprocess.Popen:
        assert_permitted_command(argv)
        with open(log_path, "wb") as log:
            return subprocess.Popen(
                argv,
                env=env,
                cwd=cwd,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )


def _install_signal_teardown() -> None:
    def _raise_exit(signum, _frame):  # noqa: ANN001 - signal handler signature
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _raise_exit)
    # SIGINT keeps its KeyboardInterrupt default: finally runs teardown.


def _run_cell(
    host: str,
    scenario: str,
    contexts: dict[str, object],
    failed: dict[str, str],
    unavailable: dict[str, str],
    cell_errors: dict[str, dict[str, str]],
    evidence: _GatewayEvidence,
) -> str:
    """One matrix cell: the verdict, recording failures; samples gateway evidence."""
    if host in failed:
        return FAIL
    if host in unavailable or host not in contexts:
        return UNSUPPORTED
    try:
        SCENARIOS[scenario](contexts[host])
        return PASS
    except Exception as exc:  # noqa: BLE001 - the cell records it
        if isinstance(exc, ScenarioUnsupported):
            return UNSUPPORTED
        cell_errors.setdefault(host, {})[scenario] = f"{type(exc).__name__}: {exc}"[
            :500
        ]
        return FAIL
    finally:
        evidence.sample_new()


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool = False,
) -> int:
    """Run the matrix and return the process exit code."""
    sys.dont_write_bytecode = True
    _install_signal_teardown()
    sync_playwright, expect, chromium = _require_tooling()
    real_home = resolve_default_home()
    run_dir: Path | None = None
    evidence: _GatewayEvidence | None = None
    survivors: list[int] = []
    started: list[tuple[object, HostHandle]] = []
    unavailable, failed, cell_errors, contexts = {}, {}, {}, {}
    try:
        # Descendant ownership for teardown, enabled before the first spawn.
        _set_child_subreaper(True)
        run_dir = _make_run_dir(real_home)
        tracker = _ProcessTracker()
        (run_dir / "logs").mkdir(parents=True)
        home = guard_hermes_home(run_dir / "home", real_home)
        db_path = guard_database_path(run_dir / "board.db", _live_factory_db())
        evidence = _GatewayEvidence(home)
        ports = {name: guard_port_free(allocate_free_port()) for name in host_names}

        # Scrubbed in place: children (worker, Playwright driver, Chromium) inherit.
        _apply_scrub(os.environ, run_dir)

        fixtures.seed_database(db_path)
        worker_state: dict = {}

        def refresh_worker() -> None:
            if (old := worker_state.get("worker")) is not None:
                fixtures.kill_fake_worker(old)
            exec_id = f"zf-parity-{time.time_ns()}"
            fresh = fixtures.spawn_fake_worker(db_path, home, execution_id=exec_id)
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
            except (RuntimeError, OSError) as exc:  # spawn/mirror failures too
                failed[name] = f"host failed to start: {exc}"
                continue
            started.append((driver, handle))

        def run_cell(host: str, scenario: str) -> str:
            return _run_cell(
                host, scenario, contexts, failed, unavailable, cell_errors, evidence
            )

        if started:
            # Context manager: the driver stops even when the launch raises.
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=chromium, headless=True)
                try:
                    expect.set_options(timeout=15_000)
                    for _, handle in started:
                        contexts[handle.name] = ScenarioContext(
                            handle.name,
                            handle.base_url,
                            browser.new_page(),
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
        # Durable ledger evidence covers the whole host lifetime through teardown.
        evidence.sample_new()
        if evidence.sightings:
            for name in sorted(_gateway_blamed_hosts([h.name for _, h in started])):
                failed[name] = "spawned a gateway process (dashboard.sessions=legacy)"
                for scenario in scenario_names:
                    matrix.cells[name][scenario] = FAIL
                    cell_errors.setdefault(name, {})[scenario] = failed[name]

        notes = {**unavailable, **{n: f"FAILED — {failed[n]}" for n in failed}}
        table = format_matrix(matrix)
        report = {"cells": matrix.cells, "errors": matrix.errors, "host_notes": notes}
        report_json = json.dumps(report, indent=2)
        report_path = run_dir / "parity-matrix.json"
        report_path.write_text(report_json, encoding="utf-8")
        print(table)
        print()
        for name in host_names:
            if notes.get(name):
                print(f"{name}: {notes[name]}")
        if keep_temp:
            print(f"JSON report: {report_path}")
        else:
            print("--- parity matrix JSON ---\n" + report_json)
        exit_code = matrix.exit_code(required_hosts)
    finally:
        # Mask teardown signals: a second interrupt mid-teardown would leak children.
        masked = {
            s: signal.getsignal(s)
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        for s in masked:
            signal.signal(s, signal.SIG_IGN)
        try:
            survivors = _reap_owned_processes()
            if survivors:
                print(
                    f"cleanup failed: {len(survivors)} harness-owned process(es) still alive: {survivors}",
                    file=sys.stderr,
                )
            if evidence is not None and evidence.sample_new():
                print(
                    "cleanup failed: a gateway start was evidenced in the throwaway home during teardown",
                    file=sys.stderr,
                )
                survivors = survivors or [-1]
            if run_dir is not None and not keep_temp:
                shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            _set_child_subreaper(False)
            for signum, handler in masked.items():
                signal.signal(signum, handler)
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
            "  python -B -m tests.e2e.parity --hosts legacy,standalone"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--hosts",
        default="legacy,standalone",
        help="host drivers (available: " + ", ".join(sorted(HOST_DRIVERS)) + ")",
    )
    parser.add_argument("--scenarios", default=None, help="subset (default: all)")
    parser.add_argument(
        "--required",
        default="legacy,standalone",
        help="hosts that must pass every cell (any non-pass or missing cell exits non-zero)",
    )
    parser.add_argument("--keep", action="store_true", help="keep throwaway state")
    args = parser.parse_args(argv)

    host_names = [name.strip() for name in args.hosts.split(",") if name.strip()]
    unknown = [name for name in host_names if name not in HOST_DRIVERS]
    if unknown:
        return refuse(
            f"Unknown host(s) {unknown}; available: {', '.join(sorted(HOST_DRIVERS))}"
        )
    # Omitted (--scenarios absent) means all; any given value must be non-empty.
    scenario_names = (
        list(SCENARIOS)
        if args.scenarios is None
        else [name.strip() for name in args.scenarios.split(",") if name.strip()]
    )
    missing = [name for name in scenario_names if name not in SCENARIOS]
    if missing:
        return refuse(
            f"Unknown scenario(s) {missing}; available: {', '.join(SCENARIOS)}"
        )
    required_hosts = [name.strip() for name in args.required.split(",") if name.strip()]
    if not host_names or not scenario_names or not required_hosts:
        return refuse(
            "an empty --hosts/--scenarios/--required selection runs nothing; "
            "name at least one of each."
        )
    if absent := [name for name in required_hosts if name not in host_names]:
        print(
            f"Required host(s) not in --hosts: {', '.join(absent)}; they fail the exit code without ever running.",
            file=sys.stderr,
        )

    try:
        return run_parity(
            host_names, scenario_names, required_hosts, keep_temp=args.keep
        )
    except (GuardRefused, RunRefused) as exc:
        print(f"Parity run refused: {exc}", file=sys.stderr)
        return RUN_REFUSAL_EXIT
