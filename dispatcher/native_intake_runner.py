"""Advance one explicitly approved native Todo, stopping at a verified local package."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Callable
from pathlib import Path

from . import native_intake_consumer as consumer
from . import native_intake_queue as queue
from . import native_intake_seed_check as seed_check
from . import native_intake_status as status
from . import native_lane as lane
from .native_db_identity import open_bound_db
from .native_intake_package_check import verify_package
from .native_intake_target import target_head

_INTENT = "intent.json"
_TEMP = _INTENT + ".tmp"
_FIELDS = {"task_id", "profile", "profile_digest", "base_sha", "task_creation"}


def _read_nomination(
    path: Path,
    *,
    limit: int | None = None,
    _check_nomination: Callable[[os.stat_result], None] | None = None,
) -> bytes:
    with queue._private_path(path, directory=False, label="nomination file") as fd:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if limit is None:
                if _check_nomination is not None:
                    _check_nomination(os.fstat(fd))
                return stream.read()
            before = os.fstat(fd)
            if _check_nomination is not None:
                _check_nomination(before)
            if before.st_size > limit:
                raise lane.LaneRefused("nomination exceeds the size limit")
            content = stream.read(before.st_size + 1)
            after = os.fstat(fd)
            if (
                len(content) != before.st_size
                or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
                or after.st_ctime_ns != before.st_ctime_ns
                or after.st_uid != os.geteuid()
                or stat.S_IMODE(after.st_mode) != 0o600
                or after.st_nlink != 1
                or not os.path.samestat(after, path.lstat())
                or path.resolve(strict=True) != path
            ):
                raise lane.LaneRefused("nomination file changed while reading")
            return content


def _parse_nomination(content: bytes) -> dict:
    try:
        nomination = json.loads(content, object_pairs_hook=queue._unique_object)
    except (ValueError, RecursionError):
        raise lane.LaneRefused("nomination file contains invalid JSON") from None
    if (
        not isinstance(nomination, dict)
        or nomination.keys() != _FIELDS
        or not queue._hex(queue._TASK_ID, nomination["task_id"])
        or not queue._text(nomination["profile"])
        or not queue._hex(queue._DIGEST, nomination["profile_digest"])
        or not queue._hex(queue._SHA, nomination["base_sha"])
    ):
        raise lane.LaneRefused("invalid exact Todo nomination")
    creation = nomination["task_creation"]
    if (
        not isinstance(creation, dict)
        or creation.keys() != {"created_at", "event_id"}
        or any(type(value) is not int for value in creation.values())
    ):
        raise lane.LaneRefused("nomination must pin the original task creation")
    return nomination


def _nomination(path: Path, *, expected: bytes | None = None) -> dict:
    content = _read_nomination(path, limit=None if expected is None else len(expected))
    if expected is not None and content != expected:
        raise lane.LaneRefused("approved nomination changed before runner entry")
    return _parse_nomination(content)


def _read_intent(state: int) -> dict | None:
    try:
        fd = os.open(_INTENT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or not os.path.samestat(
                info, os.stat(_INTENT, dir_fd=state, follow_symlinks=False)
            )
            or (
                info.st_nlink != 1
                and (
                    info.st_nlink != 2
                    or not os.path.samestat(
                        info, os.stat(_TEMP, dir_fd=state, follow_symlinks=False)
                    )
                )
            )
        ):
            raise lane.LaneRefused("invalid private runner intent")
        intent = json.load(stream, object_pairs_hook=queue._unique_object)
    if not isinstance(intent, dict):
        raise lane.LaneRefused("invalid runner intent")
    return intent


def _check_recipe(profiles, request):
    name = request["profile"]
    if profiles.keys() != {name}:
        raise lane.LaneRefused("configure exactly the nominated profile")
    profile, digest = queue._profile(profiles, name)
    if (profile["base_sha"], digest) != (
        request["base_sha"],
        request["profile_digest"],
    ):
        raise lane.LaneRefused("nominated profile or base does not match its pin")
    return profile


def _attempt_result(conn, db, args, request, profile, attempt_path, *, remaining=None):
    task, name = args.task, args.profile
    observed = status._attempt_status(
        conn, db, {name: (profile, args.profile_digest)}, task, request, attempt_path
    )
    phase = observed["status"]
    if phase == "attempted":
        raise lane.LaneRefused(
            "ambiguous attempt has no enrollment; preserve the attempt"
        )
    retired = phase == "retired"
    table = "native_retired_jobs" if retired else "native_jobs"
    broker_fields = ", broker_number, broker_phase" if retired else ""
    job = conn.execute(
        f"SELECT incarnation, phase, builder_argv, check_argv{broker_fields} "
        f"FROM {table} WHERE task_id = ?",
        (task,),
    ).fetchone()
    if any(json.loads(job[field]) != profile[field] for field in queue._ARGV_FIELDS):
        raise lane.LaneRefused("native enrollment does not match the reviewed recipe")
    if job["phase"] == "packaged":
        if not observed["drained"]:
            raise lane.LaneRefused("native package has not recorded a drained receipt")
        # Retirement freezes generation 3 before archiving the exact job.
        if retired and (job["broker_number"], job["broker_phase"]) != (3, "packaged"):
            raise lane.LaneRefused(
                "native retirement has no exact packaged broker receipt"
            )
        package = verify_package(
            attempt_path,
            request["base_sha"],
            incarnation=job["incarnation"],
            retired=retired,
            remaining=remaining,
        )
        return {"task_id": task, "status": "packaged", "drained": True, **package}
    if phase in {"enrolled", "starting", "running"}:
        return {"task_id": task, "status": phase}
    raise lane.LaneRefused(
        f"native attempt is {phase}; preserve the attempt and inspect its status"
    )


def _fresh_directory_entries(directory: int) -> list[str]:
    # Btrfs can keep a stale view on an already-read directory description.
    fresh = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory)
    try:
        return os.listdir(fresh)
    finally:
        os.close(fresh)


def _advance(
    args,
    nominee,
    state,
    pending,
    attempts,
    *,
    verify_only: bool = False,
    checkpoint=None,
    remaining=None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
):
    task, name, base = args.task, args.profile, nominee["base_sha"]
    profile_check = (
        {"_check_profile": _check_profile} if _check_profile is not None else {}
    )
    queue._check_submission_paths(
        pending, task, args.db, args.profiles, args.nomination, args.seed
    )
    filename = f"{task}.json"
    state_id = queue._queue_identity(args.state, state)
    paths = (
        queue._queue_identity(args.queue, pending),
        queue._queue_identity(args.attempts, attempts),
    )

    def entries():
        if (
            queue._queue_identity(args.state, state) != state_id
            or queue._queue_identity(args.queue, pending) != paths[0]
            or queue._queue_identity(args.attempts, attempts) != paths[1]
        ):
            raise lane.LaneRefused("runner directory identity changed")
        root_entries = set(_fresh_directory_entries(state))
        queued = set(_fresh_directory_entries(pending))
        attempted = set(_fresh_directory_entries(attempts))
        if (
            root_entries - {"queue", "attempts", _INTENT, _TEMP}
            or queued - {filename, filename + ".tmp"}
            or attempted - {task}
        ):
            raise lane.LaneRefused(
                "runner state contains another request, attempt, or file"
            )
        return root_entries, queued, bool(attempted)

    def inspect(conn, pin, profile=None):
        root_entries, queued, attempted = entries()
        info = pin.check(args.db)
        db = [str(args.db), info.st_dev, info.st_ino]
        request = {"version": 1, **nominee, "db": db}
        status._check_saved_binding(conn, db, task, request)
        previous = _read_intent(state)
        if previous is not None:
            recipe = _check_recipe({name: previous.get("recipe")}, request)
        else:
            if queued or attempted:
                raise lane.LaneRefused(
                    "queue request or attempt exists without a runner intent"
                )
            recipe = profile or _check_recipe(
                queue._profiles(args.profiles, **profile_check), request
            )
        intent = {
            "version": 1,
            "request": request,
            "recipe": recipe,
            "state": state_id,
            "paths": list(paths),
        }
        if previous is not None and not queue._same_request(previous, intent):
            raise lane.LaneRefused(
                "runner intent does not match this nomination or path binding"
            )
        if attempted:
            if _TEMP in root_entries or queued != {filename}:
                raise lane.LaneRefused(
                    "attempt does not have an exact stable runner request"
                )
            queue._exact_saved_request(pending, request, required=True)
            attempt_path = args.attempts / task
            with consumer._directory(
                attempt_path, private=True, at=attempts
            ) as attempt:
                result = _attempt_result(
                    conn, db, args, request, recipe, attempt_path, remaining=remaining
                )
                consumer._check_directory(attempt_path, attempt, private=True)
            return intent, False, result

        task_row, events, metadata = queue._todo_snapshot(conn, task)
        if task_row["status"] == "todo":
            queue._check_unqueued_todo(pending, conn, task, recipe)
        else:
            if previous is None:
                raise lane.LaneRefused(
                    "task is not a fresh Todo or this runner's own hold"
                )
            reason = queue._todo_hold_reason(paths[0], request)
            queue._check_todo_hold(reason, task_row, events, metadata)
            queue._preflight(conn, db, {name: recipe}, task, request)
            queue._exact_saved_request(pending, request, resuming=True)
        return intent, queued != {filename}, None

    def lock_queue() -> None:
        flags = fcntl.LOCK_EX
        if checkpoint is not None:
            checkpoint()
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(pending, flags)
        except BlockingIOError:
            if checkpoint is None:
                raise
            raise lane.LaneRefused("approved runner queue is busy") from None

    uri = args.db.as_uri()
    lock_queue()
    try:
        with open_bound_db(
            args.db, lambda: sqlite3.connect(uri + "?mode=ro", uri=True)
        ) as (
            conn,
            pin,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            intent, _, observed = inspect(conn, pin)
            pin.check(args.db)
            entries()
    finally:
        fcntl.flock(pending, fcntl.LOCK_UN)
    if verify_only and (
        observed is None
        or observed.get("status") != "packaged"
        or observed.get("drained") is not True
    ):
        raise lane.LaneRefused(
            "completion receipt requires an existing verified drained package"
        )
    if observed is not None:
        return observed

    request = intent["request"]
    profiles = queue._profiles(args.profiles, **profile_check)
    profile = _check_recipe(profiles, request)
    if checkpoint is not None:
        checkpoint()
    url, branch = profile["git_url"], profile["target_branch"]
    if remaining is None:
        head = target_head(url, branch)
    else:
        head = target_head(url, branch, timeout=remaining())
    if checkpoint is not None:
        checkpoint()
    if head is None:
        raise lane.LaneRefused("public target head is unavailable")
    if head != base:
        raise lane.LaneRefused("pinned base is stale for the public target head")
    if remaining is None:
        seed_check._probe(args.seed, profile)
    else:
        seed_check._probe(args.seed, profile, remaining=remaining)

    lock_queue()
    try:
        with open_bound_db(
            args.db, lambda: sqlite3.connect(uri + "?mode=rw", uri=True)
        ) as (
            conn,
            pin,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            current, submit, observed = inspect(conn, pin, profile)
            if not queue._same_request(current, intent):
                raise lane.LaneRefused("runner binding changed during preflight")
            pin.check(args.db)
            entries()
            if observed is not None:
                return observed
            # Commit the intent to disk before letting submit-todo mutate the board.
            # The reservation helper can finish cleaning up its own temporary link.
            if checkpoint is not None:
                checkpoint()
            lane._pins._check_owner(state, intent, reserve=True, name=_INTENT)
            conn.rollback()
            if submit:
                queue._submit_todo(
                    args,
                    pending,
                    conn,
                    pin,
                    profiles,
                    expected_request=request,
                    checkpoint=checkpoint,
                )
            else:
                # The final name can be visible after an interruption before
                # the queue sync. Make it durable before allowing reservation.
                if checkpoint is not None:
                    checkpoint()
                os.fsync(pending)
            pin.check(args.db)
            entries()
    finally:
        fcntl.flock(pending, fcntl.LOCK_UN)

    # The consumer acquires its own queue lock and rechecks the exact request and
    # directory identities before reserving the one attempt.
    enrolled = consumer._consume(
        args,
        expected_request=request,
        expected_paths=paths,
        **({"checkpoint": checkpoint} if checkpoint is not None else {}),
        **({"remaining": remaining} if remaining is not None else {}),
        **profile_check,
    )
    if enrolled["status"] != "enrolled" or enrolled["task_id"] != task:
        raise lane.LaneRefused(
            "cannot confirm exact enrollment; preserve request and attempt"
        )
    entries()
    return {"task_id": task, "status": "enrolled"}


def _run(
    args,
    *,
    expected_nomination: bytes | None = None,
    expected_paths: tuple | None = None,
    verify_only: bool = False,
    checkpoint=None,
    remaining=None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    if any(not path.is_absolute() for path in vars(args).values()):
        raise lane.LaneRefused("all path arguments must be absolute")
    nominee = _nomination(args.nomination, expected=expected_nomination)
    args = argparse.Namespace(
        **vars(args),
        task=nominee["task_id"],
        profile=nominee["profile"],
        profile_digest=nominee["profile_digest"],
        queue=args.state / "queue",
        attempts=args.state / "attempts",
    )
    with queue._private_path(args.state, directory=True, label="runner state") as state:
        try:
            fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise lane.LaneRefused(
                "another handoff is running for this state"
            ) from None
        with (
            queue._private_path(args.queue, directory=True) as pending,
            queue._private_path(args.attempts, directory=True) as attempts,
        ):
            if expected_paths is not None and expected_paths != (
                queue._queue_identity(args.state, state),
                queue._queue_identity(args.queue, pending),
                queue._queue_identity(args.attempts, attempts),
            ):
                raise lane.LaneRefused("approved runner directory identity changed")
            return _advance(
                args,
                nominee,
                state,
                pending,
                attempts,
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
    for name in ("db", "profiles", "seed", "nomination", "state"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        seed_check._require_unprivileged_linux()
        print(json.dumps(_run(args)))
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"native_intake_runner: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
