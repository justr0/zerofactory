"""Report on one explicitly pinned approval event without submitting it."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_approval_event as event_reader
from . import native_intake_consumer as consumer
from . import native_intake_handoff as handoff
from . import native_intake_manual_consumer as manual
from . import native_intake_queue as queue
from . import native_intake_runner as runner
from . import native_intake_seed_check as seed_check
from .native_db_identity import open_bound_db
from .native_intake_target import target_head
from .native_lane import LaneRefused


def _private_input(
    stack: ExitStack, path: Path, label: str
) -> tuple[os.stat_result, bytes, Callable[[], None]]:
    fd = stack.enter_context(queue._private_path(path, directory=False, label=label))
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, directory)
    content, info = manual._read_entry(directory, path.name, fd, location=label)

    def check() -> None:
        manual._check_entry(directory, path.name, info, location=label)
        if (
            path.resolve(strict=True) != path
            or not os.path.samestat(os.fstat(directory), path.parent.lstat())
            or manual._version(path.lstat()) != manual._version(info)
        ):
            raise LaneRefused(f"{label} changed")

    check()
    return info, content, check


def _inspect_slot(
    stack: ExitStack, root: int, task: str, content: bytes
) -> Callable[[], None]:
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_version = manual._version(os.fstat(root))
    try:
        slot = os.open(task, directory_flags, dir_fd=root)
    except FileNotFoundError:

        def check_absent() -> None:
            # Check the parent version too: a task slot may have appeared and
            # disappeared between probes.
            try:
                os.stat(task, dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                if manual._version(os.fstat(root)) == root_version:
                    return
            raise LaneRefused("task slot changed under the state root")

        return check_absent

    snapshots: list[tuple[int, str, os.stat_result]] = []

    def pin_directory(parent: int, name: str, fd: int) -> int:
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise LaneRefused(
                "task slot directories must be operator-owned with mode 0700"
            )
        snapshots.append((parent, name, info))
        return fd

    pin_directory(root, task, slot)

    def lock(fd: int, label: str) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LaneRefused(f"another handoff is running for this {label}") from None

    lock(slot, "task slot")
    entries = set(runner._fresh_directory_entries(slot))
    approval = handoff._APPROVAL
    approved = approval in entries
    if approved:
        if entries - {approval, "state", "evidence"}:
            raise LaneRefused("approved slot contains unexpected files")
        fd = os.open(approval, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=slot)
        stack.callback(os.close, fd)
        pinned, info = manual._read_entry(slot, approval, fd, location="the task slot")
        if pinned != content:
            raise LaneRefused("the task already has a different approved nomination")
        snapshots.append((slot, approval, info))
    elif entries - {"state"}:
        raise LaneRefused("unapproved slot already contains unexpected files")

    def open_directory(parent: int, name: str) -> int:
        fd = os.open(name, directory_flags, dir_fd=parent)
        return pin_directory(parent, name, fd)

    if "state" in entries:
        state = open_directory(slot, "state")
        # Direct runners also take an exclusive lock on the state directory.
        lock(state, "runner state")
        children = set(runner._fresh_directory_entries(state))
        expected = set(handoff._CHILDREN)
        if children - expected:
            raise LaneRefused(
                "task slot already contains runner state or foreign files"
            )
        if approved and children != expected:
            raise LaneRefused("approved slot is missing runner state")
        for name in handoff._CHILDREN:
            if name not in children:
                continue
            child = open_directory(state, name)
            if name == "queue":
                lock(child, "runner queue")
            if runner._fresh_directory_entries(child):
                raise LaneRefused("task slot already has a runner request or attempt")
    elif approved:
        raise LaneRefused("approved slot is missing runner state")

    def check() -> None:
        for parent, name, info in snapshots:
            manual._check_entry(parent, name, info, location="the task slot")

    check()
    return check


def _envelope(content: bytes) -> manual._ApprovalArgs:
    # Share the envelope schema, but not the manual consumer's inbox policy:
    # the recorded source can be next to its other input files.
    try:
        record = json.loads(content, object_pairs_hook=queue._unique_object)
    except (ValueError, RecursionError):
        raise LaneRefused("approval envelope contains invalid JSON") from None
    if (
        not isinstance(record, dict)
        or record.keys() != manual._FIELDS
        or not all(queue._text(value) for value in record.values())
    ):
        raise LaneRefused(
            "approval envelope must contain exactly the six string fields"
        )
    digest = record[manual._DIGEST_FIELD]
    if not queue._hex(queue._DIGEST, digest):
        raise LaneRefused("nomination SHA-256 must be 64 lowercase hexadecimal digits")
    db, profiles, seed, nomination, state_root = (
        event_reader._canonical_path(record[field], f"approval {field}")
        for field in manual._PATH_FIELDS
    )
    return db, profiles, seed, nomination, state_root, digest


def _report(args: argparse.Namespace) -> dict:
    seed_check._require_unprivileged_linux()
    digest = args.approval_sha256
    if not queue._hex(queue._DIGEST, digest):
        raise LaneRefused(
            "approval file SHA-256 must be 64 lowercase hexadecimal digits"
        )
    if not queue._hex(queue._DIGEST, args.profile_digest) or not queue._text(
        args.profile
    ):
        raise LaneRefused(
            "an explicit profile and lowercase SHA-256 digest are required"
        )
    event = event_reader._canonical_path(args.event, "approval event")
    explicit_db = event_reader._canonical_path(args.db, "explicit database")

    with ExitStack() as stack:
        delivery = event_reader._RecordedDelivery(
            *_private_input(stack, event, "approval event")
        )
        approval, event_digest = event_reader._read_event(event, delivery)
        if digest != event_digest:
            raise LaneRefused("event digest does not match --approval-sha256")
        _, envelope, check_envelope = _private_input(
            stack, Path(approval), "approval envelope"
        )
        if hashlib.sha256(envelope).hexdigest() != digest:
            raise LaneRefused("approval envelope bytes do not match --approval-sha256")
        db, profiles, seed, nomination, state_root, inner_digest = _envelope(envelope)
        if db != explicit_db:
            raise LaneRefused("approval database does not match --db")
        handoff._check_layout(db, profiles, seed, nomination, state_root)
        root_fd = stack.enter_context(
            queue._private_path(state_root, directory=True, label="state root")
        )

        _, content, check_nomination = _private_input(stack, nomination, "nomination")
        if hashlib.sha256(content).hexdigest() != inner_digest:
            raise LaneRefused("nomination bytes do not match the approved digest")
        request = runner._parse_nomination(content)
        if (request["profile"], request["profile_digest"]) != (
            args.profile,
            args.profile_digest,
        ):
            raise LaneRefused("nomination does not match the explicit profile pin")

        profile_fd = stack.enter_context(queue._private_path(profiles, directory=False))
        profile_version = manual._version(os.fstat(profile_fd))

        def check_profile(info: os.stat_result) -> None:
            if manual._version(info) != profile_version:
                raise LaneRefused("profile file changed")

        profile = runner._check_recipe(
            queue._profiles(profiles, _check_profile=check_profile), request
        )
        seed_fd = stack.enter_context(consumer._directory(seed, private=False))
        git_dir = seed / ".git"
        git_fd = stack.enter_context(
            consumer._directory(git_dir, private=False, at=seed_fd)
        )
        if manual._at_or_under(
            seed_check._SCRATCH_ROOT.resolve(strict=True), os.fstat(root_fd)
        ):
            raise LaneRefused("seed scratch directory must be outside the state root")

        task = request["task_id"]
        check_slot = _inspect_slot(stack, root_fd, task, content)

        def check_inputs() -> None:
            delivery.check()
            check_envelope()
            check_nomination()
            if profiles.resolve(strict=True) != profiles:
                raise LaneRefused("profile file path changed")
            check_profile(profiles.lstat())
            consumer._check_directory(seed, seed_fd, private=False)
            consumer._check_directory(git_dir, git_fd, private=False)
            try:
                consumer._check_directory(state_root, root_fd, private=True)
            except LaneRefused:
                raise LaneRefused(
                    "state root ownership, mode, or identity changed"
                ) from None
            check_slot()

        uri = db.as_uri() + "?mode=ro"
        conn, db_pin = stack.enter_context(
            open_bound_db(db, lambda: sqlite3.connect(uri, uri=True))
        )
        conn.row_factory = sqlite3.Row

        def check_board() -> None:
            # Each pass uses a fresh snapshot; never hold it over HTTPS or Git.
            with conn:
                conn.execute("BEGIN")
                db_pin.check(db)
                try:
                    creation = queue._check_todo_eligibility(conn, task, profile)
                except (IndexError, KeyError):
                    raise LaneRefused(
                        "board schema is incompatible with native intake"
                    ) from None
                if not queue._same_request(creation, request["task_creation"]):
                    raise LaneRefused("task no longer matches the approved creation")
                db_pin.check(db)

        check_inputs()
        check_board()
        head = target_head(profile["git_url"], profile["target_branch"])
        if head is None:
            raise LaneRefused("public target head is unknown")
        if head != profile["base_sha"]:
            raise LaneRefused("pinned base is stale for the public target head")
        check_inputs()
        check_board()
        try:
            seed_check._probe(seed, profile, _seed_fds=(seed_fd, git_fd))
        except LaneRefused as error:
            raise LaneRefused(f"seed check failed: {error}") from None
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            raise LaneRefused("seed check failed: cannot verify pinned seed") from None
        check_inputs()
        check_board()
        check_inputs()
        db_pin.check(db)

    return {
        "status": "would-submit",
        "task_id": task,
        "profile": args.profile,
        "base_sha": head,
        "approval_sha256": digest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("event", "approval-sha256", "db", "profile", "profile-digest"):
        parser.add_argument(f"--{name}", required=True)
    try:
        result = _report(parser.parse_args(argv))
    except LaneRefused as error:
        result = {"status": "refused", "reason": str(error)}
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        result = {"status": "refused", "reason": "cannot verify pinned approval inputs"}
    print(json.dumps(result))
    return 0 if result["status"] == "would-submit" else 1


if __name__ == "__main__":
    raise SystemExit(main())
