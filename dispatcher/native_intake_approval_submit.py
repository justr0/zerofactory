"""Submit one explicit native intake approval through an armed operator lane."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_approval_event as approval_event
from . import native_intake_approval_record as approval_record
from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from .native_lane import LaneRefused


def _verify_approval(approval: Path, digest: str) -> None:
    with ExitStack() as stack:
        fd = stack.enter_context(
            queue._private_path(approval, directory=False, label="approval input")
        )
        directory = os.open(
            approval.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        stack.callback(os.close, directory)
        content, info = manual._read_entry(
            directory, approval.name, fd, location="the approval input directory"
        )
        if hashlib.sha256(content).hexdigest() != digest:
            raise LaneRefused("approval input bytes do not match --approval-sha256")
        if approval.resolve(strict=True) != approval or manual._version(
            approval.lstat()
        ) != manual._version(info):
            raise LaneRefused("approval input changed")


def _require_armed(lane_fd: int) -> None:
    # Only presence and metadata are authoritative; never open or read the marker.
    try:
        info = os.stat("armed", dir_fd=lane_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise LaneRefused("approval lane is paused (armed is absent)") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise LaneRefused(
            "armed must be an operator-owned, single-link 0600 regular file"
        )


def _submit(args: argparse.Namespace) -> int:
    digest = args.approval_sha256
    if not queue._hex(queue._DIGEST, digest):
        raise LaneRefused(
            "approval file SHA-256 must be 64 lowercase hexadecimal digits"
        )
    if args.wait_seconds is not None and not 1 <= args.wait_seconds <= 300:
        raise LaneRefused("wait seconds must be an integer between 1 and 300")
    lane = approval_event._canonical_path(args.lane, "approval lane")
    approval = approval_event._canonical_path(args.approval, "approval input")
    approvals = lane / "approvals"
    inbox = lane / "inbox"
    receipts = lane / "receipts"

    with ExitStack() as stack:
        lane_fd = stack.enter_context(consumer._directory(lane, private=True))
        try:
            fcntl.flock(lane_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LaneRefused("approval lane is busy") from None

        directories = {lane: lane_fd}
        for path in (approvals, inbox, receipts):
            directories[path] = stack.enter_context(
                consumer._directory(path, private=True, at=lane_fd)
            )
        identities = {
            (info.st_dev, info.st_ino) for info in map(os.fstat, directories.values())
        }
        if len(identities) != len(directories):
            raise LaneRefused("approval lane directories must be distinct")

        _verify_approval(approval, digest)
        for path, fd in directories.items():
            consumer._check_directory(path, fd, private=True)
        _require_armed(lane_fd)

        # The marker check grants this invocation only. A subsequent removal
        # pauses new submissions without revoking the recorded delivery.
        approvals_fd = directories[approvals]
        mask = os.umask(0o077)
        try:
            handoff._ensure_directory(approvals_fd, digest)
        finally:
            os.umask(mask)
        record_dir = approvals / digest
        record_fd = stack.enter_context(
            consumer._directory(record_dir, private=True, at=approvals_fd)
        )
        os.fsync(record_fd)
        os.fsync(approvals_fd)

        command = [
            "--approval",
            args.approval,
            "--approval-sha256",
            digest,
            "--event",
            str(record_dir / "event.json"),
            "--inbox",
            str(inbox),
            "--receipts",
            str(receipts),
        ]
        if args.wait_seconds is not None:
            command.extend(("--wait-seconds", str(args.wait_seconds)))

        for path, fd in directories.items():
            consumer._check_directory(path, fd, private=True)
        consumer._check_directory(record_dir, record_fd, private=True)
        # The recorder execs the fixed launcher in this process. Inherit only
        # the lane lock, and release it by closing the fd on any normal return.
        os.set_inheritable(lane_fd, True)
        return approval_record.main(command)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--lane", required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--wait-seconds", type=int)
    args = parser.parse_args(argv)
    try:
        return _submit(args)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"native_intake_approval_submit: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
