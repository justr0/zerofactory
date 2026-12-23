"""Record one explicitly approved native intake event and deliver it to the launcher."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_approval_event as approval_event
from . import native_intake_approval_launcher as launcher
from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from .native_lane import LaneRefused

_SOURCE = "the approval input directory"
_RECORDS = "the approval event directory"
_BINDING_TYPE = "zerofactory.native-intake.approval-binding.v1"
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _record_bytes(fields: dict) -> bytes:
    return json.dumps(fields, separators=(",", ":")).encode("ascii") + b"\n"


def _check_record(directory: int, path: Path, info: os.stat_result) -> None:
    manual._check_entry(directory, path.name, info, location=_RECORDS)
    if manual._version(path.lstat()) != manual._version(info):
        raise LaneRefused(f"{path.name} changed")


def _read_record(
    directory: int, path: Path, fd: int, expected: bytes
) -> os.stat_result:
    actual, info = manual._read_entry(directory, path.name, fd, location=_RECORDS)
    if actual != expected:
        raise LaneRefused(f"{path.name} differs from the requested record")
    return info


def _durable_record(
    stack: ExitStack,
    directory: int,
    path: Path,
    record: bytes,
    check: Callable[[], None],
    *,
    check_create: Callable[[], None] | None = None,
) -> os.stat_result:
    linked = None
    try:
        fd = os.open(path.name, _READ, dir_fd=directory)
    except FileNotFoundError:

        def check_link() -> None:
            check()
            if check_create is not None:
                check_create()

        try:
            if check_create is not None:
                check_create()
            linked = handoff._pin_approval(
                directory, record, check_link, filename=path.name
            )
        except FileExistsError:
            # Accept a concurrent winner only after checking its exact bytes.
            pass
        try:
            fd = os.open(path.name, _READ, dir_fd=directory)
        except FileNotFoundError:
            raise LaneRefused(f"missing durable record: {path.name}") from None

    stack.callback(os.close, fd)
    info = _read_record(directory, path, fd, record)
    if linked is None:
        check()
        os.fsync(fd)
        os.fsync(directory)
    elif manual._version(linked) != manual._version(info):
        raise LaneRefused(f"{path.name} changed after recording")
    _check_record(directory, path, info)
    return info


def _record_paths(args: argparse.Namespace) -> tuple[Path, Path, Path, Path, Path]:
    if not queue._hex(queue._DIGEST, args.approval_sha256):
        raise LaneRefused(
            "approval file SHA-256 must be 64 lowercase hexadecimal digits"
        )
    if args.wait_seconds is not None and not 1 <= args.wait_seconds <= 300:
        raise LaneRefused("wait seconds must be an integer between 1 and 300")
    approval = approval_event._canonical_path(args.approval, "approval input")
    inbox = approval_event._canonical_path(args.inbox, "inbox")
    receipts = approval_event._canonical_path(args.receipts, "receipt directory")
    event = Path(args.event)
    if (
        not event.is_absolute()
        or event.name in ("", "..")
        or str(event) != args.event
        or event.parent.resolve(strict=True) != event.parent
    ):
        raise LaneRefused("approval event must be an absolute canonical path")
    binding = event.with_name(f"{event.name}.binding.json")
    return approval, inbox, receipts, event, binding


def _delivery_roots(
    inbox: Path, inbox_fd: int, receipts: Path, receipt_fd: int
) -> tuple[os.stat_result, os.stat_result]:
    inbox_info, receipt_info = os.fstat(inbox_fd), os.fstat(receipt_fd)
    if inbox_info.st_dev != receipt_info.st_dev or launcher._mount_id(
        inbox_fd
    ) != launcher._mount_id(receipt_fd):
        raise LaneRefused("inbox and receipts must be on the same filesystem mount")
    if manual._at_or_under(receipts, inbox_info) or manual._at_or_under(
        inbox, receipt_info
    ):
        raise LaneRefused("inbox and receipt directory must not overlap")
    return inbox_info, receipt_info


def _delivery_records(
    args: argparse.Namespace, inbox_info: os.stat_result, receipt_info: os.stat_result
) -> tuple[bytes, bytes]:
    fields = {
        "type": approval_event._EVENT_TYPE,
        "approval": args.approval,
        "approval_sha256": args.approval_sha256,
    }
    record = _record_bytes(fields)
    # A recreated directory at the same path is not the original delivery lane.
    binding_record = _record_bytes(
        {
            "type": _BINDING_TYPE,
            "event": args.event,
            "approval_event": fields,
            "operator_euid": os.geteuid(),
            "inbox": {
                "path": args.inbox,
                "device": inbox_info.st_dev,
                "inode": inbox_info.st_ino,
            },
            "receipts": {
                "path": args.receipts,
                "device": receipt_info.st_dev,
                "inode": receipt_info.st_ino,
            },
            "wait_seconds": args.wait_seconds,
        }
    )
    if max(len(record), len(binding_record)) > manual._MAX_APPROVAL_BYTES:
        raise LaneRefused("approval event or delivery binding exceeds the size limit")
    return record, binding_record


def _check_existing_delivery(
    args: argparse.Namespace, directory: int, inbox_fd: int, receipt_fd: int
) -> None:
    """Refuse incompatible records before the submitter reserves its lane."""
    approval, inbox, receipts, event, binding = _record_paths(args)

    def check_directories() -> None:
        consumer._check_directory(inbox, inbox_fd, private=True)
        consumer._check_directory(receipts, receipt_fd, private=True)
        consumer._check_directory(event.parent, directory, private=True)

    check_directories()
    roots = _delivery_roots(inbox, inbox_fd, receipts, receipt_fd)
    if any(manual._at_or_under(event.parent, root) for root in roots):
        raise LaneRefused("approval event must be outside the inbox and receipts")
    if any(manual._at_or_under(approval, root) for root in roots):
        raise LaneRefused("approval input must be outside the inbox and receipts")
    record, binding_record = _delivery_records(args, *roots)

    with ExitStack() as stack:

        def read_existing(path: Path, expected: bytes) -> os.stat_result | None:
            try:
                fd = os.open(path.name, _READ, dir_fd=directory)
            except FileNotFoundError:
                return None
            stack.callback(os.close, fd)
            return _read_record(directory, path, fd, expected)

        binding_info = read_existing(binding, binding_record)
        event_info = read_existing(event, record)
        if event_info is not None and binding_info is None:
            raise LaneRefused(f"missing durable record: {binding.name}")

        check_directories()
        for path, info in ((binding, binding_info), (event, event_info)):
            if info is not None:
                _check_record(directory, path, info)
            else:
                try:
                    os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise LaneRefused(f"{path.name} appeared while checking records")


def _record_and_deliver(
    args: argparse.Namespace,
    *,
    _check_lane: launcher._CheckLane | None = None,
    _deliver: Callable[[launcher._CheckLane], int] | None = None,
) -> int:
    approval, inbox, receipts, event, binding = _record_paths(args)
    command = [
        "--event",
        args.event,
        "--inbox",
        args.inbox,
        "--receipts",
        args.receipts,
    ]
    if args.wait_seconds is not None:
        command.extend(("--wait-seconds", str(args.wait_seconds)))

    with ExitStack() as stack:
        directory = stack.enter_context(consumer._directory(event.parent, private=True))
        inbox_fd = stack.enter_context(consumer._directory(inbox, private=True))
        receipt_fd = stack.enter_context(consumer._directory(receipts, private=True))
        opened_dirs = (
            {event.parent: directory, inbox: inbox_fd, receipts: receipt_fd}
            if _check_lane is not None
            else None
        )

        def check_lane() -> None:
            if _check_lane is not None:
                _check_lane(opened_dirs)

        check_lane()
        roots = _delivery_roots(inbox, inbox_fd, receipts, receipt_fd)
        record, binding_record = _delivery_records(args, *roots)

        approval_fd = stack.enter_context(
            queue._private_path(approval, directory=False, label="approval input")
        )
        source = os.open(approval.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, source)
        parent_info = os.fstat(source)
        check_lane()
        content, approval_info = manual._read_entry(
            source, approval.name, approval_fd, location=_SOURCE
        )
        if hashlib.sha256(content).hexdigest() != args.approval_sha256:
            raise LaneRefused("approval input bytes do not match --approval-sha256")

        def check_inputs() -> None:
            check_lane()
            consumer._check_directory(inbox, inbox_fd, private=True)
            consumer._check_directory(receipts, receipt_fd, private=True)
            consumer._check_directory(event.parent, directory, private=True)
            if any(manual._at_or_under(event.parent, root) for root in roots):
                raise LaneRefused(
                    "approval event must be outside the inbox and receipts"
                )
            if approval.resolve(strict=True) != approval or not os.path.samestat(
                parent_info, approval.parent.lstat()
            ):
                raise LaneRefused("approval input directory or canonical path changed")
            if any(manual._at_or_under(approval, root) for root in roots):
                raise LaneRefused(
                    "approval input must be outside the inbox and receipts"
                )
            manual._check_entry(source, approval.name, approval_info, location=_SOURCE)
            if manual._version(approval.lstat()) != manual._version(approval_info):
                raise LaneRefused("approval input changed")

        def check_unrecorded() -> None:
            try:
                os.stat(event.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return
            # If another invocation finished recording, its binding must exist.
            raise FileExistsError(event)

        check_inputs()
        binding_info = _durable_record(
            stack,
            directory,
            binding,
            binding_record,
            check_inputs,
            check_create=check_unrecorded,
        )

        def check_delivery() -> None:
            check_inputs()
            _check_record(directory, binding, binding_info)

        check_delivery()
        event_info = _durable_record(stack, directory, event, record, check_delivery)

        def check_recorded_delivery(opened: Mapping[Path, int] | None = None) -> None:
            check_delivery()
            _check_record(directory, event, event_info)
            # Check both sets of descriptors; the launcher reopens the same paths.
            if opened is not None and _check_lane is not None:
                _check_lane(opened)

        check_recorded_delivery()
        if _deliver is not None:
            return _deliver(check_recorded_delivery)
        return approval_event.main(
            command,
            _recorded=approval_event._RecordedDelivery(
                info=event_info, content=record, check=check_recorded_delivery
            ),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--inbox", required=True)
    parser.add_argument("--receipts", required=True)
    parser.add_argument("--wait-seconds", type=int)
    args = parser.parse_args(argv)
    try:
        return _record_and_deliver(args)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"native_intake_approval_record: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
