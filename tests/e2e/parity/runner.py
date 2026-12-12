from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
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
    MatrixResult,
    build_matrix,
    format_matrix,
)
from tests.e2e.parity.scenarios import SCENARIOS, ScenarioContext, ScenarioUnsupported

REPO_ROOT = Path(__file__).resolve().parents[3]

RUN_REFUSAL_EXIT = 2


def _live_factory_db() -> Path:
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


_LIBC = ctypes.CDLL(None, use_errno=True)


def _set_child_subreaper(enable: bool) -> None:
    if _LIBC.prctl(36, int(enable), 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise RunRefused("this harness needs Linux prctl(PR_SET_CHILD_SUBREAPER)")


def _owned_pids(root_pid: int) -> list[int]:
    parents: dict[int, tuple[int, str]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == root_pid:
            continue
        try:
            raw = (entry / "status").read_text(encoding="utf-8", errors="replace")
            fields = {}
            for row in raw.splitlines():
                key, _, value = row.partition(":")
                if key in ("State", "PPid"):
                    fields[key] = value.strip()
            ppid = int(fields["PPid"].split()[0])
            parents[int(entry.name)] = (ppid, fields.get("State", ""))
        except (OSError, KeyError, IndexError, ValueError):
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


def _owned_handles(root_pid: int) -> list[tuple[int, int]]:
    """Open stable handles, then confirm each PID is still a descendant."""
    handles = []
    for pid in _owned_pids(root_pid):
        try:
            handles.append((pid, os.pidfd_open(pid)))
        except OSError:
            pass
    still_owned = set(_owned_pids(root_pid))
    kept = [(pid, fd) for pid, fd in handles if pid in still_owned]
    for pid, fd in handles:
        if pid not in still_owned:
            os.close(fd)
    return kept


def _reap_owned_processes(
    deadline_s: float = 15.0, root_pid: int | None = None
) -> list[int]:
    me = root_pid or os.getpid()
    signalled: dict[int, int] = {}
    deadline = time.monotonic() + deadline_s
    while True:
        handles = _owned_handles(me)
        if not handles:
            return _owned_pids(me)
        for pid, fd in handles:
            prior = signalled.get(pid)
            if prior != signal.SIGKILL:
                number = signal.SIGKILL if prior == signal.SIGTERM else signal.SIGTERM
                try:
                    signal.pidfd_send_signal(fd, number)
                except OSError:
                    pass
                signalled[pid] = number
            os.close(fd)
        if time.monotonic() >= deadline:
            return _owned_pids(me)
        time.sleep(0.5)


class _GatewayEvidence:
    def __init__(self) -> None:
        self.sightings: set[tuple] = set()
        self._descendants: set[int] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None

    def start(self, root_pid: int) -> None:
        try:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 11)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            sock.bind((os.getpid(), 1))
            payload = struct.pack("=IIIIHHI", 1, 1, 0, 0, 4, 0, 1)
            sock.send(
                struct.pack("=IHHII", 16 + len(payload), 3, 0, os.getpid(), os.getpid())
                + payload
            )
            sock.settimeout(0.1)
        except OSError as exc:
            raise RunRefused(f"process-start monitoring unavailable: {exc}") from exc
        self._socket = sock
        self._descendants.add(root_pid)
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        assert self._socket is not None
        while True:
            try:
                packet = self._socket.recv(65536)
            except TimeoutError:
                if self._stop.is_set():
                    return
                continue
            except OSError:
                if not self._stop.is_set():
                    self.sightings.add(("event-monitor-error",))
                return
            if len(packet) < 68:
                continue
            what = struct.unpack_from("=I", packet, 36)[0]
            if what == 1:  # PROC_EVENT_FORK
                _, parent, _, child = struct.unpack_from("=IIII", packet, 52)
                if parent in self._descendants:
                    self._descendants.add(child)
            elif what == 2:  # PROC_EVENT_EXEC
                _, tgid = struct.unpack_from("=II", packet, 52)
                if tgid in self._descendants:
                    try:
                        argv = Path(f"/proc/{tgid}/cmdline").read_bytes().split(b"\0")
                    except OSError:
                        argv = []
                    if b"gateway" in argv:
                        self.sightings.add(("exec", tgid, argv[0]))
            elif what == 0x80000000:
                pid, tgid, _, _ = struct.unpack_from("=IIII", packet, 52)
                if pid == tgid:
                    self._descendants.discard(tgid)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                self.sightings.add(("event-monitor-error",))
                if self._socket is not None:
                    self._socket.close()
                self._thread.join(timeout=1)


class _ProcessTracker:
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
) -> str:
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


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool = False,
) -> int:
    sys.dont_write_bytecode = True
    _install_signal_teardown()
    sync_playwright, expect, chromium = _require_tooling()
    real_home = resolve_default_home()
    run_dir: Path | None = None
    evidence: _GatewayEvidence | None = None
    survivors: list[int] = []
    started: list[tuple[object, HostHandle]] = []
    unavailable, failed, cell_errors, contexts = {}, {}, {}, {}
    matrix: MatrixResult | None = None
    try:
        _set_child_subreaper(True)
        run_dir = _make_run_dir(real_home)
        tracker = _ProcessTracker()
        (run_dir / "logs").mkdir(parents=True)
        home = guard_hermes_home(run_dir / "home", real_home)
        db_path = guard_database_path(run_dir / "board.db", _live_factory_db())
        evidence = _GatewayEvidence()
        ports = {name: guard_port_free(allocate_free_port()) for name in host_names}

        # Scrubbed in place: children (worker, Playwright driver, Chromium) inherit.
        _apply_scrub(os.environ, run_dir)

        # Subscribe before any child process starts.
        evidence.start(os.getpid())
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
            return _run_cell(host, scenario, contexts, failed, unavailable, cell_errors)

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
    finally:
        # Mask teardown signals: a second interrupt mid-teardown would leak children.
        teardown_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        masked = {s: signal.getsignal(s) for s in teardown_signals}
        for s in masked:
            signal.signal(s, signal.SIG_IGN)
        try:
            survivors = _reap_owned_processes()
            if evidence is not None:
                evidence.stop()
            # Merge launch evidence before writing or rendering any result.
            if evidence is not None and matrix is not None and evidence.sightings:
                for name in {h.name for _, h in started}:
                    failed[name] = "gateway spawned; dashboard.sessions=legacy"
                    for scenario in scenario_names:
                        matrix.cells[name][scenario] = FAIL
                        cell_errors.setdefault(name, {})[scenario] = failed[name]
        finally:
            _set_child_subreaper(False)
            for signum, handler in masked.items():
                signal.signal(signum, handler)
        if matrix is None and run_dir is not None and not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)
    # Do not publish cells if cleanup could not prove ownership is gone.
    if survivors:
        print(
            f"cleanup failed: {len(survivors)} survivor(s): {survivors}",
            file=sys.stderr,
        )
        if run_dir is not None and not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)
        return 1
    assert matrix is not None and run_dir is not None
    notes = {**unavailable, **{n: f"FAILED — {failed[n]}" for n in failed}}
    report = {"cells": matrix.cells, "errors": matrix.errors, "host_notes": notes}
    report_json = json.dumps(report, indent=2)
    report_path = run_dir / "parity-matrix.json"
    try:
        report_path.write_text(report_json, encoding="utf-8")
        print(format_matrix(matrix))
        print()
        for name in host_names:
            if notes.get(name):
                print(f"{name}: {notes[name]}")
        if survivors:
            print(
                f"cleanup failed: {len(survivors)} survivor(s): {survivors}",
                file=sys.stderr,
            )
        if keep_temp:
            print(f"JSON report: {report_path}")
        else:
            print("--- parity matrix JSON ---\n" + report_json)
        return 1 if survivors else matrix.exit_code(required_hosts)
    finally:
        if not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)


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
