"""Report advisory native intake eligibility for explicit, pinned Todo nominations."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from . import native_intake_queue as queue
from . import native_intake_seed_check as seed_check
from . import native_lane as lane
from .native_db_identity import open_bound_db
from .native_intake_status import target_head

_NOMINATION_FIELDS = {"task_id", "profile", "base_sha", "profile_digest"}


def _nominations(path: Path) -> list:
    with queue._private_path(path, directory=False, label="nominations file") as fd:
        with os.fdopen(fd, "rb", closefd=False) as file:
            try:
                nominations = json.load(file, object_pairs_hook=queue._unique_object)
            except (ValueError, RecursionError):
                raise lane.LaneRefused(
                    "nominations file contains invalid JSON"
                ) from None
    if not isinstance(nominations, list):
        raise lane.LaneRefused("nominations file must be a JSON array")
    return nominations


def _task_id(value: object) -> str | None:
    return value if isinstance(value, str) and queue._TASK_ID.fullmatch(value) else None


def _bind_nominations(nominations, profiles):
    counts = Counter(
        task_id
        for nomination in nominations
        if isinstance(nomination, dict)
        and (task_id := _task_id(nomination.get("task_id"))) is not None
    )
    entries = []
    candidates = []
    for nomination in nominations:
        fields = nomination if isinstance(nomination, dict) else {}
        task_id = _task_id(fields.get("task_id"))
        profile_name = fields.get("profile")
        base = fields.get("base_sha")
        digest = fields.get("profile_digest")
        entry = {
            "task_id": task_id,
            "profile": profile_name if queue._text(profile_name) else None,
            "base_sha": base if queue._hex(queue._SHA, base) else None,
            "status": "rejected",
        }
        entries.append(entry)
        if task_id is not None and counts[task_id] > 1:
            entry["reason"] = "duplicate task ID in nominations"
        elif (
            fields.keys() != _NOMINATION_FIELDS
            or task_id is None
            or entry["profile"] is None
            or entry["base_sha"] is None
            or not queue._hex(queue._DIGEST, digest)
        ):
            entry["reason"] = "invalid nomination fields or values"
        else:
            try:
                profile, configured_digest = queue._profile(profiles, profile_name)
                if configured_digest != digest or profile["base_sha"] != base:
                    raise lane.LaneRefused(
                        "nomination does not match the profile digest or base"
                    )
            except lane.LaneRefused as error:
                entry["reason"] = str(error)
            else:
                candidates.append((entry, profile))
    return entries, candidates


def _board_pass(args, directory, conn, pin, candidates) -> None:
    fcntl.flock(directory, fcntl.LOCK_SH)
    try:
        queue._queue_identity(args.queue, directory)
        with conn:
            conn.execute("BEGIN")
            pin.check(args.db)
            for entry, profile in candidates:
                if "reason" in entry:
                    continue
                try:
                    queue._check_unqueued_todo(
                        directory, conn, entry["task_id"], profile
                    )
                except lane.LaneRefused as error:
                    entry["reason"] = str(error)
                except sqlite3.OperationalError as error:
                    if not str(error).startswith("Could not decode to UTF-8 column "):
                        raise
                    entry["reason"] = "task contains invalid text"
            pin.check(args.db)
            queue._queue_identity(args.queue, directory)
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def _check_bases(seed, candidates) -> None:
    heads = {}
    seeds = {}
    for entry, profile in candidates:
        if "reason" in entry:
            continue
        target = profile["git_url"], profile["target_branch"]
        if target not in heads:
            heads[target] = target_head(*target)
        head = heads[target]
        if head is None:
            entry["reason"] = "public target head is unknown"
            continue
        if head != profile["base_sha"]:
            entry["reason"] = "pinned base is stale for the public target head"
            continue
        key = profile["git_url"], head
        if key not in seeds:
            try:
                seed_check._probe(seed, profile)
            except lane.LaneRefused as error:
                seeds[key] = str(error)
            except (OSError, RuntimeError, ValueError):
                seeds[key] = "cannot verify pinned seed"
            else:
                seeds[key] = None
        if seeds[key] is not None:
            entry["reason"] = f"seed check failed: {seeds[key]}"


def _report(args) -> dict:
    nominations = _nominations(args.nominations)
    entries, candidates = _bind_nominations(nominations, queue._profiles(args.profiles))
    uri = args.db.as_uri() + "?mode=ro"
    with (
        queue._private_path(args.queue, directory=True) as directory,
        open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (conn, pin),
    ):
        conn.row_factory = sqlite3.Row
        _board_pass(args, directory, conn, pin, candidates)
        # Neither the queue lock nor a SQLite read snapshot should outlive a
        # local scan. Recheck mutable board and queue state after the probes.
        _check_bases(args.seed, candidates)
        _board_pass(args, directory, conn, pin, candidates)
    for entry, _profile in candidates:
        if "reason" not in entry:
            entry["status"] = "eligible"
    return {"nominations": entries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    paths = ("db", "queue", "profiles", "seed", "nominations")
    for name in paths:
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args(argv)
    if any(not getattr(args, name).is_absolute() for name in paths):
        parser.error("all path arguments must be absolute")
    try:
        seed_check._require_unprivileged_linux()
        report = _report(args)
    except (OSError, RuntimeError, sqlite3.Error, lane.LaneRefused) as error:
        print(f"native_intake_selector: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
