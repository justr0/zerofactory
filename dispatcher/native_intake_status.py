"""Report saved native intake requests and optionally check public target heads."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

from . import native_intake_queue as queue
from . import native_lane as lane
from .native_db_identity import open_bound_db
from .native_intake_target import _GITHUB_URL, target_head

_PHASES = {"queued", "starting", "running", "held", "packaged", "cancelled"}


def _read_request(directory: int, filename: str) -> dict:
    fd = os.open(
        filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
    )
    with os.fdopen(fd, "rb") as file:
        lane._pins._private_file(fd)
        record = json.load(file, object_pairs_hook=queue._unique_object)
        if not isinstance(record, dict) or not os.path.samestat(
            os.fstat(fd), os.stat(filename, dir_fd=directory, follow_symlinks=False)
        ):
            raise ValueError("invalid saved request")
    return record


def _has_attempt(attempts: int, task_id: str) -> bool:
    try:
        fd = os.open(
            task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=attempts
        )
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or not os.path.samestat(
                info, os.stat(task_id, dir_fd=attempts, follow_symlinks=False)
            )
        ):
            raise lane.LaneRefused("invalid attempt marker")
    finally:
        os.close(fd)
    return True


def _check_saved_binding(conn, db, task_id, request):
    # Unlike pending preflight, historical records do not depend on the
    # current profile or on whether a task would be enrollable again.
    if (
        request.keys() != queue._REQUEST_FIELDS
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["task_id"] != task_id
        or not queue._text(request["profile"])
        or not queue._hex(queue._SHA, request["base_sha"])
        or not queue._hex(queue._DIGEST, request["profile_digest"])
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
    creation = request["task_creation"]
    if (
        not isinstance(creation, dict)
        or creation.keys() != {"created_at", "event_id"}
        or any(type(value) is not int for value in creation.values())
        or creation != queue._creation(conn, task_id)
    ):
        raise lane.LaneRefused("native intake task creation identity changed")


def _attempt_status(conn, db, recipes, task_id, request, attempt_path):
    _check_saved_binding(conn, db, task_id, request)
    recipe = recipes.get(request["profile"])
    profile = recipe[0] if recipe and recipe[1] == request["profile_digest"] else None
    if profile is not None and request["base_sha"] != profile["base_sha"]:
        raise lane.LaneRefused("saved request profile binding changed")
    cursor = conn.cursor()
    if not all(
        lane._has_table(cursor, table)
        for table in ("native_jobs", "native_retired_jobs")
    ):
        raise lane.LaneRefused("native intake requires migrations 0003 and 0004")
    rows = cursor.execute(
        """SELECT 0 AS retired, board_slug, workspace, state, phase, drained, reason
           FROM native_jobs WHERE task_id = :task
           UNION ALL
           SELECT 1, board_slug, workspace, state, phase, drained, reason
           FROM native_retired_jobs WHERE task_id = :task""",
        {"task": task_id},
    ).fetchall()
    if not rows:
        return {
            "status": "attempted",
            "reason": "no enrollment recorded (attempt may be running or interrupted)",
        }
    if len(rows) != 1:
        raise lane.LaneRefused("conflicting native enrollment records")
    (job,) = rows
    task = cursor.execute(
        "SELECT board_slug, repo_alias FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if (
        not queue._text(task["board_slug"])
        or job["board_slug"] != task["board_slug"]
        or job["workspace"] != str(attempt_path / "checkout")
        or job["state"] != str(attempt_path / "job" / "state")
    ):
        raise lane.LaneRefused("native enrollment does not match the saved attempt")
    # An active job pins the task's repository alias, but not the mutable
    # URL/target. Retirement releases the alias; the archived board is pinned.
    if not job["retired"] and not queue._text(task["repo_alias"]):
        raise lane.LaneRefused("native enrollment requires an explicit repository")
    if profile is not None and (
        job["board_slug"] != profile["board_slug"]
        or (not job["retired"] and task["repo_alias"] != profile["repo_alias"])
    ):
        raise lane.LaneRefused("native enrollment does not match the saved profile")
    phase = job["phase"]
    drained = job["drained"]
    reason = job["reason"]
    if (
        phase not in _PHASES
        or type(drained) is not int
        or drained not in (0, 1)
        or (
            job["retired"]
            and (not drained or phase not in {"held", "packaged", "cancelled"})
        )
        or (reason is not None and not isinstance(reason, str))
    ):
        raise lane.LaneRefused("invalid native enrollment state")
    status = "retired" if job["retired"] else "enrolled" if phase == "queued" else phase
    result = {"status": status, "drained": bool(drained)}
    if reason:
        result["reason"] = reason
    return result


def _request_status(
    conn, db, profiles, recipes, directory, attempts, attempts_path, task_id
):
    entry = {
        "task_id": task_id,
        "profile": None,
        "base_sha": None,
        "status": "rejected",
    }
    try:
        request = _read_request(directory, f"{task_id}.json")
    except (OSError, ValueError, RecursionError):
        entry["reason"] = "saved request is not a valid private record"
        return entry
    if queue._text(request.get("profile")):
        entry["profile"] = request["profile"]
    if queue._hex(queue._SHA, request.get("base_sha")):
        entry["base_sha"] = request["base_sha"]
    try:
        attempted = _has_attempt(attempts, task_id)
    except (OSError, lane.LaneRefused):
        entry["reason"] = "attempt marker is not a valid private directory"
        return entry
    try:
        if attempted:
            entry.update(
                _attempt_status(
                    conn, db, recipes, task_id, request, attempts_path / task_id
                )
            )
        else:
            queue._preflight(conn, db, profiles, task_id, request)
            entry["status"] = "queued"
    except lane.LaneRefused as error:
        entry["reason"] = str(error)
    return entry


def _profile_status(profiles):
    entries = []
    recipes = {}
    for name in sorted(profiles):
        entry = {
            "profile": name,
            "target_branch": None,
            "base_sha": None,
            "target_sha": None,
            "base_status": "unchecked",
        }
        try:
            profile, digest = queue._profile(profiles, name)
        except lane.LaneRefused as error:
            entry.update(base_status="unknown", reason=str(error))
        else:
            recipes[name] = profile, digest
            entry.update(
                target_branch=profile["target_branch"], base_sha=profile["base_sha"]
            )
        entries.append(entry)
    return entries, recipes


def _check_bases(entries, recipes):
    heads = {}
    for entry in entries:
        if entry["base_status"] != "unchecked":
            continue
        profile, _ = recipes[entry["profile"]]
        url, branch = profile["git_url"], profile["target_branch"]
        match = _GITHUB_URL.fullmatch(url)
        if match:
            owner, repo = match.groups()
            key = owner.lower(), repo.removesuffix(".git").lower(), branch
        else:
            key = url, branch
        if key not in heads:
            heads[key] = target_head(url, branch)
        head = heads[key]
        if head is None:
            entry.update(
                base_status="unknown", reason="public GitHub target head unavailable"
            )
        else:
            entry.update(
                target_sha=head,
                base_status="current" if head == entry["base_sha"] else "stale",
            )


def _check_directory(path: Path, fd: int) -> None:
    if (
        not os.path.samestat(os.fstat(fd), path.lstat())
        or path.resolve(strict=True) != path
    ):
        raise lane.LaneRefused("intake status directory identity changed")


def _report(args):
    with (
        queue._private_path(args.queue, directory=True) as directory,
        queue._private_path(args.attempts, directory=True) as attempts,
    ):
        fcntl.flock(directory, fcntl.LOCK_SH)
        _check_directory(args.queue, directory)
        profiles = queue._profiles(args.profiles)
        entries, recipes = _profile_status(profiles)
        profile_filename = (
            args.profiles.name if args.profiles.parent == args.queue else None
        )
        task_ids = sorted(
            task_id
            for name in os.listdir(directory)
            if name != profile_filename
            and name.endswith(".json")
            and queue._TASK_ID.fullmatch(task_id := name.removesuffix(".json"))
        )
        uri = args.db.as_uri() + "?mode=ro"
        with open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (
            conn,
            pin,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            info = pin.check(args.db)
            db = [str(args.db), info.st_dev, info.st_ino]
            requests = [
                _request_status(
                    conn,
                    db,
                    profiles,
                    recipes,
                    directory,
                    attempts,
                    args.attempts,
                    task_id,
                )
                for task_id in task_ids
            ]
            pin.check(args.db)
        _check_directory(args.queue, directory)
        _check_directory(args.attempts, attempts)
    if args.check_base:
        _check_bases(entries, recipes)
    return {"profiles": entries, "requests": requests}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "queue", "profiles", "attempts"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--check-base", action="store_true")
    args = parser.parse_args(argv)
    for name in ("db", "queue", "profiles", "attempts"):
        if not getattr(args, name).is_absolute():
            parser.error(f"--{name} must be an absolute path")
    try:
        report = _report(args)
    except lane.LaneRefused as error:
        print(f"native_intake_status: {error}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        print(
            "native_intake_status: could not read intake status inputs", file=sys.stderr
        )
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
