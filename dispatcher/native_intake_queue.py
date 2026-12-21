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
from contextlib import contextmanager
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
def _private_path(path: Path, *, directory: bool):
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
            raise ValueError("duplicate profile JSON key")
        result[key] = value
    return result


def _profiles(path: Path) -> dict:
    with _private_path(path, directory=False) as fd:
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


def _preflight(conn, db, profiles, task_id, request) -> None:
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
    if not all(
        lane._has_table(conn.cursor(), table)
        for table in ("native_jobs", "native_retired_jobs")
    ):
        raise lane.LaneRefused("native intake requires migrations 0003 and 0004")
    if lane.native_owned(conn.cursor(), task_id):
        raise lane.LaneRefused("task is already enrolled in the native lane")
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
    repo = lane._intake_repo(conn, task)
    if any(repo[field] != profile[field] for field in _REPO_FIELDS):
        raise lane.LaneRefused(
            "native intake task board, repository, URL, or target branch does not match the profile"
        )


def _report(
    directory: int, conn, db, profiles, profile_filename: str | None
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
            request = lane._pins._read_owner(directory, f"{task_id}.json")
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
                _preflight(conn, db, profiles, task_id, request)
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
    actions.add_parser("report", allow_abbrev=False)
    args = parser.parse_args(argv)
    if args.action == "submit" and not _TASK_ID.fullmatch(args.task):
        parser.error("--task must be a filename-safe task ID")
    if not args.db.is_absolute():
        parser.error("--db must be an absolute path")

    try:
        with _private_path(args.queue, directory=True) as directory:
            submitting = args.action == "submit"
            fcntl.flock(directory, fcntl.LOCK_EX if submitting else fcntl.LOCK_SH)
            if not os.path.samestat(os.fstat(directory), args.queue.lstat()):
                raise lane.LaneRefused("queue directory identity changed")
            profiles = _profiles(args.profiles)
            uri = args.db.as_uri() + "?mode=ro"
            with open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (
                conn,
                pin,
            ):
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                info = pin.check(args.db)
                db = [str(args.db), info.st_dev, info.st_ino]
                if submitting:
                    profile, digest = _profile(profiles, args.profile)
                    request = {
                        "version": 1,
                        "task_id": args.task,
                        "profile": args.profile,
                        "base_sha": profile["base_sha"],
                        "db": db,
                        "task_creation": _creation(conn, args.task),
                        "profile_digest": digest,
                    }
                    pin.check(args.db)
                    _submit(directory, args.task, request)
                else:
                    profile_filename = (
                        args.profiles.name
                        if args.profiles.parent == args.queue
                        else None
                    )
                    result = _report(directory, conn, db, profiles, profile_filename)
                    pin.check(args.db)
        if not submitting:
            print(json.dumps(result))
    except (OSError, RuntimeError, sqlite3.Error, lane.LaneRefused) as error:
        print(f"native_intake_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
