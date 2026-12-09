"""Process group termination, worker process management, and active worker registry."""

from __future__ import annotations

import enum
import errno
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Mapping, Optional, Tuple, cast

_WORKER_IDENTITY_ATTR = "_zerofactory_worker_process_identity"
_WORKER_GROUP_TOKEN_ENV = "ZEROFACTORY_WORKER_GROUP_TOKEN"
_WORKER_IDENTITY_VERSION = 2
_WORKER_WINDOWS_IDENTITY_VERSION = 5
_WORKER_JOB_HANDLE_ATTR = "_zerofactory_worker_job_handle"
_WORKER_JOB_BOOT_ID_ATTR = "_zerofactory_worker_job_boot_id"
_WORKER_JOB_TOKEN_ATTR = "_zerofactory_worker_job_token"
_WORKER_JOB_DB_PATH_ATTR = "_zerofactory_worker_job_db_path"
_WORKER_JOB_GUARDIAN_ATTR = "_zerofactory_worker_job_guardian"
_SCANNER_PROCESS_IDENTITY_ATTR = "_zerofactory_scanner_process_identity"
_SCANNER_JOB_TOKEN_ATTR = "_zerofactory_scanner_job_token"
_SCANNER_JOB_DB_PATH_ATTR = "_zerofactory_scanner_job_db_path"
_SCANNER_UNIDENTIFIED_TOKEN_ATTR = "_zerofactory_scanner_unidentified_token"
_SCANNER_PROCESS_CREATION_ATTR = "_zerofactory_scanner_process_creation_time"
_PROC_STAT_UNKNOWN = object()
_WINDOWS_JOB_HANDLE_ENV = "ZEROFACTORY_WORKER_JOB_HANDLE"
_WINDOWS_WRAPPER_WAIT_JOB_IDLE_ENV = "ZEROFACTORY_WORKER_WRAPPER_WAIT_JOB_IDLE"

if __package__ == "dispatcher":
    from paths import (
        get_hermes_home,
        get_zerofactory_db_path,
        get_zerofactory_stop_marker_root,
    )
else:
    from ..paths import (
        get_hermes_home,
        get_zerofactory_db_path,
        get_zerofactory_stop_marker_root,
    )

from .approval_notices import approval_binding_path
from .config import _active_workers, _log, _runtime_state

if __package__ == "dispatcher":
    from zf_wincompat import (
        IS_WINDOWS,
        LOCK_EX as _WIN_LOCK_EX,
        LOCK_UN as _WIN_LOCK_UN,
        flock as _win_flock,
    )
    from zf_wincompat import is_pid_alive as _win_pid_alive
else:
    from ..zf_wincompat import (  # type: ignore
        IS_WINDOWS,
        LOCK_EX as _WIN_LOCK_EX,
        LOCK_UN as _WIN_LOCK_UN,
        flock as _win_flock,
    )
    from ..zf_wincompat import is_pid_alive as _win_pid_alive  # type: ignore

_WINDOWS_JOB_GUARDIANS = _runtime_state.windows_job_guardians
_active_workers_lock = _runtime_state.active_workers_lock

if IS_WINDOWS:
    _MARKER_LOCK_EX = _WIN_LOCK_EX
    _MARKER_LOCK_UN = _WIN_LOCK_UN
    _marker_flock = _win_flock
else:
    import fcntl

    _MARKER_LOCK_EX = fcntl.LOCK_EX
    _MARKER_LOCK_UN = fcntl.LOCK_UN
    _marker_flock = fcntl.flock

_STOP_MARKER_MAX_AGE_SECONDS = 24 * 60 * 60
_STOP_MARKER_NAME = re.compile(r"task-([0-9a-f]{64})\.(?:stop|cleanup)\Z")
_GROUP_ABSENCE_STABLE_SAMPLES = 2
_GROUP_ABSENCE_POLL_SECONDS = 0.05


class StopMarkerError(OSError):
    """A marker-store failure that must prevent an unsafe worker stop."""

    # Module aliases can load this source under different names, so callers
    # must not depend on exception class identity to recognize this failure.
    is_stop_marker_error = True


class ProcessGroupSignalSentUnconfirmed(RuntimeError):
    """At least one worker signal was sent, but teardown could not be confirmed."""




_StopMarkerAttempt = dict[str, int | float | str]


def _effective_marker_db_path(db_path: str | Path | None = None) -> Path:
    raw_path = get_zerofactory_db_path() if db_path is None else db_path
    return Path(raw_path).expanduser().resolve()


def database_path_for_connection(
    conn: sqlite3.Connection, fallback: str | Path | None = None
) -> Path:
    """Resolve the main SQLite file path without consulting environment overrides."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError("Cannot determine the database path for worker markers") from exc
    if row and row[2]:
        return Path(row[2]).expanduser().resolve()
    # SQLite in-memory connections have no file identity; use the caller's
    # known path when available, otherwise use the configured path.
    return _effective_marker_db_path(fallback)
_WORKER_DB_PATH_ATTR = "_zerofactory_worker_db_path"


def _proc_stat(
    pid: int,
) -> tuple[tuple[int, int, int], bytes, int | None] | None | object:
    """Read identity, leader state, and thread count from one Linux stat sample."""
    try:
        data = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return _PROC_STAT_UNKNOWN
    end = data.rfind(b")")
    if end < 0:
        return _PROC_STAT_UNKNOWN
    fields = data[end + 1 :].split()
    # Fields after comm start at field 3; num_threads is field 20 and
    # starttime is field 22.
    if len(fields) <= 19 or len(fields[0]) != 1:
        return _PROC_STAT_UNKNOWN
    try:
        identity = int(fields[19]), int(fields[2]), int(fields[3])
    except ValueError:
        return _PROC_STAT_UNKNOWN
    try:
        threads = int(fields[17])
    except ValueError:
        threads = None
    return identity, fields[0], threads


def _proc_stat_identity(pid: int) -> tuple[int, int, int] | None | object:
    """Return proc identity, None if gone, or an unknown sentinel on read errors."""
    proc_stat = _proc_stat(pid)
    return proc_stat[0] if isinstance(proc_stat, tuple) else proc_stat


def _kernel_boot_id() -> str | None:
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="ascii"
        ).strip()
    except (OSError, UnicodeError):
        return None
    return value or None
def _pid_namespace_identity(pid: int) -> tuple[int, int] | None:
    """Return the PID namespace visible through procfs for a process."""
    if sys.platform != "linux":
        return None
    try:
        namespace = Path(f"/proc/{pid}/ns/pid").stat()
    except OSError:
        return None
    return int(namespace.st_dev), int(namespace.st_ino)


def _proc_self_resolves_to_pid(pid: int) -> bool:
    """Verify procfs is mounted for this PID namespace, not merely self-named."""
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return False

    nstgid_values: list[str] | None = None
    for line in status.splitlines():
        if line.startswith("NStgid:"):
            if nstgid_values is not None:
                return False
            nstgid_values = line.partition(":")[2].split()
    # NStgid is ordered from the procfs mount's namespace inward. A singleton
    # matching getpid() proves procfs is mounted in the caller's own namespace;
    # an ancestor mount has additional entries, even if its PID collides.
    if nstgid_values != [str(pid)]:
        return False
    try:
        return os.readlink("/proc/self") == str(pid)
    except OSError:
        return False
def _procfs_matches_pid_namespace(namespace: tuple[int, int]) -> bool:
    """Confirm procfs PID lookups address this process in the expected namespace."""
    pid = os.getpid()
    return (
        _proc_self_resolves_to_pid(pid)
        and _pid_namespace_identity(pid) == namespace
    )


def _procfs_group_exempts_current_thread(gid: bytes) -> bool:
    if not gid.isdigit():
        return False
    try:
        # mountinfo shows initial-namespace GIDs; do not compare them with
        # remapped IDs from a different user namespace.
        if Path("/proc/thread-self/gid_map").read_bytes().split() != [
            b"0",
            b"0",
            b"4294967295",
        ]:
            return False
        group = int(gid)
        # procfs can render an invalid mount GID as the overflow GID.
        if group == int(Path("/proc/sys/kernel/overflowgid").read_bytes()):
            return False
        status = Path("/proc/thread-self/status").read_bytes()
        for line in status.splitlines():
            name, _, value = line.partition(b":")
            if name == b"Gid":
                # Linux checks the filesystem GID, which normally equals EGID.
                gids = value.split()
                if len(gids) == 4 and int(gids[3]) == group:
                    return True
            elif name == b"Groups":
                return any(int(member) == group for member in value.split())
    except (OSError, ValueError):
        pass
    return False


def _procfs_mount_allows_complete_census() -> bool:
    """Reject procfs mounts that can hide PID entries or their identity data."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_bytes()
    except OSError:
        return False

    mounts: dict[bytes, tuple[bytes, bytes]] = {}
    pid_mounts: list[bytes] = []
    proc_mounts: dict[bytes, tuple[bytes, bytes, bytes, bytes, bytes]] = {}
    for line in mountinfo.splitlines():
        mount_fields = line.split(None, 5)
        if (
            len(mount_fields) < 6
            or not mount_fields[0].isdigit()
            or not mount_fields[1].isdigit()
            or mount_fields[0] in mounts
        ):
            return False
        mount_id, parent_id, _, _, mountpoint, _ = mount_fields
        mounts[mount_id] = parent_id, mountpoint
        if mountpoint != b"/proc":
            if (
                mountpoint.startswith(b"/proc/")
                and mountpoint[6:].split(b"/", 1)[0].isdigit()
            ):
                pid_mounts.append(mount_id)
            continue
        mount, separator, filesystem = line.partition(b" - ")
        mount_fields = mount.split()
        filesystem_fields = filesystem.split(None, 2)
        if (
            not separator
            or len(mount_fields) < 6
            or len(filesystem_fields) != 3
        ):
            return False

        proc_mounts[mount_fields[0]] = (
            mount_fields[1],
            mount_fields[3],
            mount_fields[5],
            filesystem_fields[0],
            filesystem_fields[2],
        )

    # In mountinfo, an overmount's parent is the mount it covers. Validate
    # the exposed mount only when the entries form one unambiguous stack.
    top_mounts = proc_mounts.keys() - {mount[0] for mount in proc_mounts.values()}
    if len(top_mounts) != 1:
        return False
    top = mount_id = top_mounts.pop()
    for _ in proc_mounts:
        if mount_id not in proc_mounts:
            return False
        mount_id = proc_mounts[mount_id][0]
    if mount_id in mounts and mounts[mount_id][1] != b"/":
        return False

    # A PID submount on a covered /proc is hidden from path lookup. Reject
    # masks on the exposed mount and anything not traceable to this stack.
    for mount_id in pid_mounts:
        seen: set[bytes] = set()
        while mount_id not in proc_mounts:
            if mount_id in seen or mount_id not in mounts:
                return False
            seen.add(mount_id)
            parent_id, path = mounts[mount_id]
            parent = mounts.get(parent_id)
            if parent is None or not (
                path == parent[1] or path.startswith(parent[1].rstrip(b"/") + b"/")
            ):
                return False
            mount_id = parent_id
        if mount_id == top:
            return False

    _, root, mount_options, fstype, super_options = proc_mounts[top]
    if root != b"/" or fstype != b"proc":
        return False
    proc_options: dict[bytes, bytes] = {}
    for is_superblock, options in ((False, mount_options), (True, super_options)):
        for option in options.split(b","):
            name, _, value = option.partition(b"=")
            if name == b"subset":
                return False
            if name in (b"hidepid", b"gid"):
                if name in proc_options or (name == b"gid" and not is_superblock):
                    return False
                proc_options[name] = value
    hidepid = proc_options.get(b"hidepid", b"off")
    return hidepid in (b"0", b"off") or (
        # The kernel ignores the group exemption for ptraceable-only mounts.
        hidepid in (b"1", b"noaccess", b"2", b"invisible")
        and _procfs_group_exempts_current_thread(proc_options.get(b"gid", b"0"))
    )


def worker_identity_capture_supported() -> bool:
    """Whether this host can capture and resolve a managed worker identity."""
    if IS_WINDOWS:
        return True
    if sys.platform != "linux":
        return False
    pid = os.getpid()
    return (
        _proc_self_resolves_to_pid(pid)
        and isinstance(_proc_stat_identity(pid), tuple)
        and _kernel_boot_id() is not None
        and _pid_namespace_identity(pid) is not None
        and _procfs_mount_allows_complete_census()
    )


def _identity_pid_namespace(
    identity: Mapping[str, Any] | None,
) -> tuple[int, int] | None:
    if not isinstance(identity, Mapping):
        return None
    raw = identity.get("pid_namespace")
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    device, inode = raw
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in (device, inode)
    ):
        return None
    return int(device), int(inode)



def _windows_job_object_name(token: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid worker job token")
    return f"Global\\ZeroFactoryWorker-{token}"


def _windows_close_handle(handle: Any) -> None:
    if not handle:
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)


def _windows_open_job_object(token: str, access: int) -> Any | None:
    """Open a worker Job Object in the cross-session global namespace."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenJobObjectW.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.OpenJobObjectW.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    job = kernel32.OpenJobObjectW(access, False, _windows_job_object_name(token))
    if job:
        return job
    error = ctypes.get_last_error()
    if error == 2:
        return None
    raise OSError(error, "OpenJobObjectW failed")


def _windows_job_active_processes(job: Any) -> int | None:
    """Return Job Object active process count, or None when it cannot be queried."""
    import ctypes
    from ctypes import wintypes

    class BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        wintypes.INT,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    info = BasicAccountingInformation()
    if not kernel32.QueryInformationJobObject(
        job, 1, ctypes.byref(info), ctypes.sizeof(info), None
    ):
        return None
    return int(info.ActiveProcesses)

def _windows_job_contains_pid(
    job: Any, pid: int, expected_creation_time: int | None = None
) -> bool:
    """Prove a live PID is a member of this exact Job Object."""
    if not IS_WINDOWS or not is_signal_safe_target(pid):
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.IsProcessInJob.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    ]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    process = kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return False
    try:
        in_job = wintypes.BOOL()
        if not kernel32.IsProcessInJob(process, job, ctypes.byref(in_job)):
            return False
        if not in_job.value:
            return False
        if expected_creation_time is None:
            return True
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            process,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return False
        actual_creation_time = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return actual_creation_time == expected_creation_time
    finally:
        kernel32.CloseHandle(process)


def _windows_create_job_object(token: str) -> Any:
    """Create a uniquely named Job Object with explicit managed teardown."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    job = kernel32.CreateJobObjectW(None, _windows_job_object_name(token))
    error = ctypes.get_last_error()
    if not job:
        raise OSError(error, "CreateJobObjectW failed")
    if error == 183:
        _windows_close_handle(job)
        raise RuntimeError("Worker Job Object name already exists")

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    info = ExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = 0
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        wintypes.INT,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    if not kernel32.SetInformationJobObject(
        job, 9, ctypes.byref(info), ctypes.sizeof(info)
    ):
        error = ctypes.get_last_error()
        _windows_close_handle(job)
        raise OSError(error, "SetInformationJobObject failed")
    return job


