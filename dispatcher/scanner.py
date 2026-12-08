"""Board scanner spawning, tracking, and capacity-based occupancy calculations."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if os.name == "nt":
    if __package__ == "dispatcher":
        import zf_wincompat as fcntl
    else:
        from .. import zf_wincompat as fcntl  # type: ignore
else:
    import fcntl

if __package__ == "dispatcher":
    from paths import get_hermes_home
    from settings import _clamp_int, _parse_bool
else:
    from ..paths import get_hermes_home
    from ..settings import _clamp_int, _parse_bool

from .config import (
    DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
    DEFAULT_IDLE_SCAN_MAX_TODO,
    _active_scanners,
    _last_idle_scan_times,
    _log,
    _runtime_state,
    get_db_path,
)
from .process_manager import (
    _SCANNER_JOB_TOKEN_ATTR,
    _SCANNER_UNIDENTIFIED_TOKEN_ATTR,
    _WORKER_GROUP_TOKEN_ENV,
    _WORKER_IDENTITY_ATTR,
    _WORKER_JOB_TOKEN_ATTR,
    _identity_fields,
    _identity_group_state,
    _identity_matches_database,
    _identity_pid_namespace,
    _kernel_boot_id,
    _proc_stat_identity,
    _procfs_mount_allows_complete_census,
    _procfs_matches_pid_namespace,
    _spawn_windows_job_process,
    _windows_boot_identity,
    _windows_close_handle,
    _windows_job_active_processes,
    _windows_job_done_path,
    _windows_open_job_object,
    WorkerTeardownUnconfirmed,
    build_shell_wrapper,
    capture_scanner_process_identity,
    cleanup_process_artifacts,
    get_exit_file_path,
    get_process_exit_code,
    is_signal_safe_target,
    release_scanner_process_resources,
    scanner_process_tree_state,
    terminate_scanner_process,
    windows_job_tree_active,
)
from .git_ops import sync_repo_main
from .worker_spawner import build_minimal_child_env, is_unattended_approvals_enabled

if __package__ == "dispatcher":
    from zf_wincompat import (
        IS_WINDOWS,
        detached_popen_kwargs,
        resolve_hermes_bin,
    )
else:
    from ..zf_wincompat import (  # type: ignore
        IS_WINDOWS,
        detached_popen_kwargs,
        resolve_hermes_bin,
    )
_PROC_ROOT = Path("/proc")
_SCANNER_SCOPE_MANAGED_ATTR = "_zerofactory_scanner_scope_managed"
_SCANNER_SCOPE_TOKEN_ATTR = "_zerofactory_scanner_scope_token"
_SCANNER_RETIREMENT_CLAIM_ATTR = "_zerofactory_scanner_retirement_claimed"
_scanner_registry_lock = _runtime_state.scanner_registry_lock
_SCANNER_SCOPE_PREFIX = "zf-scanner-"
_LINUX_BOOT_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_WINDOWS_BOOT_ID_PATTERN = re.compile(r"[0-9a-f]{16}")


def _linux_scanner_scope_platform() -> bool:
    return os.name == "posix" and not IS_WINDOWS and sys.platform == "linux"


def _scanner_containment_platform_supported() -> bool:
    """Only launch scanners where their complete process tree can be tracked."""
    return IS_WINDOWS or _linux_scanner_scope_platform()


def _linux_scanner_scope_tools_available() -> bool:
    return (
        _linux_scanner_scope_platform()
        and shutil.which("systemd-run") is not None
        and shutil.which("systemctl") is not None
    )


def _linux_scanner_scope_manager_available(env: Mapping[str, str]) -> bool:
    """Return whether the user manager accepts a harmless read-only request."""
    if not _linux_scanner_scope_platform():
        return False
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return False
    try:
        result = subprocess.run(
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
            env=dict(env),
        )
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return False
    return result.returncode == 0


def _linux_scanner_scope_unit(token: str) -> str:
    if not _valid_scanner_job_token(token):
        raise ValueError("Invalid scanner scope token")
    return f"{_SCANNER_SCOPE_PREFIX}{token}.scope"


def _linux_scanner_scope_command(token: str, command: list[str]) -> list[str] | None:
    runner = shutil.which("systemd-run")
    if not _linux_scanner_scope_platform() or runner is None:
        return None
    try:
        result = subprocess.run(
            [runner, "--version"],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None
    version = re.match(r"systemd ([0-9]+)(?=\s|[.\-~]|$)", result.stdout)
    if result.returncode != 0 or version is None:
        return None
    # Scope runners before v254 passed argv literally and lack this option.
    # Newer ones must leave shell variables (e.g. ${prefix}) to the wrapper.
    expansion_options = ["--expand-environment=no"] if int(version[1]) >= 254 else []
    return [
        runner,
        "--user",
        "--scope",
        f"--unit={_linux_scanner_scope_unit(token)}",
        "--property=KillMode=control-group",
        "--collect",
        "--quiet",
        *expansion_options,
        "--",
        *command,
    ]


def _linux_scanner_scope_environment(env: Mapping[str, str]) -> dict[str, str]:
    """Preserve the caller's user-manager address for the scope runner."""
    scoped_env = dict(env)
    for key in (
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "SYSTEMD_BUS_ADDRESS",
    ):
        value = os.environ.get(key)
        if value is not None:
            scoped_env[key] = value
    return scoped_env


