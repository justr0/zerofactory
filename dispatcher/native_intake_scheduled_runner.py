"""Advance the staged native intake once, recording verified local completion."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from . import native_intake_runner as runner
from .native_lane import LaneRefused

_LOCATION = "the receipt directory"


def _check_receipts(directory: int, receipts: Path, paths: tuple[Path, ...]) -> None:
    consumer._check_directory(receipts, directory, private=True)
    info = os.fstat(directory)
    for path in paths:
        other = path.stat()
        if manual._at_or_under(path, info) or (
            stat.S_ISDIR(other.st_mode) and manual._at_or_under(receipts, other)
        ):
            raise LaneRefused(f"receipt directory must not overlap {path}")


def _approved_subject(
    nomination: Path,
    digest: str,
    *,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
) -> tuple[str, str]:
    content = runner._read_nomination(
        nomination,
        limit=handoff._MAX_NOMINATION_BYTES,
        **(
            {"_check_nomination": _check_nomination}
            if _check_nomination is not None
            else {}
        ),
    )
    if hashlib.sha256(content).hexdigest() != digest:
        raise LaneRefused(
            "nomination bytes do not match the separately approved digest"
        )
    nominee = runner._parse_nomination(content)
    return nominee["task_id"], nominee["base_sha"]


def _prepare_receipt(
    stack: ExitStack,
    directory: int,
    receipts: Path,
    inbox: Path,
    approval: bytes,
    args: manual._ApprovalArgs,
    active: bool,
    check_approval: Callable[[], None],
    *,
    bind_receipt: Callable[[os.stat_result], None] | None = None,
    begin_completion: Callable[[], None] | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
) -> manual._ReceiptAction:
    db, profiles, seed, nomination, state_root, nomination_digest = args
    paths = (inbox, db, profiles, seed, nomination, state_root)
    nomination_check = (
        {"_check_nomination": _check_nomination}
        if _check_nomination is not None
        else {}
    )
    approval_digest = hashlib.sha256(approval).hexdigest()
    name = f"{approval_digest}.json"
    binding = {
        "approval_sha256": approval_digest,
        "nomination_sha256": nomination_digest,
    }

    def check() -> None:
        _check_receipts(directory, receipts, paths)
        check_approval()

    def present() -> bool:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    check()
    if present():
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        stack.callback(os.close, fd)
        content, info = manual._read_entry(directory, name, fd, location=_LOCATION)
        try:
            receipt = json.loads(content, object_pairs_hook=queue._unique_object)
        except (ValueError, RecursionError):
            raise LaneRefused("completion receipt contains invalid JSON") from None
        task, base = _approved_subject(
            nomination, nomination_digest, **nomination_check
        )
        commit = receipt.get("commit") if isinstance(receipt, dict) else None
        if not queue._hex(queue._SHA, commit) or receipt != {
            **binding,
            "task_id": task,
            "base_sha": base,
            "commit": commit,
        }:
            raise LaneRefused("completion receipt does not match the exact approval")

        def check_recorded() -> None:
            check()
            manual._check_entry(directory, name, info, location=_LOCATION)
            if bind_receipt is not None:
                bind_receipt(info)

        if not active and begin_completion is not None:
            check_recorded()
            begin_completion()
        # A previous invocation may have linked the file before its directory sync.
        os.fsync(directory)
        check_recorded()
        recorded = {"status": "already-recorded", "task_id": task}
        if not active:
            return manual._ReceiptAction(recorded=recorded)

        def recover(result: dict) -> dict:
            package = (
                result.get("task_id"),
                result.get("base_sha"),
                result.get("commit"),
            )
            if not manual._drained_package(result) or package != (task, base, commit):
                raise LaneRefused(
                    "completion receipt does not match the verified drained package; "
                    "preserve active.json"
                )
            check_recorded()
            if begin_completion is not None:
                begin_completion()
            return recorded

        return manual._ReceiptAction(finish=recover, verify_only=True)

    def finish(result: dict) -> None:
        if not manual._drained_package(result):
            check()
            if present():
                raise LaneRefused(
                    "completion receipt exists while active.json is pinned"
                )
            return

        task, base, commit = result["task_id"], result["base_sha"], result["commit"]
        if not queue._hex(queue._SHA, commit):
            raise LaneRefused("verified package lacks its exact commit")
        content = json.dumps(
            {**binding, "task_id": task, "base_sha": base, "commit": commit}
        ).encode()

        def check_link() -> None:
            approved = _approved_subject(
                nomination, nomination_digest, **nomination_check
            )
            if approved != (task, base):
                raise LaneRefused("verified package does not match the exact approval")
            check()
            if begin_completion is not None:
                begin_completion()

        try:
            linked = handoff._pin_approval(
                directory, content, check_link, filename=name
            )
        except FileExistsError:
            raise LaneRefused("completion receipt appeared while recording") from None
        check()
        manual._check_entry(directory, name, linked, location=_LOCATION)
        if bind_receipt is not None:
            bind_receipt(linked)

    return manual._ReceiptAction(finish=finish)


def _advance_locked(
    inbox: Path,
    inbox_fd: int,
    receipts: Path,
    directory: int,
    *,
    check_offer: manual._CheckOffer | None = None,
    checkpoint: Callable[[], None] | None = None,
    remaining: Callable[[], float] | None = None,
    bind_receipt: Callable[[os.stat_result], None] | None = None,
    begin_completion: Callable[[], None] | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    _check_receipts(directory, receipts, (inbox,))
    nomination_check = (
        {"_check_nomination": _check_nomination}
        if _check_nomination is not None
        else {}
    )
    with ExitStack() as stack:

        def prepare(approval, args, active, check):
            return _prepare_receipt(
                stack,
                directory,
                receipts,
                inbox,
                approval,
                args,
                active,
                check,
                bind_receipt=bind_receipt,
                begin_completion=begin_completion,
                **nomination_check,
            )

        return manual._advance_locked(
            inbox,
            inbox_fd,
            prepare_receipt=prepare,
            check_offer=check_offer,
            checkpoint=checkpoint,
            remaining=remaining,
            **nomination_check,
            **(
                {"_check_profile": _check_profile} if _check_profile is not None else {}
            ),
        )


def advance(inbox: Path, receipts: Path) -> dict:
    """Report only the staged offer, or a receipt for its exact approved bytes."""
    with ExitStack() as stack:
        try:
            inbox_fd = stack.enter_context(manual._locked_inbox(inbox))
        except manual._InboxBusy:
            return {"status": "busy"}
        directory = stack.enter_context(
            queue._private_path(receipts, directory=True, label="receipt directory")
        )
        return _advance_locked(inbox, inbox_fd, receipts, directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--inbox", required=True, type=Path)
    parser.add_argument("--receipts", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(advance(args.inbox, args.receipts)))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_scheduled_runner: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