def _windows_assign_process_to_job(job: Any, proc: subprocess.Popen) -> bool:
    """Assign and verify a still-suspended worker before it can create children."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.IsProcessInJob.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    ]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    if not kernel32.AssignProcessToJobObject(job, proc._handle):
        return False
    is_member = wintypes.BOOL()
    return bool(
        kernel32.IsProcessInJob(proc._handle, job, ctypes.byref(is_member))
        and is_member.value
    )


def _windows_resume_suspended_process(pid: int) -> bool:
    """Resume the only primary thread of a CREATE_SUSPENDED process."""
    import ctypes
    from ctypes import wintypes

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Thread32First.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ThreadEntry32),
    ]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ThreadEntry32),
    ]
    kernel32.Thread32Next.restype = wintypes.BOOL
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return False
    thread_id: int | None = None
    try:
        entry = ThreadEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                if thread_id is not None:
                    return False
                thread_id = int(entry.th32ThreadID)
            more = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    if thread_id is None:
        return False

    thread = kernel32.OpenThread(0x0002, False, thread_id)  # THREAD_SUSPEND_RESUME
    if not thread:
        return False
    try:
        previous_count = kernel32.ResumeThread(thread)
        return previous_count == 1
    finally:
        kernel32.CloseHandle(thread)


def _windows_job_done_path(
    token: str, db_path: str | Path | None = None
) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid worker job token")
    database = _effective_marker_db_path(db_path)
    return (
        database.parent
        / f".{database.name}.zerofactory"
        / f"worker_job_{token}.done"
    )


def _windows_boot_identity() -> str | None:
    """Return the kernel boot time as a stable per-boot Windows identity."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        class SystemTimeOfDayInformation(ctypes.Structure):
            _fields_ = [
                ("BootTime", ctypes.c_longlong),
                ("CurrentTime", ctypes.c_longlong),
                ("TimeZoneBias", ctypes.c_longlong),
                ("TimeZoneId", ctypes.c_ulong),
                ("Reserved", ctypes.c_ulong),
                ("BootTimeBias", ctypes.c_ulonglong),
                ("SleepTimeBias", ctypes.c_ulonglong),
            ]

        ntdll = ctypes.WinDLL("ntdll")
        query = ntdll.NtQuerySystemInformation
        query.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        query.restype = ctypes.c_long
        info = SystemTimeOfDayInformation()
        status = query(3, ctypes.byref(info), ctypes.sizeof(info), None)
        if status != 0 or info.BootTime <= 0:
            return None
        return f"{info.BootTime:016x}"
    except Exception:
        return None


def _windows_identity_boot_id(
    identity: Mapping[str, Any] | None,
) -> str | None:
    if not isinstance(identity, Mapping):
        return None
    boot_id = identity.get("boot_id")
    if (
        identity.get("platform") == "windows"
        and identity.get("version") == _WORKER_WINDOWS_IDENTITY_VERSION
        and isinstance(boot_id, str)
        and re.fullmatch(r"[0-9a-f]{16}", boot_id)
    ):
        return boot_id
    return None


def _windows_job_done_marker_confirmed(
    token: str,
    db_path: str | Path | None = None,
    boot_id: str | None = None,
) -> bool:
    """Require stable, token- and boot-matched completion evidence."""
    path = _windows_job_done_path(token, db_path)
    for sample in range(_GROUP_ABSENCE_STABLE_SAMPLES):
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return False
            contents = path.read_text(encoding="ascii").strip().splitlines()
            if not contents or contents[0] != token:
                return False
            marker_boot_id = contents[1] if len(contents) == 2 else None
            if len(contents) > 2:
                return False
            if boot_id is not None and marker_boot_id != boot_id:
                return False
            if marker_boot_id is not None and not re.fullmatch(
                r"[0-9a-f]{16}", marker_boot_id
            ):
                return False
        except (OSError, UnicodeError):
            return False
        if sample + 1 < _GROUP_ABSENCE_STABLE_SAMPLES:
            time.sleep(_GROUP_ABSENCE_POLL_SECONDS)
    return True


def _windows_process_exit_is_stable(
    pid: int,
    expected_creation_time: int | None = None,
    proc: subprocess.Popen | None = None,
) -> bool:
    for sample in range(_GROUP_ABSENCE_STABLE_SAMPLES):
        if expected_creation_time is None:
            exited = _windows_process_has_exited(pid) is True
        else:
            actual_creation_time = _windows_process_creation_time(pid)
            exited = (
                actual_creation_time != expected_creation_time
                if actual_creation_time is not None
                else _windows_process_has_exited(pid) is True
            )
            if (
                not exited
                and proc is not None
                and getattr(proc, "pid", None) == pid
            ):
                exited = (
                    _windows_pinned_process_has_exited(
                        proc, expected_creation_time
                    )
                    is True
                )
        if not exited:
            return False
        if sample + 1 < _GROUP_ABSENCE_STABLE_SAMPLES:
            time.sleep(_GROUP_ABSENCE_POLL_SECONDS)
    return True


def _windows_job_absence_is_confirmed(
    token: str,
    pid: int | None,
    expected_creation_time: int | None = None,
    db_path: str | Path | None = None,
    boot_id: str | None = None,
) -> bool:
    """A proven reboot or token-bound guardian marker confirms name loss."""
    if boot_id is not None:
        current_boot_id = _windows_boot_identity()
        if current_boot_id is None:
            return False
        if current_boot_id != boot_id:
            return True
    if not _windows_job_done_marker_confirmed(token, db_path, boot_id):
        return False
    return pid is None or _windows_process_exit_is_stable(
        pid, expected_creation_time
    )


def windows_job_tree_gone(
    token: str,
    db_path: str | Path | None = None,
    boot_id: str | None = None,
) -> bool:
    """Confirm an empty named job or proven completion after name loss."""
    if not IS_WINDOWS or not re.fullmatch(r"[0-9a-f]{32}", token):
        return False
    try:
        job = _windows_open_job_object(token, 0x0004)  # JOB_OBJECT_QUERY
    except (OSError, ValueError):
        return False
    if job is None:
        return _windows_job_absence_is_confirmed(
            token, None, db_path=db_path, boot_id=boot_id
        )
    try:
        return _windows_job_active_processes(job) == 0
    finally:
        _windows_close_handle(job)


