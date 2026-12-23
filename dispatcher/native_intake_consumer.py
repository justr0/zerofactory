"""Enroll at most one explicit saved request using an offline, pinned recipe."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from selectors import EVENT_READ, PollSelector
from time import monotonic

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


def _git_output(process: subprocess.Popen, deadline: float) -> bytes:
    """Wait for stdout EOF and process exit without reaping the group leader."""
    pid_fd = os.pidfd_open(process.pid)
    chunks = []
    try:
        with PollSelector() as selector:
            selector.register(pid_fd, EVENT_READ)
            selector.register(process.stdout, EVENT_READ)
            while selector.get_map():
                timeout = deadline - monotonic()
                events = selector.select(timeout) if timeout > 0 else []
                if not events or monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(process.args, 0)
                for key, _ in events:
                    if key.fd != pid_fd:
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            chunks.append(chunk)
                            continue
                    selector.unregister(key.fd)
    finally:
        os.close(pid_fd)
    return b"".join(chunks)


def _git(
    cwd: int, operation: str, *args: str, inherited=(), allow_file=False, remaining=None
) -> bytes:
    env = {**_GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"} if allow_file else _GIT_ENV
    deadline = monotonic() + (30 if remaining is None else min(30, remaining()))
    try:
        process = subprocess.Popen(
            [*_GIT, *args],
            cwd=f"/proc/self/fd/{cwd}",
            env=env,
            pass_fds=inherited,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            output = _git_output(process, deadline)
        except BaseException:
            # Even an exited Git still anchors the group until it is reaped.
            # Signal the group first, then reap without draining helper pipes.
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=1)
            raise
        finally:
            with suppress(OSError):
                process.stdout.close()
        if process.wait(timeout=0) != 0:
            raise _Refused(f"offline Git could not {operation}")
    except subprocess.TimeoutExpired:
        raise _Refused(f"offline Git timed out trying to {operation}") from None
    except (OSError, subprocess.SubprocessError):
        raise _Refused(f"offline Git could not {operation}") from None
    return output


def _check_seed_config(git_dir: int, *, remaining=None) -> None:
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
            remaining=remaining,
        )
        if any(
            key.startswith((b"include.", b"includeif.", b"uploadpack.", b"extensions."))
            or key in (b"core.alternaterefscommand", b"core.worktree")
            for key in keys.split(b"\0")
        ):
            raise _Refused("seed Git config is not an ordinary offline repository")
    finally:
        os.close(fd)


def _clone(
    seed: Path,
    attempt_fd: int,
    profile: dict,
    *,
    remaining=None,
    _seed_fds: tuple[int, int] | None = None,
) -> None:
    with (
        _directory(seed, private=False) as seed_fd,
        _directory(seed / ".git", private=False, at=seed_fd) as git_dir,
    ):
        # Compare what the clone actually opened, not a later pathname lookup.
        if _seed_fds is not None and not all(
            os.path.samestat(os.fstat(actual), os.fstat(held))
            for actual, held in zip((seed_fd, git_dir), _seed_fds, strict=True)
        ):
            raise _Refused("seed or .git directory identity changed")
        lane._ordinary_workspace(seed)
        _check_seed_config(git_dir, remaining=remaining)
        # The local upload-pack follows the inherited Git directory fd, not
        # the seed pathname, and sends an independent pack to the fresh clone.
        _git(
            attempt_fd,
            "clone pinned seed",
            "clone",
            "--no-local",
            "--reject-shallow",
            "--no-checkout",
            "--no-recurse-submodules",
            "--template=",
            "--",
            f"file:///proc/self/fd/{git_dir}",
            "checkout",
            inherited=(git_dir,),
            allow_file=True,
            remaining=remaining,
        )
    base = profile["base_sha"]
    kind = _git(
        attempt_fd,
        "inspect pinned base",
        "-C",
        "checkout",
        "cat-file",
        "-t",
        base,
        remaining=remaining,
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
        remaining=remaining,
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
        remaining=remaining,
    )


def _reserve(
    args,
    directory,
    attempts,
    conn,
    pin,
    db_identity,
    profiles,
    *,
    queue_id,
    expected_request=None,
    checkpoint=None,
):
    profile_filename = (
        args.profiles.name if args.profiles.parent == args.queue else None
    )
    if expected_request is None:
        tasks = sorted(
            name.removesuffix(".json")
            for name in os.listdir(directory)
            if name != profile_filename
            and name.endswith(".json")
            and queue._TASK_ID.fullmatch(name.removesuffix(".json"))
        )
    else:
        task = (
            expected_request.get("task_id") if type(expected_request) is dict else None
        )
        if type(task) is not str or not queue._TASK_ID.fullmatch(task):
            raise _Refused("expected request has an invalid task ID")
        tasks = () if f"{task}.json" == profile_filename else (task,)
    for task in tasks:
        try:
            os.stat(task, dir_fd=attempts, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            continue
        try:
            if expected_request is None:
                request = queue._read_saved_request(directory, f"{task}.json")
            else:
                request = queue._exact_saved_request(
                    directory, expected_request, required=True
                )
            if request.get("profile") != args.profile:
                continue
            todo_hold = queue._pending_preflight(
                conn,
                db_identity,
                profiles,
                task,
                request,
                queue_id=queue_id,
                require_todo_hold=expected_request is not None,
            )
        except (OSError, ValueError, RecursionError):
            continue
        _check_directory(args.queue, directory, private=True)
        _check_directory(args.attempts, attempts, private=True)
        pin.check(args.db)
        if checkpoint is not None:
            checkpoint()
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
        return task, request, todo_hold
    return None


def _enroll(
    args,
    attempts,
    task,
    profile,
    pin,
    *,
    check_request,
    checkpoint=None,
    remaining=None,
):
    attempt_path = args.attempts / task
    with _directory(attempt_path, private=True, at=attempts) as attempt_fd:
        if checkpoint is not None:
            checkpoint()
        if remaining is None:
            _clone(args.seed, attempt_fd, profile)
        else:
            _clone(args.seed, attempt_fd, profile, remaining=remaining)
        if checkpoint is not None:
            checkpoint()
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
                check_request(conn, db_identity)
                check_paths()

            check_paths()
            if checkpoint is not None:
                checkpoint()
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


def _consume(
    args,
    *,
    expected_request=None,
    expected_paths=None,
    checkpoint=None,
    remaining=None,
    _check_profile: Callable[[os.stat_result], None] | None = None,
) -> dict:
    uri = args.db.as_uri() + "?mode=ro"
    with (
        _directory(args.attempts, private=True) as attempts,
        open_bound_db(args.db, lambda: sqlite3.connect(uri, uri=True)) as (conn, pin),
        queue._private_path(args.queue, directory=True) as directory,
    ):

        def check_expected_paths(queue_id):
            if expected_paths is not None:
                expected_queue_id, attempts_id = expected_paths
                if not queue._same_request(
                    queue_id, expected_queue_id
                ) or not queue._same_request(
                    queue._queue_identity(args.attempts, attempts), attempts_id
                ):
                    raise _Refused("intake queue or attempts identity changed")

        flags = fcntl.LOCK_SH
        if checkpoint is not None:
            checkpoint()
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(directory, flags)
        except BlockingIOError:
            if checkpoint is None:
                raise
            raise _Refused("approved intake queue is busy") from None
        queue_id = queue._queue_identity(args.queue, directory)
        check_expected_paths(queue_id)
        profiles = queue._profiles(
            args.profiles,
            **(
                {"_check_profile": _check_profile} if _check_profile is not None else {}
            ),
        )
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
            args,
            directory,
            attempts,
            conn,
            pin,
            db_identity,
            profiles,
            queue_id=queue_id,
            expected_request=expected_request,
            checkpoint=checkpoint,
        )
        # Retain pathname continuity, but drop the read transaction before
        # native intake opens its own writer connection.
        conn.rollback()
        exact = expected_request is not None or expected_paths is not None
        if not exact:
            fcntl.flock(directory, fcntl.LOCK_UN)
        if selected is None:
            pin.check(args.db)
            return {"task_id": None, "status": "idle"}
        task, request, todo_hold = selected

        def check_request(conn, db_identity):
            # Exact enrollment retains the shared queue lock. Ordinary intake
            # rechecks the pinned queue without taking a lock in the DB writer.
            if queue._queue_identity(args.queue, directory) != queue_id:
                raise _Refused("intake queue identity changed")
            check_expected_paths(queue_id)
            queue._exact_saved_request(directory, request, required=True)
            queue._pending_preflight(
                conn,
                db_identity,
                profiles,
                task,
                request,
                queue_id=queue_id,
                require_todo_hold=todo_hold,
            )
            if checkpoint is not None:
                checkpoint()

        try:
            return _enroll(
                args,
                attempts,
                task,
                profile,
                pin,
                check_request=check_request,
                **({"checkpoint": checkpoint} if checkpoint is not None else {}),
                **({"remaining": remaining} if remaining is not None else {}),
            )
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
