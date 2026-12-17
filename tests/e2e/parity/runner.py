from __future__ import annotations

import ctypes
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
from pathlib import Path

from tests.e2e.parity import fixtures
from tests.e2e.parity.guards import (
    GuardRefused,
    RunRefused,
    allocate_free_ports,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
    native_hermes_root,
    resolve_default_home,
)
from tests.e2e.parity.hosts import (
    HOST_DRIVERS,
    DriverUnavailable,
    HostHandle,
    HostRuntime,
    OwnershipLost,
    _apply_scrub,
    _listener_identity,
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
from tests.e2e.parity.scenarios import (
    PROFILE_SCOPE,
    SCENARIOS,
    ScenarioContext,
    ScenarioUnsupported,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

RUN_REFUSAL_EXIT = 2


def _live_factory_db() -> Path:
    from paths import get_zerofactory_db_path

    return Path(get_zerofactory_db_path()).expanduser().resolve()


def _make_run_dir(real_home: Path, bases: list[Path] | None = None) -> Path:
    native = native_hermes_root()
    if bases is None:
        tmps = [os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")]
        bases = [Path(raw).expanduser().resolve() for raw in (*tmps, "/tmp") if raw]
    for base in bases:
        resolved = Path(base).expanduser().resolve()
        if any(
            resolved.is_relative_to(path) for path in (native, real_home, REPO_ROOT)
        ):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="zf-parity-", dir=str(resolved)))
        except OSError:
            continue  # missing or unwritable base: the next candidate decides
    raise RunRefused(
        "no safe temp dir outside Hermes homes and the checkout; set TMPDIR"
    )


def _require_tooling():
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError as exc:
        raise RunRefused("Playwright missing; see tests/e2e/parity/README.md") from exc
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        if found := shutil.which(candidate):
            return sync_playwright, expect, found
    raise RunRefused("Chromium not found; browser scenarios cannot be skipped")


_LIBC = ctypes.CDLL(None, use_errno=True)


def _set_child_subreaper(enable: bool) -> None:
    if _LIBC.prctl(36, int(enable), 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise RunRefused("this harness needs Linux prctl(PR_SET_CHILD_SUBREAPER)")


def _owned_pids(root_pid: int) -> list[int]:
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with suppress(OSError, IndexError, ValueError):
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                parents[int(entry.name)] = int(fields[1])
    owned = {root_pid}
    while more := {p for p, pp in parents.items() if pp in owned} - owned:
        owned.update(more)
    return sorted(owned - {root_pid})


@contextmanager
def _owned_handles(root_pid: int):
    handles = {}
    try:
        for pid in _owned_pids(root_pid):
            with suppress(OSError):
                handles[pid] = os.pidfd_open(pid)
        owned = set(_owned_pids(root_pid))
        yield {pid: fd for pid, fd in handles.items() if pid in owned}
    finally:
        for fd in handles.values():
            os.close(fd)


def _signal_owned(root_pid: int, signum: int) -> None:
    with _owned_handles(root_pid) as handles:
        for fd in handles.values():
            with suppress(OSError):
                signal.pidfd_send_signal(fd, signum)


def _live_owned_pids(root_pid: int) -> list[int]:
    with _owned_handles(root_pid) as handles:
        live = set(_owned_pids(root_pid)) - handles.keys()
        for pid, fd in handles.items():
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if not poller.poll(0):
                live.add(pid)
    return sorted(live)


def _children_gone() -> bool:
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid == 0:
            return False


def _reap_owned_processes(deadline_s: float = 15.0) -> list[int]:
    me = os.getpid()
    live = []
    for signum, timeout in ((signal.SIGTERM, deadline_s), (signal.SIGKILL, 5)):
        deadline, send = time.monotonic() + timeout, True
        while True:
            try:
                if send:
                    _signal_owned(me, signum)
                    send = signum == signal.SIGKILL
                if not (live := _live_owned_pids(me)) and _children_gone():
                    return []
            except OSError:
                pass  # retry a failed /proc scan within the same reaper deadline
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    return live or [me]


_LIBC.ptrace.restype = ctypes.c_long
_LIBC.ptrace.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p)


def _ptrace(request: int, pid: int, data=0) -> None:
    pointer = data if not isinstance(data, int) else ctypes.c_void_p(data)
    ctypes.set_errno(0)
    if _LIBC.ptrace(request, pid, None, pointer) == -1 and ctypes.get_errno():
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _trace_exec() -> int:
    record_path, pid_path, *argv = sys.argv[1:]
    fd = os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def record(row):
        os.write(fd, json.dumps(row, separators=(",", ":")).encode() + bytes((10,)))

    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)
    child = os.fork()
    if child == 0:
        try:
            _ptrace(0, 0)
            os.kill(os.getpid(), signal.SIGSTOP)
            os.execvpe(argv[0], argv, os.environ)
        except BaseException:
            os._exit(127)
    _, status = os.waitpid(child, 0)
    if not os.WIFSTOPPED(status):
        record({"event": "complete", "lost": True})
        return 1
    options = 0x2 | 0x4 | 0x8 | 0x10 | 0x40 | 0x100000
    _ptrace(0x4200, child, options)
    _, starttime = _listener_identity(child)
    Path(pid_path).write_text(f"{child} {starttime}", encoding="ascii")
    _ptrace(7, child)
    tracees, newborn = {child}, set()
    root_code, lost = 1, []
    while tracees:
        try:
            pid, status = os.waitpid(-1, 0x40000000)
        except InterruptedError:
            continue
        except ChildProcessError:
            if any(Path(f"/proc/{pid}").exists() for pid in tracees):
                lost.append(("waitpid-echild", tuple(sorted(tracees))))
            break
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            tracees.discard(pid)
            if pid == child:
                code = os.waitstatus_to_exitcode(status)
                root_code = 128 - code if code < 0 else code
            continue
        if not os.WIFSTOPPED(status):
            continue
        stopped, event = os.WSTOPSIG(status), status >> 16
        if event == 4:
            old_tid = ctypes.c_ulong()
            _ptrace(0x4201, pid, ctypes.byref(old_tid))
            tracees.discard(old_tid.value)
            tracees.add(pid)
            try:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes().split(bytes((0,)))
                args = [os.fsdecode(item) for item in raw if item] or None
            except OSError:
                args = None
            record({"event": "exec", "pid": pid, "old": old_tid.value, "argv": args})
            lost.append(("exec-argv-missing", pid)) if args is None else None
        elif event in (1, 2, 3):
            message = ctypes.c_ulong()
            try:
                _ptrace(0x4201, pid, ctypes.byref(message))
                tracees.add(message.value)
                newborn.add(message.value)
            except OSError as exc:
                lost.append(("fork-clone-message", pid, event, exc.errno))
        deliver = 0 if event or stopped == signal.SIGTRAP else stopped
        if stopped == signal.SIGSTOP and pid in newborn:
            newborn.discard(pid)
            deliver = 0
        try:
            _ptrace(7, pid, deliver)
        except OSError as exc:
            try:
                state = tuple(
                    row.split()[1]
                    for row in Path(f"/proc/{pid}/status").read_text().splitlines()
                    if row.startswith(("Tgid:", "TracerPid:", "State:"))
                )
            except OSError:
                state = None
            shutdown_stop = stopping and stopped in (signal.SIGTERM, signal.SIGSTOP)
            owned_stop = state is not None and state[2] == str(os.getpid())
            # An already-zombie task at PTRACE_EVENT_EXIT can no longer exec.
            known_stop = owned_stop and (
                shutdown_stop or state[0] in "RSD" or (event, state[0]) == (6, "Z")
            )
            if not isinstance(exc, ProcessLookupError) or not known_stop:
                lost.append(("cont", pid, event, stopped, exc.errno, state, stopping))
    record({"event": "complete", "lost": bool(lost), "losses": lost})
    os.fsync(fd)
    os.close(fd)
    return root_code