def _windows_job_reservation_boot_id(
    token: str, db_path: str | Path | None = None
) -> str | None:
    """Read the boot identity persisted before a named Job can exist."""
    path = _windows_job_done_path(token, db_path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        contents = path.read_text(encoding="ascii").strip().splitlines()
    except (OSError, UnicodeError):
        return None
    if (
        len(contents) == 3
        and contents[0] == token
        and contents[2] == "reserved"
        and re.fullmatch(r"[0-9a-f]{16}", contents[1])
    ):
        return contents[1]
    return None


def windows_job_tree_active(
    token: str, db_path: str | Path | None = None
) -> bool:
    """Return true for a live or unknown Job; only proven absence is inactive."""
    if not IS_WINDOWS or not re.fullmatch(r"[0-9a-f]{32}", token):
        return True
    try:
        job = _windows_open_job_object(token, 0x0004)  # JOB_OBJECT_QUERY
    except (OSError, ValueError):
        return True
    if job is None:
        if _windows_job_done_marker_confirmed(token, db_path):
            return False
        reserved_boot_id = _windows_job_reservation_boot_id(token, db_path)
        current_boot_id = _windows_boot_identity()
        return (
            reserved_boot_id is None
            or current_boot_id is None
            or reserved_boot_id == current_boot_id
        )
    try:
        active = _windows_job_active_processes(job)
        return active is None or active > 0
    finally:
        _windows_close_handle(job)

def _reserve_windows_job_done_path(
    token: str, db_path: str | Path | None = None, boot_id: str | None = None
) -> Path:
    path = _windows_job_done_path(token, db_path)
    if boot_id is None or not re.fullmatch(r"[0-9a-f]{16}", boot_id):
        raise OSError("Could not persist Windows Job boot identity")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = path.read_text(encoding="ascii").strip().splitlines()
        if existing and existing[0] == token:
            path.unlink(missing_ok=True)
    except (OSError, UnicodeError):
        pass
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, f"{token}\n{boot_id}\nreserved".encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def _spawn_windows_job_guardian(
    job_handle: int,
    token: str,
    db_path: str | Path | None = None,
    boot_id: str | None = None,
) -> subprocess.Popen:
    """Launch an out-of-job monitor that keeps the named handle open."""
    wrapper_py = Path(__file__).with_name("_worker_wrapper.py")
    startupinfo = subprocess.STARTUPINFO()
    startup_attributes = dict(getattr(startupinfo, "lpAttributeList", None) or {})
    inherited_handles = list(startup_attributes.get("handle_list", ()))
    if job_handle not in inherited_handles:
        inherited_handles.append(job_handle)
    startup_attributes["handle_list"] = inherited_handles
    startupinfo.lpAttributeList = startup_attributes
    os.set_handle_inheritable(job_handle, True)
    try:
        return subprocess.Popen(
            [
                sys.executable,
                str(wrapper_py),
                "--job-guardian",
                str(job_handle),
                f"{token}\n{boot_id}" if boot_id is not None else token,
                str(_windows_job_done_path(token, db_path)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            startupinfo=startupinfo,
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            ),
        )
    finally:
        os.set_handle_inheritable(job_handle, False)



def _windows_terminate_job_handle(job: Any) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    return bool(kernel32.TerminateJobObject(job, 1))


def _spawn_windows_job_process(
    cmd: list[str],
    *,
    token: str,
    db_path: str | Path | None = None,
    **popen_kwargs: Any,
) -> subprocess.Popen:
    """Start a suspended wrapper in a Job Object and an out-of-job guardian."""
    if not IS_WINDOWS:
        raise OSError("Windows Job Object spawning is only available on Windows")
    database = _effective_marker_db_path(db_path)
    boot_id = _windows_boot_identity()
    if boot_id is None:
        raise OSError("Could not capture Windows boot identity")
    job = _windows_create_job_object(token)
    proc: subprocess.Popen | None = None
    guardian: subprocess.Popen | None = None
    assigned = False
    done_path: Path | None = None
    try:
        done_path = _reserve_windows_job_done_path(token, database, boot_id)
        creationflags = int(popen_kwargs.pop("creationflags", 0))
        job_handle = int(job)
        startupinfo = popen_kwargs.pop("startupinfo", None)
        if startupinfo is None:
            startupinfo = subprocess.STARTUPINFO()
        startup_attributes = dict(
            getattr(startupinfo, "lpAttributeList", None) or {}
        )
        inherited_handles = list(startup_attributes.get("handle_list", ()))
        if job_handle not in inherited_handles:
            inherited_handles.append(job_handle)
        startup_attributes["handle_list"] = inherited_handles
        startupinfo.lpAttributeList = startup_attributes
        popen_kwargs["close_fds"] = True
        child_env = dict(popen_kwargs.get("env") or os.environ)
        child_env[_WINDOWS_JOB_HANDLE_ENV] = str(job_handle)
        popen_kwargs["env"] = child_env
        os.set_handle_inheritable(job_handle, True)
        try:
            proc = subprocess.Popen(
                cmd,
                creationflags=creationflags | 0x00000004,
                startupinfo=startupinfo,
                **popen_kwargs,
            )
        finally:
            os.set_handle_inheritable(job_handle, False)
        setattr(proc, _WORKER_JOB_HANDLE_ATTR, job)
        setattr(proc, _WORKER_JOB_TOKEN_ATTR, token)
        setattr(proc, _WORKER_JOB_DB_PATH_ATTR, os.fspath(database))
        setattr(proc, _WORKER_JOB_BOOT_ID_ATTR, boot_id)
        if not _windows_assign_process_to_job(job, proc):
            raise OSError("Could not confirm worker Job Object assignment")
        assigned = True
        guardian = _spawn_windows_job_guardian(
            job_handle, token, database, boot_id
        )
        setattr(proc, _WORKER_JOB_GUARDIAN_ATTR, guardian)
        _WINDOWS_JOB_GUARDIANS[token] = guardian
        if (
            not is_signal_safe_target(getattr(guardian, "pid", None))
            or _windows_process_creation_time(guardian.pid) is None
        ):
            raise OSError("Could not capture guardian process identity")
        if not _windows_resume_suspended_process(proc.pid):
            raise OSError("Could not resume Job Object-pinned worker")
        return proc
    except BaseException as setup_error:
        if proc is not None:
            try:
                identity = _worker_identity_for_process(proc, database, token)
            except Exception:
                identity = None
            if identity is not None:
                identity = dict(identity)
                # A failed assignment cannot prove the suspended root belongs
                # to this Job Object.
                identity["job_membership_confirmed"] = assigned
                try:
                    setattr(proc, _WORKER_IDENTITY_ATTR, identity)
                except Exception:
                    pass
            if assigned:
                try:
                    _windows_terminate_job_handle(job)
                except Exception:
                    pass
            else:
                try:
                    proc.kill()
                except Exception:
                    pass
            process_waited = False
            try:
                proc.wait(timeout=5)
                process_waited = True
            except Exception:
                expected_creation_time = (
                    identity.get("creation_time")
                    if isinstance(identity, Mapping)
                    else None
                )
                if type(expected_creation_time) is int:
                    process_waited = (
                        _windows_pinned_process_has_exited(
                            proc, expected_creation_time
                        )
                        is True
                    )
            try:
                active_processes = _windows_job_active_processes(job)
                job_empty = type(active_processes) is int and active_processes == 0
            except Exception:
                job_empty = False
            guardian_exited = True
            if guardian is not None:
                try:
                    guardian.wait(timeout=5)
                except Exception:
                    pass
                try:
                    guardian_exited = guardian.poll() is not None
                except Exception:
                    guardian_exited = False
                if guardian_exited:
                    _WINDOWS_JOB_GUARDIANS.pop(token, None)
            if not (process_waited and job_empty and guardian_exited):
                raise WorkerTeardownUnconfirmed(
                    f"Windows worker setup failed and teardown is unconfirmed: {setup_error}",
                    pid=getattr(proc, "pid", None),
                    identity=identity,
                    db_path=database,
                    process=proc,
                ) from setup_error
        if guardian is not None:
            try:
                guardian_exited = guardian.poll() is not None
            except Exception:
                guardian_exited = False
            if guardian_exited:
                _WINDOWS_JOB_GUARDIANS.pop(token, None)
        if done_path is not None and guardian is None:
            try:
                done_path.unlink(missing_ok=True)
            except OSError:
                pass
        _windows_close_handle(job)
        raise


def _close_local_windows_job_handle(proc: subprocess.Popen) -> None:
    # Atomically take ownership before CloseHandle: another thread may be
    # waiting on the same Job's guardian while stop or transfer releases it.
    job = vars(proc).pop(_WORKER_JOB_HANDLE_ATTR, None)
    if job is not None:
        _windows_close_handle(job)


def _close_windows_job_for_process(
    proc: subprocess.Popen | None, *, wait_for_guardian: bool = False
) -> None:
    if not IS_WINDOWS or proc is None:
        return
    _close_local_windows_job_handle(proc)
    if wait_for_guardian:
        guardian = getattr(proc, _WORKER_JOB_GUARDIAN_ATTR, None)
        if guardian is not None:
            try:
                guardian.wait(timeout=5)
            except Exception:
                pass
            if guardian.poll() is not None:
                token = getattr(proc, _WORKER_JOB_TOKEN_ATTR, None)
                if isinstance(token, str):
                    _WINDOWS_JOB_GUARDIANS.pop(token, None)
                try:
                    delattr(proc, _WORKER_JOB_GUARDIAN_ATTR)
                except AttributeError:
                    pass

def transfer_windows_job_handle_to_guardian(
    proc: subprocess.Popen | None,
) -> bool:
    """Drop the local Job handle only while a live guardian owns another."""
    if not IS_WINDOWS:
        return True
    if proc is None:
        return False
    attributes = vars(proc)
    token = attributes.get(_WORKER_JOB_TOKEN_ATTR)
    guardian = attributes.get(_WORKER_JOB_GUARDIAN_ATTR)
    if (
        not isinstance(token, str)
        or guardian is None
        or _WINDOWS_JOB_GUARDIANS.get(token) is not guardian
    ):
        return False
    try:
        if guardian.poll() is not None:
            return False
    except Exception:
        return False
    _close_local_windows_job_handle(proc)
    return True



def _windows_process_creation_time(pid: int) -> int | None:
    """Return a pinned Windows process creation time in FILETIME ticks."""
    if not IS_WINDOWS or not is_signal_safe_target(pid):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        access = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(access, False, pid)
        if not handle:
            return None
        try:
            created = wintypes.FILETIME()
            exited = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            if not k32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _windows_process_has_exited(pid: int) -> bool | None:
    """Confirm Windows process exit; inaccessible is unknown, never gone."""
    if not IS_WINDOWS or not is_signal_safe_target(pid):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87
        try:
            exit_code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return None
            return exit_code.value != 259
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


class _WindowsPinnedProcessState(enum.Enum):
    MISMATCH = enum.auto()
    EXITED = enum.auto()
    LIVE = enum.auto()


def observe_windows_worker(pid: int, identity: Mapping[str, Any]) -> bool:
    """Observe the attached leader without opening a signal-capable handle."""
    if not IS_WINDOWS:
        return False

    import ctypes
    from ctypes import wintypes

    fields = _windows_identity_fields(identity)
    boot = _windows_identity_boot_id(identity)
    if (
        not fields
        or fields[0] != pid
        or not boot
        or boot != _windows_boot_identity()
        or not _windows_job_membership_confirmed(identity)
    ):
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return False
    try:
        return (
            _windows_pinned_process_state(kernel, handle, fields[1])
            is _WindowsPinnedProcessState.LIVE
        )
    finally:
        kernel.CloseHandle(handle)


def _windows_pinned_process_has_exited(
    proc: subprocess.Popen | SimpleNamespace, expected_creation_time: int
) -> bool | None:
    """Check exit status on this Popen's pinned handle and verify its identity."""
    if (
        not IS_WINDOWS
        or not is_signal_safe_target(getattr(proc, "pid", None))
        or type(expected_creation_time) is not int
        or expected_creation_time < 0
    ):
        return None
    raw_handle = getattr(proc, "_handle", None)
    if raw_handle in (None, 0, -1):
        return None
    try:
        import ctypes

        state = _windows_pinned_process_state(
            ctypes.WinDLL("kernel32", use_last_error=True),
            int(raw_handle),
            expected_creation_time,
        )
    except Exception:
        return None
    if state is None:
        return None
    return state is _WindowsPinnedProcessState.EXITED


def _windows_pinned_process_state(
    kernel32: Any, handle: int, expected_creation_time: int
) -> _WindowsPinnedProcessState | None:
    """Query identity and wait status on the same open process handle."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        actual_creation_time = (created.dwHighDateTime << 32) | created.dwLowDateTime
        if actual_creation_time != expected_creation_time:
            return _WindowsPinnedProcessState.MISMATCH
        wait_result = kernel32.WaitForSingleObject(handle, 0)
        if wait_result == 0:  # WAIT_OBJECT_0
            return _WindowsPinnedProcessState.EXITED
        if wait_result == 0x00000102:  # WAIT_TIMEOUT
            return _WindowsPinnedProcessState.LIVE
        return None
    except Exception:
        return None


def _worker_identity_for_process(
    proc: subprocess.Popen,
    db_path: str | Path | None,
    token: str,
) -> dict[str, Any] | None:
    """Snapshot the spawned worker identity for this platform and database."""
    pid = getattr(proc, "pid", None)
    if not is_signal_safe_target(pid) or not isinstance(token, str):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return None
    database = os.fspath(_effective_marker_db_path(db_path))
    if IS_WINDOWS:
        creation_time = _windows_process_creation_time(pid)
        boot_id = _windows_boot_identity()
        if creation_time is None or boot_id is None:
            return None
        return {
            "version": _WORKER_WINDOWS_IDENTITY_VERSION,
            "platform": "windows",
            "db_path": database,
            "pid": pid,
            "token": token,
            "creation_time": creation_time,
            "boot_id": boot_id,
        }
    if sys.platform != "linux" or not worker_identity_capture_supported():
        return None
    return _linux_detached_process_identity(pid, database, token)


def _linux_detached_process_identity(
    pid: int, database: str, token: str
) -> dict[str, Any] | None:
    stat_identity = _proc_stat_identity(pid)
    boot_id = _kernel_boot_id()
    worker_namespace = _pid_namespace_identity(pid)
    current_namespace = _pid_namespace_identity(os.getpid())
    if (
        not isinstance(stat_identity, tuple)
        or boot_id is None
        or worker_namespace is None
        or worker_namespace != current_namespace
    ):
        return None
    start_ticks, pgid, session = stat_identity
    if pgid != pid or session != pid:
        return None
    return {
        "version": _WORKER_IDENTITY_VERSION,
        "db_path": database,
        "pid": pid,
        "pgid": pgid,
        "start_time": start_ticks,
        "boot_id": boot_id,
        "token": token,
        "pid_namespace": list(worker_namespace),
    }

def _set_active_worker_db_identity(
    proc: subprocess.Popen,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
) -> None:
    """Attach canonical DB ownership and optional persisted group identity."""
    setattr(proc, _WORKER_DB_PATH_ATTR, os.fspath(_effective_marker_db_path(db_path)))
    if identity is not None:
        setattr(proc, _WORKER_IDENTITY_ATTR, dict(identity))


def _register_active_worker(
    task_id: str,
    proc: subprocess.Popen,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
) -> bool:
    """Register a worker, replacing only a proven-resolved prior execution."""
    database = _effective_marker_db_path(db_path)
    existing = _active_workers.get(task_id)
    if existing is not None and existing is not proc:
        if _active_worker_db_identity(existing) != database:
            return False
        old_execution = getattr(existing, "_zerofactory_worker_execution_id", None)
        new_execution = getattr(proc, "_zerofactory_worker_execution_id", None)
        old_identity = getattr(existing, _WORKER_IDENTITY_ATTR, None)
        old_pid = getattr(existing, "pid", None)
        if (
            not isinstance(old_execution, str)
            or not old_execution
            or not isinstance(new_execution, str)
            or not new_execution
            or _active_worker_db_identity(proc) != database
            or old_execution == new_execution
            or not isinstance(old_identity, Mapping)
            or not _identity_matches_database(old_identity, database)
            or not is_signal_safe_target(old_pid)
            or _identity_pid(old_identity) != old_pid
            or not _worker_process_group_gone(existing, old_pid, old_identity)
            or not _cleanup_worker_process_state(
                task_id,
                old_pid,
                db_path=database,
                identity=old_identity,
                allow_stale_handle=True,
            )
        ):
            return False
    with _active_workers_lock:
        _set_active_worker_db_identity(proc, database, identity)
        _active_workers[task_id] = proc
    return True


def _active_worker_db_identity(proc: subprocess.Popen) -> Path | None:
    raw_path = getattr(proc, _WORKER_DB_PATH_ATTR, None)
    if not isinstance(raw_path, (str, os.PathLike)):
        return None
    try:
        return Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def get_worker_process_identity(
    task_id: str, *, db_path: str | Path | None = None
) -> dict[str, Any] | None:
    """Return a JSON-safe identity only for a handle owned by this DB."""
    proc = _active_workers.get(task_id)
    database = _effective_marker_db_path(db_path)
    if proc is None or _active_worker_db_identity(proc) != database:
        return None
    identity = getattr(proc, _WORKER_IDENTITY_ATTR, None)
    if not isinstance(identity, dict):
        return None
    if identity.get("db_path") != os.fspath(database):
        return None
    return dict(identity)



def _stop_marker_locations(
    db_path: str | Path | None = None,
) -> tuple[Path, Path]:
    raw_path = get_zerofactory_db_path() if db_path is None else db_path
    requested_path = Path(raw_path).expanduser().absolute()
    database = requested_path.resolve()
    root = get_zerofactory_stop_marker_root().expanduser().absolute()
    resolved_root = root.resolve()
    for candidate in (requested_path, database):
        for reserved_root in (root, resolved_root):
            try:
                candidate.relative_to(reserved_root)
            except ValueError:
                continue
            raise ValueError(
                "Database path is inside the reserved stop-marker directory: "
                f"{reserved_root}"
            )
    namespace = hashlib.sha256(os.fsencode(str(database))).hexdigest()
    return root, root / namespace


def _is_junction(path: Path) -> bool:
    """Recognize Windows directory junctions, which are not symbolic links."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return getattr(info, "st_reparse_tag", None) == mount_point_tag


def _ensure_stop_marker_dir(db_path: str | Path | None = None) -> Path:
    root, directory = _stop_marker_locations(db_path)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _is_junction(root) or root.is_symlink() or not root.is_dir():
        raise NotADirectoryError(f"Reserved stop-marker root is obstructed: {root}")
    directory.mkdir(mode=0o700, exist_ok=True)
    if _is_junction(directory) or directory.is_symlink() or not directory.is_dir():
        raise NotADirectoryError(
            f"Stop-marker database namespace is obstructed: {directory}"
        )
    return directory


def _open_windows_stop_marker_lock(lock_path: Path) -> int:
    """Open the lock leaf itself on Windows, never following a reparse point."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    handle = create_file(
        str(lock_path),
        0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
        0x1 | 0x2,  # FILE_SHARE_READ | FILE_SHARE_WRITE; prohibit replacement
        None,
        4,  # OPEN_ALWAYS
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    invalid_handle = ctypes.c_void_p(-1).value
    if handle == invalid_handle:
        error = ctypes.get_last_error()
        raise OSError(error, "Could not open stop-marker lock", str(lock_path))

    class _FileAttributeTagInfo(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

    get_info = kernel32.GetFileInformationByHandleEx
    get_info.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    get_info.restype = wintypes.BOOL
    info = _FileAttributeTagInfo()
    if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        error = ctypes.get_last_error()
        close_handle(handle)
        raise OSError(error, "Could not inspect stop-marker lock", str(lock_path))
    if info.FileAttributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        close_handle(handle)
        raise OSError(f"Stop-marker lock is a reparse point: {lock_path}")
    try:
        return msvcrt.open_osfhandle(
            int(handle), os.O_RDWR | getattr(os, "O_BINARY", 0)
        )
    except Exception:
        close_handle(handle)
        raise


@contextmanager
def _stop_marker_lock(root: Path):
    """Serialize marker replacement, consumption, and expiry across profiles."""
    lock_path = root / ".stop-marker.lock"
    fd: int | None = None
    try:
        if os.name == "nt":
            fd = _open_windows_stop_marker_lock(lock_path)
        else:
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(lock_path, flags, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StopMarkerError(f"Stop-marker lock is not a regular file: {lock_path}")
        _marker_flock(fd, _MARKER_LOCK_EX)
        try:
            yield
        finally:
            _marker_flock(fd, _MARKER_LOCK_UN)
    except StopMarkerError:
        raise
    except OSError as exc:
        raise StopMarkerError(f"Could not lock stop-marker store: {lock_path}") from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError as exc:
                raise StopMarkerError(
                    f"Could not close stop-marker lock: {lock_path}"
                ) from exc


@contextmanager
def _locked_stop_marker_dir(db_path: str | Path | None = None):
    try:
        directory = _ensure_stop_marker_dir(db_path)
        with _stop_marker_lock(directory.parent):
            # Recheck both managed directories after acquiring the shared lock.
            yield _ensure_stop_marker_dir(db_path)
    except StopMarkerError:
        raise
    except OSError as exc:
        raise StopMarkerError("Could not access stop-marker store") from exc


def _stop_markers_dir(db_path: str | Path | None = None) -> Path:
    return _stop_marker_locations(db_path)[1]


def _task_marker_hash(task_id: str) -> str:
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()


def _stop_marker_path(
    task_id: str, db_path: str | Path | None = None
) -> Path:
    return _stop_markers_dir(db_path) / f"task-{_task_marker_hash(task_id)}.stop"


def _read_marker_record(
    marker: Path, task_hash: str
) -> list[_StopMarkerAttempt] | None:
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StopMarkerError(f"Could not inspect stop-marker record: {marker}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise StopMarkerError(f"Stop-marker path is not a regular file: {marker}")
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(marker, flags)
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise StopMarkerError(
                    f"Stop-marker path is not a regular file: {marker}"
                )
            record = json.load(source)
    except FileNotFoundError:
        return None
    except StopMarkerError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise StopMarkerError(f"Malformed or unreadable stop-marker record: {marker}") from exc

    if not isinstance(record, dict) or record.get("task_hash") != task_hash:
        raise StopMarkerError(f"Malformed stop-marker record: {marker}")
    pid = record.get("pid")
    if type(pid) is not int or pid <= 0:
        raise StopMarkerError(f"Malformed stop-marker record: {marker}")
    if set(record) == {"task_hash", "pid"}:
        # Read records written before attempt-scoped ownership was introduced.
        return [
            {
                "attempt_id": f"legacy-{pid}",
                "pid": pid,
                "created_at": info.st_mtime,
            }
        ]

    if set(record) != {"task_hash", "pid", "attempts"}:
        raise StopMarkerError(f"Malformed stop-marker record: {marker}")
    attempts = record["attempts"]
    if not isinstance(attempts, list) or not attempts:
        raise StopMarkerError(f"Malformed stop-marker record: {marker}")
    result: list[_StopMarkerAttempt] = []
    seen_ids: set[str] = set()
    for attempt in attempts:
        created_at = attempt.get("created_at") if isinstance(attempt, dict) else None
        finite_timestamp = False
        if type(created_at) in (int, float):
            try:
                finite_timestamp = math.isfinite(created_at)
            except OverflowError:
                pass
        attempt_fields = set(attempt) if isinstance(attempt, dict) else set()
        if (
            not isinstance(attempt, dict)
            or attempt_fields
            not in (
                {"attempt_id", "pid", "created_at"},
                {"attempt_id", "pid", "created_at", "execution_id"},
            )
            or not isinstance(attempt.get("attempt_id"), str)
            or not attempt["attempt_id"]
            or attempt["attempt_id"] in seen_ids
            or type(attempt.get("pid")) is not int
            or attempt["pid"] <= 0
            or not finite_timestamp
            or (
                "execution_id" in attempt
                and (
                    not isinstance(attempt["execution_id"], str)
                    or not attempt["execution_id"]
                )
            )
        ):
            raise StopMarkerError(f"Malformed stop-marker record: {marker}")
        seen_ids.add(attempt["attempt_id"])
        result.append(attempt)
    if result[-1]["pid"] != pid:
        raise StopMarkerError(f"Malformed stop-marker record: {marker}")
    return result


def _write_marker_record(
    marker: Path, task_hash: str, attempts: list[_StopMarkerAttempt]
) -> None:
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{marker.name}.", suffix=".tmp", dir=marker.parent
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            json.dump(
                {
                    "task_hash": task_hash,
                    "pid": attempts[-1]["pid"],
                    "attempts": attempts,
                },
                tmp,
            )
            tmp.write("\n")
            tmp.flush()
        os.replace(tmp_path, marker)
        tmp_path = None
    except OSError as exc:
        raise StopMarkerError(f"Could not write stop-marker record: {marker}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _sweep_stale_stop_markers(db_path: str | Path | None = None) -> None:
    """Remove only expired, well-formed marker attempts in this DB namespace."""
    cutoff = time.time() - _STOP_MARKER_MAX_AGE_SECONDS
    with _locked_stop_marker_dir(db_path) as directory:
        for marker in directory.iterdir():
            match = _STOP_MARKER_NAME.fullmatch(marker.name)
            if match is None:
                continue
            try:
                info = marker.lstat()
            except OSError:
                # A bad matching leaf must not block cleanup for other tasks.
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            mtime = info.st_mtime
            try:
                attempts = _read_marker_record(marker, match.group(1))
            except StopMarkerError:
                # Sweeping is opportunistic; direct reads surface a task's own
                # corrupt or unreadable marker without blocking other records.
                continue
            if attempts is None:
                continue
            fresh = (
                []
                if mtime < cutoff
                else [
                    attempt
                    for attempt in attempts
                    if attempt["created_at"] >= cutoff
                ]
            )
            if len(fresh) == len(attempts):
                continue
            if fresh:
                try:
                    _write_marker_record(marker, match.group(1), fresh)
                except StopMarkerError:
                    continue
            else:
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    continue




def _read_stop_marker(
    task_id: str, db_path: str | Path | None = None
) -> int | None:
    task_hash = _task_marker_hash(task_id)
    with _locked_stop_marker_dir(db_path) as directory:
        attempts = _read_marker_record(directory / f"task-{task_hash}.stop", task_hash)
        return int(attempts[-1]["pid"]) if attempts else None


def mark_deliberate_stop(
    task_id: str | None,
    pid: int | None,
    db_path: str | Path | None = None,
    *,
    execution_id: str,
) -> str | None:
    """Record a stop attempt and return its cleanup token when it owns the entry."""
    if not task_id or not isinstance(execution_id, str) or not execution_id:
        return None
    try:
        stopped_pid = int(pid) if pid is not None else 0
    except (TypeError, ValueError):
        return None
    if stopped_pid <= 0:
        return None

    database = _effective_marker_db_path(db_path)
    task_hash = _task_marker_hash(str(task_id))
    _sweep_stale_stop_markers(database)
    token = uuid.uuid4().hex
    with _locked_stop_marker_dir(database) as directory:
        marker = directory / f"task-{task_hash}.stop"
        attempts = _read_marker_record(marker, task_hash) or []
        attempts.append(
            {
                "attempt_id": token,
                "pid": stopped_pid,
                "created_at": time.time(),
                "execution_id": execution_id,
            }
        )
        _write_marker_record(marker, task_hash, attempts)
    return token


def forget_deliberate_stop(
    task_id: str | None,
    pid: int | str | None,
    db_path: str | Path | None = None,
    *,
    attempt_id: str | None = None,
    execution_id: str,
) -> None:
    """Remove only the marker entry owned by this execution and attempt."""
    if not task_id or not attempt_id:
        return
    marker_pid = _as_pid(pid)
    if pid is not None and marker_pid is None:
        return
    task_hash = _task_marker_hash(str(task_id))
    with _locked_stop_marker_dir(db_path) as directory:
        marker = directory / f"task-{task_hash}.stop"
        attempts = _read_marker_record(marker, task_hash)
        if not attempts:
            return
        remaining = [
            attempt
            for attempt in attempts
            if not (
                attempt["attempt_id"] == attempt_id
                and (marker_pid is None or attempt["pid"] == marker_pid)
                and attempt.get("execution_id") == execution_id
            )
        ]
        if len(remaining) == len(attempts):
            return
        if remaining:
            _write_marker_record(marker, task_hash, remaining)
        else:
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                raise StopMarkerError(
                    f"Could not remove stop-marker record: {marker}"
                ) from exc


def _as_pid(pid: int | str | None) -> int | None:
    """Task metadata stores the worker pid as JSON: accept int or digit string."""
    try:
        value = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        return None
    return value if value is not None and value > 0 else None


def consume_deliberate_stop(
    task_id: str,
    pid: int | str | None,
    db_path: str | Path | None = None,
    *,
    execution_id: str,
) -> bool:
    """Consume matching stop attempts once for this worker PID and execution."""
    if not isinstance(execution_id, str) or not execution_id:
        return False
    reaped_pid = _as_pid(pid)
    if reaped_pid is None:
        return False
    task_hash = _task_marker_hash(task_id)
    with _locked_stop_marker_dir(db_path) as directory:
        marker = directory / f"task-{task_hash}.stop"
        attempts = _read_marker_record(marker, task_hash)
        if not attempts or not any(
            attempt["pid"] == reaped_pid
            and attempt.get("execution_id") == execution_id
            for attempt in attempts
        ):
            return False
        remaining = [
            attempt
            for attempt in attempts
            if not (
                attempt["pid"] == reaped_pid
                and attempt.get("execution_id") == execution_id
            )
        ]
        if remaining:
            _write_marker_record(marker, task_hash, remaining)
        else:
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                raise StopMarkerError(
                    f"Could not consume stop-marker record: {marker}"
                ) from exc
        return True

def mark_residual_group_cleanup(
    task_id: str | None,
    pid: int | None,
    db_path: str | Path | None = None,
) -> str | None:
    """Durably mark residual-descendant cleanup, not a deliberate worker stop."""
    if not task_id:
        return None
    try:
        cleanup_pid = int(pid) if pid is not None else 0
    except (TypeError, ValueError):
        return None
    if cleanup_pid <= 0:
        return None
    database = _effective_marker_db_path(db_path)
    task_hash = _task_marker_hash(str(task_id))
    _sweep_stale_stop_markers(database)
    token = uuid.uuid4().hex
    with _locked_stop_marker_dir(database) as directory:
        marker = directory / f"task-{task_hash}.cleanup"
        attempts = _read_marker_record(marker, task_hash) or []
        attempts.append(
            {"attempt_id": token, "pid": cleanup_pid, "created_at": time.time()}
        )
        _write_marker_record(marker, task_hash, attempts)
    return token


def forget_residual_group_cleanup(
    task_id: str | None,
    pid: int | str | None,
    db_path: str | Path | None = None,
    *,
    attempt_id: str | None = None,
) -> None:
    """Remove only the residual-cleanup marker attempt owned by this caller."""
    if not task_id or not attempt_id:
        return
    marker_pid = _as_pid(pid)
    if pid is not None and marker_pid is None:
        return
    task_hash = _task_marker_hash(str(task_id))
    with _locked_stop_marker_dir(db_path) as directory:
        marker = directory / f"task-{task_hash}.cleanup"
        attempts = _read_marker_record(marker, task_hash)
        if not attempts:
            return
        remaining = [
            attempt
            for attempt in attempts
            if not (
                attempt["attempt_id"] == attempt_id
                and (marker_pid is None or attempt["pid"] == marker_pid)
            )
        ]
        if len(remaining) == len(attempts):
            return
        if remaining:
            _write_marker_record(marker, task_hash, remaining)
        else:
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                raise StopMarkerError(
                    f"Could not remove residual-cleanup record: {marker}"
                ) from exc


def consume_residual_group_cleanup(
    task_id: str,
    pid: int | str | None,
    db_path: str | Path | None = None,
) -> bool:
    """Consume residual-cleanup evidence for this worker PID only."""
    cleanup_pid = _as_pid(pid)
    if cleanup_pid is None:
        return False
    task_hash = _task_marker_hash(task_id)
    with _locked_stop_marker_dir(db_path) as directory:
        marker = directory / f"task-{task_hash}.cleanup"
        attempts = _read_marker_record(marker, task_hash)
        if not attempts or not any(
            attempt["pid"] == cleanup_pid for attempt in attempts
        ):
            return False
        remaining = [
            attempt for attempt in attempts if attempt["pid"] != cleanup_pid
        ]
        if remaining:
            _write_marker_record(marker, task_hash, remaining)
        else:
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                raise StopMarkerError(
                    f"Could not consume residual-cleanup record: {marker}"
                ) from exc
        return True

class ProcessState(str, enum.Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    CRASHED = "CRASHED"



def _windows_parent_pid_map() -> dict[int, int] | None:
    """Snapshot process-parent IDs for Windows ancestry checks, or unknown."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ProcessEntry32W),
        ]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ProcessEntry32W),
        ]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            return None
        try:
            parents: dict[int, int] = {}
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return None
            while True:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    continue
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    return None
                return parents
        finally:
            kernel32.CloseHandle(snapshot)
    except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
        return None


