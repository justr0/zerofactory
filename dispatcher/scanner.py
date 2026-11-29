"""Board scanner spawning, tracking, and capacity-based occupancy calculations."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if os.name == "nt":
    try:
        import zf_wincompat as fcntl
    except ImportError:
        from .. import zf_wincompat as fcntl  # type: ignore
else:
    import fcntl

from paths import get_hermes_home
from settings import _clamp_int, _parse_bool

from .config import (
    DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
    DEFAULT_IDLE_SCAN_MAX_TODO,
    _active_scanners,
    _last_idle_scan_times,
    _log,
)
from .git_ops import sync_repo_main
from .process_manager import (
    build_shell_wrapper,
    cleanup_process_artifacts,
    get_exit_file_path,
    get_process_exit_code,
    is_pid_alive,
    is_signal_safe_target,
    process_matches_identity,
    terminate_process_group,
)
from .worker_spawner import build_minimal_child_env, is_unattended_approvals_enabled

try:
    from zf_wincompat import (
        IS_WINDOWS,
        detached_popen_kwargs,
        kill_tree,
        resolve_hermes_bin,
    )
except ImportError:  # package-mode import without plugin root on sys.path
    from ..zf_wincompat import (  # type: ignore
        IS_WINDOWS,
        detached_popen_kwargs,
        kill_tree,
        resolve_hermes_bin,
    )


def get_active_scanner_pids() -> dict[str, int]:
    """Return mapping of board_slug -> active scanner PID across all processes."""
    active: dict[str, int] = {}
    logs_dir = get_hermes_home() / "logs"
    if logs_dir.exists():
        for pf in logs_dir.glob("scanner_*.pid"):
            slug = pf.stem.removeprefix("scanner_")
            pid = _get_active_pid_from_file(pf, slug)
            if pid is not None:
                active[slug] = pid
    for slug, proc in list(_active_scanners.items()):
        if proc is not None and proc.poll() is None:
            active[slug] = proc.pid
    return active


def _get_active_pid_from_file(pid_file: Path, slug: str) -> int | None:
    """Resolve a persisted PID, retrying when stale cleanup loses a race."""
    for _ in range(3):
        pid = _read_scanner_pid_file(pid_file)
        if pid is None:
            if _unlink_scanner_pid_file(pid_file, None):
                return None
            continue
        try:
            if is_pid_alive(pid) and process_matches_identity(pid, f"scanner_{slug}"):
                return pid
        except Exception:
            # Inspection failure is not evidence that the PID is stale.
            return pid
        if _unlink_scanner_pid_file(pid_file, pid):
            return None
    raise OSError(f"Scanner PID record for board '{slug}' changed during cleanup")


@contextmanager
def _scanner_pid_file_lock(pid_file: Path) -> Iterator[None]:
    """Serialize scanner PID publication and cleanup across processes."""
    lock_path = pid_file.parent / "scanner_pids.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_scanner_pid_file(pid_file: Path) -> int | None:
    """Read a PID while excluding concurrent publication or removal."""
    try:
        with _scanner_pid_file_lock(pid_file):
            return int(pid_file.read_text().strip())
    except FileNotFoundError:
        return None
    except ValueError:
        return None


def _write_scanner_pid_file(pid_file: Path, pid: int) -> None:
    """Publish a PID under the same lock used by conditional cleanup."""
    with _scanner_pid_file_lock(pid_file):
        pid_file.write_text(str(pid))


def _unlink_scanner_pid_file(pid_file: Path, expected_pid: int | None) -> bool:
    """Remove only the checked PID record, or a still-invalid record.

    Return False when another valid PID now owns the file.
    """
    try:
        with _scanner_pid_file_lock(pid_file):
            try:
                content = pid_file.read_text().strip()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            try:
                current_pid = int(content)
            except ValueError:
                if expected_pid is not None:
                    return False
                pid_file.unlink(missing_ok=True)
                return True
            if current_pid != expected_pid:
                return False
            pid_file.unlink(missing_ok=True)
            return True
    except OSError:
        return False


def kill_board_scanner(board_slug: str) -> bool:
    """Stop a board scanner, returning False while its process remains live."""
    proc = _active_scanners.get(board_slug)
    if proc is not None and proc.poll() is None:
        try:
            terminate_process_group(proc, proc.pid)
        except Exception:
            pass
    logs_dir = get_hermes_home() / "logs"
    pid_file = logs_dir / f"scanner_{board_slug}.pid"
    try:
        pid = _read_scanner_pid_file(pid_file)
    except OSError as exc:
        _log.warning(
            "Unable to confirm scanner PID record for board '%s'; retaining it: %s",
            board_slug,
            exc,
        )
        return False
    pid_matched_identity = False
    if pid is not None:
        try:
            if (
                is_signal_safe_target(pid)
                and is_pid_alive(pid)
                and process_matches_identity(pid, f"scanner_{board_slug}")
            ):
                pid_matched_identity = True
                try:
                    if IS_WINDOWS:
                        kill_tree(pid)
                    else:
                        import signal

                        os.killpg(os.getpgid(pid), signal.SIGTERM)
                except Exception:
                    try:
                        import signal

                        os.kill(pid, signal.SIGTERM)
                    except Exception:
                        pass
        except Exception:
            pass

    # Keep both local and persisted liveness records until the scanner is
    # confirmed dead. A dashboard may be running in another process, so the
    # PID file is the dispatcher's only duplicate-spawn guard in that case.
    still_running = False
    try:
        if pid_matched_identity and is_pid_alive(pid):
            still_running = True
    except Exception:
        still_running = pid_matched_identity
    if proc is not None and proc.poll() is None:
        still_running = True
    if still_running:
        _log.warning(
            "Scanner process for board '%s' is still alive after termination attempt; "
            "retaining its PID record",
            board_slug,
        )
        return False

    if _active_scanners.get(board_slug) is proc:
        _active_scanners.pop(board_slug, None)
    if _unlink_scanner_pid_file(pid_file, pid):
        cleanup_process_artifacts(f"scanner_{board_slug}")
    return True


def reap_active_scanners() -> int:
    """Clean up finished or exited scanner worker processes."""
    reaped = 0
    logs_dir = get_hermes_home() / "logs"
    for slug, proc in list(_active_scanners.items()):
        task_ref = f"scanner_{slug}"
        pid = proc.pid if proc is not None else None
        _, exit_code = get_process_exit_code(task_ref, pid)
        proc_done = proc is not None and proc.poll() is not None
        if proc_done or exit_code is not None:
            _active_scanners.pop(slug, None)
            pid_file = logs_dir / f"scanner_{slug}.pid"
            if _unlink_scanner_pid_file(pid_file, pid):
                cleanup_process_artifacts(task_ref)
            reaped += 1
            code = exit_code if exit_code is not None else (proc.poll() if proc else 0)
            _log.debug("Scanner process for board '%s' exited with code %s", slug, code)

    # Also reap dead PID files from other processes
    if logs_dir.exists():
        for pf in logs_dir.glob("scanner_*.pid"):
            slug = pf.stem.removeprefix("scanner_")
            if slug in _active_scanners:
                continue
            try:
                pid = _read_scanner_pid_file(pf)
            except OSError:
                continue
            if pid is None:
                if _unlink_scanner_pid_file(pf, None):
                    reaped += 1
                continue
            try:
                if not is_pid_alive(pid) or not process_matches_identity(
                    pid, f"scanner_{slug}"
                ):
                    if _unlink_scanner_pid_file(pf, pid):
                        cleanup_process_artifacts(f"scanner_{slug}")
                        reaped += 1
            except Exception:
                continue
    return reaped


def _global_llm_occupancy(running_agent_tasks: int) -> int:
    """Agent-running tasks and active scanners currently using LLM capacity."""
    return running_agent_tasks + len(get_active_scanner_pids())


def get_scanner_cron_config(board_slug: str, cursor: Any = None) -> dict[str, Any]:
    """Retrieve scanner configuration for a board slug from settings or environment defaults."""
    raw_settings: dict[str, Any] = {}
    if cursor is not None:
        try:
            for row in cursor.execute("SELECT key, value FROM settings").fetchall():
                raw_settings[str(row[0])] = str(row[1])
        except Exception:
            pass
    else:
        try:
            from .config import get_db_path

            db_p = get_db_path()
            if db_p.exists():
                import sqlite3

                with sqlite3.connect(str(db_p)) as conn:
                    for row in conn.execute(
                        "SELECT key, value FROM settings"
                    ).fetchall():
                        raw_settings[str(row[0])] = str(row[1])
        except Exception:
            pass

    # Check board-specific or global override (disabled by default)
    setting_val = raw_settings.get(
        f"cron_enabled_zero-factory-improvement-scanner-{board_slug}"
    )
    if setting_val is None:
        setting_val = raw_settings.get(f"scan_on_idle_{board_slug}")
    if setting_val is None:
        setting_val = raw_settings.get("scan_on_idle")

    if setting_val is not None:
        scan_on_idle = _parse_bool(setting_val)
    else:
        scan_on_idle = False

    env_soi = os.environ.get("ZEROFACTORY_SCAN_ON_IDLE")
    if env_soi is not None:
        scan_on_idle = _parse_bool(env_soi)

    return {
        "enabled": scan_on_idle,
        "scan_on_idle": scan_on_idle,
        "idle_scan_cooldown_minutes": _clamp_int(
            raw_settings.get(f"idle_scan_cooldown_minutes_{board_slug}"), 1
        )
        or DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
        "idle_scan_max_todo": (
            parsed_max_todo
            if (
                parsed_max_todo := _clamp_int(
                    raw_settings.get(f"idle_scan_max_todo_{board_slug}"), 0
                )
            )
            is not None
            else DEFAULT_IDLE_SCAN_MAX_TODO
        ),
        "last_run_timestamp": _last_idle_scan_times.get(board_slug, 0),
    }


def spawn_board_scanner(board_slug: str, repo_path: Path | None = None) -> int | None:
    """Spawn an improvement scanner agent worker process for a specific board."""
    if not repo_path or not repo_path.is_dir():
        _log.warning(
            "Skipping idle improvement scan for board '%s': repository path is unavailable",
            board_slug,
        )
        return None

    if os.environ.get("ZEROFACTORY_SKIP_WORKER_SPAWN") or os.environ.get(
        "ZEROFACTORY_SKIP_SCANNER_SPAWN"
    ):
        return None

    # Cross-process duplicate prevention check
    try:
        active_pids = get_active_scanner_pids()
    except OSError as exc:
        _log.warning(
            "Unable to resolve scanner PID records; skipping spawn for '%s': %s",
            board_slug,
            exc,
        )
        return None
    if board_slug in active_pids:
        _log.debug(
            "Scanner already active for board '%s' (PID: %d); skipping spawn",
            board_slug,
            active_pids[board_slug],
        )
        return None

    cron_cfg = get_scanner_cron_config(board_slug)
    if not cron_cfg.get("scan_on_idle"):
        _log.debug(
            "Idle scanning disabled; skipping scanner spawn for '%s'", board_slug
        )
        return None

    hermes_bin = resolve_hermes_bin()

    prompt = (
        f"Scan repository for board '{board_slug}' for high-signal improvements and "
        "technical debt following the Ponytail 7-Rung Ladder of Laziness. "
        "Anti-slop rules: (1) Only file tasks backed by concrete evidence — verified dead code, "
        "real bugs, duplicate logic, or net-LOC-reducing simplifications (never cosmetic or "
        "speculative rewrites). (2) Cite exact file/line references and the Ponytail rung. "
        "(3) Queue newly filed tasks in `todo` assigned to `zf-builder` "
        "(`--status todo --assignee zf-builder`) so the dispatcher can pick them up "
        "(respecting the board's `idle_scan_max_todo` cap)."
    )
    cmd = [hermes_bin, "-p", "zf-orchestrator"]
    if is_unattended_approvals_enabled():
        cmd.extend(["--yolo", "--accept-hooks"])
    cmd.extend(["--cli", "chat", "-q", prompt])

    task_ref = f"scanner_{board_slug}"
    exit_file = get_exit_file_path(task_ref)
    if exit_file.exists():
        exit_file.unlink(missing_ok=True)
    wrapped_cmd = build_shell_wrapper(cmd, exit_file)

    log_dir = get_hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file_path = log_dir / f"scanner_{board_slug}.log"

    env = build_minimal_child_env(
        {
            "HERMES_PROFILE": "zf-orchestrator",
            "ZEROFACTORY_IDLE_SCAN": "1",
            "ZEROFACTORY_IDLE_SCAN_BOARD": board_slug,
            "ZEROFACTORY_DISABLE_DISPATCHER": "1",
        }
    )

    workdir = str(repo_path)

    try:
        sync_repo_main(repo_path)
    except Exception as e:
        _log.debug(
            "Auto-pull before idle scanner spawn failed for '%s': %s",
            board_slug,
            e,
        )

    try:
        with open(log_file_path, "ab") as log_f:
            proc = subprocess.Popen(
                wrapped_cmd,
                cwd=workdir,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                env=env,
                **detached_popen_kwargs(),
            )
        pid_file = log_dir / f"scanner_{board_slug}.pid"
        try:
            _write_scanner_pid_file(pid_file, proc.pid)
        except Exception as pe:
            _log.debug("Failed to write scanner pid file for %s: %s", board_slug, pe)
        _active_scanners[board_slug] = proc
        _last_idle_scan_times[board_slug] = int(time.time())
        _log.info(
            "Spawned idle improvement scanner for board '%s' (PID: %d, cwd: %s)",
            board_slug,
            proc.pid,
            workdir,
        )
        return proc.pid
    except Exception as e:
        _log.error(
            "Failed to spawn idle improvement scanner for board '%s': %s",
            board_slug,
            e,
        )
        return None


def reset_idle_scanner_state() -> None:
    """Reset scanner state tracking (useful for test isolation)."""
    _last_idle_scan_times.clear()
    for slug, proc in list(_active_scanners.items()):
        if proc is not None and proc.poll() is None:
            terminate_process_group(proc, proc.pid)
        cleanup_process_artifacts(f"scanner_{slug}")
    logs_dir = get_hermes_home() / "logs"
    if logs_dir.exists():
        for pf in logs_dir.glob("scanner_*.pid"):
            pf.unlink(missing_ok=True)
    _active_scanners.clear()
