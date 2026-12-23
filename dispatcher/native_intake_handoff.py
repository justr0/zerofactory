"""Hand one separately approved nomination to the native intake runner."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_consumer as consumer
from . import native_intake_queue as queue
from . import native_intake_runner as runner
from . import native_intake_seed_check as seed_check
from .native_lane import LaneRefused

_APPROVAL = "approval.json"
_CHILDREN = ("queue", "attempts")
_MAX_NOMINATION_BYTES = 64 * 1024


def _ensure_directory(parent: int, name: str) -> None:
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        # The caller still opens and checks it without following links.
        pass


def _pin_approval(
    slot: int, content: bytes, check: Callable[[], None], *, filename: str = _APPROVAL
) -> os.stat_result:
    # An interrupted write leaves no temporary filename to adopt or clean up.
    fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=slot)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(fd)
        check()
        os.link(
            f"/proc/self/fd/{fd}",
            filename,
            dst_dir_fd=slot,
            follow_symlinks=True,
        )
        info = os.fstat(fd)
    os.fsync(slot)
    return info


def _check_empty_state(state: int, children: dict[str, int]) -> None:
    if any(name not in _CHILDREN for name in runner._fresh_directory_entries(state)):
        raise LaneRefused("unapproved slot already contains runner state")
    if any(runner._fresh_directory_entries(fd) for fd in children.values()):
        raise LaneRefused("unapproved slot already has a request or attempt")


def _open_state(
    stack: ExitStack, state_path: Path, slot: int, *, initializing: bool
) -> tuple[int, dict[str, int]]:
    if initializing:
        _ensure_directory(slot, "state")
    try:
        state = stack.enter_context(
            consumer._directory(state_path, private=True, at=slot)
        )
        entries = runner._fresh_directory_entries(state) if initializing else _CHILDREN
        if any(name not in _CHILDREN for name in entries):
            raise LaneRefused("unapproved slot already contains runner state")
        children = {
            name: stack.enter_context(
                consumer._directory(state_path / name, private=True, at=state)
            )
            for name in _CHILDREN
            if name in entries
        }
    except FileNotFoundError:
        if not initializing:
            raise LaneRefused(
                "approved slot is missing runner state; do not recreate it"
            ) from None
        raise
    if initializing:
        _check_empty_state(state, children)
        for name in _CHILDREN:
            if name not in children:
                _ensure_directory(state, name)
                children[name] = stack.enter_context(
                    consumer._directory(state_path / name, private=True, at=state)
                )
    return state, children


def _check_layout(
    db: Path, profiles: Path, seed: Path, nomination: Path, state_root: Path
) -> None:
    paths = (db, profiles, seed, nomination, state_root)
    if any(not path.is_absolute() for path in paths):
        raise LaneRefused("all path arguments must be absolute")
    if any(path.resolve(strict=True) != path for path in paths):
        raise LaneRefused("all path arguments must be canonical and without symlinks")
    seed_info = seed.stat()
    if any(
        os.path.samestat(seed_info, path.stat())
        for path in (state_root, *state_root.parents)
    ):
        raise LaneRefused("state root must be outside the seed")


def advance(
    db: Path,
    profiles: Path,
    seed: Path,
    nomination: Path,
    state_root: Path,
    expected_digest: str,
) -> dict:
    """Advance only the nomination whose original bytes match the approval digest."""
    return _advance(db, profiles, seed, nomination, state_root, expected_digest)


def _advance(
    db: Path,
    profiles: Path,
    seed: Path,
    nomination: Path,
    state_root: Path,
    expected_digest: str,
    *,
    verify_only: bool = False,
    checkpoint: Callable[[], None] | None = None,
    remaining: Callable[[], float] | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    seed_check._require_unprivileged_linux()
    if not queue._hex(queue._DIGEST, expected_digest):
        raise LaneRefused("approval SHA-256 must be 64 lowercase hexadecimal digits")
    _check_layout(db, profiles, seed, nomination, state_root)

    content = runner._read_nomination(
        nomination,
        limit=_MAX_NOMINATION_BYTES,
        **(
            {"_check_nomination": _check_nomination}
            if _check_nomination is not None
            else {}
        ),
    )
    if hashlib.sha256(content).hexdigest() != expected_digest:
        raise LaneRefused(
            "nomination bytes do not match the separately approved digest"
        )
    task = runner._parse_nomination(content)["task_id"]
    with queue._private_path(profiles, directory=False):
        pass  # Refuse unsafe input before staging; the runner owns recipe validation.

    slot_path = state_root / task
    state_path = slot_path / "state"
    approval_path = slot_path / _APPROVAL
    with queue._private_path(state_root, directory=True, label="state root") as root:
        if not verify_only:
            if checkpoint is not None:
                checkpoint()
            _ensure_directory(root, task)
        with (
            consumer._directory(slot_path, private=True, at=root) as slot,
            ExitStack() as stack,
        ):
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LaneRefused(
                    "another approval handoff is running for this task"
                ) from None

            def check_slot() -> None:
                queue._queue_identity(state_root, root)
                queue._queue_identity(slot_path, slot)

            check_slot()
            entries = set(runner._fresh_directory_entries(slot))
            initializing = _APPROVAL not in entries
            if initializing:
                if verify_only:
                    raise LaneRefused(
                        "completion receipt requires an existing approved slot"
                    )
                if entries - {"state"}:
                    raise LaneRefused(
                        "unapproved slot already contains unexpected files"
                    )
            else:
                # Operator evidence is outside the runner's state and is never read.
                if entries - {_APPROVAL, "state", "evidence"}:
                    raise LaneRefused("approved slot contains unexpected files")
                approved = runner._read_nomination(
                    approval_path, limit=_MAX_NOMINATION_BYTES
                )
                if approved != content:
                    raise LaneRefused(
                        "the task already has a different approved nomination"
                    )

            if initializing and checkpoint is not None:
                checkpoint()
            state, children = _open_state(
                stack, state_path, slot, initializing=initializing
            )

            def state_binding() -> tuple:
                check_slot()
                return (
                    queue._queue_identity(state_path, state),
                    *(
                        queue._queue_identity(state_path / name, children[name])
                        for name in _CHILDREN
                    ),
                )

            binding = state_binding()
            if initializing:
                # Exclude a direct runner using this state until approval is durable.
                try:
                    fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LaneRefused(
                        "another handoff is running for this state"
                    ) from None
                try:
                    # Sync even directories left by interrupted initial staging.
                    for fd in (*children.values(), state, slot, root):
                        os.fsync(fd)

                    def check_staging() -> None:
                        state_binding()
                        if runner._fresh_directory_entries(slot) != ["state"]:
                            raise LaneRefused(
                                "unapproved slot changed during approval staging"
                            )
                        _check_empty_state(state, children)
                        if checkpoint is not None:
                            checkpoint()

                    _pin_approval(slot, content, check_staging)
                finally:
                    fcntl.flock(state, fcntl.LOCK_UN)
            elif not verify_only:
                # A previously interrupted invocation may have linked approval
                # but not yet synced its directory.
                os.fsync(slot)

            return runner._run(
                argparse.Namespace(
                    db=db,
                    profiles=profiles,
                    seed=seed,
                    nomination=approval_path,
                    state=state_path,
                ),
                expected_nomination=content,
                expected_paths=binding,
                verify_only=verify_only,
                checkpoint=checkpoint,
                remaining=remaining,
                **(
                    {"_check_profile": _check_profile}
                    if _check_profile is not None
                    else {}
                ),
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "profiles", "seed", "nomination", "state-root"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--approval-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = advance(
            args.db,
            args.profiles,
            args.seed,
            args.nomination,
            args.state_root,
            args.approval_sha256,
        )
        print(json.dumps(result))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_handoff: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
