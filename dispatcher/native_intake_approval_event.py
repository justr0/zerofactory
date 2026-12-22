"""Forward one durably recorded operator approval event to the installed launcher."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from .native_lane import LaneRefused

_EVENT_TYPE = "zerofactory.native-intake.approved.v1"
_EVENT_FIELDS = {"type", "approval", "approval_sha256"}


@dataclass(frozen=True)
class _RecordedDelivery:
    info: os.stat_result
    content: bytes
    check: Callable[[], None]


def _canonical_path(value: str, label: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or str(path.resolve(strict=True)) != value:
        raise LaneRefused(f"{label} must be an absolute canonical path")
    return path


def _read_event(event: Path, recorded: _RecordedDelivery | None) -> tuple[str, str]:
    with ExitStack() as stack:
        fd = stack.enter_context(
            queue._private_path(event, directory=False, label="approval event")
        )
        directory = os.open(event.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        content, info = manual._read_entry(
            directory, event.name, fd, location="the approval event directory"
        )
        if recorded is not None and (
            manual._version(info) != manual._version(recorded.info)
            or content != recorded.content
        ):
            raise LaneRefused("approval event changed before delivery")
        try:
            record = json.loads(
                content.decode("utf-8"), object_pairs_hook=queue._unique_object
            )
        except (ValueError, RecursionError):
            raise LaneRefused("approval event contains invalid JSON") from None
        if not isinstance(record, dict) or record.keys() != _EVENT_FIELDS:
            raise LaneRefused(
                "approval event must contain exactly the three event fields"
            )
        if record["type"] != _EVENT_TYPE:
            raise LaneRefused("unsupported approval event type")
        approval = record["approval"]
        if not queue._text(approval):
            raise LaneRefused("event approval must be an absolute canonical path")
        _canonical_path(approval, "event approval")
        digest = record["approval_sha256"]
        if not queue._hex(queue._DIGEST, digest):
            raise LaneRefused(
                "approval file SHA-256 must be 64 lowercase hexadecimal digits"
            )
        if event.resolve(strict=True) != event or manual._version(
            event.lstat()
        ) != manual._version(info):
            raise LaneRefused("approval event changed")
        return approval, digest


def main(
    argv: list[str] | None = None, *, _recorded: _RecordedDelivery | None = None
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--event", required=True)
    parser.add_argument("--inbox", required=True)
    parser.add_argument("--receipts", required=True)
    parser.add_argument("--wait-seconds", type=int)
    args = parser.parse_args(argv)
    try:
        event = _canonical_path(args.event, "approval event")
        _canonical_path(args.inbox, "inbox")
        _canonical_path(args.receipts, "receipt directory")
        if args.wait_seconds is not None and not 1 <= args.wait_seconds <= 300:
            raise LaneRefused("wait seconds must be an integer between 1 and 300")
        launcher = Path.home() / ".local/bin/zerofactory-intake-approval-launcher"
        if not launcher.is_absolute():
            raise LaneRefused("installed launcher path must be absolute")
        approval, digest = _read_event(event, _recorded)
        command = [
            str(launcher),
            "--approval",
            approval,
            "--approval-sha256",
            digest,
            "--inbox",
            args.inbox,
            "--receipts",
            args.receipts,
        ]
        if args.wait_seconds is not None:
            command.extend(("--wait-seconds", str(args.wait_seconds)))
        if _recorded is not None:
            _recorded.check()
        os.execv(launcher, command)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"native_intake_approval_event: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
