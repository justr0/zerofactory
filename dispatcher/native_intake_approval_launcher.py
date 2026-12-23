"""Observe one explicitly approved native intake offer to local completion."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from time import monotonic, sleep
from typing import Protocol

from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from . import native_intake_runner as runner
from . import native_intake_scheduled_runner as scheduled
from . import worktree_provision as provision
from .native_lane import LaneRefused

_DEFAULT_WAIT_SECONDS = 120
_PROGRESS = {"enrolled", "starting", "running"}
_SOURCE = "the approval input directory"


class _CheckLane(Protocol):
    def __call__(self, opened: Mapping[Path, int] | None = None) -> None: ...


def _entries(inbox_fd: int) -> set[str]:
    names = set(runner._fresh_directory_entries(inbox_fd))
    if names - manual._ENTRIES:
        raise LaneRefused("inbox contains unexpected entries")
    return names


def _mount_id(fd: int) -> bytes:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_bytes().splitlines():
        if line.startswith(b"mnt_id:\t"):
            return line
    raise LaneRefused("cannot identify inbox or receipt directory mount")


def launch(
    approval: Path,
    approval_sha256: str,
    inbox: Path,
    receipts: Path,
    wait_seconds: int = _DEFAULT_WAIT_SECONDS,
) -> dict:
    """Stage the exact approved envelope and follow only that offer under the lock."""
    return _launch(approval, approval_sha256, inbox, receipts, wait_seconds)


def _launch(
    approval: Path,
    approval_sha256: str,
    inbox: Path,
    receipts: Path,
    wait_seconds: int = _DEFAULT_WAIT_SECONDS,
    *,
    _check_lane: _CheckLane | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    if not queue._hex(queue._DIGEST, approval_sha256):
        raise LaneRefused(
            "approval file SHA-256 must be 64 lowercase hexadecimal digits"
        )
    if type(wait_seconds) is not int or not 1 <= wait_seconds <= 300:
        raise LaneRefused("wait seconds must be an integer between 1 and 300")

    with ExitStack() as stack:
        try:
            inbox_fd = stack.enter_context(manual._locked_inbox(inbox))
        except manual._InboxBusy:
            return {"status": "busy"}
        deadline = monotonic() + wait_seconds
        completing = False

        def remaining() -> float:
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise consumer._Refused("timed out observing the approved offer")
            return seconds

        def checkpoint() -> None:
            if not completing:
                remaining()

        def begin_completion() -> None:
            nonlocal completing
            # Finish the authorized durable transition without another time decision.
            remaining()
            completing = True

        receipt_fd = stack.enter_context(
            queue._private_path(receipts, directory=True, label="receipt directory")
        )
        opened = (
            {inbox: inbox_fd, receipts: receipt_fd} if _check_lane is not None else None
        )

        def check_lane() -> None:
            if _check_lane is not None:
                _check_lane(opened)

        check_lane()
        scheduled._check_receipts(receipt_fd, receipts, (inbox,))
        if provision._renameat2 is None:
            raise LaneRefused("retiring an approval requires atomic no-replace rename")
        if os.fstat(inbox_fd).st_dev != os.fstat(receipt_fd).st_dev or _mount_id(
            inbox_fd
        ) != _mount_id(receipt_fd):
            raise LaneRefused("inbox and receipts must be on the same filesystem mount")
        approval_fd = stack.enter_context(
            queue._private_path(approval, directory=False, label="approval input")
        )
        parent_fd = os.open(
            approval.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        stack.callback(os.close, parent_fd)
        parent_info = os.fstat(parent_fd)
        check_lane()
        content, source_info = manual._read_entry(
            parent_fd, approval.name, approval_fd, location=_SOURCE
        )
        if hashlib.sha256(content).hexdigest() != approval_sha256:
            raise LaneRefused("approval input bytes do not match --approval-sha256")

        def check_source() -> None:
            check_lane()
            consumer._check_directory(inbox, inbox_fd, private=True)
            consumer._check_directory(receipts, receipt_fd, private=True)
            if approval.resolve(strict=True) != approval or not os.path.samestat(
                parent_info, approval.parent.lstat()
            ):
                raise LaneRefused("approval input directory or canonical path changed")
            if manual._at_or_under(approval, os.fstat(inbox_fd)) or manual._at_or_under(
                approval, os.fstat(receipt_fd)
            ):
                raise LaneRefused(
                    "approval input must be outside the inbox and receipts"
                )
            current, info = manual._read_entry(
                parent_fd, approval.name, approval_fd, location=_SOURCE
            )
            if current != content or manual._version(info) != manual._version(
                source_info
            ):
                raise LaneRefused("approval input changed")

        check_source()
        args = manual._approval_args(inbox, inbox_fd, content)
        db, profiles, seed, nomination, state_root, digest = args
        receipt_paths = (inbox, db, profiles, seed, nomination, state_root)
        scheduled._check_receipts(receipt_fd, receipts, receipt_paths)
        nomination_check = (
            {"_check_nomination": _check_nomination}
            if _check_nomination is not None
            else {}
        )
        task, base = scheduled._approved_subject(nomination, digest, **nomination_check)
        receipt_name = f"{approval_sha256}.json"
        archive = receipts / f"{approval_sha256}.approval"
        receipt_info = None

        def bind_receipt(info: os.stat_result) -> None:
            nonlocal receipt_info
            if receipt_info is not None and manual._version(info) != manual._version(
                receipt_info
            ):
                raise LaneRefused(
                    "completion receipt changed while following the offer"
                )
            receipt_info = info

        def check_receipt() -> None:
            if receipt_info is None:
                raise LaneRefused(
                    "scheduled completion did not bind a verified receipt"
                )
            manual._check_entry(
                receipt_fd, receipt_name, receipt_info, location=scheduled._LOCATION
            )

        def read_archive(fd: int) -> os.stat_result:
            archived, info = manual._read_entry(
                receipt_fd, archive.name, fd, location=scheduled._LOCATION
            )
            if archived != content or os.path.samestat(info, source_info):
                raise LaneRefused("retired envelope does not match the approved input")
            return info

        check_lane()
        names = _entries(inbox_fd)
        try:
            archive_fd = os.open(
                archive.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=receipt_fd,
            )
        except FileNotFoundError:
            pass
        else:
            stack.callback(os.close, archive_fd)
            if names:
                raise LaneRefused(
                    "retired envelope already exists and inbox is not empty"
                )
            archive_info = read_archive(archive_fd)

            def check_archive() -> None:
                check_source()
                if _entries(inbox_fd):
                    raise LaneRefused("inbox changed while checking retired envelope")
                manual._check_entry(
                    receipt_fd, archive.name, archive_info, location=scheduled._LOCATION
                )
                checkpoint()

            action = scheduled._prepare_receipt(
                stack,
                receipt_fd,
                receipts,
                inbox,
                content,
                args,
                False,
                check_archive,
                bind_receipt=bind_receipt,
                begin_completion=begin_completion,
                **nomination_check,
            )
            if action.recorded is None:
                raise LaneRefused("retired envelope has no matching completion receipt")
            check_lane()
            os.fsync(inbox_fd)
            check_archive()
            check_receipt()
            return action.recorded

        linked = None
        if manual._APPROVAL not in names:
            if names:
                raise LaneRefused(
                    "approval.json is missing while active.json is pinned"
                )

            def check_link() -> None:
                check_source()
                scheduled._check_receipts(receipt_fd, receipts, receipt_paths)
                if _entries(inbox_fd):
                    raise LaneRefused("inbox is no longer empty; cannot stage approval")
                checkpoint()

            try:
                check_lane()
                linked = handoff._pin_approval(inbox_fd, content, check_link)
            except FileExistsError:
                raise LaneRefused(
                    "approval.json appeared while staging the offer"
                ) from None

        staged_fd = os.open(
            manual._APPROVAL,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=inbox_fd,
        )
        stack.callback(os.close, staged_fd)
        staged, staged_info = manual._read_entry(inbox_fd, manual._APPROVAL, staged_fd)
        if staged != content:
            raise LaneRefused(
                "approval.json in the inbox differs from the approved input"
            )
        if linked is not None and manual._version(linked) != manual._version(
            staged_info
        ):
            raise LaneRefused("approval.json changed after staging")
        if os.path.samestat(staged_info, source_info):
            raise LaneRefused("approval input aliases approval.json in the inbox")
        staged_version = manual._version(staged_info)
        pin_version = None

        def check_offer(
            current: bytes, info: os.stat_result, pin: os.stat_result | None
        ) -> None:
            nonlocal pin_version
            if current != content or manual._version(info) != staged_version:
                raise LaneRefused("staged approval.json changed")
            if pin is not None and os.path.samestat(pin, source_info):
                raise LaneRefused("approval input aliases active.json in the inbox")
            current_pin = manual._version(pin) if pin is not None else None
            if pin_version is not None and current_pin != pin_version:
                raise LaneRefused(
                    "active.json changed while following the approved offer"
                )
            pin_version = current_pin
            check_source()
            if receipt_info is not None:
                check_receipt()

        def check_staged() -> None:
            check_source()
            current, info = manual._read_entry(inbox_fd, manual._APPROVAL, staged_fd)
            if current != content or manual._version(info) != staged_version:
                raise LaneRefused("staged approval.json changed")

        while True:
            check_staged()
            checkpoint()
            result = scheduled._advance_locked(
                inbox,
                inbox_fd,
                receipts,
                receipt_fd,
                check_offer=check_offer,
                checkpoint=checkpoint,
                remaining=remaining,
                bind_receipt=bind_receipt,
                begin_completion=begin_completion,
                **nomination_check,
                **(
                    {"_check_profile": _check_profile}
                    if _check_profile is not None
                    else {}
                ),
            )
            check_staged()
            status = result.get("status")
            if result.get("task_id") != task:
                raise LaneRefused("scheduled result does not match the approved task")
            if status == "already-recorded" or (
                manual._drained_package(result) and result.get("base_sha") == base
            ):
                if _entries(inbox_fd) != {manual._APPROVAL}:
                    raise LaneRefused(
                        "cannot retire approval.json while active.json is pinned"
                    )
                manual._check_entry(inbox_fd, manual._APPROVAL, staged_info)
                check_receipt()
                check_lane()
                provision._rename_noreplace(
                    inbox_fd, inbox / manual._APPROVAL, receipt_fd, archive
                )
                os.fsync(receipt_fd)
                os.fsync(inbox_fd)
                check_source()
                if _entries(inbox_fd):
                    raise LaneRefused("inbox changed during approval retirement")
                # Rename changes ctime; the open staged descriptor still pins its inode.
                if manual._version(read_archive(staged_fd))[:-1] != staged_version[:-1]:
                    raise LaneRefused("archived approval changed during retirement")
                check_receipt()
                return result
            if status not in _PROGRESS:
                raise LaneRefused(
                    "scheduled result does not confirm progress or completion"
                )
            sleep(min(2, remaining()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--approval", required=True, type=Path)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--inbox", required=True, type=Path)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--wait-seconds", type=int, default=_DEFAULT_WAIT_SECONDS)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(launch(**vars(args))))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_approval_launcher: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
