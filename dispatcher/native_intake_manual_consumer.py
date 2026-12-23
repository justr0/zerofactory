"""Advance one operator-approved native intake from a private manual inbox."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_queue as queue
from . import native_intake_runner as runner
from .native_lane import LaneRefused

_APPROVAL = "approval.json"
_ACTIVE = "active.json"
_ENTRIES = {_APPROVAL, _ACTIVE}
_PATH_FIELDS = ("db", "profiles", "seed", "nomination", "state_root")
_DIGEST_FIELD = "approval_sha256"
_FIELDS = {*_PATH_FIELDS, _DIGEST_FIELD}
_MAX_APPROVAL_BYTES = 64 * 1024

_ApprovalArgs = tuple[Path, Path, Path, Path, Path, str]
_FinishReceipt = Callable[[dict], dict | None]


@dataclass(frozen=True)
class _ReceiptAction:
    recorded: dict | None = None
    finish: _FinishReceipt | None = None
    verify_only: bool = False


_PrepareReceipt = Callable[
    [bytes, _ApprovalArgs, bool, Callable[[], None]], _ReceiptAction
]
_CheckOffer = Callable[[bytes, os.stat_result, os.stat_result | None], None]


class _InboxBusy(LaneRefused):
    pass


def _at_or_under(path: Path, ancestor: os.stat_result) -> bool:
    # Real paths remove symlink aliases but not bind-mount aliases.
    return os.path.samestat(path.stat(), ancestor) or any(
        os.path.samestat(parent.stat(), ancestor) for parent in path.parents
    )


def _approval_args(inbox: Path, directory: int, content: bytes) -> _ApprovalArgs:
    try:
        approval = json.loads(content, object_pairs_hook=queue._unique_object)
    except (ValueError, RecursionError):
        raise LaneRefused("approval.json contains invalid JSON") from None
    if (
        not isinstance(approval, dict)
        or approval.keys() != _FIELDS
        or not all(queue._text(value) for value in approval.values())
    ):
        raise LaneRefused("approval.json must contain exactly the six string fields")
    digest = approval[_DIGEST_FIELD]
    if not queue._hex(queue._DIGEST, digest):
        raise LaneRefused("approval SHA-256 must be 64 lowercase hexadecimal digits")

    inbox_info = os.fstat(directory)

    def canonical(name: str) -> Path:
        value = approval[name]
        path = Path(value)
        if not path.is_absolute() or str(path.resolve(strict=True)) != value:
            raise LaneRefused(f"approval {name} must be an absolute canonical path")
        if _at_or_under(path, inbox_info):
            raise LaneRefused(f"approval {name} must be outside the inbox")
        return path

    db, profiles, seed, nomination, state_root = map(canonical, _PATH_FIELDS)
    if _at_or_under(inbox, state_root.stat()) or _at_or_under(inbox, seed.stat()):
        raise LaneRefused("inbox must not overlap the state root or seed")
    return db, profiles, seed, nomination, state_root, digest


def _version(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _check_entry(
    directory: int, name: str, info: os.stat_result, *, location: str = "the inbox"
) -> None:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        raise LaneRefused(f"{name} disappeared from {location}") from None
    if _version(info) != _version(current):
        raise LaneRefused(f"{name} changed in {location}")


def _read_entry(
    directory: int, name: str, fd: int, *, location: str = "the inbox"
) -> tuple[bytes, os.stat_result]:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise LaneRefused(f"{name} must be a private, single-link regular file")
    if info.st_size > _MAX_APPROVAL_BYTES:
        raise LaneRefused(f"{name} exceeds the size limit")
    content = os.pread(fd, info.st_size + 1, 0)
    if len(content) != info.st_size:
        raise LaneRefused(f"{name} changed while reading")
    _check_entry(directory, name, info, location=location)
    return content, info


@contextmanager
def _locked_inbox(inbox: Path):
    with queue._private_path(inbox, directory=True, label="inbox") as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _InboxBusy(
                "another manual consumer is running for this inbox"
            ) from None
        yield directory


def _drained_package(result: dict) -> bool:
    return result.get("status") == "packaged" and result.get("drained") is True


def _advance_locked(
    inbox: Path,
    directory: int,
    *,
    prepare_receipt: _PrepareReceipt | None = None,
    check_offer: _CheckOffer | None = None,
    checkpoint: Callable[[], None] | None = None,
    remaining: Callable[[], float] | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    with ExitStack() as stack:

        def entries() -> set[str]:
            names = set(runner._fresh_directory_entries(directory))
            consumer._check_directory(inbox, directory, private=True)
            if names - _ENTRIES:
                raise LaneRefused("inbox contains unexpected entries")
            return names

        names = entries()
        if not names:
            return {"status": "idle"}
        if _APPROVAL not in names:
            raise LaneRefused("approval.json is missing while active.json is pinned")

        snapshots: dict[str, tuple[int, bytes, os.stat_result]] = {}

        def load(name: str, linked: os.stat_result | None = None) -> bytes:
            fd = stack.enter_context(
                queue._private_path(inbox / name, directory=False, label=name)
            )
            content, info = _read_entry(directory, name, fd)
            if linked is not None and _version(linked) != _version(info):
                raise LaneRefused(f"{name} changed after pinning")
            snapshots[name] = fd, content, info
            return content

        def check() -> None:
            for name, (fd, expected, info) in snapshots.items():
                content, current = _read_entry(directory, name, fd)
                if content != expected or _version(info) != _version(current):
                    raise LaneRefused(f"{name} changed in the inbox")
            if check_offer is not None:
                active = snapshots.get(_ACTIVE)
                check_offer(
                    approval, snapshots[_APPROVAL][2], active[2] if active else None
                )
            if entries() != snapshots.keys():
                raise LaneRefused("inbox entries changed")
            for name, (_, _, info) in snapshots.items():
                _check_entry(directory, name, info)
            consumer._check_directory(inbox, directory, private=True)
            if checkpoint is not None:
                checkpoint()

        approval = load(_APPROVAL)
        if _ACTIVE in names and load(_ACTIVE) != approval:
            raise LaneRefused("approval.json does not match pinned active.json")
        args = _approval_args(inbox, directory, approval)
        action = None
        if prepare_receipt is not None:
            action = prepare_receipt(approval, args, _ACTIVE in names, check)
            if action.recorded is not None:
                return action.recorded
        if _ACTIVE in names:
            # An earlier invocation may have linked the pin without syncing it.
            os.fsync(directory)
        else:
            linked = handoff._pin_approval(directory, approval, check, filename=_ACTIVE)
            if load(_ACTIVE, linked) != approval:
                raise LaneRefused("active.json does not match approval.json")

        check()
        verify_only = action is not None and action.verify_only
        if (
            checkpoint is not None
            or verify_only
            or _check_nomination is not None
            or _check_profile is not None
        ):
            result = handoff._advance(
                *args,
                verify_only=verify_only,
                **(
                    {"checkpoint": check, "remaining": remaining}
                    if checkpoint is not None
                    else {}
                ),
                **(
                    {"_check_nomination": _check_nomination}
                    if _check_nomination is not None
                    else {}
                ),
                **(
                    {"_check_profile": _check_profile}
                    if _check_profile is not None
                    else {}
                ),
            )
        else:
            result = handoff.advance(*args)
        # A scheduled completion must be durable before retiring the pinned offer.
        reported = (
            action.finish(result) if action is not None and action.finish else None
        )
        if _drained_package(result):
            check()
            os.unlink(_ACTIVE, dir_fd=directory)
            os.fsync(directory)
        return result if reported is None else reported


def advance(inbox: Path) -> dict:
    """Advance the exact approval currently staged by the operator, if any."""
    with _locked_inbox(inbox) as directory:
        return _advance_locked(inbox, directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--inbox", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(advance(args.inbox)))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_manual_consumer: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
