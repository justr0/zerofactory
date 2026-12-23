"""Submit one explicit native intake approval through an armed operator lane."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_approval_event as approval_event
from . import native_intake_approval_launcher as approval_launcher
from . import native_intake_approval_record as approval_record
from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from . import native_intake_scheduled_runner as scheduled
from . import worktree_provision as provision
from .native_lane import LaneRefused


_PENDING_TYPE = "zerofactory.native-intake.approval-pending.v1"
_LANE_LOCATION = "the approval lane"
_SOURCE_LOCATION = "the approval input directory"
_CheckLane = Callable[[Mapping[Path, int] | None], None]


def _reject_armed_alias(info: os.stat_result, marker: os.stat_result) -> None:
    if os.path.samestat(info, marker):
        raise LaneRefused("approval input aliases the armed marker")


def _verify_approval(
    stack: ExitStack, approval: Path, digest: str, marker: os.stat_result
) -> tuple[bytes, Callable[[], None]]:
    _reject_armed_alias(approval.lstat(), marker)
    fd = stack.enter_context(
        queue._private_path(approval, directory=False, label="approval input")
    )
    directory = os.open(approval.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, directory)
    _reject_armed_alias(os.fstat(fd), marker)
    content, info = manual._read_entry(
        directory, approval.name, fd, location=_SOURCE_LOCATION
    )
    if hashlib.sha256(content).hexdigest() != digest:
        raise LaneRefused("approval input bytes do not match --approval-sha256")

    def check_source() -> None:
        manual._check_entry(directory, approval.name, info, location=_SOURCE_LOCATION)
        if (
            approval.resolve(strict=True) != approval
            or not os.path.samestat(os.fstat(directory), approval.parent.lstat())
            or manual._version(approval.lstat()) != manual._version(info)
        ):
            raise LaneRefused("approval input changed")

    check_source()
    return content, check_source


def _require_armed(lane_fd: int) -> os.stat_result:
    # Only inspect metadata; never open or read the marker.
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
    return info


def _directory_identity(fd: int) -> tuple[int, int, int]:
    info = os.fstat(fd)
    return info.st_dev, info.st_ino, int(approval_launcher._mount_id(fd).split()[-1])


def _submit(args: argparse.Namespace) -> int:
    digest = args.approval_sha256
    if not queue._hex(queue._DIGEST, digest):
        raise LaneRefused(
            "approval file SHA-256 must be 64 lowercase hexadecimal digits"
        )
    if args.wait_seconds is not None and not 1 <= args.wait_seconds <= 300:
        raise LaneRefused("wait seconds must be an integer between 1 and 300")
    lane = approval_event._canonical_path(args.lane, "approval lane")
    marker_path = lane / "armed"
    if Path(args.approval) == marker_path:
        raise LaneRefused("approval input aliases the armed marker")
    approval = approval_event._canonical_path(args.approval, "approval input")
    approvals = lane / "approvals"
    inbox = lane / "inbox"
    receipts = lane / "receipts"
    record_dir = approvals / digest
    pending_name = "pending.json"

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
        approvals_fd = directories[approvals]
        inbox_fd, receipt_fd = directories[inbox], directories[receipts]
        identities = {path: _directory_identity(fd) for path, fd in directories.items()}

        def require_distinct() -> None:
            if len({identity[:2] for identity in identities.values()}) != len(
                identities
            ):
                raise LaneRefused("approval lane directories must be distinct")

        def check_directories(opened: Mapping[Path, int] | None = None) -> None:
            # Repeat the walk through fresh descriptors, including mount IDs:
            # stat alone can't detect a bind mount of the same inode.
            with ExitStack() as fresh_stack:
                fresh: dict[Path, int] = {}
                for path, fd in directories.items():
                    consumer._check_directory(path, fd, private=True)
                    fresh[path] = fresh_stack.enter_context(
                        consumer._directory(
                            path, private=True, at=fresh.get(path.parent)
                        )
                    )
                    if _directory_identity(fresh[path]) != identities[path]:
                        raise LaneRefused("approval lane directory identity changed")
            if opened is not None:
                for path, fd in opened.items():
                    if _directory_identity(fd) != identities.get(path):
                        raise LaneRefused(
                            "approval delivery directory identity changed"
                        )

        def open_pending() -> int:
            return os.open(
                pending_name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=lane_fd,
            )

        def read_pending(fd: int) -> tuple[bytes, os.stat_result]:
            return manual._read_entry(
                lane_fd, pending_name, fd, location=_LANE_LOCATION
            )

        def check_unreserved() -> None:
            try:
                os.stat(pending_name, dir_fd=lane_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise LaneRefused("approval lane already has a pending reservation")

        require_distinct()
        check_directories()
        reservation = {
            "type": _PENDING_TYPE,
            "approval": str(approval),
            "approval_sha256": digest,
            "wait_seconds": args.wait_seconds,
            # Kernel mount IDs are invocation-local checks, not durable names.
            "directories": {
                str(path): list(identity[:2]) for path, identity in identities.items()
            },
        }
        try:
            pending_fd = open_pending()
        except FileNotFoundError:
            pending_fd = None
        if pending_fd is not None:
            stack.callback(os.close, pending_fd)
            recorded, pending_info = read_pending(pending_fd)
            stored = json.loads(recorded)
            if not isinstance(stored, dict) or any(
                stored.get(key) != value for key, value in reservation.items()
            ):
                raise LaneRefused(
                    "approval lane is reserved for a different pending submission"
                )

        if any(
            manual._at_or_under(approval, os.fstat(directories[path]))
            for path in (inbox, receipts)
        ):
            raise LaneRefused("approval input must be outside the inbox and receipts")
        marker = _require_armed(lane_fd)
        # Removing the marker pauses new invocations, not this delivery.
        content, check_envelope = _verify_approval(stack, approval, digest, marker)
        db, profiles, seed, nomination, state_root, nomination_digest = (
            manual._approval_args(inbox, inbox_fd, content)
        )
        inputs: dict[Path, os.stat_result] = {}

        def check_input_identity(path: Path, info: os.stat_result) -> None:
            _reject_armed_alias(info, marker)
            if not os.path.samestat(info, inputs[path]):
                raise LaneRefused(f"approval input identity changed: {path}")

        for path in (db, profiles, seed, nomination, state_root):
            if path == marker_path:
                raise LaneRefused("approval input aliases the armed marker")
            if path in inputs:
                continue
            info = path.lstat()
            _reject_armed_alias(info, marker)
            inputs[path] = info
            # Keep the admitted inode from being recycled without freezing its
            # data (the database and state root change during delivery).
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            check_input_identity(path, os.fstat(fd))

        def check_nomination(info: os.stat_result) -> None:
            check_input_identity(nomination, info)

        def check_profile(info: os.stat_result) -> None:
            check_input_identity(profiles, info)

        def check_source() -> None:
            check_envelope()
            for path in inputs:
                check_input_identity(path, path.lstat())
                if path.resolve(strict=True) != path:
                    raise LaneRefused(f"approval input canonical path changed: {path}")

        if pending_fd is None:
            if provision._renameat2 is None:
                raise LaneRefused(
                    "retiring an approval requires atomic no-replace rename"
                )
            check_directories()
            check_source()
            handoff._check_layout(db, profiles, seed, nomination, state_root)
            scheduled._check_receipts(
                receipt_fd,
                receipts,
                (inbox, db, profiles, seed, nomination, state_root),
            )
            approval_record._delivery_roots(inbox, inbox_fd, receipts, receipt_fd)
            scheduled._approved_subject(
                nomination, nomination_digest, _check_nomination=check_nomination
            )
            check_unreserved()
            mask = os.umask(0o077)
            try:
                handoff._ensure_directory(approvals_fd, digest)
            finally:
                os.umask(mask)
        record_fd = stack.enter_context(
            consumer._directory(record_dir, private=True, at=approvals_fd)
        )
        directories[record_dir] = record_fd
        identities[record_dir] = _directory_identity(record_fd)
        require_distinct()
        record = approval_record._record_bytes(
            {**reservation, "record_directory": identities[record_dir][:2]}
        )
        if len(record) > manual._MAX_APPROVAL_BYTES:
            raise LaneRefused("pending reservation exceeds the size limit")
        record_args = argparse.Namespace(
            approval=str(approval),
            approval_sha256=digest,
            event=str(record_dir / "event.json"),
            inbox=str(inbox),
            receipts=str(receipts),
            wait_seconds=args.wait_seconds,
        )

        resuming = pending_fd is not None
        if pending_fd is None:

            def check_create() -> None:
                check_directories()
                check_source()
                check_unreserved()

            check_create()
            approval_record._check_existing_delivery(
                record_args, record_fd, inbox_fd, receipt_fd
            )
            os.fsync(record_fd)
            os.fsync(approvals_fd)
            pending_info = handoff._pin_approval(
                lane_fd, record, check_create, filename=pending_name
            )
            pending_fd = open_pending()
            stack.callback(os.close, pending_fd)
        elif recorded != record:
            raise LaneRefused(
                "pending reservation or record directory identity changed"
            )

        def check_lane(opened: Mapping[Path, int] | None = None) -> None:
            check_directories(opened)
            check_source()
            current, info = read_pending(pending_fd)
            if current != record or manual._version(info) != manual._version(
                pending_info
            ):
                raise LaneRefused("pending reservation changed")

        check_lane()
        if resuming:
            # An interrupted writer may have linked the file without syncing
            # its directory entry; establish durability before recording.
            os.fsync(pending_fd)
            os.fsync(lane_fd)

        result = None

        def deliver(check_recorded_delivery: _CheckLane) -> int:
            nonlocal result
            result = approval_launcher._launch(
                approval,
                digest,
                inbox,
                receipts,
                args.wait_seconds
                if args.wait_seconds is not None
                else approval_launcher._DEFAULT_WAIT_SECONDS,
                _check_lane=check_recorded_delivery,
                _check_nomination=check_nomination,
                _check_profile=check_profile,
            )
            return 0

        status = approval_record._record_and_deliver(
            record_args,
            _check_lane=check_lane,
            _deliver=deliver,
        )
        if status == 0 and result is not None:
            if result.get("status") == "already-recorded" or manual._drained_package(
                result
            ):
                # A successful launcher result includes verified durable retirement.
                check_lane()
                os.unlink(pending_name, dir_fd=lane_fd)
                os.fsync(lane_fd)
            print(json.dumps(result))
        return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--lane", required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--wait-seconds", type=int)
    args = parser.parse_args(argv)
    try:
        return _submit(args)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_approval_submit: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
