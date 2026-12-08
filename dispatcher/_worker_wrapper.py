"""Cross-platform worker launcher and exit-code wrapper.

When requested, reports the worker's actual OS launch result through
``<prefix>.spawn`` before waiting, then atomically writes its exit code to
``<prefix>.exit``. Normal worker exits 126/127 remain distinct from exec failures.
The separate Windows guardian holds the named Job Object open until its process
tree is empty.

Usage: python _worker_wrapper.py <exit_prefix> [--report-launch] <cmd...>
       python _worker_wrapper.py --job-guardian <handle> <token> <done_path>
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_JOB_HANDLE_ENV = "ZEROFACTORY_WORKER_JOB_HANDLE"
_WAIT_JOB_IDLE_ENV = "ZEROFACTORY_WORKER_WRAPPER_WAIT_JOB_IDLE"
_POLL_SECONDS = 0.05


def _query_job_active_processes(handle: int) -> int | None:
    if os.name != "nt":
        return None

    from ctypes import wintypes

    class BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaults", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    info = BasicAccountingInformation()
    if not kernel32.QueryInformationJobObject(
        wintypes.HANDLE(handle),
        1,  # JobObjectBasicAccountingInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
        None,
    ):
        return None
    return int(info.ActiveProcesses)


def _close_job_handle(handle: int) -> None:
    if os.name != "nt":
        return
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(wintypes.HANDLE(handle))


def _write_done_marker(path: Path, token: str) -> bool:
    tmp = Path(f"{path}.tmp.{os.getpid()}")
    try:
        tmp.write_text(token, encoding="ascii")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def run_job_guardian(handle: int, token: str, done_path: str | Path) -> int:
    """Hold the inherited job handle until every job process has exited."""
    path = Path(done_path)
    while True:
        active = _query_job_active_processes(handle)
        if active == 0:
            if _write_done_marker(path, token):
                _close_job_handle(handle)
                return 0
        time.sleep(_POLL_SECONDS)


def _wait_for_job_to_empty_except_wrapper(handle: int) -> None:
    """Keep a scanner wrapper alive while any of its worker descendants live."""
    while True:
        active = _query_job_active_processes(handle)
        if active == 1:
            return
        time.sleep(_POLL_SECONDS)


def _write_exit_record(prefix: str, rc: int) -> None:
    tmp = f"{prefix}.exit.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as output:
            output.write(str(int(rc)))
        os.replace(tmp, f"{prefix}.exit")
    except OSError:
        pass


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--job-guardian":
        if len(sys.argv) != 5:
            return 2
        try:
            handle = int(sys.argv[2])
        except ValueError:
            return 2
        return run_job_guardian(handle, sys.argv[3], sys.argv[4])

    if len(sys.argv) < 3:
        return 2
    prefix = sys.argv[1]
    report_launch = sys.argv[2] == "--report-launch"
    cmd = sys.argv[3:] if report_launch else sys.argv[2:]
    if not cmd:
        return 2
    handle_value = os.environ.pop(_JOB_HANDLE_ENV, None)
    wait_for_job_idle = os.environ.pop(_WAIT_JOB_IDLE_ENV, "") == "1"
    worker: subprocess.Popen | None = None
    try:
        # POSIX inherits fd 0 by default. On Windows, explicitly forward the
        # redirected handle so subprocess sets STARTF_USESTDHANDLES.
        if os.name == "nt" and sys.stdin is not None:
            worker = subprocess.Popen(cmd, stdin=0)
        else:
            worker = subprocess.Popen(cmd)
    except OSError as exc:
        # Only acknowledge an OS rejection of the launch. An error in the
        # parent's subprocess plumbing need not mean no executable started.
        exec_failed = (
            getattr(exc, "winerror", None) is not None
            if os.name == "nt"
            else exc.filename == cmd[0]
        )
        if not exec_failed:
            raise
        status = {"started": False, "errno": exc.errno or errno.EIO, "error": str(exc)}
        rc = 126 if exc.errno in (errno.EACCES, errno.ENOEXEC) else 127
    else:
        status = {"started": True}
    if report_launch:
        status_path = f"{prefix}.spawn"
        status_tmp = f"{status_path}.tmp"
        try:
            with open(status_tmp, "w", encoding="utf-8") as output:
                json.dump(status, output)
            os.replace(status_tmp, status_path)
        except OSError as exc:
            print(
                f"Failed to publish worker launch status at {status_path}: {exc}",
                file=sys.stderr,
                flush=True,
            )
    if worker is not None:
        rc = worker.wait()
    if wait_for_job_idle and handle_value is not None:
        try:
            _wait_for_job_to_empty_except_wrapper(int(handle_value))
        except ValueError:
            # An invalid inherited handle cannot prove descendant absence.
            while True:
                time.sleep(_POLL_SECONDS)
    _write_exit_record(prefix, rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
