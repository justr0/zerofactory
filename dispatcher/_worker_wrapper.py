"""Cross-platform worker launcher and exit-code wrapper.

Reports the worker's actual OS launch error through ``<prefix>.spawn`` before
waiting for it, then atomically writes its exit code to ``<prefix>.exit``.
Normal worker exits 126/127 therefore remain distinct from exec failures.

Usage: python _worker_wrapper.py <exit_prefix> <cmd...>
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys


def main() -> int:
    prefix = sys.argv[1]
    cmd = sys.argv[2:]
    worker: subprocess.Popen | None = None
    try:
        worker = subprocess.Popen(cmd)
    except OSError as exc:
        status = {"errno": exc.errno, "error": str(exc)}
        rc = 126 if exc.errno in (errno.EACCES, errno.ENOEXEC) else 127
    else:
        status = {"started": True}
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