def _query_linux_scanner_scope(token: str) -> tuple[str, str] | None:
    """Read only the exact launch scope; ambiguous manager output is unknown."""
    if not _linux_scanner_scope_platform() or not _valid_scanner_job_token(token):
        return None
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return None
    try:
        result = subprocess.run(
            [
                systemctl,
                "--user",
                "show",
                "--property=LoadState",
                "--property=ActiveState",
                "--no-pager",
                "--plain",
                "--",
                _linux_scanner_scope_unit(token),
            ],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None
    if result.returncode != 0:
        return None
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if (
            not separator
            or key not in {"LoadState", "ActiveState"}
            or key in values
            or not value
        ):
            return None
        values[key] = value
    if set(values) != {"LoadState", "ActiveState"}:
        return None
    return values["LoadState"], values["ActiveState"]


def _linux_scanner_scope_is_inactive(status: tuple[str, str] | None) -> bool:
    return (
        status is not None
        and status[0] in {"loaded", "not-found"}
        and status[1] == "inactive"
    )


def _tag_linux_scanner_scope_process(proc: subprocess.Popen, token: str) -> bool:
    try:
        setattr(proc, _SCANNER_SCOPE_MANAGED_ATTR, True)
        setattr(proc, _SCANNER_SCOPE_TOKEN_ATTR, token)
    except Exception:
        return False
    return True


def _linux_scanner_runner_is_gone(identity: Mapping[str, Any]) -> bool:
    """Prove runner exit independently of how much of procfs can be read."""
    fields = _identity_fields(identity)
    if fields is None:
        return False
    pid, _, start_time, boot_id, _, _ = fields
    current_boot_id = _scanner_current_boot_id()
    if current_boot_id is None or not _LINUX_BOOT_ID_PATTERN.fullmatch(boot_id):
        return False
    if boot_id != current_boot_id:
        return True
    namespace = _identity_pid_namespace(identity)
    if namespace is None or not _procfs_matches_pid_namespace(namespace):
        return False
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        return False
    try:
        pidfd = pidfd_open(pid)
    except ProcessLookupError:
        # Unlike missing /proc/<pid> entries, ESRCH is independent of hidepid.
        return True
    except (OSError, OverflowError, ValueError):
        return False
    try:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        if any(events & select.POLLIN for _, events in poller.poll(0)):
            return True
        # A live pidfd can pin a replacement. Only a positive start-time
        # mismatch in a trusted view proves reuse; missing stat is not proof.
        if not _procfs_mount_allows_complete_census():
            return False
        current = _proc_stat_identity(pid)
        return isinstance(current, tuple) and 0 <= current[0] != start_time
    except OSError:
        return False
    finally:
        os.close(pidfd)


def _linux_scanner_scope_tree_state(
    proc: subprocess.Popen | None,
    pid: int,
    *,
    job_token: str | None,
    db_path: str | Path | None,
    identity: Mapping[str, Any] | None,
    scope_managed: bool,
) -> str:
    if (
        not scope_managed
        or not _linux_scanner_scope_platform()
        or not is_signal_safe_target(pid)
        or not _valid_scanner_job_token(job_token)
    ):
        return "unknown"
    database = _scanner_database(db_path)
    local_owner = (
        proc is not None
        and is_signal_safe_target(getattr(proc, "pid", None))
        and proc.pid == pid
        and vars(proc).get(_SCANNER_SCOPE_MANAGED_ATTR) is True
        and vars(proc).get(_SCANNER_SCOPE_TOKEN_ATTR) == job_token
    )
    if identity is not None and (
        not isinstance(identity, Mapping)
        or identity.get("pid") != pid
        or identity.get("token") != job_token
        or not isinstance(identity.get("db_path"), str)
        or not _identity_matches_database(identity, database)
    ):
        return "unknown"
    if local_owner:
        try:
            if proc.poll() is None:
                return "unknown"
        except Exception:
            return "unknown"
    elif (
        proc is not None
        or identity is None
        or not _linux_scanner_runner_is_gone(identity)
    ):
        return "unknown"
    # Until the runner exits, an inactive scope may just be unregistered.
    return (
        "gone"
        if _linux_scanner_scope_is_inactive(_query_linux_scanner_scope(job_token))
        else "unknown"
    )


def _wait_for_linux_scanner_scope(
    proc: subprocess.Popen, token: str, *, timeout: float = 5.0
) -> str:
    """Wait for confirmed activation or a completed runner; never launch bare."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            runner_exited = proc.poll() is not None
        except Exception:
            return "unknown"
        status = _query_linux_scanner_scope(token)
        if status is not None and status[0] == "loaded" and status[1] == "active":
            return "active"
        if runner_exited and _linux_scanner_scope_is_inactive(status):
            return "complete"
        if time.monotonic() >= deadline:
            return "unknown"
        time.sleep(0.025)


def _stop_linux_scanner_scope(
    proc: subprocess.Popen | None,
    pid: int,
    token: str,
    database: Path,
    identity: Mapping[str, Any] | None,
) -> bool:
    """Stop only this launch's systemd scope, then confirm it and its runner gone."""
    systemctl = shutil.which("systemctl")
    if (
        systemctl is None
        or not _linux_scanner_scope_platform()
        or not _valid_scanner_job_token(token)
    ):
        return False
    deadline = time.monotonic() + 5.0
    while True:
        try:
            subprocess.run(
                [systemctl, "--user", "stop", _linux_scanner_scope_unit(token)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
            return False
        if (
            _linux_scanner_scope_tree_state(
                proc,
                pid,
                job_token=token,
                db_path=database,
                identity=identity,
                scope_managed=True,
            )
            == "gone"
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        # The scope can still be registering after Popen returns. Retry the
        # token-scoped stop until the manager confirms the runner is gone.
        time.sleep(0.025)


def _scanner_pid_file_path(logs_dir: Path, slug: str, database: Path) -> Path:
    database = _scanner_database(database)
    database_id = hashlib.sha256(str(database).encode("utf-8")).hexdigest()[:32]
    return logs_dir / "scanner_pids" / database_id / f"scanner_{slug}.pid"


def _scanner_legacy_pid_file_path(logs_dir: Path, slug: str) -> Path:
    return logs_dir / f"scanner_{slug}.pid"


def _scanner_pid_files(logs_dir: Path, database: Path) -> list[Path]:
    scoped_dir = _scanner_pid_file_path(logs_dir, "", database).parent
    files = list(scoped_dir.glob("scanner_*.pid"))
    if logs_dir.exists():
        files.extend(logs_dir.glob("scanner_*.pid"))
    return files


def _scanner_registry_key(slug: str, database: Path) -> tuple[str, str]:
    return str(_scanner_database(database)), slug


def _scanner_cooldown_key(slug: str, database: str | Path) -> tuple[str, str]:
    return str(_scanner_database(database)), slug


def _scanner_identity_matches_database(
    identity: Mapping[str, Any] | None, database: Path
) -> bool:
    if not isinstance(identity, Mapping) or not isinstance(
        identity.get("db_path"), str
    ):
        return True
    try:
        return _scanner_database(identity["db_path"]) == database
    except (OSError, RuntimeError, ValueError):
        return True


def _scanner_registry_items(database: Path):
    with _scanner_registry_lock:
        items = list(_active_scanners.items())
    for key, proc in items:
        if isinstance(key, tuple) and len(key) == 2:
            key_database, slug = key
            if key_database != str(database):
                continue
        elif isinstance(key, str):
            slug = key
            identity = (
                vars(proc).get(_WORKER_IDENTITY_ATTR) if proc is not None else None
            )
            if not _scanner_identity_matches_database(identity, database):
                continue
        else:
            continue
        yield key, slug, proc


def _register_local_scanner(proc: subprocess.Popen, slug: str, database: Path) -> None:
    key = _scanner_registry_key(slug, database)
    with _scanner_registry_lock:
        _active_scanners[key] = proc


def _scanner_local_process(slug: str, database: Path):
    key = _scanner_registry_key(slug, database)
    with _scanner_registry_lock:
        proc = _active_scanners.get(key)
        if proc is not None:
            return proc
        proc = _active_scanners.get(slug)
    if proc is None:
        return None
    identity = vars(proc).get(_WORKER_IDENTITY_ATTR)
    return proc if _scanner_identity_matches_database(identity, database) else None


def _scanner_local_job_token(proc: subprocess.Popen) -> tuple[str | None, bool]:
    """Return one consistent token pinned to this local scanner process."""
    attributes = vars(proc)
    tokens = [
        attributes.get(name)
        for name in (
            _SCANNER_JOB_TOKEN_ATTR,
            _SCANNER_UNIDENTIFIED_TOKEN_ATTR,
            _WORKER_JOB_TOKEN_ATTR,
            _SCANNER_SCOPE_TOKEN_ATTR,
        )
        if attributes.get(name) is not None
    ]
    if not tokens:
        return None, False
    if any(not _valid_scanner_job_token(token) for token in tokens):
        return None, True
    if len(set(tokens)) != 1:
        return None, True
    return tokens[0], False


def _scanner_no_child_after_spawn_error(error: Exception) -> bool:
    """Classify only launch failures whose helper contract proves no live child."""
    if isinstance(error, FileNotFoundError):
        return True
    # The Windows helper raises WorkerTeardownUnconfirmed whenever a created
    # process, Job, or guardian could not be proven torn down.
    return IS_WINDOWS and not isinstance(error, WorkerTeardownUnconfirmed)


def _scanner_windows_job_tree_active(token: str, database: Path) -> bool:
    """Treat an absent Job and absent marker as a fresh launch, not an unknown Job."""
    try:
        _windows_job_done_path(token, database).lstat()
    except FileNotFoundError:
        try:
            job = _windows_open_job_object(token, 0x0004)  # JOB_OBJECT_QUERY
        except Exception:
            return True
        if job is None:
            return False
        try:
            active = _windows_job_active_processes(job)
            return active is None or active > 0
        except Exception:
            return True
        finally:
            try:
                _windows_close_handle(job)
            except Exception:
                pass
    except OSError:
        return True
    return windows_job_tree_active(token, database)


def _scanner_database(db_path: str | Path | None = None) -> Path:
    return (
        Path(db_path if db_path is not None else get_db_path()).expanduser().resolve()
    )


def _valid_scanner_job_token(token: Any) -> bool:
    return (
        isinstance(token, str)
        and len(token) == 32
        and all(char in "0123456789abcdef" for char in token)
    )


def _scanner_procfs_view_is_complete(proc: Path) -> bool:
    """Reject procfs mounts that can hide processes or malformed mount views."""
    try:
        mountinfo = (proc / "self/mountinfo").read_text(encoding="utf-8")
        own_stat = (proc / "self/stat").read_bytes()
        status = (proc / "self/status").read_text(encoding="utf-8")
        own_pid = int(own_stat.split(b" ", 1)[0])
        stat_parts = own_stat.rsplit(b")", 1)
        if len(stat_parts) != 2:
            return False
        stat_prefix, stat_suffix = stat_parts
        prefix_pid, separator, command = stat_prefix.partition(b" ")
        stat_fields = stat_suffix.split()
        if (
            not separator
            or prefix_pid != str(os.getpid()).encode()
            or not command.startswith(b"(")
            or len(stat_fields) < 20
            or stat_fields[0]
            not in {
                b"R",
                b"S",
                b"D",
                b"Z",
                b"T",
                b"t",
                b"X",
                b"x",
                b"K",
                b"W",
                b"P",
                b"I",
            }
        ):
            return False
    except (OSError, UnicodeError, ValueError):
        return False
    if own_pid != os.getpid():
        return False
    nspid_lines = [
        line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")
    ]
    if (
        len(nspid_lines) != 1
        or not nspid_lines[0]
        or any(not value.isdecimal() for value in nspid_lines[0])
        or int(nspid_lines[0][-1]) != os.getpid()
    ):
        return False

    procfs_mounted = False
    for line in mountinfo.splitlines():
        parts = line.split(" - ")
        if len(parts) != 2:
            return False
        mount_fields = parts[0].split()
        filesystem_fields = parts[1].split()
        if len(mount_fields) < 6 or len(filesystem_fields) < 3:
            return False
        try:
            int(mount_fields[0])
            int(mount_fields[1])
            major, minor = mount_fields[2].split(":", 1)
            int(major)
            int(minor)
        except ValueError:
            return False
        if mount_fields[4] != "/proc":
            continue
        if mount_fields[3] != "/" or filesystem_fields[0] != "proc":
            return False
        procfs_mounted = True
        options = mount_fields[5].split(",") + filesystem_fields[2].split(",")
        if any(
            option == "hidepid"
            or option.startswith("hidepid=")
            or option == "subset"
            or option.startswith("subset=")
            for option in options
        ):
            return False
    return procfs_mounted


def _scanner_original_session_state(pid: int) -> str:
    """Return unknown unless a scanner-specific boundary proves the full tree gone."""
    if (
        not is_signal_safe_target(pid)
        or os.name != "posix"
        or IS_WINDOWS
        or sys.platform != "linux"
    ):
        return "unknown"
    if not _scanner_procfs_view_is_complete(_PROC_ROOT):
        return "unknown"
    # Session and parent scans miss descendants that call setsid() and are
    # reparented after the scanner leader exits. Scanners do not currently run
    # in a dedicated cgroup, so a complete procfs view still cannot prove absence.
    return "unknown"


def _identityless_scanner_tree_state(
    pid: int,
    slug: str,
    database: str | Path,
    job_token: str | None = None,
    *,
    scope_managed: bool = False,
    proc: subprocess.Popen | None = None,
) -> str:
    """Return gone only when a platform ownership boundary proves tree absence."""
    if not is_signal_safe_target(pid):
        return "unknown"
    database = _scanner_database(database)
    if scope_managed and not _linux_scanner_scope_platform():
        return "unknown"
    if IS_WINDOWS:
        if not _valid_scanner_job_token(job_token):
            return "unknown"
        if _scanner_windows_job_tree_active(job_token, database):
            return "unknown"
        if proc is None or getattr(proc, "pid", None) != pid:
            return "unknown"
        try:
            poll = getattr(proc, "poll", None)
            if not callable(poll) or poll() is None:
                return "unknown"
        except Exception:
            return "unknown"
        # A local Popen wait handle pins the root process even when identity
        # capture failed; an external PID record has no equivalent proof.
        return "gone"
    if _linux_scanner_scope_platform() and scope_managed:
        return _linux_scanner_scope_tree_state(
            proc,
            pid,
            job_token=job_token,
            db_path=database,
            identity=None,
            scope_managed=True,
        )
    return _scanner_original_session_state(pid)


def _scanner_full_tree_absence_unprovable() -> bool:
    """Linux scanner sessions lack a containment boundary for escaped children."""
    return os.name == "posix" and not IS_WINDOWS and sys.platform == "linux"


def _scanner_tree_state(
    proc: subprocess.Popen | None,
    pid: int,
    *,
    job_token: str | None = None,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    scope_managed: bool = False,
) -> str:
    """Use platform-specific evidence, including unassigned Windows roots."""
    if (
        IS_WINDOWS
        and isinstance(identity, Mapping)
        and identity.get("job_membership_confirmed", True) is not True
    ):
        token = job_token or identity.get("token")
        if (
            not _valid_scanner_job_token(token)
            or identity.get("token") != token
            or identity.get("pid") != pid
            or (proc is not None and getattr(proc, "pid", None) != pid)
            or not _scanner_identity_matches_database(
                identity, _scanner_database(db_path)
            )
        ):
            return "unknown"
        try:
            state, _target = _identity_group_state(identity, proc)
        except Exception:
            return "unknown"
        return state
    if scope_managed:
        if not _linux_scanner_scope_platform():
            return "unknown"
        return _linux_scanner_scope_tree_state(
            proc,
            pid,
            job_token=job_token,
            db_path=db_path,
            identity=identity,
            scope_managed=True,
        )
    state = scanner_process_tree_state(
        proc,
        pid,
        job_token=job_token,
        db_path=db_path,
        identity=identity,
    )
    if state == "gone" and _scanner_full_tree_absence_unprovable():
        # Pre-scope Linux records may still have setsid() descendants.
        return "unknown"
    return state


@dataclass(frozen=True)
class _ScannerPidRecord:
    pid: int | None
    identity: dict[str, Any] | None
    job_token: str | None
    raw: str
    scope_managed: bool = False
    is_reservation: bool = False
    boot_id: str | None = None


@dataclass(frozen=True)
class _LocalScannerLaunch:
    pid: int
    token: str
    identity: Mapping[str, Any] | None
    scope_managed: bool


def _scanner_local_launch(
    proc: subprocess.Popen, database: Path
) -> _LocalScannerLaunch | None:
    pid = getattr(proc, "pid", None)
    if not is_signal_safe_target(pid):
        return None
    attributes = vars(proc)
    identity = attributes.get(_WORKER_IDENTITY_ATTR)
    token, conflict = _scanner_local_job_token(proc)
    if conflict:
        return None
    if identity is not None:
        if (
            not isinstance(identity, Mapping)
            or not is_signal_safe_target(identity.get("pid"))
            or identity["pid"] != pid
            or not _identity_matches_database(identity, database)
            or (token is not None and identity.get("token") != token)
        ):
            return None
        token = identity.get("token")
    if not _valid_scanner_job_token(token):
        return None
    scope_managed = attributes.get(_SCANNER_SCOPE_MANAGED_ATTR) is True
    if scope_managed and attributes.get(_SCANNER_SCOPE_TOKEN_ATTR) != token:
        return None
    return _LocalScannerLaunch(pid, token, identity, scope_managed)


def _scanner_record_matches_local(
    record: _ScannerPidRecord, local: _LocalScannerLaunch | None
) -> bool:
    return (
        local is not None
        and is_signal_safe_target(record.pid)
        and record.pid == local.pid
        and record.job_token == local.token
        and record.scope_managed == local.scope_managed
        and record.identity == local.identity
    )


def _scanner_reservation_matches_local(
    record: _ScannerPidRecord, local: _LocalScannerLaunch | None
) -> bool:
    # A PID-less reservation cannot provide local handle evidence. It can be
    # removed once the independently known launch with this token is gone.
    return (
        local is not None
        and record.is_reservation
        and record.job_token == local.token
        and record.scope_managed == local.scope_managed
    )


def _scanner_local_tree_state(
    proc: subprocess.Popen,
    local: _LocalScannerLaunch,
    slug: str,
    database: Path,
) -> str:
    if local.identity is None:
        return _identityless_scanner_tree_state(
            local.pid,
            slug,
            database,
            local.token,
            scope_managed=local.scope_managed,
            proc=proc,
        )
    return _scanner_tree_state(
        proc,
        local.pid,
        job_token=local.token,
        db_path=database,
        identity=local.identity,
        scope_managed=local.scope_managed,
    )


def _retire_local_scanner(
    proc: subprocess.Popen,
    local: _LocalScannerLaunch,
    slug: str,
    database: Path,
) -> bool:
    """Release only this process's local resources, not board-wide artifacts."""
    attributes = vars(proc)
    key = _scanner_registry_key(slug, database)
    with _scanner_registry_lock:
        if _SCANNER_RETIREMENT_CLAIM_ATTR in attributes:
            return False
        attributes[_SCANNER_RETIREMENT_CLAIM_ATTR] = True

    # Releasing a Windows Job can wait for its guardian. Do not hold the
    # registry or PID-file lock while releasing this process's resources.
    released = False
    try:
        released = release_scanner_process_resources(
            proc, job_token=local.token, db_path=database
        )
    except Exception as exc:
        _log.warning(
            "Could not release local scanner resources for '%s': %s", slug, exc
        )
    finally:
        with _scanner_registry_lock:
            if released:
                # Keep the claim on the retired Popen: another caller may
                # already hold a snapshot of it. Never remove a replacement.
                for candidate in (key, slug):
                    if _active_scanners.get(candidate) is proc:
                        _active_scanners.pop(candidate, None)
            else:
                attributes.pop(_SCANNER_RETIREMENT_CLAIM_ATTR)
    return released


def get_active_scanner_pids(*, db_path: str | Path | None = None) -> dict[str, int]:
    """Return active scanner PIDs for this database, keyed by board slug."""
    database = _scanner_database(db_path)
    active: dict[str, int] = {}
    logs_dir = get_hermes_home() / "logs"
    for pf in _scanner_pid_files(logs_dir, database):
        slug = pf.stem.removeprefix("scanner_")
        try:
            pid = _get_active_pid_from_file(pf, slug, db_path=database)
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            _log.warning(
                "Unable to resolve scanner PID record for board '%s'; "
                "retaining unknown occupancy: %s",
                slug,
                exc,
            )
            active[slug] = 0
            continue
        if pid is not None:
            active.setdefault(slug, pid)
    for _key, slug, proc in _scanner_registry_items(database):
        if proc is None:
            continue
        if active.get(slug):
            # Persisted ownership gets precedence for the reported PID when
            # two distinct launches still have evidence on the same board.
            continue
        pid = getattr(proc, "pid", None)
        if not is_signal_safe_target(pid):
            active.setdefault(slug, 0)
            continue
        local = _scanner_local_launch(proc, database)
        if (
            local is None
            or _scanner_local_tree_state(proc, local, slug, database) != "gone"
        ):
            active[slug] = pid
    return active


def _get_active_pid_from_file(
    pid_file: Path, slug: str, *, db_path: str | Path | None = None
) -> int | None:
    """Resolve persisted scanner occupancy without trusting a bare PID."""
    database = _scanner_database(db_path)
    local_proc = _scanner_local_process(slug, database)
    local = (
        _scanner_local_launch(local_proc, database) if local_proc is not None else None
    )
    for _ in range(3):
        record = _read_scanner_pid_file(pid_file)
        if record is None:
            return None
        matches_local = _scanner_record_matches_local(record, local)
        own_reservation = _scanner_reservation_matches_local(record, local)
        if (
            local is not None
            and not matches_local
            and not own_reservation
            and _scanner_identity_matches_database(record.identity, database)
            and _scanner_local_tree_state(local_proc, local, slug, database) == "gone"
            and _retire_local_scanner(local_proc, local, slug, database)
        ):
            local_proc = local = None
        if record.pid is None:
            if record.job_token is not None:
                if not own_reservation and _reclaim_prior_boot_scanner_reservation(
                    pid_file, record, slug, database
                ):
                    continue
                return 0
            raise OSError(f"Malformed scanner PID record: {pid_file}")
        proc = local_proc if matches_local and record.scope_managed else None
        if record.identity is None:
            state = _identityless_scanner_tree_state(
                record.pid,
                slug,
                database,
                record.job_token,
                scope_managed=record.scope_managed,
                proc=proc,
            )
            if state != "gone":
                # Keep a Windows guard on disk until the reaper releases its
                # resources, even if the exact local handle proves root exit.
                if (
                    matches_local
                    and IS_WINDOWS
                    and (
                        _scanner_local_tree_state(local_proc, local, slug, database)
                        == "gone"
                    )
                ):
                    return None
                return record.pid
            if pid_file.parent == get_hermes_home() / "logs":
                if _unlink_legacy_scanner_pid_file(pid_file, record):
                    return None
            elif _unlink_scanner_pid_file(pid_file, record):
                return None
            continue
        if not _scanner_identity_matches_database(record.identity, database):
            return None
        token = record.job_token or record.identity.get("token")
        if not _valid_scanner_job_token(token):
            return record.pid
        state = _scanner_tree_state(
            proc,
            record.pid,
            job_token=token,
            db_path=database,
            identity=record.identity,
            scope_managed=record.scope_managed,
        )
        if state != "gone":
            if (
                matches_local
                and IS_WINDOWS
                and (
                    _scanner_local_tree_state(local_proc, local, slug, database)
                    == "gone"
                )
            ):
                return None
            return record.pid
        if _unlink_scanner_pid_file(pid_file, record):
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


def _read_scanner_pid_file_unlocked(pid_file: Path) -> _ScannerPidRecord | None:
    try:
        raw = pid_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return _parse_scanner_pid_record(raw)


def _scanner_pid_record_payload(
    pid: int | None,
    identity: Mapping[str, Any] | None,
    job_token: str | None,
    *,
    scope_managed: bool = False,
    boot_id: str | None = None,
) -> str:
    if job_token is None and identity is not None:
        job_token = identity.get("token")
    if job_token is not None and not _valid_scanner_job_token(job_token):
        raise ValueError("Invalid scanner job token")
    if pid is None and job_token is None:
        raise ValueError("A scanner reservation requires a job token")
    if identity is not None and (
        not is_signal_safe_target(pid)
        or identity.get("pid") != pid
        or identity.get("token") != job_token
    ):
        raise ValueError("Scanner identity does not match its launch record")
    payload = {
        "version": 3 if scope_managed else 2,
        "pid": pid,
        "job_token": job_token,
        "identity": dict(identity) if identity is not None else None,
    }
    if boot_id is not None:
        payload["boot_id"] = boot_id
    return json.dumps(payload, sort_keys=True)


def _write_scanner_pid_file_locked(pid_file: Path, payload: str) -> None:
    temporary_path: Path | None = None
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{pid_file.name}.",
        suffix=".tmp",
        dir=pid_file.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temporary:
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, pid_file)
        temporary_path = None
        if os.name != "nt":
            directory_fd = os.open(pid_file.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _write_scanner_pid_file(
    pid_file: Path,
    pid: int | None,
    identity: Mapping[str, Any] | None = None,
    *,
    job_token: str | None = None,
    scope_managed: bool = False,
) -> None:
    """Atomically publish the per-launch token and ownership boundary."""
    payload = _scanner_pid_record_payload(
        pid, identity, job_token, scope_managed=scope_managed
    )
    with _scanner_pid_file_lock(pid_file):
        _write_scanner_pid_file_locked(pid_file, payload)


def _scanner_current_boot_id() -> str | None:
    if IS_WINDOWS:
        boot_id = _windows_boot_identity()
        pattern = _WINDOWS_BOOT_ID_PATTERN
    elif _linux_scanner_scope_platform():
        boot_id = _kernel_boot_id()
        pattern = _LINUX_BOOT_ID_PATTERN
    else:
        return None
    return boot_id if isinstance(boot_id, str) and pattern.fullmatch(boot_id) else None


def _reserve_scanner_launch(
    pid_file: Path, job_token: str, *, scope_managed: bool = False
) -> _ScannerPidRecord | None:
    """Create the durable per-launch guard only if this board has no record."""
    payload = _scanner_pid_record_payload(
        None,
        None,
        job_token,
        scope_managed=scope_managed,
        boot_id=_scanner_current_boot_id(),
    )
    with _scanner_pid_file_lock(pid_file):
        if _read_scanner_pid_file_unlocked(pid_file) is not None:
            return None
        _write_scanner_pid_file_locked(pid_file, payload)
    return _parse_scanner_pid_record(payload)


def _update_scanner_pid_file(
    pid_file: Path,
    expected_record: _ScannerPidRecord,
    pid: int,
    identity: Mapping[str, Any] | None,
    job_token: str,
    *,
    scope_managed: bool = False,
) -> bool:
    """Replace this launch's reservation atomically, never another owner's."""
    payload = _scanner_pid_record_payload(
        pid, identity, job_token, scope_managed=scope_managed
    )
    with _scanner_pid_file_lock(pid_file):
        current = _read_scanner_pid_file_unlocked(pid_file)
        if current is None or current.raw.strip() != expected_record.raw.strip():
            return False
        _write_scanner_pid_file_locked(pid_file, payload)
    return True


def _parse_scanner_pid_record(raw: str) -> _ScannerPidRecord:
    """Parse a record, preserving malformed and contradictory ownership as unknown."""
    content = raw.strip()
    try:
        value = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        try:
            pid = int(content)
        except ValueError:
            return _ScannerPidRecord(None, None, None, raw)
        return _ScannerPidRecord(
            pid if is_signal_safe_target(pid) else None, None, None, raw
        )
    if is_signal_safe_target(value):
        return _ScannerPidRecord(value, None, None, raw)
    if not isinstance(value, dict) or value.get("version") not in (1, 2, 3):
        return _ScannerPidRecord(None, None, None, raw)

    pid = value.get("pid")
    identity_value = value.get("identity")
    identity_supplied = identity_value is not None
    identity_token = (
        identity_value.get("token") if isinstance(identity_value, dict) else None
    )
    job_token = value.get("job_token")
    if (
        job_token is not None
        and identity_token is not None
        and job_token != identity_token
    ):
        return _ScannerPidRecord(
            pid if is_signal_safe_target(pid) else None, None, None, raw
        )

    identity = identity_value
    if (
        not isinstance(identity, dict)
        or not is_signal_safe_target(pid)
        or identity.get("pid") != pid
        or not isinstance(identity.get("token"), str)
    ):
        identity = None
        if identity_supplied:
            job_token = None
    elif job_token is None:
        job_token = identity_token
    if not _valid_scanner_job_token(job_token):
        job_token = None
        identity = None
    if (
        pid is None
        and value.get("version") in (2, 3)
        and identity is None
        and job_token is not None
    ):
        boot_id = value.get("boot_id")
        return _ScannerPidRecord(
            None,
            None,
            job_token,
            raw,
            scope_managed=value["version"] == 3,
            is_reservation=(
                type(value["version"]) is int
                and "pid" in value
                and "identity" in value
                and ("boot_id" not in value or isinstance(boot_id, str))
            ),
            boot_id=boot_id if isinstance(boot_id, str) else None,
        )
    if not is_signal_safe_target(pid):
        return _ScannerPidRecord(None, None, job_token, raw)
    return _ScannerPidRecord(
        pid,
        identity,
        job_token,
        raw,
        scope_managed=value.get("version") == 3,
    )


def _read_scanner_pid_file(pid_file: Path) -> _ScannerPidRecord | None:
    """Read a pinned scanner record; preserve legacy and malformed records."""
    with _scanner_pid_file_lock(pid_file):
        return _read_scanner_pid_file_unlocked(pid_file)


def _historical_windows_scanner_boot_id(token: str, database: Path) -> str | None:
    """Read a boot ID from the exact Job's reservation or completion marker."""
    marker = _windows_job_done_path(token, database)
    try:
        if not stat.S_ISREG(marker.lstat().st_mode):
            return None
        lines = marker.read_text(encoding="ascii").strip().splitlines()
    except (OSError, UnicodeError):
        return None
    if (len(lines) == 2 or (len(lines) == 3 and lines[2] == "reserved")) and (
        lines[0] == token
    ):
        return lines[1]
    return None


def _reclaim_prior_boot_scanner_reservation(
    pid_file: Path, record: _ScannerPidRecord, slug: str, database: Path
) -> bool:
    """Release only the exact DB-scoped, PID-less guard from a different boot."""
    if (
        not record.is_reservation
        or record.job_token is None
        or (IS_WINDOWS and record.scope_managed)
        or pid_file
        != _scanner_pid_file_path(get_hermes_home() / "logs", slug, database)
    ):
        return False
    try:
        with _scanner_pid_file_lock(pid_file):
            current = _read_scanner_pid_file_unlocked(pid_file)
            if current is None or current.raw != record.raw:
                return False
            current_boot_id = _scanner_current_boot_id()
            if current_boot_id is None:
                return False
            boot_id = record.boot_id
            if IS_WINDOWS and boot_id is None:
                boot_id = _historical_windows_scanner_boot_id(
                    record.job_token, database
                )
            pattern = _WINDOWS_BOOT_ID_PATTERN if IS_WINDOWS else _LINUX_BOOT_ID_PATTERN
            if (
                boot_id is None
                or boot_id == current_boot_id
                or not pattern.fullmatch(boot_id)
            ):
                return False
            # No board-wide cleanup: a new launch can reserve as soon as we unlock.
            pid_file.unlink()
            return True
    except (OSError, UnicodeError):
        return False


def _unlink_scanner_pid_file(
    pid_file: Path, expected_record: _ScannerPidRecord | None
) -> bool:
    """Remove only the exact record whose original tree was proven gone."""
    if expected_record is None:
        return not pid_file.exists()
    try:
        with _scanner_pid_file_lock(pid_file):
            try:
                content = pid_file.read_text(encoding="utf-8")
            except FileNotFoundError:
                return True
            except (OSError, UnicodeError):
                return False
            if content.strip() != expected_record.raw.strip():
                return False
            pid_file.unlink(missing_ok=True)
            return True
    except OSError:
        return False


def _legacy_pid_is_confirmed_absent(pid: int) -> bool:
    """Bare legacy PIDs prove absence only when their original session is empty."""
    return _scanner_original_session_state(pid) == "gone"


def _unlink_legacy_scanner_pid_file(
    pid_file: Path, expected_record: _ScannerPidRecord
) -> bool:
    """Prune only the exact confirmed-dead legacy PID record."""
    try:
        with _scanner_pid_file_lock(pid_file):
            try:
                content = pid_file.read_text(encoding="utf-8")
            except FileNotFoundError:
                return True
            except (OSError, UnicodeError):
                return False
            if content != expected_record.raw:
                return False
            pid_file.unlink(missing_ok=True)
            return True
    except OSError:
        return False


def kill_board_scanner(board_slug: str, *, db_path: str | Path | None = None) -> bool:
    """Stop a scanner only when its DB-scoped process tree is identifiable."""
    database = _scanner_database(db_path)
    proc = _scanner_local_process(board_slug, database)
    logs_dir = get_hermes_home() / "logs"
    pid_file = _scanner_pid_file_path(logs_dir, board_slug, database)
    try:
        record = _read_scanner_pid_file(pid_file)
        if record is None:
            legacy_file = _scanner_legacy_pid_file_path(logs_dir, board_slug)
            legacy_record = _read_scanner_pid_file(legacy_file)
            if legacy_record is not None and _scanner_identity_matches_database(
                legacy_record.identity, database
            ):
                pid_file, record = legacy_file, legacy_record
    except (OSError, UnicodeError, ValueError) as exc:
        _log.warning(
            "Unable to confirm scanner PID record for board '%s'; retaining it: %s",
            board_slug,
            exc,
        )
        return False
    if record is not None and not _scanner_identity_matches_database(
        record.identity, database
    ):
        return False
    local = _scanner_local_launch(proc, database) if proc is not None else None
    local_unconfirmed = False
    if record is not None:
        if _scanner_reservation_matches_local(record, local):
            # The reaper may still need this handle to release the reservation.
            return False
        if proc is not None and not _scanner_record_matches_local(record, local):
            local_unconfirmed = (
                local is None
                or _scanner_local_tree_state(proc, local, board_slug, database)
                != "gone"
                or not _retire_local_scanner(proc, local, board_slug, database)
            )
            # Regardless of the old tree's state, its handle is not evidence
            # about the replacement record.
            proc = None
        pid, token, identity, scope_managed = (
            record.pid,
            record.job_token,
            record.identity,
            record.scope_managed,
        )
    elif local is not None:
        pid, token, identity, scope_managed = (
            local.pid,
            local.token,
            local.identity,
            local.scope_managed,
        )
    else:
        return False
    if (
        not is_signal_safe_target(pid)
        or not _valid_scanner_job_token(token)
        or not isinstance(identity, Mapping)
        or not _identity_matches_database(identity, database)
        or identity.get("token") != token
        or identity.get("pid") != pid
        or (scope_managed and not _linux_scanner_scope_platform())
    ):
        return False
    state = _scanner_tree_state(
        proc,
        pid,
        job_token=token,
        db_path=database,
        identity=identity,
        scope_managed=scope_managed,
    )
    if local_unconfirmed:
        _log.warning(
            "Scanner for board '%s' has an unconfirmed local tree distinct from "
            "its PID record; retaining both ownership guards",
            board_slug,
        )
        return False
    if (
        state != "gone"
        and IS_WINDOWS
        and identity.get("job_membership_confirmed", True) is not True
    ):
        # The root is outside the Job, so terminating an empty Job cannot
        # establish that the pinned root process has exited.
        return False
    if state != "gone":
        try:
            if _linux_scanner_scope_platform() and scope_managed:
                stopped = _stop_linux_scanner_scope(
                    proc, pid, token, database, identity
                )
            else:
                stopped = terminate_scanner_process(
                    proc,
                    pid,
                    db_path=database,
                    job_token=token,
                    identity=identity,
                )
        except Exception:
            stopped = False
        if not stopped:
            _log.warning(
                "Scanner process tree for board '%s' could not be confirmed stopped; "
                "retaining its PID record",
                board_slug,
            )
            return False
        if _scanner_full_tree_absence_unprovable() and not (
            _linux_scanner_scope_platform() and scope_managed
        ):
            _log.warning(
                "Scanner process group for board '%s' stopped, but its complete "
                "tree cannot be confirmed; retaining its PID record",
                board_slug,
            )
            return False
    if proc is not None and not _retire_local_scanner(
        proc, local, board_slug, database
    ):
        return False
    if _unlink_scanner_pid_file(pid_file, record):
        cleanup_process_artifacts(f"scanner_{board_slug}")
    return True


def reap_active_scanners(*, db_path: str | Path | None = None) -> int:
    """Reap scanner records only after confirming the complete tree is gone."""
    database = _scanner_database(db_path)
    reaped = 0
    logs_dir = get_hermes_home() / "logs"
    for _key, slug, proc in _scanner_registry_items(database):
        if proc is None:
            continue
        local = _scanner_local_launch(proc, database)
        if local is None:
            continue
        try:
            poll = getattr(proc, "poll", None)
            if callable(poll):
                poll()
        except Exception:
            # A failed local reap leaves process state untrusted.
            continue

        pid_file = _scanner_pid_file_path(logs_dir, slug, database)
        try:
            record = _read_scanner_pid_file(pid_file)
            if record is None:
                pid_file = _scanner_legacy_pid_file_path(logs_dir, slug)
                record = _read_scanner_pid_file(pid_file)
        except (OSError, UnicodeError, TypeError, ValueError):
            continue
        if _scanner_local_tree_state(proc, local, slug, database) != "gone":
            continue
        if not _retire_local_scanner(proc, local, slug, database):
            continue
        reaped += 1
        task_ref = f"scanner_{slug}"
        if record is not None:
            if not (
                _scanner_record_matches_local(record, local)
                or (
                    pid_file.parent != logs_dir
                    and _scanner_reservation_matches_local(record, local)
                )
            ):
                # Do not clean up or read board-wide artifacts for a stale
                # local handle. The persisted record is evaluated separately.
                continue
            if not _unlink_scanner_pid_file(pid_file, record):
                continue
            cleanup_process_artifacts(task_ref)
        try:
            _, exit_code = get_process_exit_code(task_ref, local.pid)
        except Exception:
            exit_code = None
        _log.debug(
            "Scanner process for board '%s' exited with code %s",
            slug,
            exit_code,
        )

    for pid_file in _scanner_pid_files(logs_dir, database):
        slug = pid_file.stem.removeprefix("scanner_")
        try:
            record = _read_scanner_pid_file(pid_file)
        except (OSError, UnicodeError, TypeError, ValueError):
            continue
        if record is None:
            continue
        proc = _scanner_local_process(slug, database)
        local = _scanner_local_launch(proc, database) if proc is not None else None
        if _scanner_record_matches_local(
            record, local
        ) or _scanner_reservation_matches_local(record, local):
            # A matching local launch still owns its record until the local
            # reaper has also released its process resources.
            continue
        if record.pid is None:
            if _reclaim_prior_boot_scanner_reservation(
                pid_file, record, slug, database
            ):
                reaped += 1
            continue
        if record.identity is None:
            if pid_file.parent == logs_dir and not record.scope_managed:
                if not _legacy_pid_is_confirmed_absent(record.pid):
                    continue
                if _unlink_legacy_scanner_pid_file(pid_file, record):
                    if proc is None:
                        cleanup_process_artifacts(f"scanner_{slug}")
                    reaped += 1
                continue
            tree_state = _identityless_scanner_tree_state(
                record.pid,
                slug,
                database,
                record.job_token,
                scope_managed=record.scope_managed,
            )
        else:
            if (
                not _scanner_identity_matches_database(record.identity, database)
                or not is_signal_safe_target(record.pid)
                or not _valid_scanner_job_token(record.job_token)
                or record.identity.get("token") != record.job_token
            ):
                continue
            tree_state = _scanner_tree_state(
                None,
                record.pid,
                job_token=record.job_token,
                db_path=database,
                identity=record.identity,
                scope_managed=record.scope_managed,
            )
        if tree_state != "gone":
            continue
        if _unlink_scanner_pid_file(pid_file, record):
            if proc is None:
                cleanup_process_artifacts(f"scanner_{slug}")
            reaped += 1
    return reaped


def _global_llm_occupancy(
    running_agent_tasks: int, *, db_path: str | Path | None = None
) -> int:
    """Agent-running tasks and active scanners currently using LLM capacity."""
    return running_agent_tasks + len(get_active_scanner_pids(db_path=db_path))


def get_scanner_cron_config(
    board_slug: str,
    cursor: Any = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Retrieve scanner configuration for a board slug from settings or environment defaults."""
    raw_settings: dict[str, str] = {}
    if cursor is not None:
        try:
            for row in cursor.execute("SELECT key, value FROM settings").fetchall():
                raw_settings[str(row[0])] = str(row[1])
        except Exception:
            pass
    else:
        try:
            db_p = _scanner_database(db_path)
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
        "last_run_timestamp": _last_idle_scan_times.get(
            _scanner_cooldown_key(board_slug, db_path), 0
        ),
    }


def spawn_board_scanner(
    board_slug: str,
    repo_path: Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> int | None:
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
    if not _scanner_containment_platform_supported():
        _log.warning(
            "Skipping idle scanner for board '%s': process-tree containment is "
            "unsupported on this platform",
            board_slug,
        )
        return None
    scope_managed = _linux_scanner_scope_platform()
    if scope_managed and not _linux_scanner_scope_tools_available():
        _log.warning(
            "Skipping idle scanner for board '%s': systemd user scopes are unavailable",
            board_slug,
        )
        return None

    database = _scanner_database(db_path)
    job_token = uuid.uuid4().hex

    # Cross-process duplicate prevention check
    try:
        active_pids = get_active_scanner_pids(db_path=database)
    except (OSError, UnicodeError, TypeError, ValueError) as exc:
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

    cron_cfg = get_scanner_cron_config(board_slug, db_path=database)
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
        '(3) Create tasks on this scanned board with `hermes zerofactory create "<title>" '
        f"--board {shlex.quote(board_slug)} --status todo --assignee zf-builder`; "
        "do not rely on the default board. Queue newly filed tasks in `todo` assigned to `zf-builder` "
        "(`--status todo --assignee zf-builder`) so the dispatcher can pick them up "
        "(respecting the board's `idle_scan_max_todo` cap)."
    )
    cmd = [hermes_bin, "-p", "zf-orchestrator"]
    if is_unattended_approvals_enabled(database):
        cmd.extend(["--yolo", "--accept-hooks"])
    cmd.extend(["--cli", "chat", "-q", prompt])

    task_ref = f"scanner_{board_slug}"
    exit_file = get_exit_file_path(task_ref, db_path=database)
    if exit_file.exists():
        exit_file.unlink(missing_ok=True)
    wrapped_cmd = build_shell_wrapper(cmd, exit_file)
    scope_command = (
        _linux_scanner_scope_command(job_token, wrapped_cmd) if scope_managed else None
    )
    if scope_managed and scope_command is None:
        _log.warning(
            "Skipping idle scanner for board '%s': unable to prepare its systemd scope",
            board_slug,
        )
        return None

    log_dir = get_hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file_path = log_dir / f"scanner_{board_slug}.log"

    env = build_minimal_child_env(
        {
            "HERMES_PROFILE": "zf-orchestrator",
            "ZEROFACTORY_IDLE_SCAN": "1",
            "ZEROFACTORY_IDLE_SCAN_BOARD": board_slug,
            "ZEROFACTORY_DISABLE_DISPATCHER": "1",
            _WORKER_GROUP_TOKEN_ENV: job_token,
        },
        db_path=database,
    )
    launch_env = _linux_scanner_scope_environment(env) if scope_managed else env

    workdir = str(repo_path)

    try:
        sync_repo_main(repo_path)
    except Exception as e:
        _log.debug(
            "Auto-pull before idle scanner spawn failed for '%s': %s",
            board_slug,
            e,
        )

    pid_file = _scanner_pid_file_path(log_dir, board_slug, database)
    reservation: _ScannerPidRecord | None = None
    proc = None
    try:
        with open(log_file_path, "ab") as log_f:
            if scope_managed and not _linux_scanner_scope_manager_available(launch_env):
                _log.warning(
                    "Skipping idle scanner for board '%s': systemd user manager "
                    "is unavailable",
                    board_slug,
                )
                return None
            reservation = _reserve_scanner_launch(
                pid_file, job_token, scope_managed=scope_managed
            )
            if reservation is None:
                return None
            try:
                if IS_WINDOWS:
                    env["ZEROFACTORY_WORKER_WRAPPER_WAIT_JOB_IDLE"] = "1"
                    proc = _spawn_windows_job_process(
                        wrapped_cmd,
                        token=job_token,
                        db_path=database,
                        cwd=workdir,
                        stdin=subprocess.DEVNULL,
                        stdout=log_f,
                        stderr=subprocess.STDOUT,
                        env=env,
                    )
                else:
                    proc = subprocess.Popen(
                        scope_command if scope_managed else wrapped_cmd,
                        cwd=workdir,
                        stdin=subprocess.DEVNULL,
                        stdout=log_f,
                        stderr=subprocess.STDOUT,
                        env=launch_env,
                        **detached_popen_kwargs(),
                    )
                    if scope_managed:
                        _tag_linux_scanner_scope_process(proc, job_token)
            except WorkerTeardownUnconfirmed as exc:
                proc = exc.process
                proc_pid = getattr(proc, "pid", None) if proc is not None else None
                error_pid = exc.pid
                if (
                    is_signal_safe_target(error_pid)
                    and is_signal_safe_target(proc_pid)
                    and error_pid != proc_pid
                ):
                    pid = None
                else:
                    pid = error_pid if is_signal_safe_target(error_pid) else proc_pid
                identity = exc.identity
                if not (
                    isinstance(identity, Mapping)
                    and is_signal_safe_target(pid)
                    and identity.get("pid") == pid
                    and identity.get("token") == job_token
                    and _scanner_identity_matches_database(identity, database)
                ):
                    identity = None
                elif proc is not None:
                    try:
                        setattr(proc, _WORKER_IDENTITY_ATTR, dict(identity))
                    except Exception:
                        pass
                if is_signal_safe_target(pid):
                    try:
                        _update_scanner_pid_file(
                            pid_file,
                            reservation,
                            pid,
                            identity,
                            job_token,
                            scope_managed=scope_managed,
                        )
                    except Exception as publish_error:
                        _log.warning(
                            "Could not persist scanner teardown evidence for "
                            "board '%s': %s",
                            board_slug,
                            publish_error,
                        )
                raise
            except Exception as spawn_error:
                # A scope runner may have reached the user manager before an
                # error surfaced, so only a known no-child failure can release
                # the durable launch reservation.
                if _scanner_no_child_after_spawn_error(spawn_error):
                    _unlink_scanner_pid_file(pid_file, reservation)
                raise

        try:
            captured = capture_scanner_process_identity(
                proc, job_token=job_token, db_path=database, scope_managed=scope_managed
            )
        except Exception:
            captured = False
        identity = vars(proc).get(_WORKER_IDENTITY_ATTR)
        if (
            not captured
            or not isinstance(identity, Mapping)
            or identity.get("token") != job_token
            or identity.get("pid") != getattr(proc, "pid", None)
            or not _scanner_identity_matches_database(identity, database)
        ):
            if scope_managed:
                try:
                    stopped = _linux_scanner_scope_tree_state(
                        proc,
                        getattr(proc, "pid", None),
                        job_token=job_token,
                        db_path=database,
                        identity=None,
                        scope_managed=True,
                    ) == "gone" or _stop_linux_scanner_scope(
                        proc, proc.pid, job_token, database, None
                    )
                except Exception:
                    stopped = False
            else:
                try:
                    stopped = terminate_scanner_process(
                        proc,
                        getattr(proc, "pid", None),
                        db_path=database,
                        job_token=job_token,
                    )
                except Exception:
                    stopped = False
            if stopped:
                try:
                    stopped = release_scanner_process_resources(
                        proc, job_token=job_token, db_path=database
                    )
                except Exception:
                    stopped = False
            if stopped:
                _unlink_scanner_pid_file(pid_file, reservation)
            else:
                _register_local_scanner(proc, board_slug, database)
                _log.warning(
                    "Retaining scanner launch reservation for board '%s' after "
                    "identity capture or teardown could not be confirmed",
                    board_slug,
                )
            return None

        try:
            updated = _update_scanner_pid_file(
                pid_file,
                reservation,
                proc.pid,
                identity,
                job_token,
                scope_managed=scope_managed,
            )
        except Exception as pe:
            _log.warning(
                "Could not publish scanner ownership for board '%s'; retaining "
                "its launch reservation: %s",
                board_slug,
                pe,
            )
            updated = False
        if not updated:
            _register_local_scanner(proc, board_slug, database)
            _log.warning(
                "Could not atomically publish scanner PID for board '%s'; "
                "retaining its launch reservation",
                board_slug,
            )
            return None
        published_record = _parse_scanner_pid_record(
            _scanner_pid_record_payload(
                proc.pid,
                identity,
                job_token,
                scope_managed=scope_managed,
            )
        )

        if scope_managed:
            scope_state = _wait_for_linux_scanner_scope(proc, job_token)
            if scope_state != "active":
                if scope_state == "complete":
                    _unlink_scanner_pid_file(pid_file, published_record)
                    try:
                        release_scanner_process_resources(
                            proc, job_token=job_token, db_path=database
                        )
                    except Exception:
                        pass
                else:
                    _register_local_scanner(proc, board_slug, database)
                    _log.warning(
                        "Scanner scope for board '%s' could not be confirmed; "
                        "retaining its launch guard",
                        board_slug,
                    )
                return None
        _register_local_scanner(proc, board_slug, database)
        _last_idle_scan_times[_scanner_cooldown_key(board_slug, database)] = int(
            time.time()
        )
        _log.info(
            "Spawned idle improvement scanner for board '%s' (PID: %d, cwd: %s)",
            board_slug,
            proc.pid,
            workdir,
        )
        return proc.pid
    except Exception as e:
        if proc is not None and reservation is not None:
            _register_local_scanner(proc, board_slug, database)
            _log.warning(
                "Retaining scanner launch reservation for board '%s' after "
                "post-spawn failure: %s",
                board_slug,
                e,
            )
        else:
            _log.error(
                "Failed to spawn idle improvement scanner for board '%s': %s",
                board_slug,
                e,
            )
        return None