def _pid_is_ancestor(pid: int) -> bool:
    """True when ``pid`` is this process or one of its parents.

    ``hermes zerofactory block <own task>`` runs as a tool command of the very
    worker whose task it transitions.  Tool commands get their own session, so
    the session guard does not see the relationship; the command then
    SIGTERMed its own worker mid-command and the reaper booked the stop as a
    crash.  Walking the parent chain catches that case.

    Windows has no ``/proc``: the same walk follows the parent PIDs recorded
    in a tool-help process snapshot.
    """
    if pid <= 1:
        return False
    my_pid = os.getpid()
    if pid in (my_pid, os.getppid()):
        return True
    if IS_WINDOWS:
        parents = _windows_parent_pid_map()
        if parents is None:
            # An unreadable snapshot cannot prove that the target is not an ancestor.
            return True
        current = my_pid
        for _ in range(64):
            ppid = parents.get(current, 0)
            if ppid <= 1:
                return False
            if ppid == pid:
                return True
            current = ppid
        return False
    if not Path("/proc/self/stat").exists():
        return False
    current = my_pid
    for _ in range(64):
        try:
            data = Path(f"/proc/{current}/stat").read_bytes()
            ppid = int(data[data.rfind(b")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        if ppid <= 1:
            return False
        if ppid == pid:
            return True
        current = ppid
    return False


def build_shell_wrapper(
    cmd: list[str], exit_prefix: Path | str, *, report_launch: bool = False
) -> list[str]:
    """Wrap command so an integer exit code is written atomically to ``<exit_prefix>.exit`` on exit.

    POSIX callers without launch reporting retain the shell wrapper's signal
    behavior. Task workers use the Python helper for the launch-status handshake.
    """
    if not IS_WINDOWS and not report_launch:
        script = (
            'prefix="$1"; shift; '
            'trap "rc=\\$?; printf \\"%d\\n\\" \\"\\$rc\\" > \\"${prefix}.exit.tmp\\" && '
            'mv \\"${prefix}.exit.tmp\\" \\"${prefix}.exit\\"; exit \\$rc" EXIT INT TERM; '
            '"$@"'
        )
        return ["sh", "-c", script, "zf-runner", str(exit_prefix)] + cmd

    wrapper_py = Path(__file__).with_name("_worker_wrapper.py")
    launch_flag = ["--report-launch"] if report_launch else []
    return [sys.executable, str(wrapper_py), str(exit_prefix), *launch_flag, *cmd]


def _identity_artifact_prefix(
    task_id: str,
    identity: Mapping[str, Any] | None,
    db_path: str | Path | None,
) -> Path | None:
    if identity is None:
        return get_hermes_home() / "logs" / f"worker_{task_id}"
    if not _identity_is_valid(identity) or not _identity_matches_database(
        identity, db_path if db_path is not None else identity.get("db_path")
    ):
        return None
    return get_hermes_home() / "logs" / f"worker_{task_id}.{identity['token']}"


def get_exit_file_path(
    task_id: str,
    *,
    identity: Mapping[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> Path:
    """Return the task's legacy or identity-scoped worker exit record path."""
    logs_dir = get_hermes_home() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    prefix = _identity_artifact_prefix(task_id, identity, db_path)
    if prefix is None:
        raise ValueError("Worker exit path identity does not match its database")
    return Path(f"{prefix}.exit")


def cleanup_process_artifacts(
    task_id: str,
    *,
    identity: Mapping[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Remove only artifacts whose per-worker identity is proven."""
    if identity is None:
        # A task ID alone cannot establish ownership of shared worker artifacts.
        return
    prefix = _identity_artifact_prefix(task_id, identity, db_path)
    if prefix is None:
        return
    try:
        approval_binding_path(task_id, identity["token"]).unlink(missing_ok=True)
    except OSError:
        pass
    for suffix in (".exit", ".exit.tmp", ".spawn", ".spawn.tmp", ".prompt"):
        path = Path(f"{prefix}{suffix}")
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _cleanup_worker_process_state(
    task_id: str,
    pid: int | None,
    *,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    allow_stale_handle: bool = False,
) -> bool:
    """Clean identity-owned artifacts and release only its matching registry slot."""
    database = _effective_marker_db_path(db_path)
    if (
        identity is None
        or not _identity_is_valid(identity)
        or not _identity_matches_database(identity, database)
    ):
        return False
    identity_pid = _identity_pid(identity)
    if identity_pid is None or (pid is not None and identity_pid != pid):
        return False
    registry_cleaned = True
    proc = _active_workers.get(task_id)
    if proc is not None:
        if (
            _active_worker_db_identity(proc) != database
            or getattr(proc, _WORKER_IDENTITY_ATTR, None) != dict(identity)
            or (
                not allow_stale_handle
                and pid is not None
                and getattr(proc, "pid", None) != pid
            )
        ):
            registry_cleaned = False
        else:
            _close_windows_job_for_process(proc, wait_for_guardian=True)
            with _active_workers_lock:
                if (
                    _active_workers.get(task_id) is proc
                    and _active_worker_db_identity(proc) == database
                    and getattr(proc, _WORKER_IDENTITY_ATTR, None)
                    == dict(identity)
                ):
                    _active_workers.pop(task_id, None)
                else:
                    registry_cleaned = False
    cleanup_process_artifacts(task_id, identity=identity, db_path=database)
    return registry_cleaned


def cleanup_stopped_task_worker(
    task_id: str,
    pid: int | None,
    *,
    cursor: sqlite3.Cursor | None = None,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    execution_id: str | None = None,
) -> bool:
    """Release worker registry/artifacts after the owning task transaction commits."""
    database = (
        database_path_for_connection(cursor.connection)
        if db_path is None and cursor is not None
        else _effective_marker_db_path(db_path)
    )
    if identity is None and execution_id:
        proc = _active_workers.get(task_id)
        candidate = getattr(proc, _WORKER_IDENTITY_ATTR, None)
        candidate_pid = (
            _identity_pid(candidate) if isinstance(candidate, Mapping) else None
        )
        proc_pid = getattr(proc, "pid", None)
        if (
            proc is not None
            and _active_worker_db_identity(proc) == database
            and getattr(proc, "_zerofactory_worker_execution_id", None)
            == execution_id
            and isinstance(candidate, Mapping)
            and candidate_pid == proc_pid
            and _identity_matches_database(candidate, database)
            and (pid is None or pid == proc_pid)
        ):
            identity = candidate
            pid = proc_pid
    if isinstance(execution_id, str) and execution_id and pid is not None:
        try:
            consume_deliberate_stop(
                task_id,
                pid,
                db_path=database,
                execution_id=execution_id,
            )
        except Exception as exc:
            _log.warning(
                "Could not consume committed worker stop marker for task %s: %s",
                task_id,
                exc,
            )
            return False
    return _cleanup_worker_process_state(
        task_id,
        pid,
        db_path=database,
        identity=identity,
        allow_stale_handle=True,
    )



def is_signal_safe_target(value: object) -> bool:
    """True iff ``value`` may be addressed by os.kill/os.killpg safely.

    os.kill(-1, sig) signals every process the caller may signal, and
    os.killpg(1, sig) is exactly that broadcast (killpg(p) == kill(-p)).
    Only plain ints > 1 are accepted; bool, float, str, None, 0, 1 and
    negatives are refused.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 1


def is_pid_alive(pid: int | None) -> bool:
    """Check if a process exists and is actively running (not a zombie/defunct)."""
    if not pid or not isinstance(pid, int) or pid <= 0:
        return False
    if IS_WINDOWS:
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OSError, ValueError):
        return False

    # Inspect direct children without stealing the exit status from Popen/reaper.
    if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        try:
            result = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if result is not None and result.si_pid == pid:
                return False
        except (ChildProcessError, OSError):
            pass

    # On Linux, inspect /proc/<pid>/status to ensure the process is not a zombie (defunct)
    try:
        status_path = Path(f"/proc/{pid}/status")
        if status_path.exists():
            for line in status_path.read_text().splitlines():
                if line.startswith("State:"):
                    # 'Z' indicates zombie state (e.g. "State:\tZ (zombie)")
                    return "Z" not in line and "zombie" not in line.lower()
    except Exception:
        pass

    return True


def is_process_group_alive(pgid: object) -> bool:
    """Check for a live worker process group without signaling the group."""
    if not is_signal_safe_target(pgid):
        return False
    pgid = cast(int, pgid)
    if IS_WINDOWS:
        return is_pid_alive(pgid)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        # An inaccessible group is not evidence that the previous worker is gone.
        return True
    return True


def _windows_command_line(pid: int) -> str | None:
    """Command line of ``pid`` per WMI; ``None`` when this caller cannot read it."""
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        # The query itself failed (no PowerShell, slow start, timeout).
        return None
    if result.returncode != 0:
        return None
    # Alive, but its command line is not readable by this caller.
    return result.stdout.strip() or None


def inspect_process_identity(pid: int, task_id: str) -> bool | None:
    """Inspect the live PID and report how it relates to the given worker task.

    Returns ``True`` when the command line proves the PID is this task's worker,
    ``False`` when it proves the PID is something else, and ``None`` when the
    command line could not be read.

    ``None`` is a third answer, not a softer ``False``: a failed query says
    nothing about the PID, and each caller decides what to do without the
    evidence. A liveness check must not call a live worker stale (it would
    start a duplicate); a stop must not signal a PID it cannot identify.
    :func:`process_matches_identity` applies the liveness policy.
    """
    if not isinstance(pid, int) or pid <= 0 or not task_id:
        return False
    try:
        if IS_WINDOWS:
            cmd_data = _windows_command_line(pid)
            if cmd_data is None:
                return None
        else:
            procfs_path = Path("/proc")
            try:
                procfs_mode = procfs_path.stat().st_mode
            except FileNotFoundError:
                # Keep best-effort behavior only when procfs is confirmed absent.
                return True
            except OSError:
                # An inaccessible procfs does not establish that it is absent,
                # and says nothing about this PID.
                return None
            if not stat.S_ISDIR(procfs_mode):
                return None
            cmdline_path = Path(f"/proc/{pid}/cmdline")
            cmd_data = cmdline_path.read_bytes()
            if not cmd_data:
                # Kernel thread, zombie, or not populated yet: not identified.
                return None
        if isinstance(cmd_data, bytes):
            args = [os.fsdecode(arg) for arg in cmd_data.split(b"\0") if arg]
        else:
            args = [
                quoted or bare
                for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', cmd_data)
            ]

        def is_exit_prefix(argument: str) -> bool:
            basename = argument.replace("\\", "/").rsplit("/", 1)[-1]
            legacy = basename in (f"worker_{task_id}", f"worker_{task_id}.exit")
            scoped = re.fullmatch(
                rf"worker_{re.escape(task_id)}\.[0-9a-f]{{32}}(?:\.exit)?",
                basename,
            )
            return legacy or scoped is not None

        # POSIX build_shell_wrapper: sh -c <script> zf-runner <prefix> ...
        if (
            len(args) > 4
            and args[0].replace("\\", "/").rsplit("/", 1)[-1] == "sh"
            and args[1] == "-c"
            and args[3] == "zf-runner"
            and is_exit_prefix(args[4])
        ):
            return True
        # Python helper on either platform: python _worker_wrapper.py <prefix> ...
        return (
            len(args) > 2
            and args[1].replace("\\", "/").rsplit("/", 1)[-1] == "_worker_wrapper.py"
            and is_exit_prefix(args[2])
        )
    except Exception:
        # The command line could not be read or parsed: the PID was not inspected.
        return None


def process_matches_identity(pid: int, task_id: str) -> bool:
    """Check whether a live process still belongs to the given worker task.

    True unless the PID is proven not to be this task's worker. An unreadable
    command line does not count as a mismatch: a scanner PID record must not be
    declared stale for the same reason, or a duplicate worker gets started.
    This is the liveness policy; code that signals a PID wants the proof itself
    and calls :func:`inspect_process_identity`.
    """
    verdict = inspect_process_identity(pid, task_id)
    if verdict is not None:
        return verdict
    # The command line could not be read. On Windows it comes from a PowerShell
    # query that can fail or time out, and booking that as a mismatch is how a
    # live worker got a duplicate. On POSIX an unreadable entry is an exiting or
    # zombie process, so there the long-standing rule stands: treat it as gone.
    return bool(IS_WINDOWS)


def describe_process_cmdline(pid: int) -> str:
    """Command line of ``pid`` for a log line; empty when it cannot be read."""
    if IS_WINDOWS:
        return _windows_command_line(pid) or ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return ""
    return os.fsdecode(raw).replace("\0", " ").strip()


def _handle_covers_pid(proc: subprocess.Popen | None, pid: int | None) -> bool:
    """Whether ``proc`` is a live handle this process holds for exactly ``pid``.

    A handle we spawned pins its own process: the OS cannot have recycled that
    PID for something else while the handle is open and the process has not
    exited, so the command line does not need to be inspected.
    """
    if proc is None or pid is None:
        return False
    try:
        return proc.pid == pid and proc.poll() is None
    except Exception:
        return False


def get_process_exit_code(
    task_id: str,
    pid: int | None,
    *,
    identity: Mapping[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> Tuple[ProcessState, Optional[int]]:
    """Read this worker's exit evidence and check its PID liveness."""
    try:
        exit_path = get_exit_file_path(task_id, identity=identity, db_path=db_path)
    except ValueError:
        return ProcessState.CRASHED, -1
    if exit_path.exists():
        try:
            content = exit_path.read_text(encoding="utf-8").strip()
            if content:
                rc = int(content)
                return ProcessState.COMPLETED, rc
        except Exception:
            pass

    if pid and is_pid_alive(pid):
        if process_matches_identity(pid, task_id):
            return ProcessState.RUNNING, None

    return ProcessState.CRASHED, -1



def _identity_fields(
    identity: Mapping[str, Any] | None,
) -> tuple[int, int, int, str, str, str] | None:
    """Validate the persisted POSIX process-group identity schema."""
    if not isinstance(identity, Mapping) or identity.get("platform") == "windows":
        return None
    try:
        version = identity.get("version")
        pid = identity.get("pid")
        pgid = identity.get("pgid")
        start_time = identity.get("start_time")
        boot_id = identity.get("boot_id")
        token = identity.get("token")
        if (
            version != _WORKER_IDENTITY_VERSION
            or not is_signal_safe_target(pid)
            or pgid != pid
            or _identity_pid_namespace(identity) is None
            or not isinstance(start_time, int)
            or isinstance(start_time, bool)
            or start_time < 0
            or not isinstance(boot_id, str)
            or not boot_id
            or not isinstance(token, str)
            or not re.fullmatch(r"[0-9a-f]{32}", token)
        ):
            return None
        return pid, pgid, start_time, boot_id, token, str(identity.get("db_path") or "")
    except (TypeError, ValueError, OverflowError):
        return None



def _windows_identity_fields(
    identity: Mapping[str, Any] | None,
) -> tuple[int, int, str, str] | None:
    """Validate a persisted Windows process identity without assuming POSIX."""
    if not isinstance(identity, Mapping):
        return None
    try:
        pid = identity.get("pid")
        created = identity.get("creation_time")
        token = identity.get("token")
        version = identity.get("version")
        boot_id = identity.get("boot_id")
        if (
            identity.get("platform") != "windows"
            or version not in (4, _WORKER_WINDOWS_IDENTITY_VERSION)
            or (version == _WORKER_WINDOWS_IDENTITY_VERSION and (
                not isinstance(boot_id, str)
                or not re.fullmatch(r"[0-9a-f]{16}", boot_id)
            ))
            or not is_signal_safe_target(pid)
            or not isinstance(created, int)
            or isinstance(created, bool)
            or created < 0
            or not isinstance(token, str)
            or not re.fullmatch(r"[0-9a-f]{32}", token)
        ):
            return None
        return pid, created, token, str(identity.get("db_path") or "")
    except (TypeError, ValueError, OverflowError):
        return None


def _windows_job_membership_confirmed(
    identity: Mapping[str, Any] | None,
) -> bool:
    """Older identities predate this marker and were captured after assignment."""
    if not isinstance(identity, Mapping):
        return False
    return identity.get("job_membership_confirmed", True) is True


def _identity_is_valid(identity: Mapping[str, Any] | None) -> bool:
    return _identity_fields(identity) is not None or (
        _windows_identity_fields(identity) is not None
    )


def _identity_pid(identity: Mapping[str, Any] | None) -> int | None:
    fields = _identity_fields(identity)
    if fields is not None:
        return fields[0]
    windows_fields = _windows_identity_fields(identity)
    return windows_fields[0] if windows_fields is not None else None


def _process_has_group_token(pid: int, token: str) -> bool | None:
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    expected = f"{_WORKER_GROUP_TOKEN_ENV}={token}".encode("ascii")
    return expected in environ.split(b"\0")


def _snapshot_owned_process_group(
    identity: Mapping[str, Any] | None,
) -> tuple[str, list[tuple[int, int]], int | None]:
    """Snapshot token-bearing members of the persisted POSIX session."""
    fields = _identity_fields(identity)
    if fields is None:
        return "unknown", [], None
    pid, pgid, start_time, boot_id, token, _db_path = fields
    namespace = _identity_pid_namespace(identity)
    if namespace is None:
        return "unknown", [], pgid
    current_boot_id = _kernel_boot_id()
    if current_boot_id is None:
        return "unknown", [], pgid
    if current_boot_id != boot_id:
        return "gone", [], pgid
    if not (
        _procfs_matches_pid_namespace(namespace)
        and _procfs_mount_allows_complete_census()
    ):
        return "unknown", [], pgid
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return "unknown", [], pgid

    root_identity = _proc_stat_identity(pid)
    if root_identity is _PROC_STAT_UNKNOWN:
        return "unknown", [], pgid
    if root_identity is not None and (
        root_identity[0] != start_time or root_identity[2] != pgid
    ):
        return "unknown", [], pgid

    members: list[tuple[int, int]] = []
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        member_pid = int(entry.name)
        proc_stat = _proc_stat(member_pid)
        if not isinstance(proc_stat, tuple):
            if proc_stat is None:
                continue
            return "unknown", [], pgid
        stat_identity, leader_state, threads = proc_stat
        member_start, _member_pgid, member_session = stat_identity
        if member_session < 0:
            if _proc_stat_identity(member_pid) is None:
                continue
            return "unknown", [], pgid
        if member_session != pgid:
            continue
        if leader_state == b"Z":
            # /proc enumerates thread-group leaders, not the live threads
            # that can outlast them. A zombie leader cannot prove its group's
            # absence unless it is the group's only remaining thread.
            if threads == 1:
                continue
            return "unknown", [], pgid
        if _pid_namespace_identity(member_pid) != namespace:
            return "unknown", [], pgid
        token_match = _process_has_group_token(member_pid, token)
        if token_match is not True:
            if _proc_stat_identity(member_pid) is None:
                continue
            return "unknown", [], pgid
        if member_pid == pid and member_start != start_time:
            return "unknown", [], pgid
        # Close PID-reuse and session-migration races around the environment read.
        latest_identity = _proc_stat_identity(member_pid)
        if latest_identity is None:
            continue
        if latest_identity is _PROC_STAT_UNKNOWN or latest_identity != stat_identity:
            return "unknown", [], pgid
        if _process_has_group_token(member_pid, token) is not True:
            if _proc_stat_identity(member_pid) is None:
                continue
            return "unknown", [], pgid
        members.append((member_pid, member_start))

    if not members:
        return "gone", [], pgid
    return "owned", members, pgid


def _identity_group_state(
    identity: Mapping[str, Any] | None,
    proc: subprocess.Popen | None = None,
) -> tuple[str, int | None]:
    if IS_WINDOWS:
        fields = _windows_identity_fields(identity)
        if fields is None:
            return "unknown", None
        pid, creation_time, token, _db_path = fields
        try:
            job = _windows_open_job_object(token, 0x0004)  # JOB_OBJECT_QUERY
        except (OSError, ValueError):
            return "unknown", pid
        if job is None:
            return (
                ("gone", pid)
                if _windows_job_absence_is_confirmed(
                    token, pid, creation_time, _db_path,
                    _windows_identity_boot_id(identity)
                )
                else ("unknown", pid)
            )
        try:
            active = _windows_job_active_processes(job)
            if active is None:
                return "unknown", pid
            if not _windows_job_membership_confirmed(identity):
                if active == 0 and _windows_process_exit_is_stable(
                    pid, creation_time, proc
                ):
                    return "gone", pid
                return "unknown", pid
            return ("gone", pid) if active == 0 else ("owned", pid)
        finally:
            _windows_close_handle(job)
    state, _members, pgid = _snapshot_owned_process_group(identity)
    return state, pgid


def _worker_process_group_gone(
    proc: subprocess.Popen | None,
    pid: int | None,
    identity: Mapping[str, Any] | None = None,
) -> bool:
    """Confirm a persisted worker identity is absent, not merely its numeric PID."""
    if IS_WINDOWS:
        fields = _windows_identity_fields(identity)
        if fields is None:
            return False
        worker_pid, _creation_time, _token, _db_path = fields
        if pid is not None and worker_pid != pid:
            return False
        if proc is not None:
            if getattr(proc, "pid", None) != worker_pid:
                return False
            try:
                if proc.poll() is None:
                    return False
            except Exception:
                return False
        state, _target = _identity_group_state(identity, proc)
        return state == "gone"
    return _wait_for_worker_group_gone(
        identity, _GROUP_ABSENCE_POLL_SECONDS, sig=None
    )



def _pidfd_signal_verified_member(
    identity: Mapping[str, Any],
    member_pid: int,
    member_start: int,
    sig: int,
) -> bool | None:
    """Return True if sent, None if gone, or False if verification was inconclusive."""
    fields = _identity_fields(identity)
    if fields is None or not hasattr(os, "pidfd_open"):
        return False
    _worker_pid, pgid, _start, boot_id, token, _db_path = fields
    send_signal = getattr(signal, "pidfd_send_signal", None)
    if send_signal is None or _kernel_boot_id() != boot_id:
        return False
    namespace = _identity_pid_namespace(identity)
    if namespace is None or not _procfs_matches_pid_namespace(namespace):
        return False
    try:
        pidfd = os.pidfd_open(member_pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        raise
    except OSError:
        return False
    try:
        stat_identity = _proc_stat_identity(member_pid)
        if stat_identity is None:
            return None
        if (
            stat_identity is _PROC_STAT_UNKNOWN
            or stat_identity[0] != member_start
            or stat_identity[2] != pgid
            or _process_has_group_token(member_pid, token) is not True
        ):
            return False
        latest_identity = _proc_stat_identity(member_pid)
        if latest_identity is None:
            return None
        if latest_identity is _PROC_STAT_UNKNOWN or latest_identity != stat_identity:
            return False
        try:
            send_signal(pidfd, sig, None, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            raise
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return None
            return False
        return True
    finally:
        try:
            os.close(pidfd)
        except OSError:
            pass


def _signal_owned_group(
    identity: Mapping[str, Any],
    members: list[tuple[int, int]],
    sig: int,
    *,
    signaled_members: set[tuple[int, int]],
    signal_started: list[bool],
) -> bool:
    """Record each successful send immediately, even if a later member fails."""
    for member in members:
        if member in signaled_members:
            continue
        member_pid, member_start = member
        result = _pidfd_signal_verified_member(identity, member_pid, member_start, sig)
        if result is False:
            # Do not use the rest of a stale sample. A fresh census can
            # resolve the race after at least one signal has been sent.
            return False
        if result is True:
            signal_started[0] = True
            signaled_members.add(member)
    return True


def _wait_for_worker_group_gone(
    identity: Mapping[str, Any],
    timeout: float,
    sig: int | None = None,
    *,
    signaled_members: set[tuple[int, int]] | None = None,
    signal_started: list[bool] | None = None,
) -> bool:
    if sig is not None and signaled_members is None:
        signaled_members = set()
    if signal_started is None:
        signal_started = [False]
    deadline = time.monotonic() + max(0.0, timeout)
    absent_samples = 0
    while True:
        state, members, _pgid = _snapshot_owned_process_group(identity)
        if state == "gone":
            absent_samples += 1
            if absent_samples >= _GROUP_ABSENCE_STABLE_SAMPLES:
                return True
        else:
            absent_samples = 0
            if state == "owned":
                if sig is not None and signaled_members is not None:
                    resolved = _signal_owned_group(
                        identity,
                        members,
                        sig,
                        signaled_members=signaled_members,
                        signal_started=signal_started,
                    )
                    if not resolved and not signal_started[0]:
                        return False
            elif not signal_started[0]:
                return False
            # An exiting member can lose its token before stat reports the
            # zombie, either during the census or during pidfd verification.
            # After a signal, let a fresh census settle either race.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_GROUP_ABSENCE_POLL_SECONDS, remaining))


def _windows_terminate_verified_process(
    identity: Mapping[str, Any],
    proc: subprocess.Popen | None = None,
    timeout: float = 5.0,
    *,
    defer_cleanup: bool = False,
    _signal_started: list[bool] | None = None,
) -> bool:
    """Terminate and confirm the complete process tree in its pinned Job Object."""
    fields = _windows_identity_fields(identity)
    if fields is None:
        return False
    _pid, _creation_time, token, _db_path = fields
    try:
        job = _windows_open_job_object(token, 0x0004 | 0x0008)
    except (OSError, ValueError):
        return False
    if job is None:
        if _windows_job_absence_is_confirmed(
            token, _pid, _creation_time, _db_path,
            _windows_identity_boot_id(identity)
        ):
            if not defer_cleanup:
                _close_windows_job_for_process(proc, wait_for_guardian=True)
            return True
        return False
    signal_sent = False
    try:
        active = _windows_job_active_processes(job)
        if active is None:
            return False
        if active > 0:
            if not _windows_terminate_job_handle(job):
                return False
            signal_sent = True
            if _signal_started is not None:
                _signal_started[0] = True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            active = _windows_job_active_processes(job)
            if active is None:
                if signal_sent:
                    raise ProcessGroupSignalSentUnconfirmed(
                        "A worker Job Object was terminated but its teardown is unknown"
                    )
                return False
            if active == 0:
                if not defer_cleanup:
                    _close_windows_job_for_process(proc, wait_for_guardian=True)
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if signal_sent:
                    raise ProcessGroupSignalSentUnconfirmed(
                        "A worker Job Object was terminated but remains active"
                    )
                return False
            time.sleep(min(0.05, remaining))
    except ProcessGroupSignalSentUnconfirmed:
        raise
    except Exception as exc:
        if signal_sent:
            raise ProcessGroupSignalSentUnconfirmed(
                "A worker Job Object was terminated but teardown was not confirmed"
            ) from exc
        raise
    finally:
        _windows_close_handle(job)

def terminate_process_group(
    proc: subprocess.Popen | None,
    pid: int | None,
    grace: float = 2.0,
    *,
    identity: Mapping[str, Any] | None = None,
    defer_cleanup: bool = False,
    _signal_started: list[bool] | None = None,
) -> bool:
    """Stop an identity-pinned group; raise if signaling began without confirmation."""
    if IS_WINDOWS:
        fields = _windows_identity_fields(identity)
        if fields is None or not is_signal_safe_target(pid) or fields[0] != pid:
            return False
        if proc is not None and getattr(proc, "pid", None) != pid:
            return False
        if _pid_is_ancestor(pid):
            return False
        state, _target = _identity_group_state(identity, proc)
        if state == "gone":
            if not defer_cleanup:
                _close_windows_job_for_process(proc, wait_for_guardian=True)
            return True
        if state != "owned":
            return False
        if defer_cleanup:
            return _windows_terminate_verified_process(
                identity,
                proc,
                timeout=5.0,
                defer_cleanup=True,
                _signal_started=_signal_started,
            )
        return _windows_terminate_verified_process(
            identity, proc, timeout=5.0, _signal_started=_signal_started
        )

    fields = _identity_fields(identity)
    if fields is None or not is_signal_safe_target(pid) or fields[0] != pid:
        return False
    _worker_pid, session_id, _start, _boot_id, _token, _db_path = fields
    try:
        if session_id == os.getsid(0):
            return False
    except (AttributeError, OSError):
        return False
    if _pid_is_ancestor(pid):
        return False

    signal_started = _signal_started if _signal_started is not None else [False]
    try:
        state, members, _pgid = _snapshot_owned_process_group(identity)
        if state == "gone":
            return _wait_for_worker_group_gone(
                identity, _GROUP_ABSENCE_POLL_SECONDS, sig=None
            )
        if state != "owned":
            return False

        # Give each verified member one SIGTERM. Repeat the census during
        # grace for new descendants, not signals to a running cleanup handler.
        term_members: set[tuple[int, int]] = set()
        resolved = _signal_owned_group(
            identity,
            members,
            signal.SIGTERM,
            signaled_members=term_members,
            signal_started=signal_started,
        )
        if not resolved and not signal_started[0]:
            return False
        if signal_started[0]:
            if proc is not None and getattr(proc, "pid", None) == pid:
                try:
                    proc.wait(timeout=max(0.0, grace))
                except Exception:
                    pass
            if _wait_for_worker_group_gone(
                identity,
                grace,
                signal.SIGTERM,
                signaled_members=term_members,
                signal_started=signal_started,
            ):
                return True

        # SIGKILL gets its own member set: a member that received TERM may
        # still need KILL, but should not be signaled again on every census.
        if _wait_for_worker_group_gone(
            identity, 5.0, signal.SIGKILL, signal_started=signal_started
        ):
            return True
    except PermissionError as exc:
        if signal_started[0]:
            raise ProcessGroupSignalSentUnconfirmed(
                "A worker signal was sent but permission was denied during group signaling"
            ) from exc
        return False
    except Exception as exc:
        if signal_started[0]:
            raise ProcessGroupSignalSentUnconfirmed(
                "A worker signal was sent but group teardown was not confirmed"
            ) from exc
        raise
    if signal_started[0]:
        raise ProcessGroupSignalSentUnconfirmed(
            "Worker signals were sent but group teardown was not confirmed"
        )
    return False


def terminate_windows_job_object(
    token: str,
    pid: int | None,
    timeout: float = 5.0,
    *,
    proc: subprocess.Popen | None = None,
    db_path: str | Path | None = None,
    expected_creation_time: int | None = None,
    expected_boot_id: str | None = None,
    allow_wrapper_exit: bool = False,
) -> bool:
    """Terminate a named managed tree only after identifying its root member."""
    if (
        not IS_WINDOWS
        or (pid is not None and not is_signal_safe_target(pid))
        or not isinstance(token, str)
        or not re.fullmatch(r"[0-9a-f]{32}", token)
        or (proc is not None and (pid is None or getattr(proc, "pid", None) != pid))
    ):
        return False
    database = _effective_marker_db_path(
        db_path
        if db_path is not None
        else getattr(proc, _WORKER_JOB_DB_PATH_ATTR, None)
        or getattr(proc, _SCANNER_JOB_DB_PATH_ATTR, None)
    )
    if expected_creation_time is None:
        expected_creation_time = (
            getattr(proc, _SCANNER_PROCESS_CREATION_ATTR, None)
            if proc is not None
            else None
        )
    if expected_boot_id is None and proc is not None:
        expected_boot_id = getattr(proc, _WORKER_JOB_BOOT_ID_ATTR, None)
    try:
        job = _windows_open_job_object(token, 0x0004 | 0x0008)
    except (OSError, ValueError):
        return False
    if job is None:
        if not _windows_job_absence_is_confirmed(
            token,
            pid,
            expected_creation_time,
            database,
            expected_boot_id,
        ):
            return False
        if proc is None:
            return True
        try:
            proc.wait(timeout=max(0.0, timeout))
        except Exception:
            return False
        _close_windows_job_for_process(proc, wait_for_guardian=True)
        return proc.poll() is not None
    try:
        active = _windows_job_active_processes(job)
        if active is None:
            return False
        if active > 0:
            if pid is None or not _windows_job_contains_pid(
                job, pid, expected_creation_time
            ):
                if not (
                    allow_wrapper_exit
                    and pid is not None
                    and expected_creation_time is not None
                    and expected_boot_id is not None
                    and expected_boot_id == _windows_boot_identity()
                    and _windows_job_reservation_boot_id(token, database)
                    == expected_boot_id
                    and _windows_process_exit_is_stable(
                        pid, expected_creation_time, proc
                    )
                ):
                    return False
            if not _windows_terminate_job_handle(job):
                return False
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            active = _windows_job_active_processes(job)
            if active is None:
                return False
            if active == 0:
                if proc is None:
                    return True
                try:
                    proc.wait(timeout=max(0.0, timeout))
                except Exception:
                    return False
                _close_windows_job_for_process(proc, wait_for_guardian=True)
                return proc.poll() is not None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))
    except Exception:
        return False
    finally:
        _windows_close_handle(job)


def _provisional_spawned_process_identity(
    proc: subprocess.Popen | int,
    token: str,
    db_path: str | Path | None,
) -> dict[str, Any] | None:
    """Build an immediate cleanup identity for a just-spawned managed process."""
    pid = proc if isinstance(proc, int) else getattr(proc, "pid", None)
    if (
        not is_signal_safe_target(pid)
        or not isinstance(token, str)
        or not re.fullmatch(r"[0-9a-f]{32}", token)
    ):
        return None
    database = os.fspath(_effective_marker_db_path(db_path))
    if IS_WINDOWS:
        creation_time = _windows_process_creation_time(pid)
        boot_id = _windows_boot_identity()
        if creation_time is None or boot_id is None:
            return None
        return {
            "version": _WORKER_WINDOWS_IDENTITY_VERSION,
            "platform": "windows",
            "db_path": database,
            "pid": pid,
            "token": token,
            "creation_time": creation_time,
            "boot_id": boot_id,
        }
    if sys.platform != "linux" or not worker_identity_capture_supported():
        return None
    boot_id = _kernel_boot_id()
    namespace = _pid_namespace_identity(os.getpid())
    if boot_id is None or namespace is None:
        return None
    root = _proc_stat_identity(pid)
    if root is _PROC_STAT_UNKNOWN:
        return None
    if root is not None and root[1:] != (pid, pid):
        return None
    if root is not None and _pid_namespace_identity(pid) != namespace:
        return None
    return {
        "version": _WORKER_IDENTITY_VERSION,
        "db_path": database,
        "pid": pid,
        "pgid": pid,
        "start_time": root[0] if root is not None else 0,
        "boot_id": boot_id,
        "token": token,
        "pid_namespace": list(namespace),
    }


def terminate_unidentified_spawned_process(
    proc: subprocess.Popen,
    *,
    token: str,
    db_path: str | Path | None = None,
    grace: float = 2.0,
) -> bool:
    """Tear down a just-launched tree and confirm its complete absence."""
    identity = _provisional_spawned_process_identity(proc, token, db_path)
    if identity is None:
        return False
    try:
        return terminate_process_group(
            proc, getattr(proc, "pid", None), grace=grace, identity=identity
        )
    except Exception:
        return False

def scanner_process_tree_state(
    proc: subprocess.Popen | None,
    pid: int,
    *,
    job_token: str | None = None,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
) -> str:
    """Return gone/owned/unknown using stable scanner process identity."""
    if not is_signal_safe_target(pid):
        return "unknown"
    token = job_token or getattr(proc, _SCANNER_JOB_TOKEN_ATTR, None)
    if not isinstance(token, str):
        token = getattr(proc, _SCANNER_UNIDENTIFIED_TOKEN_ATTR, None)
    database = db_path or getattr(proc, _SCANNER_JOB_DB_PATH_ATTR, None)
    identity = identity or getattr(proc, _WORKER_IDENTITY_ATTR, None)
    if not isinstance(token, str) or not _identity_matches_database(
        identity, database
    ):
        return "unknown"
    if IS_WINDOWS:
        fields = _windows_identity_fields(identity)
        if fields is None or fields[0] != pid or fields[2] != token:
            return "unknown"
        try:
            job = _windows_open_job_object(token, 0x0004)  # JOB_OBJECT_QUERY
        except (OSError, ValueError):
            return "unknown"
        if job is None:
            return (
                "gone"
                if _windows_job_absence_is_confirmed(
                    token,
                    pid,
                    fields[1],
                    database,
                    _windows_identity_boot_id(identity),
                )
                else "unknown"
            )
        try:
            active = _windows_job_active_processes(job)
            return "unknown" if active is None else "gone" if active == 0 else "owned"
        finally:
            _windows_close_handle(job)
    fields = _identity_fields(identity)
    if fields is None or fields[0] != pid or fields[4] != token:
        return "unknown"
    state, _members, _pgid = _snapshot_owned_process_group(identity)
    return state


def capture_scanner_process_identity(
    proc: subprocess.Popen | None,
    *,
    job_token: str | None = None,
    db_path: str | Path | None = None,
    scope_managed: bool = False,
) -> bool:
    """Pin a scanner's local Job Object, scope runner, or detached session."""
    pid = getattr(proc, "pid", None)
    if (
        not is_signal_safe_target(pid)
        or not isinstance(job_token, str)
        or not re.fullmatch(r"[0-9a-f]{32}", job_token)
    ):
        return False
    if scope_managed and (IS_WINDOWS or sys.platform != "linux"):
        return False
    database = os.fspath(_effective_marker_db_path(db_path))
    try:
        setattr(proc, _SCANNER_UNIDENTIFIED_TOKEN_ATTR, job_token)
        setattr(proc, _SCANNER_JOB_DB_PATH_ATTR, database)
    except Exception:
        return False
    if IS_WINDOWS:
        if getattr(proc, _WORKER_JOB_HANDLE_ATTR, None) is None:
            return False
        creation_time = _windows_process_creation_time(pid)
        if creation_time is None:
            return False
        try:
            setattr(proc, _SCANNER_JOB_TOKEN_ATTR, job_token)
            setattr(proc, _SCANNER_PROCESS_CREATION_ATTR, creation_time)
        except Exception:
            return False
    else:
        if not _proc_self_resolves_to_pid(os.getpid()):
            return False
        stat_identity = _proc_stat_identity(pid)
        boot_id = _kernel_boot_id()
        if (
            stat_identity is None
            or stat_identity is _PROC_STAT_UNKNOWN
            or stat_identity[1:] != (pid, pid)
            or boot_id is None
        ):
            return False
        try:
            setattr(
                proc,
                _SCANNER_PROCESS_IDENTITY_ATTR,
                (stat_identity[0], boot_id),
            )
        except Exception:
            return False
    # A scope contains the scanner independently of procfs-wide visibility.
    # Non-scope callers still rely on a complete detached-session census.
    identity = (
        _linux_detached_process_identity(pid, database, job_token)
        if scope_managed
        else _worker_identity_for_process(proc, database, job_token)
    )
    if identity is None:
        return False
    try:
        setattr(proc, _WORKER_IDENTITY_ATTR, identity)
    except Exception:
        return False
    return True


def release_scanner_process_resources(
    proc: subprocess.Popen | None,
    *,
    job_token: str,
    db_path: str | Path | None = None,
) -> bool:
    """Release local Windows Job handles only after guardian completion."""
    if not IS_WINDOWS or proc is None:
        return True
    attributes = vars(proc)
    guardian = attributes.get(_WORKER_JOB_GUARDIAN_ATTR)
    if attributes.get(_WORKER_JOB_HANDLE_ATTR) is None and guardian is None:
        return True
    database = _effective_marker_db_path(
        db_path
        if db_path is not None
        else attributes.get(_WORKER_JOB_DB_PATH_ATTR)
        or attributes.get(_SCANNER_JOB_DB_PATH_ATTR)
    )
    boot_id = attributes.get(_WORKER_JOB_BOOT_ID_ATTR)
    if boot_id is None:
        boot_id = _windows_identity_boot_id(
            attributes.get(_WORKER_IDENTITY_ATTR)
        )
    if not windows_job_tree_gone(job_token, database, boot_id):
        return False
    if guardian is not None:
        try:
            guardian.wait(timeout=5)
        except Exception:
            return False
        if guardian.poll() is None or not _windows_job_done_marker_confirmed(
            job_token, database, boot_id
        ):
            return False
    _close_local_windows_job_handle(proc)
    if guardian is not None:
        _WINDOWS_JOB_GUARDIANS.pop(job_token, None)
        try:
            delattr(proc, _WORKER_JOB_GUARDIAN_ATTR)
        except AttributeError:
            pass
    return True




def terminate_scanner_process(
    proc: subprocess.Popen | None,
    pid: int | None,
    grace: float = 1.0,
    *,
    db_path: str | Path | None = None,
    job_token: str | None = None,
    identity: Mapping[str, Any] | None = None,
) -> bool:
    """Stop a scanner only through its DB-scoped persisted identity."""
    if (
        not is_signal_safe_target(pid)
        or (proc is not None and getattr(proc, "pid", None) != pid)
    ):
        return False
    if IS_WINDOWS:
        # Windows scanner callers must pass the token from the persisted
        # per-launch record; a board/database name cannot identify a Job generation.
        token = job_token
    else:
        token = job_token or getattr(proc, _SCANNER_JOB_TOKEN_ATTR, None)
        if not isinstance(token, str):
            token = getattr(proc, _SCANNER_UNIDENTIFIED_TOKEN_ATTR, None)
    if not isinstance(token, str):
        return False
    database = db_path or getattr(proc, _SCANNER_JOB_DB_PATH_ATTR, None)
    identity = identity or (
        vars(proc).get(_WORKER_IDENTITY_ATTR) if proc is not None else None
    )
    if identity is None:
        identity = _provisional_spawned_process_identity(
            proc if proc is not None else pid, token, database
        )
    if not _identity_matches_database(identity, database):
        return False
    if IS_WINDOWS:
        fields = _windows_identity_fields(identity)
        if fields is None or fields[0] != pid or fields[2] != token:
            return False
        return terminate_windows_job_object(
            token,
            pid,
            timeout=max(5.0, grace),
            proc=proc,
            db_path=database,
            expected_creation_time=fields[1],
            expected_boot_id=_windows_identity_boot_id(identity),
            allow_wrapper_exit=True,
        )
    fields = _identity_fields(identity)
    if fields is None or fields[0] != pid or fields[4] != token:
        return False
    try:
        return terminate_process_group(
            proc, pid, grace=max(0.0, grace), identity=identity
        )
    except (ProcessGroupSignalSentUnconfirmed, OSError, ValueError):
        return False


class WorkerTeardownUnconfirmed(RuntimeError):
    """A worker group could not be proven gone; retain the supplied evidence."""

    is_worker_teardown_unconfirmed = True

    def __init__(
        self,
        message: str,
        *,
        task_id: str | None = None,
        pid: int | None = None,
        identity: Mapping[str, Any] | None = None,
        db_path: str | Path | None = None,
        session_id: str | None = None,
        marker_error: bool = False,
        process: subprocess.Popen | None = None,
    ) -> None:
        super().__init__(message)
        self.task_id = task_id
        self.pid = pid
        self.worker_pid = pid
        self.identity = dict(identity) if isinstance(identity, Mapping) else None
        self.worker_identity = self.identity
        self.db_path = str(_effective_marker_db_path(db_path))
        self.session_id = session_id
        self.process = process
        self.marker_error = marker_error
        if marker_error:
            self.is_stop_marker_error = True


def _identity_matches_database(
    identity: Mapping[str, Any] | None, db_path: str | Path | None
) -> bool:
    if not _identity_is_valid(identity):
        return False
    try:
        stored_path = Path(str(identity.get("db_path"))).expanduser().resolve()
        return stored_path == _effective_marker_db_path(db_path)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def resolve_quarantined_worker_stop(
    cursor: sqlite3.Cursor,
    task_id: str,
    db_path: str | Path | None,
    *,
    execution_id: str | None = None,
    pid: int | None = None,
    identity: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any], str] | None:
    """Resolve one exact durable worker quarantine without trusting its PID alone."""
    table = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'superseded_worker_stops'"
    ).fetchone()
    if table is None:
        return None
    if isinstance(execution_id, str) and execution_id:
        rows = cursor.execute(
            "SELECT worker_execution_id, pid, identity, state "
            "FROM superseded_worker_stops WHERE task_id = ? "
            "AND worker_execution_id = ?",
            (task_id, execution_id),
        ).fetchall()
    else:
        rows = cursor.execute(
            "SELECT worker_execution_id, pid, identity, state "
            "FROM superseded_worker_stops WHERE task_id = ? "
            "ORDER BY created_at DESC, rowid DESC",
            (task_id,),
        ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    keys = row.keys() if hasattr(row, "keys") else ()
    if keys:
        record_execution_id = row["worker_execution_id"]
        record_pid = row["pid"]
        raw_identity = row["identity"]
        state = row["state"]
    else:
        record_execution_id, record_pid, raw_identity, state = row
    if (
        state != "quarantined"
        or not isinstance(record_execution_id, str)
        or not record_execution_id
        or type(record_pid) is not int
        or record_pid <= 1
        or (pid is not None and pid != record_pid)
        or (
            isinstance(execution_id, str)
            and execution_id
            and execution_id != record_execution_id
        )
    ):
        return None
    try:
        record_identity = json.loads(raw_identity) if raw_identity else None
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    if (
        not isinstance(record_identity, dict)
        or not _identity_is_valid(record_identity)
        or not _identity_matches_database(record_identity, db_path)
        or _identity_pid(record_identity) != record_pid
        or (
            identity is not None
            and (
                not isinstance(identity, Mapping)
                or dict(identity) != record_identity
            )
        )
    ):
        return None
    return record_pid, record_identity, record_execution_id

def terminate_worker_process(
    proc: subprocess.Popen | None,
    pid: int | None,
    task_id: str | None = None,
    *,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    cleanup_only: bool = False,
    execution_id: str | None = None,
    defer_cleanup: bool = False,
) -> bool:
    """Stop a proven worker identity; persist its marker before every probe."""
    if identity is None and proc is not None:
        identity = getattr(proc, _WORKER_IDENTITY_ATTR, None)
    if pid is None and proc is not None:
        pid = getattr(proc, "pid", None)
    if pid is None:
        if proc is None and identity is None:
            return True
        raise WorkerTeardownUnconfirmed(
            f"Worker task {task_id} has identity evidence but no PID",
            task_id=task_id,
            pid=None,
            identity=identity,
            db_path=db_path,
        )
    if not is_signal_safe_target(pid):
        _log.warning(
            "terminate_worker_process: refusing unsafe recorded pid %r for task %s",
            pid,
            task_id,
        )
        return False
    if task_id is None:
        raise WorkerTeardownUnconfirmed(
            "A task ID is required to persist worker stop evidence",
            pid=pid,
            identity=identity,
            db_path=db_path,
            marker_error=True,
        )
    if not cleanup_only and (not isinstance(execution_id, str) or not execution_id):
        raise WorkerTeardownUnconfirmed(
            "A worker execution ID is required to persist deliberate-stop evidence",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=db_path,
            marker_error=True,
        )
    marker_attempt: str | None = None
    try:
        marker_attempt = (
            mark_residual_group_cleanup(task_id, pid, db_path=db_path)
            if cleanup_only
            else mark_deliberate_stop(
                task_id, pid, db_path=db_path, execution_id=execution_id
            )
        )
        if marker_attempt is None:
            raise StopMarkerError("Could not create worker stop marker")
    except Exception as exc:
        raise WorkerTeardownUnconfirmed(
            f"Could not record stop marker for task {task_id}",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=db_path,
            marker_error=True,
        ) from exc

    def forget_own_marker() -> None:
        if task_id is None or marker_attempt is None:
            return
        if cleanup_only:
            forget_residual_group_cleanup(
                task_id, pid, db_path=db_path, attempt_id=marker_attempt
            )
        else:
            forget_deliberate_stop(
                task_id,
                pid,
                db_path=db_path,
                attempt_id=marker_attempt,
                execution_id=execution_id,
            )

    if identity is not None and not _identity_matches_database(identity, db_path):
        forget_own_marker()
        return False
    identity_pid = _identity_pid(identity)
    if identity is not None and (
        identity_pid is None or pid is None or identity_pid != pid
    ):
        forget_own_marker()
        return False

    target_proc = proc if getattr(proc, "pid", None) == pid else None
    try:
        group_gone = _worker_process_group_gone(target_proc, pid, identity)
    except Exception as exc:
        forget_own_marker()
        _log.debug("terminate_worker_process: group probe raised: %s", exc)
        return False
    if group_gone:
        if not defer_cleanup:
            _close_windows_job_for_process(
                target_proc, wait_for_guardian=True
            )
        forget_own_marker()
        return True
    signal_started = [False]
    try:
        if defer_cleanup:
            stopped = terminate_process_group(
                target_proc,
                pid,
                identity=identity,
                defer_cleanup=True,
                _signal_started=signal_started,
            )
        else:
            stopped = terminate_process_group(
                target_proc,
                pid,
                identity=identity,
                _signal_started=signal_started,
            )
    except ProcessGroupSignalSentUnconfirmed as exc:
        _log.debug(
            "terminate_worker_process: signal sent but group teardown is unconfirmed: %s",
            exc,
        )
        return False
    except Exception as exc:
        if not defer_cleanup:
            forget_own_marker()
        _log.debug("terminate_worker_process: group termination raised: %s", exc)
        return False
    if not stopped or not signal_started[0]:
        forget_own_marker()
    return stopped


def terminate_task_worker(
    task_id: str,
    pid: int | None,
    *,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    execution_id: str | None = None,
    defer_cleanup: bool = False,
) -> None:
    database = _effective_marker_db_path(db_path)
    proc = _active_workers.get(task_id)
    if proc is not None and _active_worker_db_identity(proc) != database:
        # Same task IDs may occur in separate databases. A foreign or unowned
        # registry handle is never used or removed by this DB's stop path.
        proc = None
    if identity is None and proc is not None:
        identity = getattr(proc, _WORKER_IDENTITY_ATTR, None)
    if pid is None and proc is not None:
        pid = getattr(proc, "pid", None)
    if pid is None:
        if proc is None and identity is None:
            return
        raise WorkerTeardownUnconfirmed(
            f"Worker identity for task {task_id} has no usable PID",
            task_id=task_id,
            pid=None,
            identity=identity,
            db_path=database,
        )
    if identity is not None and not _identity_matches_database(identity, database):
        raise WorkerTeardownUnconfirmed(
            f"Worker identity for task {task_id} belongs to another database",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=database,
        )
    if not is_signal_safe_target(pid):
        raise WorkerTeardownUnconfirmed(
            f"Refusing unsafe worker PID {pid!r} for task {task_id}",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=database,
        )

    if defer_cleanup:
        stopped = terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id=execution_id,
            defer_cleanup=True,
        )
    else:
        stopped = terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=database,
            identity=identity,
            execution_id=execution_id,
        )
    if not stopped:
        raise WorkerTeardownUnconfirmed(
            f"Could not confirm worker process-group teardown for task {task_id}",
            task_id=task_id,
            pid=pid,
            identity=identity,
            db_path=database,
        )
    if identity is not None and not defer_cleanup:
        _cleanup_worker_process_state(
            task_id,
            pid,
            db_path=database,
            identity=identity,
            allow_stale_handle=True,
        )
def stop_task_worker(
    task_id: str,
    cursor: sqlite3.Cursor | None = None,
    pid: int | None = None,
    *,
    db_path: str | Path | None = None,
    identity: Mapping[str, Any] | None = None,
    execution_id: str | None = None,
    worker_teardown_snapshot: Mapping[str, Any] | None = None,
    defer_cleanup: bool = False,
    require_target: bool = False,
) -> bool:
    """Stop the persisted worker identity, using a registry handle only when it matches."""
    supplied_identity = identity

    proc = _active_workers.get(task_id)
    recorded_pid: int | None = None
    recorded_pid_value: Any = None
    has_recorded_pid_evidence = False
    recorded_identity: Mapping[str, Any] | None = None
    recorded_execution_id: str | None = None
    snapshot_values: dict[str, Any] | None = None
    snapshot_columns: list[str] | None = None
    if worker_teardown_snapshot is not None:
        allowed_snapshot_fields = {
            "status",
            "assignee",
            "metadata",
            "worker_pid",
            "started_at",
        }
        if (
            cursor is None
            or not isinstance(worker_teardown_snapshot, Mapping)
            or not {"status", "assignee", "metadata"}.issubset(
                worker_teardown_snapshot
            )
            or not set(worker_teardown_snapshot).issubset(allowed_snapshot_fields)
        ):
            return False
        snapshot_values = dict(worker_teardown_snapshot)
        snapshot_columns = ["worker_pid", "metadata"]
        for column in ("status", "assignee", "started_at"):
            if column in snapshot_values and column not in snapshot_columns:
                snapshot_columns.append(column)

    if cursor is not None:
        metadata_only = False
        try:
            if snapshot_columns is None:
                cursor.execute(
                    "SELECT worker_pid, metadata FROM tasks WHERE id = ?", (task_id,)
                )
            else:
                columns_sql = ", ".join(snapshot_columns)
                cursor.execute(
                    f"SELECT {columns_sql} FROM tasks WHERE id = ?", (task_id,)
                )
            row = cursor.fetchone()
        except sqlite3.OperationalError:
            if snapshot_values is not None:
                _log.warning(
                    "stop_task_worker: cannot verify row snapshot for %s", task_id
                )
                return False
            metadata_only = True
            try:
                cursor.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
                row = cursor.fetchone()
            except sqlite3.Error:
                _log.warning(
                    "stop_task_worker: cannot read persisted worker identity for %s",
                    task_id,
                )
                return False
        except sqlite3.Error:
            _log.warning(
                "stop_task_worker: cannot read persisted worker identity for %s",
                task_id,
            )
            return False
        if snapshot_values is not None:
            if row is None:
                return False
            row_keys = row.keys() if hasattr(row, "keys") else ()
            if row_keys:
                current_values = {key: row[key] for key in row_keys}
            else:
                current_values = dict(zip(snapshot_columns or (), row))
            if any(
                key not in current_values or current_values[key] != value
                for key, value in snapshot_values.items()
            ):
                return False
        if row:
            keys = row.keys() if hasattr(row, "keys") else ()
            if metadata_only:
                raw_pid = None
                raw_meta = row["metadata"] if "metadata" in keys else row[0]
            else:
                raw_pid = row["worker_pid"] if "worker_pid" in keys else row[0]
                raw_meta = (
                    row["metadata"]
                    if "metadata" in keys
                    else (row[1] if len(row) > 1 else None)
                )
            try:
                metadata = json.loads(raw_meta or "{}")
            except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
                raise WorkerTeardownUnconfirmed(
                    f"Cannot parse worker metadata for task {task_id}",
                    task_id=task_id,
                    pid=_as_pid(raw_pid),
                    db_path=db_path,
                ) from exc
            if not isinstance(metadata, dict):
                raise WorkerTeardownUnconfirmed(
                    f"Invalid worker metadata for task {task_id}",
                    task_id=task_id,
                    pid=_as_pid(raw_pid),
                    db_path=db_path,
                )
            recorded_identity = metadata.get("worker_process_identity")
            metadata_pid = metadata.get("worker_pid")
            raw_execution_id = metadata.get("worker_execution_id")
            if isinstance(raw_execution_id, str) and raw_execution_id:
                recorded_execution_id = raw_execution_id
            recorded_pid_value = raw_pid if raw_pid is not None else metadata_pid
            has_recorded_pid_evidence = recorded_pid_value is not None
            recorded_pid = (
                _as_pid(raw_pid)
                if raw_pid is not None
                else _as_pid(metadata_pid)
            )
    if db_path is not None:
        marker_db_path = _effective_marker_db_path(db_path)
    elif cursor is not None:
        marker_db_path = database_path_for_connection(cursor.connection)
    else:
        marker_db_path = _effective_marker_db_path()
    supplied_identity_pid = (
        _identity_pid(supplied_identity)
        if isinstance(supplied_identity, Mapping)
        else None
    )
    identity_conflict = supplied_identity is not None and (
        not isinstance(supplied_identity, Mapping)
        or (
            recorded_identity is not None
            and (
                not isinstance(recorded_identity, Mapping)
                or dict(supplied_identity) != dict(recorded_identity)
            )
        )
        or (
            recorded_identity is None
            and recorded_pid is not None
            and supplied_identity_pid != recorded_pid
        )
    )
    execution_conflict = (
        execution_id is not None
        and recorded_execution_id is not None
        and execution_id != recorded_execution_id
    )
    if identity_conflict or execution_conflict:
        quarantine = (
            resolve_quarantined_worker_stop(
                cursor,
                task_id,
                marker_db_path,
                execution_id=execution_id,
                pid=pid,
                identity=supplied_identity,
            )
            if cursor is not None
            else None
        )
        if quarantine is None:
            if identity_conflict:
                raise WorkerTeardownUnconfirmed(
                    f"Supplied worker identity conflicts with task {task_id} metadata",
                    pid=pid if pid is not None else recorded_pid,
                    identity=recorded_identity,
                    db_path=marker_db_path,
                )
            raise WorkerTeardownUnconfirmed(
                f"Worker execution ID conflicts with task {task_id} metadata",
                pid=pid if pid is not None else recorded_pid,
                identity=recorded_identity,
                db_path=marker_db_path,
            )
        quarantine_pid, quarantine_identity, quarantine_execution_id = quarantine
        # The row snapshot still protects task A; only exact ledger evidence
        # authorizes tearing down the superseded execution B.
        pid = quarantine_pid
        recorded_pid = quarantine_pid
        recorded_pid_value = quarantine_pid
        has_recorded_pid_evidence = True
        recorded_identity = quarantine_identity
        recorded_execution_id = quarantine_execution_id
        proc = None
    if recorded_identity is None and isinstance(supplied_identity, Mapping):
        recorded_identity = supplied_identity
    if execution_id is None:
        execution_id = recorded_execution_id
    if proc is not None and _active_worker_db_identity(proc) != marker_db_path:
        proc = None
    snapshot_blocks_registry_fallback = (
        snapshot_values is not None
        and recorded_pid is None
        and recorded_identity is None
        and supplied_identity is None
    )
    if pid is None:
        pid = recorded_pid
    if pid is None and isinstance(recorded_identity, Mapping):
        pid = _as_pid(recorded_identity.get("pid"))
    if (
        pid is None
        and proc is not None
        and not snapshot_blocks_registry_fallback
    ):
        pid = getattr(proc, "pid", None)
    if proc is not None and getattr(proc, "pid", None) != pid:
        proc = None
    if (
        recorded_identity is None
        and proc is not None
        and not snapshot_blocks_registry_fallback
    ):
        recorded_identity = getattr(proc, _WORKER_IDENTITY_ATTR, None)
    if pid is None and proc is None and recorded_identity is None:
        if has_recorded_pid_evidence:
            raise WorkerTeardownUnconfirmed(
                f"Task {task_id} has an invalid recorded worker PID",
                task_id=task_id,
                pid=recorded_pid_value,
                identity=recorded_identity,
                db_path=marker_db_path,
            )
        if require_target:
            return False
        return True
    if pid is None or not is_signal_safe_target(pid):
        raise WorkerTeardownUnconfirmed(
            f"Worker task {task_id} has a PID but no verified teardown target",
            task_id=task_id,
            pid=pid if pid is not None else recorded_pid_value,
            identity=recorded_identity,
            db_path=marker_db_path,
        )
    if defer_cleanup:
        stopped = terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=marker_db_path,
            identity=recorded_identity,
            execution_id=execution_id,
            defer_cleanup=True,
        )
    else:
        stopped = terminate_worker_process(
            proc,
            pid,
            task_id=task_id,
            db_path=marker_db_path,
            identity=recorded_identity,
            execution_id=execution_id,
        )
    if not stopped:
        raise WorkerTeardownUnconfirmed(
            f"Could not confirm worker process-group teardown for task {task_id}",
            task_id=task_id,
            pid=pid,
            identity=recorded_identity,
            db_path=marker_db_path,
        )
    if recorded_identity is not None and not defer_cleanup:
        _cleanup_worker_process_state(
            task_id,
            pid,
            db_path=marker_db_path,
            identity=recorded_identity,
            allow_stale_handle=True,
        )
    return True

