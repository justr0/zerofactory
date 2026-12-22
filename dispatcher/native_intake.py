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
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from . import native_intake_systemd as systemd
from . import native_lane as lane

_REQUEST = "request.json"
_KEEPER = "keeper.json"
_INIT = "init-start.json"
_STATE = "state"
_RELEASE = "release-start.json"
_UNIT = re.compile(r"zerofactory-native-intake-([0-9a-f]{32})\.service")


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


def _check_checkout(
    workspace: Path, origin: str, *, clean=True, expected_base=None
) -> None:
    git_dir = workspace / ".git"
    if clean and any(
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
    if clean and lane._exists(git_dir / "info" / "grafts"):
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
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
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
            if argv[0] == "remote":
                raise lane.LaneRefused("could not verify native intake origin")
            raise lane.LaneRefused(
                f"could not verify native intake checkout with Git {argv[0]}"
            )
        return result

    promisor = git(
        "config",
        "--includes",
        "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$",
        allowed=(0, 1),
    )
    if promisor.returncode == 0:
        raise lane.LaneRefused("native intake does not allow promisor checkouts")
    with suppress(FileNotFoundError), os.scandir(git_dir / "objects" / "pack") as packs:
        if any(entry.name.endswith(".promisor") for entry in packs):
            raise lane.LaneRefused("native intake does not allow promisor packs")

    # Compare the effective URL after Git's own include and insteadOf rules;
    # no provider-specific parsing and no remote access.
    target = os.fsencode(origin)
    if (
        not target
        or b"\n" in target
        or b"\r" in target
        or any(
            git("remote", "get-url", "--all", *options, "origin").stdout
            != target + b"\n"
            for options in ((), ("--push",))
        )
    ):
        raise lane.LaneRefused(
            "native intake origin must exactly match the linked repository"
        )
    if expected_base is not None and (
        git("rev-parse", "--verify", "HEAD^{commit}").stdout
        != os.fsencode(expected_base) + b"\n"
    ):
        raise lane.LaneRefused(
            "native intake checkout HEAD does not match the requested base"
        )
    if not clean:
        return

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
    if expected_base is None:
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


def _state_identity(state: Path, state_fd: int) -> dict:
    location = _location(state, stat.S_ISDIR)
    if list(lane._pins._identity(os.fstat(state_fd))) != location[1:]:
        raise lane.LaneRefused("native intake state directory identity changed")
    return {"state": location}


@contextmanager
def _pin_db(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise lane.LaneRefused(
                "native intake database must be a singly linked regular file"
            )
        if _location(path, stat.S_ISREG)[1:] != [info.st_dev, info.st_ino]:
            raise lane.LaneRefused("native intake database identity changed")
        yield fd
    finally:
        os.close(fd)


def _regular_fds() -> dict[int, os.stat_result]:
    regular = {}
    with os.scandir("/proc/self/fd") as entries:
        for entry in entries:
            fd = int(entry.name)
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                regular[fd] = info
    return regular


@contextmanager
def _open_intake_db(path: Path, pinned_fd: int):
    # This is the single-threaded Linux CLI. Between inventories only the
    # SQLite connection is opened. A recycled or ambiguous fd is not proof.
    before = _regular_fds()
    with closing(lane._connect(path)) as conn:
        after = _regular_fds()
        new = after.keys() - before.keys()
        if len(new) != 1 or any(
            fd not in after or not os.path.samestat(info, after[fd])
            for fd, info in before.items()
        ):
            raise lane.LaneRefused(
                "could not identify the native intake SQLite descriptor"
            )
        (sqlite_fd,) = new
        # The connection itself keeps this descriptor open; do not duplicate
        # and close a SQLite fd, which could release its POSIX file locks.
        lane._verify_intake_db(conn, path, pinned_fd, sqlite_fd)
        yield conn, sqlite_fd


def _check_workspace_access(workspace: Path) -> None:
    if workspace.lstat().st_uid != os.geteuid():
        raise lane.LaneRefused("the checkout must be owned by the invoking user")
    if not os.access(workspace, os.R_OK | os.W_OK | os.X_OK):
        raise lane.LaneRefused(
            "the checkout must be readable and writable by the invoking user"
        )


def _separate_checkout(workspace: Path, job: Path, job_fd: int) -> None:
    workspace_id = lane._pins._directory_identity(workspace)
    job_id = lane._pins._identity(os.fstat(job_fd))
    if (
        lane._overlap(workspace, job)
        or workspace_id == job_id
        or lane._pins._lineage_overlaps(job, job_fd, {workspace_id})
        or lane._pins._lineage_overlaps(workspace, None, {job_id})
    ):
        raise lane.LaneRefused(
            "native intake workspace and job directory must be separate"
        )


def _task_creation(conn, task):
    events = conn.execute(
        "SELECT id FROM task_activity WHERE task_id = ? AND action = 'create' LIMIT 2",
        (task["id"],),
    ).fetchall()
    if len(events) != 1:
        raise lane.LaneRefused("native intake requires a unique task creation event")
    if type(task["created_at"]) is not int:
        raise lane.LaneRefused("invalid native intake task creation timestamp")
    return {"created_at": task["created_at"], "event_id": events[0]["id"]}


class _Intake:
    def __init__(
        self,
        args,
        conn,
        db_fd,
        sqlite_fd,
        job_fd,
        request,
        roots,
        *,
        queue_guard,
        expected_base,
    ):
        self.args, self.conn = args, conn
        self.job_fd, self.db_fd, self.sqlite_fd = job_fd, db_fd, sqlite_fd
        self.request, self.roots = request, roots
        self.locations = args.workspace, args.job_dir
        self.queue_guard, self.expected_base = queue_guard, expected_base

    def check_queue(self):
        if self.queue_guard is not None:
            lane._verify_intake_db(self.conn, self.args.db, self.db_fd, self.sqlite_fd)
            self.queue_guard(self.conn, self.request["db"])

    def check_paths(self):
        lane._verify_intake_db(self.conn, self.args.db, self.db_fd, self.sqlite_fd)
        _check_paths(self.args, self.request, self.job_fd)
        _separate_checkout(*self.locations, self.job_fd)

    def row(self, *, required=True):
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (self.args.task,)
        ).fetchone()
        if required and row is None:
            raise lane.LaneRefused("native intake requires an existing task")
        return row

    def check_task_creation(self, task):
        creation = _task_creation(self.conn, task)
        if self.request["task_creation"] != creation:
            raise lane.LaneRefused("native intake task creation identity changed")
        return creation

    def require_lifecycle_schema(self):
        if not all(
            lane._has_table(self.conn.cursor(), table)
            for table in ("native_jobs", "native_retired_jobs")
        ):
            raise lane.LaneRefused("native intake requires migrations 0003 and 0004")

    def preflight(self, locations):
        self.check_queue()
        self.require_lifecycle_schema()
        if lane.native_owned(self.conn.cursor(), self.args.task):
            raise lane.LaneRefused("task is already enrolled in the native lane")
        self.check_overlaps(locations)
        task, _ = lane._enrollment_task(self.conn, self.args.task, intake=True)
        creation = (
            self.check_task_creation(task)
            if "task_creation" in self.request
            else _task_creation(self.conn, task)
        )
        repo = lane._intake_repo(self.conn, task)
        if self.request.get("repo", repo) != repo:
            raise lane.LaneRefused("native intake task repository binding changed")
        _check_workspace_access(self.args.workspace)
        lane._ordinary_workspace(self.args.workspace)
        _check_checkout(
            self.args.workspace, repo["git_url"], expected_base=self.expected_base
        )
        lane._legacy_checkouts(
            task, lane._board_repos(self.conn), self.roots, locations
        )
        return repo, creation

    def check_overlaps(self, locations, *, except_task=None):
        if any(
            lane._native_conflicts(self.conn.cursor(), path, except_task=except_task)
            for path in locations
        ):
            raise lane.LaneRefused("native intake overlaps an existing native job")

    def check_metadata_paths(self, locations, *, except_task=None, release=False):
        self.check_overlaps(locations, except_task=except_task)
        row = self.row(required=not release)
        boards = {row["board_slug"]} if row is not None else set()
        if release:
            # Use the original board from the matching durable pins, not just
            # the current row (which may be missing or have been replaced).
            boards.add(self.request["repo"]["board_slug"])
        repos = lane._board_repos(self.conn)
        for board in boards:
            lane._legacy_checkouts(
                {"id": self.args.task, "board_slug": board},
                repos,
                self.roots,
                locations,
                check_refs=False,
            )

    @contextmanager
    def registry(self, locations, *, initialized=False, incarnation=None):
        # Same order as enrollment: database writer, then account registry.
        # Init borrows this lock; status and finalize authenticate read-only.
        lane._pins._check_registry_separation(locations)
        with (
            lane._pins._registry(create=True) as registry,
            lane._runner_lock(registry) as lock,
        ):
            if lock is None:
                raise lane.LaneRefused("another native reservation is in progress")
            keys = ()
            if initialized:
                bound = self.args.workspace, self.args.state, self.cgroup
                key = lane._pins._workspace_key(self.args.workspace)
                broker_key = f"broker-{key}"
                try:
                    lane._verify_broker_pin(
                        registry, broker_key, bound, intake_id=self.request["intake_id"]
                    )
                except FileNotFoundError:
                    if incarnation is not None:
                        raise
                else:
                    keys = (broker_key,)
                    owner = _read(registry, key)
                    if owner is not None:
                        bound_incarnation = owner.get("incarnation")
                        if not isinstance(bound_incarnation, str) or not re.fullmatch(
                            r"[0-9a-f]{32}", bound_incarnation
                        ):
                            raise lane.LaneRefused(
                                "invalid native intake board reservation"
                            )
                        expected = lane._owner(
                            self.args.db,
                            self.args.task,
                            bound_incarnation,
                            db_fd=self.db_fd,
                        )
                        if owner != {
                            **expected,
                            "locations": list(map(str, bound)),
                        } or (
                            incarnation is not None and incarnation != bound_incarnation
                        ):
                            raise lane.LaneRefused(
                                "native intake board reservation changed"
                            )
                        keys += (key,)
            lane._pins._check_registry_overlaps(
                registry,
                locations,
                except_keys=keys,
                directory_fds={self.args.job_dir: self.job_fd},
            )
            self.check_paths()
            yield registry, lock

    def load_request(self, task_fd, lock_path):
        name = lane._intake_pin_path(lock_path).name
        saved = _read(self.job_fd, _REQUEST)
        pin = _read(task_fd, name)
        if saved is None:
            if pin is not None:
                raise lane.LaneRefused(
                    "task already has a different or incomplete intake request"
                )
            if os.listdir(self.job_fd):
                raise lane.LaneRefused(
                    "native intake requires an empty job directory for a new request"
                )
            with lane._write(self.conn):
                repo, creation = self.preflight(self.locations)
                task_dir = lock_path.parent
                self.check_metadata_paths((task_dir,))
                with self.registry((*self.locations, task_dir)) as (registry, _):
                    lane._verify_checkout_fd(lock_path, self.checkout_fd)
                    if not os.path.samestat(os.fstat(task_fd), task_dir.lstat()):
                        raise lane.LaneRefused(
                            "native intake task checkout lock directory changed"
                        )
                    # Persist the directory entry as well as the pin inside it.
                    parent = os.open(
                        task_dir.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    )
                    try:
                        os.fsync(parent)
                    finally:
                        os.close(parent)
                    systemd.require_provision_support()
                    intake_id = uuid4().hex
                    self.request.update(
                        unit=f"zerofactory-native-intake-{intake_id}.service",
                        intake_id=intake_id,
                        repo=repo,
                        task_creation=creation,
                    )
                    # The per-task pin is first. Either incomplete half of the
                    # two-directory commit permanently prevents reprovisioning.
                    self.check_paths()
                    _save(task_fd, name, self.request)
                    self.check_paths()
                    _save(self.job_fd, _REQUEST, self.request)
                    return self.load_keeper(release=False, registry=registry)

        if self.queue_guard is not None:
            raise lane.LaneRefused(
                "queued native intake cannot resume an existing request"
            )
        self.accept_request(saved, pin)
        return self.load_keeper(release=False)

    def accept_request(self, saved, pin):
        mismatch = "native intake request, path identities, or boot changed"
        if (
            saved is None
            or pin != saved
            or saved.get("version") != self.request["version"]
        ):
            raise lane.LaneRefused(mismatch)
        unit, repo = saved.get("unit"), saved.get("repo")
        match = _UNIT.fullmatch(unit) if isinstance(unit, str) else None
        if match is None or saved.get("intake_id") != match[1]:
            raise lane.LaneRefused("invalid native intake unit identity")
        if not isinstance(repo, dict) or not isinstance(repo.get("board_slug"), str):
            raise lane.LaneRefused("invalid native intake task repository binding")
        creation = saved.get("task_creation")
        if (
            not isinstance(creation, dict)
            or creation.keys() != {"created_at", "event_id"}
            or any(type(value) is not int for value in creation.values())
        ):
            raise lane.LaneRefused("invalid native intake task creation identity")
        self.request.update(
            unit=unit, intake_id=match[1], repo=repo, task_creation=creation
        )
        if saved != self.request:
            raise lane.LaneRefused(mismatch)

    def broker(self, action, state_fd, ticket=(), *, registry_lock=None):
        try:
            return lane._ticket(
                self.args.workspace,
                self.args.state,
                self.cgroup,
                action,
                ticket,
                intake_lock=self.job_fd,
                checkout_lock=self.checkout_fd,
                state_lock=state_fd,
                registry_lock=registry_lock,
                intake_id=self.request["intake_id"] if action == "init" else None,
            )
        except subprocess.SubprocessError as error:
            message = {
                "init": "native broker initialization did not complete",
                "status": "native broker status could not authenticate the existing initialization",
                "finalize": "native broker could not confirm the exact finalized pipeline",
            }[action]
            raise lane.LaneRefused(message) from error

    def bound_job(self, job):
        args = self.args
        repo = self.request["repo"]
        if (
            job["board_slug"] != repo["board_slug"]
            or tuple(job[key] for key in ("workspace", "state", "cgroup"))
            != tuple(map(str, (args.workspace, args.state, self.cgroup)))
            or json.loads(job["builder_argv"]) != args.builder_argv
            or json.loads(job["check_argv"]) != args.check_argv
        ):
            raise lane.LaneRefused(
                "existing native job does not match the intake request"
            )
        return job

    def verify_keeper(self):
        job_dir, *identity = self.request["job_dir"]
        if (
            self.keeper.get("job_dir") != job_dir
            or self.keeper.get("job_dir_inode") != identity
        ):
            raise lane.LaneRefused(
                "native intake keeper job directory identity changed"
            )
        systemd.verify(self.request["unit"], self.keeper)
        cgroup = Path(self.keeper["cgroup"])
        _location(cgroup, stat.S_ISDIR)
        lane._enrollment_paths(self.args.db, (*self.locations, cgroup))
        if any(lane._overlap(cgroup, path) for path in self.locations):
            raise lane.LaneRefused("native intake cgroup overlaps a request path")
        self.check_paths()
        self.cgroup = cgroup
        return (*self.locations, cgroup)

    def lock_recorded_checkout(self, stack, lock_path):
        import fcntl

        # No new lock entries are needed to release a recorded keeper. Open
        # only the existing lock so neither an absent row nor an unverified
        # job-directory request can authorize writes to a checkout path.
        try:
            task_fd = stack.enter_context(lane._state_dir(lock_path.parent))
            fd = os.open(
                lock_path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=task_fd,
            )
        except FileNotFoundError as error:
            raise lane.LaneRefused(
                "native intake release requires an exact recorded request"
            ) from error
        stack.callback(os.close, fd)
        lane._verify_checkout_fd(lock_path, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise lane.LaneRefused("task checkout is already in use") from error
        self.checkout_fd = fd
        self.accept_request(
            _read(self.job_fd, _REQUEST),
            _read(task_fd, lane._intake_pin_path(lock_path).name),
        )

    def run(self, stack, *, release):
        from .worktree import _checkout_file_lock, _task_checkout_lock_path

        args = self.args
        lock_path = _task_checkout_lock_path(self.conn, args.db, args.task)
        task_dir = lock_path.parent
        lane._enrollment_paths(args.db, (task_dir,))
        if any(lane._overlap(task_dir, path) for path in self.locations):
            raise lane.LaneRefused("native intake paths overlap the task checkout lock")
        if release:
            self.require_lifecycle_schema()
            self.lock_recorded_checkout(stack, lock_path)
            return self.release(self.load_keeper(release=True), stack, lock_path)
        with lane._write(self.conn):
            self.check_queue()
            self.require_lifecycle_schema()
            self.check_metadata_paths((task_dir,))
            with self.registry((task_dir,)):
                self.checkout_fd = stack.enter_context(_checkout_file_lock(lock_path))
                if self.checkout_fd is None:
                    raise lane.LaneRefused("task checkout is already in use")
                lane._verify_checkout_fd(lock_path, self.checkout_fd)
                task_fd = stack.enter_context(lane._state_dir(task_dir))
        return self.enroll(self.load_request(task_fd, lock_path), stack)

    def load_keeper(self, *, release, registry=None):
        entries = set(os.listdir(self.job_fd))
        if entries - {
            _REQUEST,
            _KEEPER,
            systemd.LAUNCH_RECEIPT,
            _INIT,
            _STATE,
            _RELEASE,
        }:
            raise lane.LaneRefused(
                "native intake job directory contains unexplained state"
            )
        if not release and _RELEASE in entries:
            raise lane.LaneRefused("native intake keeper release was requested")
        self.keeper = _read(self.job_fd, _KEEPER)
        if self.keeper is not None:
            return self.verify_keeper()
        if registry is None:
            raise lane.LaneRefused("native intake has no recorded keeper binding")

        # The caller still holds the writer and registry locks that authorized
        # the fresh request. A busy registry cannot strand its recorded pin.
        self.preflight(self.locations)
        self.check_paths()
        self.keeper = systemd.provision(
            self.request["unit"], self.args.job_dir, job_fd=self.job_fd
        )
        locations = self.verify_keeper()
        self.check_metadata_paths(locations)
        lane._pins._check_registry_overlaps(registry, (self.cgroup,))
        self.check_paths()
        _save(self.job_fd, _KEEPER, self.keeper)
        return locations

    def enroll(self, locations, stack):
        args, conn = self.args, self.conn
        init = _read(self.job_fd, _INIT)
        enrolled = lane.native_owned(conn.cursor(), args.task)
        if init is None:
            if enrolled:
                raise lane.LaneRefused(
                    "existing native job has no intake initialization binding"
                )
            with lane._write(conn):
                self.preflight(locations)
                with self.registry(locations) as (_, lock):
                    with suppress(FileExistsError):
                        os.mkdir(_STATE, mode=0o700, dir_fd=self.job_fd)
                    state_fd = stack.enter_context(
                        lane._state_dir(_STATE, at=self.job_fd)
                    )
                    state = _state_identity(args.state, state_fd)
                    if os.listdir(state_fd):
                        raise lane.LaneRefused(
                            "native intake found nonempty state without an initialization binding"
                        )
                    self.verify_keeper()
                    _check_workspace_access(args.workspace)
                    _save(self.job_fd, _INIT, state)
                    incarnation, generation, phase = self.broker(
                        "init", state_fd, registry_lock=lock
                    )
        else:
            state_fd = stack.enter_context(lane._state_dir(_STATE, at=self.job_fd))
            state = _state_identity(args.state, state_fd)
            if init != state:
                raise lane.LaneRefused("native intake state directory identity changed")
            with lane._write(conn):
                job = self.bound_job(lane._job(conn, args.task)) if enrolled else None
                if job is not None:
                    row = self.row()
                    self.check_task_creation(row)
                    if lane._intake_repo(conn, row) != self.request["repo"]:
                        raise lane.LaneRefused(
                            "native intake task repository binding changed"
                        )
                    lane._verify_job_owner(state_fd, args.db, job, db_fd=self.db_fd)
                    self.check_metadata_paths(locations, except_task=args.task)
                else:
                    self.preflight(locations)
                with self.registry(
                    locations,
                    initialized=True,
                    incarnation=job["incarnation"] if job is not None else None,
                ):
                    if _state_identity(args.state, state_fd) != state:
                        raise lane.LaneRefused(
                            "native intake state directory identity changed"
                        )
                    incarnation, generation, phase = self.broker("status", state_fd)

        def check_state(fd):
            self.verify_keeper()
            if _state_identity(args.state, fd) != state:
                raise lane.LaneRefused("native intake state directory identity changed")

        check_state(state_fd)
        if enrolled:
            with lane._write(conn):
                self.check_task_creation(self.row())
                current = self.bound_job(lane._job(conn, args.task))
                if (
                    incarnation != job["incarnation"]
                    or incarnation != current["incarnation"]
                ):
                    raise lane.LaneRefused(
                        "existing native job broker incarnation changed"
                    )
                result = {"task_id": args.task, "phase": current["phase"]}
        else:
            if (generation, phase) != (1, "ready"):
                raise lane.LaneRefused(
                    "native intake requires an exact ready generation-1 pipeline"
                )
            with lane._write(conn):
                self.check_metadata_paths(locations)
                with self.registry(
                    locations, initialized=True, incarnation=incarnation
                ):
                    check_state(state_fd)
                    runner = stack.enter_context(lane._runner_lock(state_fd))
                    if runner is None:
                        raise lane.LaneRefused("native pipeline is already in use")
            args.cgroup = self.cgroup

            def check_enrollment(fd):
                check_state(fd)
                self.check_queue()
                _check_checkout(
                    args.workspace,
                    self.request["repo"]["git_url"],
                    clean=self.expected_base is not None,
                    expected_base=self.expected_base,
                )
                self.check_task_creation(self.row())

            result = lane._enroll(
                conn,
                args.db,
                args,
                intake_lock=self.job_fd,
                checkout_fd=self.checkout_fd,
                runner_fd=runner,
                expected_incarnation=incarnation,
                intake_repo=self.request["repo"],
                intake_id=self.request["intake_id"],
                db_fds=(self.db_fd, self.sqlite_fd),
                intake_check=check_enrollment,
            )
        return {**result, "unit": self.request["unit"]}

    def archived_job(self):
        return self.conn.execute(
            "SELECT * FROM native_retired_jobs WHERE task_id = ?", (self.args.task,)
        ).fetchone()

    def require_uninitialized(self):
        if _INIT in os.listdir(self.job_fd):
            raise lane.LaneRefused(
                "cannot release an initialized keeper without retirement"
            )
        try:
            with lane._state_dir(_STATE, at=self.job_fd) as fd:
                _state_identity(self.args.state, fd)
                if os.listdir(fd):
                    raise lane.LaneRefused(
                        "cannot release keeper with unexplained state"
                    )
        except FileNotFoundError:
            if _STATE in os.listdir(self.job_fd):
                raise

    def release(self, locations, stack, lock_path):
        args, conn = self.args, self.conn
        unit = self.request["unit"]
        marker = {"request": self.request, "keeper": self.keeper, "retired": None}
        with lane._write(conn):
            if lane.native_owned(conn.cursor(), args.task):
                raise lane.LaneRefused(
                    "cannot release the keeper of an active native job"
                )
            archive = self.archived_job()
            incarnation = None
            if archive is None:
                self.require_uninitialized()
            else:
                job = self.bound_job(archive)
                incarnation = job["incarnation"]
                receipt = incarnation, job["broker_number"], job["broker_phase"]
                if (
                    not job["drained"]
                    or job["reason"] == "cancel_pending"
                    or lane._DRAINED_PHASES.get(receipt[1:]) != job["phase"]
                ):
                    raise lane.LaneRefused(
                        "retired job does not identify a drained native pipeline"
                    )
                marker["retired"] = list(receipt)
                state_fd = stack.enter_context(lane._state_dir(_STATE, at=self.job_fd))
                init = _read(self.job_fd, _INIT)
                if init != _state_identity(args.state, state_fd):
                    raise lane.LaneRefused(
                        "native intake state directory identity changed"
                    )
                lane._verify_job_owner(state_fd, args.db, job, db_fd=self.db_fd)

            started = _read(self.job_fd, _RELEASE)
            if started is not None and started != marker:
                raise lane.LaneRefused("native keeper release binding changed")

            candidates = (*locations, lock_path.parent)
            self.check_metadata_paths(
                candidates, except_task=args.task if archive else None, release=True
            )
            with self.registry(
                candidates, initialized=archive is not None, incarnation=incarnation
            ):
                if archive:
                    # An authenticated archival row is only written after finalization.
                    # Confirm the exact drain/finalization using the broker under our
                    # checkout and directory fences; do not alter any DB rows.
                    if self.broker("status", state_fd) != receipt:
                        raise lane.LaneRefused("retired job broker receipt changed")
                    if self.broker("finalize", state_fd, receipt[:2]) != receipt:
                        raise lane.LaneRefused(
                            "retired job could not authenticate exact finalization"
                        )
                    if init != _state_identity(args.state, state_fd):
                        raise lane.LaneRefused(
                            "native intake state directory identity changed"
                        )
                else:
                    self.require_uninitialized()
                self.verify_keeper()
                lane._verify_checkout_fd(lock_path, self.checkout_fd)
                if started is None:
                    _save(self.job_fd, _RELEASE, marker)
                # The intent fences future intake even if termination succeeds
                # but this process never observes the exact keeper exit.
                systemd.release(unit, self.keeper)
        return {"task_id": args.task, "phase": "released", "unit": unit}


def _intake(args: argparse.Namespace, *, queue_guard=None, expected_base=None) -> dict:
    import fcntl

    release = getattr(args, "release", False)
    if (queue_guard is None) != (expected_base is None) or (
        queue_guard is not None and release
    ):
        raise lane.LaneRefused(
            "queued native intake requires a guard and an expected base without release"
        )

    request = {
        "version": 3,
        "boot": systemd.boot_id(),
        "task": args.task,
        "db": _location(args.db, stat.S_ISREG),
        "workspace": _location(args.workspace, stat.S_ISDIR),
        "job_dir": _location(args.job_dir, stat.S_ISDIR),
        "builder_argv": args.builder_argv,
        "check_argv": args.check_argv,
    }
    roots = lane._enrollment_paths(args.db, (args.workspace, args.job_dir))
    args.state = args.job_dir / _STATE
    with (
        _pin_db(args.db) as db_fd,
        lane._state_dir(args.job_dir) as job_fd,
        ExitStack() as stack,
    ):
        try:
            fcntl.flock(job_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise lane.LaneRefused(
                "native intake job directory is already in use"
            ) from error
        _check_paths(args, request, job_fd)
        _separate_checkout(args.workspace, args.job_dir, job_fd)
        if list(lane._pins._identity(os.fstat(db_fd))) != request["db"][1:]:
            raise lane.LaneRefused("native intake database identity changed")
        with _open_intake_db(args.db, db_fd) as (conn, sqlite_fd):
            operation = _Intake(
                args,
                conn,
                db_fd,
                sqlite_fd,
                job_fd,
                request,
                roots,
                queue_guard=queue_guard,
                expected_base=expected_base,
            )
            operation.check_paths()
            return operation.run(stack, release=release)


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
    parser.add_argument(
        "--release", action="store_true", help="stop the exact recorded keeper"
    )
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
