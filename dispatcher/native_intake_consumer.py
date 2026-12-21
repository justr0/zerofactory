"""Enroll at most one explicit saved request using an offline, pinned recipe."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import native_intake_queue as queue
from . import native_lane as lane
from .native_db_identity import open_bound_db
from .native_intake import _intake


class _Refused(lane.LaneRefused):
    """A diagnostic safe to log (no Git or keeper argv or child output)."""


_ERRORS = (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError)
_GIT_ENV = {
    **lane._ENV,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "",
}
_GIT = (
    "/usr/bin/git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "transfer.bundleURI=false",
    "-c",
    "uploadpack.advertiseBundleURIs=false",
    "-c",
    "maintenance.auto=false",
    "-c",
    "gc.auto=0",
)


def _check_directory(path: Path, fd: int, *, private: bool) -> None:
    info = os.fstat(fd)
    if (
        info.st_uid != os.geteuid()
        or (private and stat.S_IMODE(info.st_mode) != 0o700)
        or not os.path.samestat(info, path.lstat())
        or path.resolve(strict=True) != path
    ):
        raise _Refused("directory ownership, mode, or identity changed")


@contextmanager
def _directory(path: Path, *, private: bool, at: int | None = None):
    fd = os.open(
        path if at is None else path.name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=at,
    )
    try:
        _check_directory(path, fd, private=private)
        yield fd
    finally:
        os.close(fd)


def _git(cwd: int, operation: str, *args: str, inherited=(), allow_file=False) -> bytes:
    env = {**_GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"} if allow_file else _GIT_ENV
    try:
        return subprocess.run(
            [*_GIT, *args],
            cwd=f"/proc/self/fd/{cwd}",
            env=env,
            pass_fds=inherited,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise _Refused(f"offline Git could not {operation}") from None


def _check_seed_config(git_dir: int) -> None:
    fd = os.open("config", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=git_dir)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise _Refused("seed Git config must be an operator-owned regular file")
        keys = _git(
            git_dir,
            "read seed config",
            "config",
            "--file",
            f"/proc/self/fd/{fd}",
            "--no-includes",
            "--name-only",
            "--null",
            "--list",
            inherited=(fd,),
        )
        if any(
            key.startswith((b"include.", b"includeif.", b"uploadpack.", b"extensions."))
            or key in (b"core.alternaterefscommand", b"core.worktree")
            for key in keys.split(b"\0")
        ):
            raise _Refused("seed Git config is not an ordinary offline repository")
    finally:
        os.close(fd)


def _clone(seed: Path, attempt_fd: int, profile: dict) -> None:
    with (
        _directory(seed, private=False) as seed_fd,
        _directory(seed / ".git", private=False, at=seed_fd) as git_dir,
    ):
        lane._ordinary_workspace(seed)
        _check_seed_config(git_dir)
        # The local upload-pack follows the inherited Git directory fd, not
        # the seed pathname, and sends an independent pack to the fresh clone.
        _git(
            attempt_fd,
            "clone pinned seed",
            "clone",
            "--no-local",
            "--no-checkout",
            "--no-recurse-submodules",
            "--template=",
            "--",
            f"file:///proc/self/fd/{git_dir}",
            "checkout",
            inherited=(git_dir,),
            allow_file=True,
        )
    base = profile["base_sha"]
    kind = _git(
        attempt_fd, "inspect pinned base", "-C", "checkout", "cat-file", "-t", base
    )
    if kind != b"commit\n":
        raise _Refused("pinned base is not a commit")
    _git(
        attempt_fd,
        "detach pinned base",
        "-C",
        "checkout",
        "checkout",
        "--detach",
        "--no-recurse-submodules",
        base,
        "--",
    )
    _git(
        attempt_fd,
        "configure exact origin",
        "-C",
        "checkout",
        "config",
        "--local",
        "--replace-all",
        "--",
        "remote.origin.url",
        profile["git_url"],
    )


def _reserve(args, directory, attempts, conn, pin, db_identity, profiles):
    profile_filename = (
        args.profiles.name if args.profiles.parent == args.queue else None
    )
    tasks = (
        name.removesuffix(".json")
        for name in os.listdir(directory)
        if name != profile_filename and name.endswith(".json")
    )
    for task in sorted(task for task in tasks if queue._TASK_ID.fullmatch(task)):
        try:
            os.stat(task, dir_fd=attempts, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            continue
        try:
            request = lane._pins._read_owner(directory, f"{task}.json")
            if request.get("profile") != args.profile:
                continue
            queue._preflight(conn, db_identity, profiles, task, request)
        except (OSError, ValueError, RecursionError):
            continue
        _check_directory(args.queue, directory, private=True)
        _check_directory(args.attempts, attempts, private=True)
        pin.check(args.db)
        try:
            os.mkdir(task, mode=0o700, dir_fd=attempts)
        except FileExistsError:
            continue
        # Never remove this entry: even a killed invocation consumes its attempt.
        try:
            os.fsync(attempts)
        except OSError:
            raise _Refused(
                f"cannot confirm durable reservation for task {task}"
            ) from None
        return task, request
    return None


def _enroll(args, attempts, task, request, profile, profiles, pin):
    attempt_path = args.attempts / task
    with _directory(attempt_path, private=True, at=attempts) as attempt_fd:
        _clone(args.seed, attempt_fd, profile)
        os.mkdir("job", mode=0o700, dir_fd=attempt_fd)
        os.fsync(attempt_fd)
        workspace = attempt_path / "checkout"
        job_dir = attempt_path / "job"
        with (
            _directory(workspace, private=False, at=attempt_fd) as workspace_fd,
            _directory(job_dir, private=True, at=attempt_fd) as job_fd,
        ):

            def check_paths():
                pin.check(args.db)
                _check_directory(args.attempts, attempts, private=True)
                _check_directory(attempt_path, attempt_fd, private=True)
                _check_directory(workspace, workspace_fd, private=False)
                _check_directory(job_dir, job_fd, private=True)

            def guard(conn, db_identity):
                check_paths()
                queue._preflight(conn, db_identity, profiles, task, request)
                check_paths()

            check_paths()
            result = _intake(
                argparse.Namespace(
                    db=args.db,
                    task=task,
                    workspace=workspace,
                    job_dir=job_dir,
                    builder_argv=list(profile["builder_argv"]),
                    check_argv=list(profile["check_argv"]),
                ),
                queue_guard=guard,
                expected_base=profile["base_sha"],
            )
    return {
        "task_id": task,
        "status": "enrolled",
        "phase": result["phase"],
        "unit": result["unit"],
    }


def _consume(args) -> dict:
    uri = args.db.as_uri() + "?mode=ro"
    with (
        _directory(args.attempts, private=True) as attempts,
        open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (conn, pin),
    ):
        with queue._private_path(args.queue, directory=True) as directory:
            fcntl.flock(directory, fcntl.LOCK_SH)
            _check_directory(args.queue, directory, private=True)
            profiles = queue._profiles(args.profiles)
            if set(profiles) != {args.profile}:
                raise _Refused("configure exactly the selected profile")
            profile, digest = queue._profile(profiles, args.profile)
            if digest != args.profile_digest:
                raise _Refused("configured profile digest does not match its pin")
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            info = pin.check(args.db)
            db_identity = [str(args.db), info.st_dev, info.st_ino]
            selected = _reserve(
                args, directory, attempts, conn, pin, db_identity, profiles
            )
            # Retain pathname continuity, but drop the read transaction before
            # native intake opens its own writer connection.
            conn.rollback()
        if selected is None:
            pin.check(args.db)
            return {"task_id": None, "status": "idle"}
        task, request = selected
        try:
            return _enroll(args, attempts, task, request, profile, profiles, pin)
        except _Refused as error:
            raise _Refused(f"task {task}: {error}; reservation retained") from None
        except _ERRORS:
            raise _Refused(
                f"cannot confirm intake for task {task}; reservation retained"
            ) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "queue", "profiles", "seed", "attempts"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--profile-digest", required=True)
    args = parser.parse_args(argv)
    if any(
        not getattr(args, name).is_absolute()
        for name in ("db", "queue", "profiles", "seed", "attempts")
    ):
        parser.error("all path arguments must be absolute")
    if not queue._DIGEST.fullmatch(args.profile_digest):
        parser.error("--profile-digest must be 64 lowercase hexadecimal digits")
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise _Refused("native intake consumer requires an unprivileged Linux user")
        print(json.dumps(_consume(args)), flush=True)
    except _Refused as error:
        print(f"native_intake_consumer: {error}", file=sys.stderr)
        return 1
    except _ERRORS:
        print("native_intake_consumer: cannot confirm intake pass", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
