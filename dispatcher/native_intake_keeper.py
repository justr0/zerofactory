"""Publish the systemd main process identity before declaring the keeper ready."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
from pathlib import Path

LAUNCH_RECEIPT = "keeper-launch.json"
_INVOCATION = re.compile(r"[0-9a-f]{32}")


def _process_start(stat: bytes, pid: int) -> int:
    # The command name can include spaces and parentheses; fields 3+
    # follow its final closing parenthesis.
    prefix, separator, tail = stat.rpartition(b")")
    fields = tail.split()
    if (
        not separator
        or not prefix.startswith(f"{pid} (".encode("ascii"))
        or len(fields) < 20
        or fields[0] in {b"Z", b"X", b"x"}
        or not fields[19].isdigit()
    ):
        raise ValueError("cannot establish native intake keeper process start time")
    return int(fields[19])


def _receipt(invocation: str, pid: int, start: int) -> bytes:
    return json.dumps(
        {"invocation_id": invocation, "main_pid": pid, "main_pid_start": start}
    ).encode("ascii")


def _check_job(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(
            "native intake job directory must be private and operator-owned"
        )


def _publish(job_dir: str, device: int, inode: int, contents: bytes) -> None:
    job = os.open(job_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(job)
        _check_job(info)
        if (info.st_dev, info.st_ino) != (device, inode):
            raise ValueError("native intake job directory identity changed")
        launch = os.open(
            LAUNCH_RECEIPT,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o400,
            dir_fd=job,
        )
        with os.fdopen(launch, "wb") as stream:
            os.fchmod(stream.fileno(), 0o400)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(job)
    finally:
        os.close(job)


def _main() -> None:
    job_hex, device, inode = sys.argv[1:]
    invocation = os.environ["INVOCATION_ID"]
    if not _INVOCATION.fullmatch(invocation) or not invocation.strip("0"):
        raise ValueError("native intake keeper has no systemd invocation ID")
    address = os.fsencode(os.environ["NOTIFY_SOCKET"])
    if address.startswith(b"@"):
        address = b"\0" + address[1:]
    pid = os.getpid()
    start = _process_start(Path("/proc/self/stat").read_bytes(), pid)
    _publish(
        os.fsdecode(bytes.fromhex(job_hex)),
        int(device),
        int(inode),
        _receipt(invocation, pid, start),
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
        notifier.sendto(b"READY=1", address)
    while True:
        signal.pause()


if __name__ == "__main__":
    _main()
