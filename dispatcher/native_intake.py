"""Provision and enroll one explicitly selected native job; never publish it."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, suppress
from pathlib import Path
from uuid import uuid4

from . import native_intake_systemd as systemd
from . import native_lane as lane

_REQUEST = "request.json"
_KEEPER = "keeper.json"
_INIT = "init-start.json"
_STATE = "state"
_UNIT = re.compile(r"zerofactory-native-intake-[0-9a-f]{32}\.service")


def _location(path: Path, kind) -> list:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise lane.LaneRefused(
            f"native intake requires an absolute path without symlinks: {path}"
        )
    info = path.lstat()
    if not kind(info.st_mode):
        raise lane.LaneRefused(
            f"native intake path is not the required file type: {path}"
        )
    return [str(path), info.st_dev, info.st_ino]


def _read(directory: int, name: str) -> dict | None:
    with suppress(FileNotFoundError):
        return lane._pins._read_owner(directory, name)
    return None


def _save(directory: int, name: str, record: dict) -> None:
    lane._pins._check_owner(directory, record, reserve=True, fresh=True, name=name)


def _check_paths(args, request, job_fd):
    for name, check in (
        ("db", stat.S_ISREG),
        ("workspace", stat.S_ISDIR),
        ("job_dir", stat.S_ISDIR),
    ):
        if _location(getattr(args, name), check) != request[name]:
            raise lane.LaneRefused(f"native intake {name} identity changed")
    if list(lane._pins._identity(os.fstat(job_fd))) != request["job_dir"][1:]:
        raise lane.LaneRefused("native intake job directory identity changed")


def _clean_checkout(workspace: Path) -> None:
    git_dir = workspace / ".git"
    if any(
        lane._exists(git_dir / name)
        for name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-apply",
            "rebase-merge",
            "sequencer",
            "BISECT_START",
        )
    ):
        raise lane.LaneRefused("native intake checkout has an unfinished Git operation")
    if lane._exists(git_dir / "info" / "grafts"):
        raise lane.LaneRefused("native intake checkout must not have Git grafts")

    command = [
        "/usr/bin/git",
        f"--git-dir={git_dir}",
        f"--work-tree={workspace}",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.ignoreStat=false",
    ]
    env = dict(
        lane._ENV,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
    )

    def git(*argv, allowed=(0,)):
        result = subprocess.run(
            [*command, *argv],
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
        if result.returncode not in allowed or result.stderr:
            raise lane.LaneRefused(
                f"could not verify native intake checkout with Git {argv[0]}"
            )
        return result

    # Status may execute clean/process filters from repository config, including
    # config includes. Do not invoke any of them on the host.
    filters = git(
        "config",
        "--includes",
        "--get-regexp",
        r"^filter\..*\.(clean|process)$",
        allowed=(0, 1),
    )
    if filters.returncode == 0:
        raise lane.LaneRefused(
            "native intake checkout config defines executable Git filters"
        )
    git("rev-parse", "--verify", "HEAD^{commit}")
    tracked = git("ls-files", "-v", "--stage", "-z").stdout.split(b"\0")
    for entry in tracked[:-1]:
        metadata, _, path = entry.partition(b"\t")
        if not metadata.startswith(b"H "):
            raise lane.LaneRefused(
                "native intake cannot verify hidden or unmerged Git index entries"
            )
        if metadata.startswith(b"H 160000 "):
            submodule = workspace / os.fsdecode(path)
            # Do not let Git status recurse into another repository's config.
            if submodule.is_symlink() or (
                submodule.exists() and any(submodule.iterdir())
            ):
                raise lane.LaneRefused(
                    "native intake requires unpopulated Git submodules"
                )
    if git(
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored=traditional",
        "--ignore-submodules=none",
    ).stdout:
        raise lane.LaneRefused("native intake requires a clean Git checkout")


def _preflight(conn, args, roots, locations, *, expected_repo=None):
    if lane.native_owned(conn.cursor(), args.task):
        raise lane.LaneRefused("task is already enrolled in the native lane")
    task, _ = lane._enrollment_task(conn, args.task, intake=True)
    repo = lane._intake_repo(conn, task)
    if expected_repo is not None and expected_repo != repo:
        raise lane.LaneRefused("native intake task repository binding changed")
    if any(lane.native_workspace_conflicts(conn.cursor(), path) for path in locations):
        raise lane.LaneRefused("native intake overlaps an existing native job")
    lane._ordinary_workspace(args.workspace)
    lane._legacy_checkouts(task, lane._board_repos(conn), roots, locations)
    _clean_checkout(args.workspace)
    return repo


def _state_identity(state: Path, state_fd: int) -> dict:
    location = _location(state, stat.S_ISDIR)
    if list(lane._pins._identity(os.fstat(state_fd))) != location[1:]:
        raise lane.LaneRefused("native intake state directory identity changed")
    return {"state": location}


def _broker(args, cgroup, action, lock):
    try:
        return lane._ticket(
            args.workspace, args.state, cgroup, action, intake_lock=lock
        )
    except subprocess.SubprocessError as error:
        if action == "init":
            message = "native broker initialization did not complete"
        else:
            message = "native broker status could not authenticate the existing initialization"
        raise lane.LaneRefused(message) from error


def _existing(conn, args, cgroup, state_fd, lock, repo):
    def bound_job():
        job = lane._job(conn, args.task)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (args.task,)).fetchone()
        if (
            row is None
            or job["board_slug"] != repo["board_slug"]
            or lane._intake_repo(conn, row) != repo
            or tuple(job[key] for key in ("workspace", "state", "cgroup"))
            != tuple(map(str, (args.workspace, args.state, cgroup)))
            or json.loads(job["builder_argv"]) != args.builder_argv
            or json.loads(job["check_argv"]) != args.check_argv
        ):
            raise lane.LaneRefused(
                "existing native job does not match the intake request"
            )
        return job

    job = bound_job()
    lane._verify_job_owner(state_fd, args.db, job)
    incarnation, _, _ = _broker(args, cgroup, "status", lock)
    current = bound_job()
    if incarnation != job["incarnation"] or incarnation != current["incarnation"]:
        raise lane.LaneRefused("existing native job broker incarnation changed")
    return {"task_id": args.task, "phase": current["phase"]}


def _intake_locked(conn, args, request, roots, job_fd, lock):
    locations = args.workspace, args.job_dir
    saved = _read(job_fd, _REQUEST)
    if saved is None:
        if set(os.listdir(job_fd)) != {lane._LOCK}:
            raise lane.LaneRefused(
                "native intake requires an empty job directory for a new request"
            )
        request["repo"] = _preflight(conn, args, roots, locations)
        unit = f"zerofactory-native-intake-{uuid4().hex}.service"
        request["unit"] = unit
        _check_paths(args, request, job_fd)
        _save(job_fd, _REQUEST, request)
    else:
        unit, repo = saved.get("unit"), saved.get("repo")
        if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
            raise lane.LaneRefused("invalid native intake unit identity")
        if not isinstance(repo, dict) or not isinstance(repo.get("board_slug"), str):
            raise lane.LaneRefused("invalid native intake task repository binding")
        request.update(unit=unit, repo=repo)
        if saved != request:
            raise lane.LaneRefused(
                "native intake request, path identities, or boot changed"
            )
        os.fsync(job_fd)

    keeper = _read(job_fd, _KEEPER)
    if keeper is None:
        if set(os.listdir(job_fd)) != {lane._LOCK, _REQUEST}:
            raise lane.LaneRefused("native intake has state but no keeper binding")
        if saved is not None:
            _preflight(conn, args, roots, locations, expected_repo=request["repo"])
        keeper = systemd.provision(unit, start=saved is None)
        _save(job_fd, _KEEPER, keeper)
    systemd.verify(unit, keeper)
    cgroup = Path(keeper["cgroup"])
    locations = (*locations, cgroup)
    lane._enrollment_paths(args.db, locations)
    if any(lane._overlap(cgroup, path) for path in locations[:-1]):
        raise lane.LaneRefused("native intake cgroup overlaps a request path")
    _check_paths(args, request, job_fd)

    init = _read(job_fd, _INIT)
    enrolled = lane.native_owned(conn.cursor(), args.task)
    if not enrolled:
        _preflight(conn, args, roots, locations, expected_repo=request["repo"])
    if init is None:
        if enrolled:
            raise lane.LaneRefused(
                "existing native job has no intake initialization binding"
            )
        with suppress(FileExistsError):
            os.mkdir(_STATE, mode=0o700, dir_fd=job_fd)
        os.fsync(job_fd)

    with lane._state_dir(_STATE, at=job_fd) as state_fd:
        state = _state_identity(args.state, state_fd)
        if init is None:
            if os.listdir(state_fd):
                raise lane.LaneRefused(
                    "native intake found nonempty state without an initialization binding"
                )
            systemd.verify(unit, keeper)
            _save(job_fd, _INIT, state)
            action = "init"
        elif init != state:
            raise lane.LaneRefused("native intake state directory identity changed")
        else:
            os.fsync(job_fd)
            action = "status"
        if enrolled:
            result = _existing(conn, args, cgroup, state_fd, lock, request["repo"])
        else:
            incarnation, generation, phase = _broker(args, cgroup, action, lock)
            if (generation, phase) != (1, "ready"):
                raise lane.LaneRefused(
                    "native intake requires an exact ready generation-1 pipeline"
                )
        systemd.verify(unit, keeper)
        _check_paths(args, request, job_fd)
        if _state_identity(args.state, state_fd) != state:
            raise lane.LaneRefused("native intake state directory identity changed")
        if not enrolled:
            args.cgroup = cgroup
            result = lane._enroll(
                conn,
                args.db,
                args,
                intake_lock=lock,
                expected_incarnation=incarnation,
                intake_repo=request["repo"],
            )
    return {**result, "unit": unit}


def _intake(args: argparse.Namespace) -> dict:
    request = {
        "version": 1,
        "boot": systemd.boot_id(),
        "task": args.task,
        "db": _location(args.db, stat.S_ISREG),
        "workspace": _location(args.workspace, stat.S_ISDIR),
        "job_dir": _location(args.job_dir, stat.S_ISDIR),
        "builder_argv": args.builder_argv,
        "check_argv": args.check_argv,
    }
    roots = lane._enrollment_paths(args.db, (args.workspace, args.job_dir))
    if (
        lane._overlap(args.workspace, args.job_dir)
        or request["workspace"][1:] == request["job_dir"][1:]
    ):
        raise lane.LaneRefused(
            "native intake workspace and job directory must be separate"
        )
    args.state = args.job_dir / _STATE
    with lane._state_dir(args.job_dir) as job_fd, lane._runner_lock(job_fd) as lock:
        if lock is None:
            raise lane.LaneRefused("native intake job directory is already in use")
        _check_paths(args, request, job_fd)
        with closing(lane._connect(args.db)) as conn:
            _check_paths(args, request, job_fd)
            return _intake_locked(conn, args, request, roots, job_fd, lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("db", "workspace", "job-dir"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    for name in ("builder", "check"):
        parser.add_argument(
            f"--{name}-argv",
            required=True,
            type=lane._argv,
            help="trusted sandbox argv as JSON; do not include secrets",
        )
    parser.add_argument("--task", required=True)
    args = parser.parse_args(argv)
    if not args.task or "\0" in args.task:
        parser.error("--task requires a nonempty task identifier")
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise lane.LaneRefused("native intake requires an unprivileged Linux user")
        print(json.dumps(_intake(args)))
        return 0
    except subprocess.SubprocessError as error:
        print(
            f"native_intake: host operation did not complete: {error}", file=sys.stderr
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"native_intake: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
