"""Save explicit native intake requests and report board preflight without enrollment."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from itertools import chain
from pathlib import Path

from . import native_lane as lane
from .native_db_identity import open_bound_db
from .native_intake import _task_creation

# Leave room for the .json.tmp suffix of the atomic reservation protocol.
_TASK_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,245}")
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REPO_FIELDS = ("board_slug", "repo_alias", "git_url", "target_branch")
_ARGV_FIELDS = ("builder_argv", "check_argv")
_PROFILE_FIELDS = {*_REPO_FIELDS, *_ARGV_FIELDS, "base_sha"}
_TODO_HOLD_MARKER = "Native intake queued:"
_REQUEST_FIELDS = {
    "version",
    "task_id",
    "profile",
    "base_sha",
    "db",
    "task_creation",
    "profile_digest",
}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _hex(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


@contextmanager
def _private_path(path: Path, *, directory: bool, label: str | None = None):
    if label is None:
        label = "queue directory" if directory else "profile file"
    mode = 0o700 if directory else 0o600
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise lane.LaneRefused(f"{label} must be an absolute path without symlinks")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != mode
            or (
                not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
            )
            or not os.path.samestat(info, path.lstat())
            or path.resolve(strict=True) != path
        ):
            raise lane.LaneRefused(
                f"{label} must be operator-owned with mode {mode:04o}"
            )
        yield fd
    finally:
        os.close(fd)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _profiles(
    path: Path,
    *,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    with _private_path(path, directory=False) as fd:
        if _check_profile is not None:
            _check_profile(os.fstat(fd))
        with os.fdopen(fd, "rb", closefd=False) as file:
            try:
                profiles = json.load(file, object_pairs_hook=_unique_object)
            except (ValueError, RecursionError):
                raise lane.LaneRefused("profile file contains invalid JSON") from None
    if not isinstance(profiles, dict) or any(not _text(name) for name in profiles):
        raise lane.LaneRefused("profile file must be a JSON object of named profiles")
    return profiles


def _profile(profiles: dict, name: str) -> tuple[dict, str]:
    if name not in profiles:
        raise lane.LaneRefused("selected profile is not configured")
    profile = profiles[name]
    if not isinstance(profile, dict) or profile.keys() != _PROFILE_FIELDS:
        raise lane.LaneRefused(
            "profile must contain exactly the required recipe fields"
        )
    if not all(_text(profile[field]) for field in _REPO_FIELDS):
        raise lane.LaneRefused(
            "profile must specify a board, repository URL and alias, and target branch"
        )
    if not _hex(_SHA, profile["base_sha"]):
        raise lane.LaneRefused("profile base_sha must be a full lowercase 40-digit SHA")
    for field in _ARGV_FIELDS:
        argv = profile[field]
        if (
            not isinstance(argv, list)
            or not argv
            or not argv[0]
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        ):
            raise lane.LaneRefused(
                f"profile {field} must be a nonempty JSON string argv array"
            )
    data = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("ascii")
    return profile, hashlib.sha256(data).hexdigest()


def _creation(conn: sqlite3.Connection, task_id: str) -> dict:
    task = conn.execute(
        "SELECT id, created_at FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if task is None:
        raise lane.LaneRefused("native intake request requires an existing task")
    return _task_creation(conn, task)


def _request(conn, db, task_id, profile_name, profile, digest) -> dict:
    return {
        "version": 1,
        "task_id": task_id,
        "profile": profile_name,
        "base_sha": profile["base_sha"],
        "db": db,
        "task_creation": _creation(conn, task_id),
        "profile_digest": digest,
    }


def _matches_reservation(path: Path, identities: set[tuple[int, int]]) -> bool:
    if not identities:
        return False
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return (info.st_dev, info.st_ino) in identities


def _check_submission_paths(directory: int, task_id: str, *inputs: Path) -> None:
    names = (f"{task_id}.json", f"{task_id}.json.tmp")
    identity = os.fstat(directory)
    entries = set()
    directories = set()
    for name in names:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        entry = (info.st_dev, info.st_ino)
        entries.add(entry)
        if stat.S_ISDIR(info.st_mode):
            directories.add(entry)

    # Reservation retries can unlink the temporary name. Compare the parent
    # inode for bind mounts and the entries for case-insensitive names.
    for path in inputs:
        for candidate in chain((path,), path.parents):
            matching = entries if candidate == path else directories
            if (
                candidate.name in names
                and os.path.samestat(identity, candidate.parent.stat())
            ) or _matches_reservation(candidate, matching):
                raise lane.LaneRefused(
                    "queue request or reservation path conflicts with a configured input"
                )


def _submit(directory: int, task_id: str, request: dict) -> None:
    try:
        lane._pins._check_owner(
            directory, request, reserve=True, name=f"{task_id}.json"
        )
    except lane.LaneRefused:
        raise lane.LaneRefused(
            "saved request is invalid or conflicts with this database, task creation, or profile binding"
        ) from None
    except (ValueError, RecursionError):
        raise lane.LaneRefused("saved request contains invalid JSON") from None


def _preflight(conn, db, profiles, task_id, request):
    if (
        request.keys() != _REQUEST_FIELDS
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["task_id"] != task_id
        or not _text(request["profile"])
        or not _hex(_SHA, request["base_sha"])
        or not _hex(_DIGEST, request["profile_digest"])
    ):
        raise lane.LaneRefused("invalid saved request")
    saved_db = request["db"]
    if (
        not isinstance(saved_db, list)
        or len(saved_db) != 3
        or any(type(value) is not int for value in saved_db[1:])
        or saved_db != db
    ):
        raise lane.LaneRefused("saved request database identity changed")
    profile, digest = _profile(profiles, request["profile"])
    if (
        digest != request["profile_digest"]
        or profile["base_sha"] != request["base_sha"]
    ):
        raise lane.LaneRefused("saved request profile binding changed")
    _require_not_enrolled(conn, task_id)
    try:
        task, _ = lane._enrollment_task(conn, task_id, intake=True)
    except lane.LaneRefused:
        raise
    except (ValueError, RecursionError):
        raise lane.LaneRefused("task contains invalid metadata") from None
    except sqlite3.OperationalError as error:
        if not str(error).startswith("Could not decode to UTF-8 column "):
            raise
        raise lane.LaneRefused("task contains invalid text") from None
    saved_creation = request["task_creation"]
    if (
        not isinstance(saved_creation, dict)
        or saved_creation.keys() != {"created_at", "event_id"}
        or any(type(value) is not int for value in saved_creation.values())
        or saved_creation != _task_creation(conn, task)
    ):
        raise lane.LaneRefused("native intake task creation identity changed")
    _check_repo(conn, task, profile)
    return task


def _pending_preflight(
    conn, db, profiles, task_id, request, *, queue_id, require_todo_hold=False
) -> bool:
    task = _preflight(conn, db, profiles, task_id, request)
    reason = task["blocked_reason"]
    # Recognize the marker even if its digest or separating space is missing.
    if not require_todo_hold and not (reason and reason.startswith(_TODO_HOLD_MARKER)):
        return False
    _check_todo_hold(
        _todo_hold_reason(queue_id, request),
        task,
        *_todo_history(conn, task_id, task),
    )
    return True


def _require_not_enrolled(conn, task_id) -> None:
    cursor = conn.cursor()
    if not all(
        lane._has_table(cursor, table)
        for table in ("native_jobs", "native_retired_jobs")
    ):
        raise lane.LaneRefused("native intake requires migrations 0003 and 0004")
    if lane.native_owned(cursor, task_id):
        raise lane.LaneRefused("task is already enrolled in the native lane")


def _check_repo(conn, task, profile) -> None:
    repo = lane._intake_repo(conn, task)
    if any(repo[field] != profile[field] for field in _REPO_FIELDS):
        raise lane.LaneRefused(
            "native intake task board, repository, URL, or target branch does not match the profile"
        )


def _queue_identity(path: Path, directory: int) -> list:
    info = os.fstat(directory)
    if (
        not os.path.samestat(info, path.lstat())
        or path.resolve(strict=True) != path
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise lane.LaneRefused("private queue directory identity changed")
    return [str(path), info.st_dev, info.st_ino]


def _same_request(actual, expected) -> bool:
    # In particular, JSON booleans and floats must not stand in for integers.
    if type(actual) is not type(expected):
        return False
    if type(actual) is dict:
        return actual.keys() == expected.keys() and all(
            type(key) is str and _same_request(actual[key], value)
            for key, value in expected.items()
        )
    if type(actual) is list:
        return len(actual) == len(expected) and all(
            _same_request(left, right)
            for left, right in zip(actual, expected, strict=True)
        )
    return actual == expected


def _read_saved_request(
    directory: int, name: str, *, resuming=False, missing_ok=False
) -> dict | None:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        if not missing_ok:
            raise
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("invalid private saved request")
        if info.st_nlink != 1:
            # A crash between link and unlink leaves a temporary name
            # for precisely this record. _submit cleans it up on retry.
            if (
                not resuming
                or info.st_nlink != 2
                or not os.path.samestat(
                    info,
                    os.stat(name + ".tmp", dir_fd=directory, follow_symlinks=False),
                )
            ):
                raise ValueError("invalid private saved request")
        record = json.load(file, object_pairs_hook=_unique_object)
        if not isinstance(record, dict) or not os.path.samestat(
            info, os.stat(name, dir_fd=directory, follow_symlinks=False)
        ):
            raise ValueError("invalid saved request")
    return record


def _exact_saved_request(
    directory, request, *, resuming=False, required=False
) -> dict | None:
    try:
        actual = _read_saved_request(
            directory,
            f"{request['task_id']}.json",
            resuming=resuming,
            missing_ok=not required,
        )
        if actual is not None and not _same_request(actual, request):
            raise ValueError
        return actual
    except (OSError, ValueError, RecursionError):
        raise lane.LaneRefused(
            "saved request is invalid or conflicts with this database, task creation, or profile binding"
        ) from None


def _todo_snapshot(conn, task_id):
    task = conn.execute(
        "SELECT status, assignee, branch_name, blocked_reason, metadata, created_at, updated_at "
        "FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if task is None:
        raise lane.LaneRefused("native intake request requires an existing task")
    events, metadata = _todo_history(conn, task_id, task)
    return task, events, metadata


def _todo_history(conn, task_id, task):
    events = conn.execute(
        "SELECT actor, action, details, created_at FROM task_activity WHERE task_id = ? "
        "ORDER BY id LIMIT 3",
        (task_id,),
    ).fetchall()
    if (
        not events
        or events[0]["actor"] not in ("user", "human")
        or tuple(events[0])[1:3] != ("create", "Task created in todo")
        or conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id = ? LIMIT 1", (task_id,)
        ).fetchone()
    ):
        raise lane.LaneRefused("native intake requires a pristine Todo creation")
    try:
        metadata = json.loads(task["metadata"], object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError):
        metadata = None
    if not isinstance(metadata, dict):
        raise lane.LaneRefused("task contains invalid metadata")
    return events, metadata


def _check_pristine_todo(task_id, task, events, metadata) -> None:
    if (
        len(events) != 1
        or task["created_at"] != task["updated_at"]
        or task["branch_name"] not in (None, f"task/{task_id}")
        or task["blocked_reason"] is not None
    ):
        raise lane.LaneRefused("native intake requires a pristine Todo task")
    if (
        "blocked_reason" in metadata
        or metadata.get("blocked_reason_type", "human-gate") != "human-gate"
    ):
        raise lane.LaneRefused("task has non-pristine block metadata")


def _check_unqueued_todo(directory, conn, task_id, profile) -> None:
    for suffix in (".json", ".json.tmp"):
        try:
            os.stat(task_id + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise lane.LaneRefused("task already has a queue request or reservation")
    _check_todo_eligibility(conn, task_id, profile)


def _check_todo_eligibility(conn, task_id, profile) -> dict:
    _require_not_enrolled(conn, task_id)
    if lane._archived(conn, task_id):
        raise lane.LaneRefused("task has already retired from the native lane")
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None or task["status"] != "todo":
        raise lane.LaneRefused("native intake requires an existing Todo task")
    events, metadata = _todo_history(conn, task_id, task)
    _check_pristine_todo(task_id, task, events, metadata)
    creation = _task_creation(conn, task)
    lane._task_board(conn, task, intake=True)
    lane._pristine_identity(conn, task, metadata)
    _check_repo(conn, task, profile)
    return creation


def _nomination_exists(directory: int, name: str, expected: dict) -> bool:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or not _same_request(
                json.load(stream, object_pairs_hook=_unique_object), expected
            )
            or not os.path.samestat(
                info, os.stat(name, dir_fd=directory, follow_symlinks=False)
            )
        ):
            raise lane.LaneRefused("existing nomination conflicts with this exact pin")
    return True


def _nomination_profile(
    profiles_path: Path, profile_name: str, approved_digest: str
) -> tuple[dict, str]:
    profiles = _profiles(profiles_path)
    if profiles.keys() != {profile_name}:
        raise lane.LaneRefused("configure exactly one reviewed native intake profile")
    profile, digest = _profile(profiles, profile_name)
    if not _hex(_DIGEST, approved_digest) or digest != approved_digest:
        raise lane.LaneRefused("configured native intake profile digest does not match")
    return profile, digest


def _check_nomination_readiness(
    inbox: Path, profiles_path: Path, profile_name: str, approved_digest: str
) -> None:
    _nomination_profile(profiles_path, profile_name, approved_digest)
    with _private_path(inbox, directory=True, label="nomination inbox") as fd:
        if os.fstatvfs(fd).f_flag & os.ST_RDONLY:
            raise lane.LaneRefused("nomination inbox is on a read-only mount")


def _nominate_todo(
    db: Path,
    task_id: str,
    inbox: Path,
    profiles_path: Path,
    profile_name: str,
    approved_digest: str,
) -> None:
    if not _hex(_TASK_ID, task_id):
        raise lane.LaneRefused("invalid native intake task ID")
    profile, digest = _nomination_profile(profiles_path, profile_name, approved_digest)

    name = f"{task_id}.json"
    uri = db.as_uri() + "?mode=ro"
    with _private_path(inbox, directory=True, label="nomination inbox") as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with open_bound_db(db, lambda: sqlite3.connect(uri, uri=True)) as (conn, pin):
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            nomination = {
                "task_id": task_id,
                "profile": profile_name,
                "profile_digest": digest,
                "base_sha": profile["base_sha"],
                "task_creation": _check_todo_eligibility(conn, task_id, profile),
            }
            if _nomination_exists(directory, name, nomination):
                _queue_identity(inbox, directory)
                pin.check(db)
                os.fsync(directory)
                return

            # Stage an unnamed inode: a crash cannot leave a temp name or a
            # second link that makes the runner reject a published nomination.
            fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(fd, 0o600)
                json.dump(nomination, stream)
                stream.flush()
                os.fsync(fd)
                _queue_identity(inbox, directory)
                pin.check(db)
                os.link(
                    f"/proc/self/fd/{fd}",
                    name,
                    dst_dir_fd=directory,
                    follow_symlinks=True,
                )
            os.fsync(directory)


def _hold_todo(conn, task_id, reason, task, events, metadata) -> None:
    _check_pristine_todo(task_id, task, events, metadata)
    now = int(time.time())
    metadata.update(blocked_reason=reason, blocked_reason_type="human-gate")
    updated = conn.execute(
        "UPDATE tasks SET status = 'blocked', assignee = 'human', branch_name = NULL, "
        "blocked_reason = ?, metadata = ?, updated_at = ? WHERE id = ? AND status = 'todo'",
        (reason, json.dumps(metadata), now, task_id),
    )
    if updated.rowcount != 1:
        raise lane.LaneRefused("native intake Todo status changed")
    conn.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, 'user', 'status_change', 'todo -> blocked', ?)",
        (task_id, now),
    )


def _check_todo_hold(reason, task, events, metadata) -> None:
    if (
        task["status"] != "blocked"
        or task["assignee"] != "human"
        or task["branch_name"] is not None
        or task["blocked_reason"] != reason
        or len(events) != 2
        or tuple(events[1])
        != ("user", "status_change", "todo -> blocked", task["updated_at"])
        or metadata.get("blocked_reason") != reason
        or metadata.get("blocked_reason_type") != "human-gate"
    ):
        raise lane.LaneRefused(
            "native intake requires a pristine Todo or this exact pending submit-todo hold"
        )


def _todo_hold_reason(queue_id, request) -> str:
    binding = json.dumps([queue_id, request], sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(binding.encode("ascii")).hexdigest()
    return f"{_TODO_HOLD_MARKER} {digest}"


def _submit_todo(
    args, directory, conn, pin, profiles, *, expected_request=None, checkpoint=None
) -> dict:
    task_id = args.task
    _check_submission_paths(directory, task_id, args.db, args.profiles)
    profile, digest = _profile(profiles, args.profile)
    if digest != args.profile_digest:
        raise lane.LaneRefused(
            "selected profile digest does not match --profile-digest"
        )
    queue_id = _queue_identity(args.queue, directory)
    # Persist the hold even if the platform defaults to WAL synchronous=NORMAL.
    conn.execute("PRAGMA synchronous = EXTRA")
    with lane._scheduled_write(conn, args.db, pin):
        info = pin.check(args.db)
        db = [str(args.db), info.st_dev, info.st_ino]
        request = _request(conn, db, task_id, args.profile, profile, digest)
        if expected_request is not None and not _same_request(
            request, expected_request
        ):
            raise lane.LaneRefused(
                "native intake request differs from the expected request"
            )
        reason = _todo_hold_reason(queue_id, request)
        task, events, metadata = _todo_snapshot(conn, task_id)
        if task["status"] == "todo":
            _exact_saved_request(directory, request)
            if checkpoint is not None:
                checkpoint()
            _hold_todo(conn, task_id, reason, task, events, metadata)
            _preflight(conn, db, profiles, task_id, request)
            _queue_identity(args.queue, directory)
        else:
            _check_todo_hold(reason, task, events, metadata)

    # A request must never become visible before the new hold is durable.
    # Fence board edits between checking the committed hold and publishing.
    with lane._scheduled_write(conn, args.db, pin):
        _check_todo_hold(reason, *_todo_snapshot(conn, task_id))
        _preflight(conn, db, profiles, task_id, request)
        _exact_saved_request(directory, request, resuming=True)
        _queue_identity(args.queue, directory)
        pin.check(args.db)
        if checkpoint is not None:
            checkpoint()
        _submit(directory, task_id, request)
        _queue_identity(args.queue, directory)
    return {
        "task_id": task_id,
        "profile": args.profile,
        "base_sha": profile["base_sha"],
        "status": "queued",
    }


def _diagnose(args, directory, conn, db, profiles, result: dict) -> None:
    profile, digest = _profile(profiles, args.profile)
    result["base_sha"] = profile["base_sha"]
    if digest != args.profile_digest:
        raise lane.LaneRefused(
            "selected profile digest does not match --profile-digest"
        )
    request = _request(conn, db, args.task, args.profile, profile, digest)
    if _pending_preflight(
        conn,
        db,
        profiles,
        args.task,
        request,
        queue_id=_queue_identity(args.queue, directory),
    ):
        raise lane.LaneRefused("preflight only accepts ordinary human-held tasks")
    _exact_saved_request(directory, request, resuming=True)
    _queue_identity(args.queue, directory)


def _report(
    directory: int, conn, db, profiles, profile_filename: str | None, *, queue_id
) -> list[dict]:
    tasks = (
        name.removesuffix(".json")
        for name in os.listdir(directory)
        if name != profile_filename and name.endswith(".json")
    )
    result = []
    for task_id in sorted(task for task in tasks if _TASK_ID.fullmatch(task)):
        entry = {
            "task_id": task_id,
            "profile": None,
            "base_sha": None,
            "status": "rejected",
        }
        try:
            request = _read_saved_request(directory, f"{task_id}.json")
        except (OSError, ValueError, RecursionError):
            entry["reason"] = "saved request is not a valid private record"
        else:
            profile = request.get("profile")
            base = request.get("base_sha")
            if _text(profile):
                entry["profile"] = profile
            if _hex(_SHA, base):
                entry["base_sha"] = base
            try:
                _pending_preflight(
                    conn, db, profiles, task_id, request, queue_id=queue_id
                )
            except lane.LaneRefused as error:
                entry["reason"] = str(error)
            else:
                entry["status"] = "eligible"
        result.append(entry)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "queue", "profiles"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    submit = actions.add_parser("submit", allow_abbrev=False)
    submit.add_argument("--task", required=True)
    submit.add_argument("--profile", required=True)
    submit_todo = actions.add_parser("submit-todo", allow_abbrev=False)
    submit_todo.add_argument("--task", required=True)
    submit_todo.add_argument("--profile", required=True)
    submit_todo.add_argument("--profile-digest", required=True)
    preflight = actions.add_parser("preflight", allow_abbrev=False)
    preflight.add_argument("--task", required=True)
    preflight.add_argument("--profile", required=True)
    preflight.add_argument("--profile-digest", required=True)
    actions.add_parser("report", allow_abbrev=False)
    args = parser.parse_args(argv)
    writing_todo = args.action == "submit-todo"
    submitting = args.action in ("submit", "submit-todo")
    diagnosing = args.action == "preflight"
    if (submitting or diagnosing) and not _TASK_ID.fullmatch(args.task):
        parser.error("--task must be a filename-safe task ID")
    if (writing_todo or diagnosing) and not _DIGEST.fullmatch(args.profile_digest):
        parser.error("--profile-digest must be 64 lowercase hexadecimal digits")
    if not args.db.is_absolute():
        parser.error("--db must be an absolute path")

    diagnostic = (
        {"task_id": args.task, "profile": args.profile, "base_sha": None}
        if diagnosing
        else None
    )
    try:
        with _private_path(args.queue, directory=True) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX if submitting else fcntl.LOCK_SH)
            if not os.path.samestat(os.fstat(directory), args.queue.lstat()):
                raise lane.LaneRefused("queue directory identity changed")
            if submitting or diagnosing:
                _check_submission_paths(directory, args.task, args.db, args.profiles)
            profiles = _profiles(args.profiles)
            uri = args.db.as_uri() + ("?mode=rw" if writing_todo else "?mode=ro")
            with open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (
                conn,
                pin,
            ):
                conn.row_factory = sqlite3.Row
                if writing_todo:
                    result = _submit_todo(args, directory, conn, pin, profiles)
                else:
                    conn.execute("BEGIN")
                    info = pin.check(args.db)
                    db = [str(args.db), info.st_dev, info.st_ino]
                    if diagnostic is not None:
                        _diagnose(args, directory, conn, db, profiles, diagnostic)
                        pin.check(args.db)
                    elif submitting:
                        profile, digest = _profile(profiles, args.profile)
                        request = _request(
                            conn, db, args.task, args.profile, profile, digest
                        )
                        pin.check(args.db)
                        _submit(directory, args.task, request)
                    else:
                        profile_filename = (
                            args.profiles.name
                            if args.profiles.parent == args.queue
                            else None
                        )
                        result = _report(
                            directory,
                            conn,
                            db,
                            profiles,
                            profile_filename,
                            queue_id=_queue_identity(args.queue, directory),
                        )
                        pin.check(args.db)
        if diagnostic is not None:
            diagnostic["status"] = "eligible"
            print(json.dumps(diagnostic))
        elif writing_todo or not submitting:
            print(json.dumps(result))
    except (OSError, RuntimeError, sqlite3.Error, lane.LaneRefused) as error:
        if diagnostic is None:
            print(f"native_intake_queue: {error}", file=sys.stderr)
        else:
            diagnostic.update(status="rejected", reason=str(error))
            if isinstance(error, lane._UnsupportedIntakeMetadata):
                diagnostic["unsupported_metadata_keys"] = error.keys
            print(json.dumps(diagnostic))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
