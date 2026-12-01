"""Cross-platform worker launcher and exit-code wrapper.

When requested, reports the worker's actual OS launch error through
``<prefix>.spawn`` before waiting, then atomically writes its exit code to
``<prefix>.exit``. Normal worker exits 126/127 remain distinct from exec failures.

Usage: python _worker_wrapper.py <exit_prefix> [--report-launch] <cmd...>
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys


def main() -> int:
    prefix = sys.argv[1]
    report_launch = len(sys.argv) > 2 and sys.argv[2] == "--report-launch"
    cmd = sys.argv[3:] if report_launch else sys.argv[2:]
    worker: subprocess.Popen | None = None
    try:
        worker = subprocess.Popen(cmd)
    except OSError as exc:
        error_number = exc.errno
        if (
            not isinstance(error_number, int)
            or isinstance(error_number, bool)
            or error_number <= 0
        ):
            error_number = errno.EIO
        status = {"started": False, "errno": error_number}
        rc = 126 if exc.errno in (errno.EACCES, errno.ENOEXEC) else 127
    else:
        status = {"started": True}
    if report_launch:
        status_path = f"{prefix}.spawn"
        status_tmp = f"{status_path}.tmp"
        try:
            with open(status_tmp, "w", encoding="utf-8") as f:
                json.dump(status, f)
            os.replace(status_tmp, status_path)
        except OSError as exc:
            print(
                f"Failed to publish worker launch status at {status_path}: {exc}",
                file=sys.stderr,
                flush=True,
            )
    if worker is not None:
        rc = worker.wait()
    tmp = f"{prefix}.exit.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(int(rc)))
        os.replace(tmp, f"{prefix}.exit")
    except OSError:
        pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
