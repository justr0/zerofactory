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
    native = native_hermes_root()
    if bases is None:
        tmps = [os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")]
        bases = [Path(raw).expanduser().resolve() for raw in (*tmps, "/tmp") if raw]
    for base in bases:
        resolved = Path(base).expanduser().resolve()
        if resolved.is_relative_to(native) or resolved.is_relative_to(real_home):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="zf-parity-", dir=str(resolved)))
        except OSError:
            continue  # missing or unwritable base: the next candidate decides
    raise RunRefused(f"no safe temp dir outside {native} and {real_home}; set TMPDIR")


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
        if not entry.name.isdigit() or int(entry.name) == root_pid:
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            parents[int(entry.name)] = int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
    owned = {root_pid}
    while True:
        descendants = {pid for pid, parent in parents.items() if parent in owned}
        if descendants <= owned:
            return sorted(owned - {root_pid})
        owned.update(descendants)


def _owned_handles(root_pid: int) -> list[tuple[int, int]]:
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


def _signal_owned(root_pid: int, signum: int) -> None:
    for _, fd in _owned_handles(root_pid):
        try:
            signal.pidfd_send_signal(fd, signum)
        except OSError:
            pass
        os.close(fd)


def _live_owned_pids(root_pid: int) -> list[int]:
    handles = _owned_handles(root_pid)
    opened = {pid for pid, _ in handles}
    live = set(_owned_pids(root_pid)) - opened
    try:
        for pid, fd in handles:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if not poller.poll(0):
                live.add(pid)
    finally:
        for _, fd in handles:
            os.close(fd)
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
    _signal_owned(me, signal.SIGTERM)
    for signum, timeout in ((None, deadline_s), (signal.SIGKILL, 5)):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if signum is not None:
                _signal_owned(me, signum)
            if not _live_owned_pids(me) and _children_gone():
                return []
            time.sleep(0.1)
    return _live_owned_pids(me) or [me]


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
    Path(pid_path).write_text(str(child), encoding="ascii")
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
                root_code = (
                    os.WEXITSTATUS(status)
                    if os.WIFEXITED(status)
                    else 128 + os.WTERMSIG(status)
                )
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
            known_stop = owned_stop and (shutdown_stop or state[0] in ("R", "S", "D"))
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
            command = [
                sys.executable,
                "-B",
                "-c",
                code,
                str(exec_record),
                str(pid_path),
                *argv,
            ]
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


def _install_signal_teardown() -> None:
    def _raise_exit(signum, _frame):  # noqa: ANN001 - signal handler signature
        raise SystemExit(128 + signum)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _raise_exit)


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
        message = f"{type(exc).__name__}: {exc}"
        cell_errors.setdefault(host, {})[scenario] = message[:500]
        return FAIL


def _run_parity_supervised(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool,
    startup_mask: set[int],
) -> int:
    sys.dont_write_bytecode = True
    sync_playwright, expect, chromium = _require_tooling()
    real_home = resolve_default_home()
    run_dir: Path | None = None
    exec_log: Path | None = None
    survivors: list[int] = []
    supervising = False
    started: list[tuple[object, HostHandle]] = []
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
        ports = {name: guard_port_free(allocate_free_port()) for name in host_names}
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

        def spawn_for(name: str):
            def spawn(*args, **kwargs):
                if name == "legacy":
                    assert exec_log is not None
                    kwargs["exec_record"] = exec_log
                return tracker.spawn(*args, **kwargs)

            return spawn

        runtime_by_host = {
            name: HostRuntime(
                ports[name], db_path, home, REPO_ROOT, spawn_for(name), run_dir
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
                            worker_state,
                            refresh_worker,
                        )
                    matrix = build_matrix(host_names, scenario_names, run_cell)
                finally:
                    browser.close()
        else:
            matrix = build_matrix(host_names, scenario_names, run_cell)
        matrix.errors = cell_errors
    finally:
        teardown_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        masked = {s: signal.signal(s, signal.SIG_IGN) for s in teardown_signals}
        try:
            if supervising:
                survivors = _reap_owned_processes()
            if (
                matrix is not None
                and exec_log is not None
                and any(handle.name == "legacy" for _, handle in started)
                and _gateway_evidence_failed(exec_log)
            ):
                failed["legacy"] = (
                    "gateway started or legacy exec evidence was unavailable"
                )
                for scenario in scenario_names:
                    matrix.cells["legacy"][scenario] = FAIL
                    cell_errors.setdefault("legacy", {})[scenario] = failed["legacy"]
        finally:
            if supervising:
                _set_child_subreaper(False)
            for signum, handler in masked.items():
                signal.signal(signum, handler)
        if matrix is None and run_dir is not None and not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)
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
        if keep_temp:
            print(f"JSON report: {report_path}")
        else:
            print("--- parity matrix JSON ---\n" + report_json)
        return matrix.exit_code(required_hosts)
    finally:
        if not keep_temp:
            shutil.rmtree(run_dir, ignore_errors=True)


def run_parity(
    host_names: list[str],
    scenario_names: list[str],
    required_hosts: list[str],
    keep_temp: bool = False,
) -> int:
    if not hasattr(os, "fork"):
        raise RunRefused("the parity harness requires Linux process supervision")
    blocked = {signal.SIGINT, signal.SIGTERM}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        pid = os.fork()
    except OSError as exc:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        raise RunRefused(f"could not start isolated supervisor: {exc}") from exc
    if pid == 0:
        code = 1
        try:
            _install_signal_teardown()
            code = _run_parity_supervised(
                host_names, scenario_names, required_hosts, keep_temp, old_mask
            )
        except (GuardRefused, RunRefused) as exc:
            print(f"Parity run refused: {exc}", file=sys.stderr)
            code = RUN_REFUSAL_EXIT
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        except BaseException:
            traceback.print_exc()
        finally:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            finally:
                os._exit(code)

    handlers = {signum: signal.getsignal(signum) for signum in blocked}

    def forward(signum, _frame):
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass

    try:
        for signum in blocked:
            signal.signal(signum, forward)
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        while True:
            try:
                _, status = os.waitpid(pid, 0)
                break
            except InterruptedError:
                continue
    finally:
        signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return 128 + os.WTERMSIG(status) if os.WIFSIGNALED(status) else 1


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
    if unknown := [name for name in host_names if name not in HOST_DRIVERS]:
        return refuse(f"Unknown host(s): {unknown}")
    scenario_names = (
        list(SCENARIOS)
        if args.scenarios is None
        else [name.strip() for name in args.scenarios.split(",") if name.strip()]
    )
    if missing := [name for name in scenario_names if name not in SCENARIOS]:
        return refuse(f"Unknown scenario(s): {missing}")
    required_hosts = [name.strip() for name in args.required.split(",") if name.strip()]
    if not host_names or not scenario_names or not required_hosts:
        return refuse("empty host, scenario, or required selection is not allowed")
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