def _gateway_evidence_failed(path: Path) -> bool:
    try:
        rows = [json.loads(line) for line in path.read_text().splitlines()]
    except (OSError, ValueError):
        return True
    if not rows or not all(isinstance(row, dict) for row in rows):
        return True
    if rows[-1].get("event") != "complete" or rows[-1].get("lost"):
        return True
    executions = [row for row in rows if row.get("event") == "exec"]
    return not executions or any(
        not isinstance(row.get("argv"), list) or "gateway" in row["argv"]
        for row in executions
    )


class _ProcessTracker:
    def spawn(
        self,
        argv: list[str],
        *,
        env: dict,
        cwd: str,
        log_path: Path,
        exec_record: Path | None = None,
    ) -> subprocess.Popen:
        assert_permitted_command(argv)
        command = argv
        pid_path = None
        if exec_record is not None:
            exec_record.touch(mode=0o600, exist_ok=False)
            pid_path = exec_record.with_suffix(".pid")
            code = f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); from tests.e2e.parity.runner import _trace_exec; raise SystemExit(_trace_exec())"
            records = [str(exec_record), str(pid_path)]
            command = [sys.executable, "-B", "-c", code, *records, *argv]
        with open(log_path, "wb") as log:
            process = subprocess.Popen(
                command,
                env=env,
                cwd=cwd,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        if pid_path is not None:
            setattr(process, "_parity_listener_pid_file", pid_path)
        return process


def _run_parity_supervised(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool,
    startup_mask: set[int],
    output,
) -> int:
    stopping = False
    cancelled = 0

    def cancel(signum, _frame):
        nonlocal stopping, cancelled
        cancelled = cancelled or 128 + signum
        if not stopping:
            stopping = True
            raise SystemExit(cancelled)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    sys.dont_write_bytecode = True
    sync_playwright, expect, chromium = _require_tooling()
    real_home = resolve_default_home()
    run_dir: Path | None = None
    exec_log: Path | None = None
    safety_failures: dict[str, str] = {}
    survivors: list[int] = []
    supervising = False
    started: list[HostHandle] = []
    unavailable, failed, cell_errors, contexts = {}, {}, {}, {}
    matrix: MatrixResult | None = None
    try:
        run_dir = _make_run_dir(real_home)
        signal.pthread_sigmask(signal.SIG_SETMASK, startup_mask)
        tracker = _ProcessTracker()
        (run_dir / "logs").mkdir(parents=True)
        home = guard_hermes_home(run_dir / "home", real_home)
        db_path = guard_database_path(run_dir / "board.db", _live_factory_db())
        exec_log = run_dir / "legacy-execs.jsonl"
        ports = dict(
            zip(
                host_names,
                map(guard_port_free, allocate_free_ports(len(host_names))),
                strict=True,
            )
        )
        # Construction only validates launch inputs in the caller environment.
        # Workers and hosts must not start until after scrub and supervision.
        drivers = [(name, driver_for(name)) for name in host_names]
        _apply_scrub(os.environ, run_dir)
        _set_child_subreaper(True)
        supervising = True
        fixtures.seed_database(db_path)
        worker_state: dict = {}

        def refresh_worker() -> None:
            exec_id = f"zf-parity-{time.time_ns()}"
            fresh = fixtures.spawn_fake_worker(db_path, home, execution_id=exec_id)
            fixtures.track_running_task(db_path, fresh)
            worker_state["worker"] = fresh

        refresh_worker()

        def run_cell(host: str, scenario: str) -> str:
            if host in failed:
                return FAIL
            if host not in contexts:
                return UNSUPPORTED
            try:
                SCENARIOS[scenario](contexts[host])
                return PASS
            except ScenarioUnsupported as exc:
                cell_errors.setdefault(host, {})[scenario] = str(exc)
                return UNSUPPORTED
            except Exception as exc:  # noqa: BLE001 - the cell records it
                message = f"{type(exc).__name__}: {exc}"
                cell_errors.setdefault(host, {})[scenario] = message[:500]
                return FAIL

        for name, driver in drivers:
            reason = driver.available()
            if reason:
                unavailable[name] = reason
                continue
            record = exec_log if name == "legacy" else None
            spawn = partial(tracker.spawn, exec_record=record)
            runtime = HostRuntime(ports[name], db_path, home, REPO_ROOT, spawn, run_dir)
            try:
                started.append(driver.start(runtime))
            except DriverUnavailable as exc:
                unavailable[name] = str(exc)
            except OwnershipLost as exc:
                safety_failures[name] = failed[name] = str(exc)
            except (RuntimeError, OSError) as exc:
                failed[name] = f"host failed to start: {exc}"

        with ExitStack() as traffic:
            if started:
                pw = sync_playwright().start()
                browser = pw.chromium.launch(executable_path=chromium, headless=True)
                expect.set_options(timeout=15_000)
                for handle in started:
                    with ExitStack() as host_traffic:
                        try:
                            page = handle.open_page(browser, host_traffic)
                        except OwnershipLost as exc:
                            safety_failures[handle.name] = failed[handle.name] = str(
                                exc
                            )
                            continue
                        except Exception as exc:  # noqa: BLE001 - host setup boundary
                            failed[handle.name] = f"browser setup failed: {exc}"
                            continue
                        traffic.enter_context(host_traffic.pop_all())
                    contexts[handle.name] = ScenarioContext(
                        handle.name,
                        handle.base_url,
                        page,
                        expect,
                        db_path,
                        worker_state,
                        refresh_worker,
                        profile=handle.profile,
                    )
            result = build_matrix(
                host_names,
                scenario_names,
                run_cell,
                scenario_hosts={PROFILE_SCOPE: {"webapp"}},
            )
            if PROFILE_SCOPE in scenario_names:
                for host in host_names:
                    if PROFILE_SCOPE not in result.rows_for(host):
                        cell_errors.setdefault(host, {})[PROFILE_SCOPE] = (
                            "profile-scope runs on the webapp host only"
                        )
            # Playwright shutdown RPCs are unbounded; the reaper owns the processes.
        matrix = result
    finally:
        try:
            try:
                stopping = True
            finally:
                if supervising:
                    survivors = _reap_owned_processes()
            for handle in started:
                if handle.traffic_failed:
                    safety_failures.setdefault(
                        handle.name, "browser connection ownership lost"
                    )
            if (
                exec_log is not None
                and exec_log.exists()
                and _gateway_evidence_failed(exec_log)
            ):
                safety_failures.setdefault(
                    "legacy", "gateway started or legacy exec evidence was unavailable"
                )
            for host, message in safety_failures.items():
                failed[host] = message
                if matrix is not None:
                    for scenario in matrix.rows_for(host):
                        matrix.cells[host][scenario] = FAIL
                        cell_errors.setdefault(host, {})[scenario] = message
            if survivors:
                message = f"cleanup failed: {len(survivors)} survivor(s): {survivors}"
                print(message, file=sys.stderr)
        finally:
            if run_dir is not None and not keep_temp:
                shutil.rmtree(run_dir)
    if cancelled or survivors:
        return cancelled or 1
    notes = {**unavailable, **{n: f"FAILED — {failed[n]}" for n in failed}}
    report = dict(cells=matrix.cells, errors=cell_errors, host_notes=notes)
    report_json = json.dumps(report, indent=2)
    if keep_temp:
        report_path = run_dir / "parity-matrix.json"
        print(json.dumps((str(report_path), report_json)), file=output)
        footer = f"JSON report: {report_path}"
    else:
        footer = "--- parity matrix JSON ---\n" + report_json
    print(format_matrix(matrix), "", sep="\n", file=output)
    for name in host_names:
        if notes.get(name):
            print(f"{name}: {notes[name]}", file=output)
    print(footer, file=output, flush=True)
    return cancelled or int(bool(safety_failures)) or matrix.exit_code(required_hosts)


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool = False,
) -> int:
    if not hasattr(os, "memfd_create"):
        raise RunRefused("the parity harness requires Linux process supervision")
    fd = os.memfd_create("zf-parity-report")
    with os.fdopen(fd, "w+", encoding="utf-8") as output:
        blocked = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        sys.stdout.flush()
        sys.stderr.flush()
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
        try:
            pid = os.fork()
        except OSError as exc:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            raise RunRefused(f"could not start isolated supervisor: {exc}") from exc
        if pid == 0:
            code = 1
            try:
                selection = host_names, scenario_names, required_hosts, keep_temp
                code = _run_parity_supervised(*selection, old_mask, output)
            except (GuardRefused, RunRefused) as exc:
                print(f"Parity run refused: {exc}", file=sys.stderr)
                code = RUN_REFUSAL_EXIT
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
            except BaseException:
                traceback.print_exc()
            finally:
                try:
                    sys.stderr.flush()
                finally:
                    os._exit(code)

        handlers = {signum: signal.getsignal(signum) for signum in blocked}
        cancelled = 0

        def forward(signum, _frame):
            nonlocal cancelled
            cancelled = cancelled or 128 + signum
            if pid is not None:
                with suppress(ProcessLookupError):
                    os.kill(pid, signum)

        try:
            for signum in blocked:
                signal.signal(signum, forward)
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
            child, pid = pid, None  # stop forwarding before the pid can be reused
            _, status = os.waitpid(child, 0)
            output.seek(0)
            retained = output.readline() if keep_temp else ""
            text = output.read()
            code = os.waitstatus_to_exitcode(status)
            verdict = cancelled or (128 - code if code < 0 else code)  # commit cutoff
            if verdict < 128:
                if retained:
                    path, report_json = json.loads(retained)
                    try:
                        Path(path).write_text(report_json, encoding="utf-8")
                    except OSError as exc:
                        print(f"Writing JSON report {path}: {exc}", file=sys.stderr)
                        return 1
                print(text, end="", flush=True)
            return verdict
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def main(argv: list[str] | None = None) -> int:
    import argparse

    def refuse(message: str) -> int:
        print(message, file=sys.stderr)
        return RUN_REFUSAL_EXIT

    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.parity",
        description="Run the parity matrix: named board scenarios on each dashboard host.",
        epilog="Documented invocation (pins mirror the precommit test stack):\n  uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 --with uvicorn==0.40.0 --with playwright \\\n  python -B -m tests.e2e.parity --hosts legacy,standalone",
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
        help="hosts that must pass every applicable cell and run at least one",
    )
    parser.add_argument("--keep", action="store_true", help="keep throwaway state")
    args = parser.parse_args(argv)

    def split(values):
        return list(filter(None, map(str.strip, values.split(","))))

    host_names = split(args.hosts)
    if unknown := [name for name in host_names if name not in HOST_DRIVERS]:
        return refuse(f"Unknown host(s): {unknown}")
    if args.scenarios is None:
        scenario_names = [
            name
            for name in SCENARIOS
            if name != PROFILE_SCOPE or "webapp" in host_names
        ]
    else:
        scenario_names = split(args.scenarios)
    if missing := [name for name in scenario_names if name not in SCENARIOS]:
        return refuse(f"Unknown scenario(s): {missing}")
    required_hosts = split(args.required)
    if not host_names or not scenario_names or not required_hosts:
        return refuse("empty host, scenario, or required selection is not allowed")
    if absent := [name for name in required_hosts if name not in host_names]:
        print(
            f"Required host(s) not in --hosts: {', '.join(absent)}; they fail the exit code without ever running.",
            file=sys.stderr,
        )

    try:
        return run_parity(host_names, scenario_names, required_hosts, args.keep)
    except (GuardRefused, RunRefused) as exc:
        return refuse(f"Parity run refused: {exc}")
