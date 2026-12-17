"""Trusted, opt-in scheduler lane for offline native build and local packaging."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent"}
_OWNER = "lane-owner.json"
_LOCK = "lane-runner.lock"
_REGISTRY_PARTS = (".local", "state", "zerofactory-native")
_DRAINED_PHASES = {
    (3, "packaged"): "packaged",
    (2, "cancelled"): "cancelled",
    (3, "cancelled"): "cancelled",
    (2, "build_failed"): "held",
    (3, "incomplete"): "held",
}


class LaneRefused(ValueError):
    pass


def _has_table(cursor: sqlite3.Cursor, name: str) -> bool:
    return (
        cursor.execute(
            "SELECT 1 FROM main.sqlite_schema WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def native_owned(cursor: sqlite3.Cursor, task_id: str) -> bool:
    try:
        return (
            cursor.execute(
                "SELECT 1 FROM main.native_jobs WHERE task_id = ?", (task_id,)
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError as error:
        if str(error) != "no such table: main.native_jobs":
            raise
        return False


def native_phases(cursor: sqlite3.Cursor, task_ids: tuple[str, ...]) -> dict[str, str]:
    phases: dict[str, str] = {}
    for start in range(0, len(task_ids), 500):
        batch = task_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        try:
            phases.update(
                cursor.execute(
                    f"SELECT task_id, phase FROM main.native_jobs WHERE task_id IN ({placeholders})",
                    batch,
                )
            )
        except sqlite3.OperationalError as error:
            if str(error) != "no such table: main.native_jobs":
                raise
            return {}
    return phases


def native_workspace_conflicts(cursor: sqlite3.Cursor, path: Path) -> bool:
    """Reject provisioning that touches any active or retired native binding."""
    path = path.resolve()
    return any(
        _overlap(path, Path(bound))
        for table in ("native_jobs", "native_retired_jobs")
        if _has_table(cursor, table)
        for row in cursor.execute(f"SELECT workspace, state, cgroup FROM main.{table}")
        for bound in row
    )


@contextmanager
def _write(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        yield


def _spawn_args(module: str) -> list[str]:
    return [sys.executable, "-B", "-E", "-s", "-m", module]


def _managed_root() -> Path:
    if __package__ == "dispatcher":
        from paths import get_workspaces_root
    else:
        from ..paths import get_workspaces_root
    return get_workspaces_root().resolve()


def _overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def tick_native_lane(conn: sqlite3.Connection, db_path: Path) -> int:
    """Reserve one job, then start a detached runner outside the DB transaction."""
    if (
        os.environ.get("ZEROFACTORY_NATIVE_DISPATCH") != "1"
        or sys.platform != "linux"
        or os.geteuid() == 0
    ):
        return 0
    if not _has_table(conn.cursor(), "native_jobs"):
        return 0
    with _write(conn):
        job = conn.execute(
            "SELECT task_id, phase, workspace, state, cgroup FROM native_jobs "
            "WHERE phase IN ('starting', 'running') LIMIT 1"
        ).fetchone()
        if job is None:
            job = conn.execute(
                "SELECT task_id, phase, workspace, state, cgroup FROM native_jobs "
                "WHERE phase = 'queued' AND NOT EXISTS ("
                "SELECT 1 FROM native_jobs WHERE phase = 'held' AND drained = 0) "
                "ORDER BY created_at, task_id LIMIT 1"
            ).fetchone()
        if job is None:
            return 0
        task, phase, *locations = job
        db = db_path.resolve(strict=True)
        main_file = next(
            name
            for _, schema, name in conn.execute("PRAGMA database_list")
            if schema == "main"
        )
        if not main_file or Path(main_file).resolve() != db:
            raise LaneRefused(
                "scheduler connection does not identify the supplied native lane database"
            )
        managed = _managed_root()
        if phase != "running" and any(
            _overlap(Path(path), managed) for path in locations
        ):
            conn.execute(
                "UPDATE native_jobs SET phase = 'held', reason = 'managed_workspace_overlap' "
                "WHERE task_id = ? AND phase = ?",
                (task, phase),
            )
            return 0
        if phase == "queued":
            conn.execute(
                "UPDATE native_jobs SET phase = 'starting' WHERE task_id = ? AND phase = 'queued'",
                (task,),
            )
    try:
        subprocess.Popen(
            [
                *_spawn_args("dispatcher.native_lane"),
                "_run",
                "--db",
                str(db),
                f"--task={task}",
            ],
            cwd=_ROOT,
            env=_ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            umask=0o077,
        )
    except OSError:
        if phase != "running":
            with conn:
                conn.execute(
                    "UPDATE native_jobs SET phase = 'held', reason = 'scheduler_launch_failed' "
                    "WHERE task_id = ? AND phase = 'starting'",
                    (task,),
                )
        return 0
    return int(phase == "queued")


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _job(conn: sqlite3.Connection, task: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM native_jobs WHERE task_id = ?", (task,)
    ).fetchone()
    if row is None:
        raise LaneRefused("task is not enrolled in the native lane")
    return row


def _archived(conn: sqlite3.Connection, task: str) -> bool:
    return _has_table(conn.cursor(), "native_retired_jobs") and (
        conn.execute(
            "SELECT 1 FROM native_retired_jobs WHERE task_id = ?", (task,)
        ).fetchone()
        is not None
    )


def _ticket(workspace, state, cgroup, action, ticket=(), argv=(), *, lock=None):
    command = [
        *_spawn_args("native_pipeline"),
        "--workspace",
        str(workspace),
        "--state",
        str(state),
        "--cgroup",
        str(cgroup),
        action,
        *(str(value) for value in ticket),
    ]
    if argv:
        command.extend(("--", *argv))
    result = subprocess.run(
        command,
        cwd=_ROOT,
        env=_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=None if action in ("dispatch", "package") else 15,
        pass_fds=() if lock is None else (lock,),
    )
    receipt = json.loads(result.stdout)
    if not (
        isinstance(receipt, dict)
        and receipt.keys() == {"incarnation", "number", "phase"}
        and isinstance(receipt["incarnation"], str)
        and len(receipt["incarnation"]) == 32
        and all(c in "0123456789abcdef" for c in receipt["incarnation"])
        and type(receipt["number"]) is int
        and 1 <= receipt["number"] <= 3
        and isinstance(receipt["phase"], str)
    ):
        raise LaneRefused("native pipeline returned an invalid ticket")
    return receipt["incarnation"], receipt["number"], receipt["phase"]


_BROKER_ERRORS = (OSError, subprocess.SubprocessError, ValueError)


def _pipeline(job: sqlite3.Row, action: str, ticket=(), argv=(), *, lock=None):
    receipt = _ticket(
        job["workspace"], job["state"], job["cgroup"], action, ticket, argv, lock=lock
    )
    if receipt[0] != job["incarnation"]:
        raise LaneRefused("native pipeline incarnation changed")
    return receipt


@contextmanager
def _state_dir(path: str | Path, *, at: int | None = None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LaneRefused(
                "native state directory must be private and operator-owned"
            )
        yield fd
    finally:
        os.close(fd)


def _private_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise LaneRefused("invalid private native lane file")


@contextmanager
def _runner_lock(state: int):
    import fcntl

    fd = os.open(
        _LOCK,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=state,
    )
    try:
        _private_file(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            # Close instead of LOCK_UN so an in-flight broker subprocess also
            # fences recovery if its supervisor exits unexpectedly.
            yield fd
    finally:
        os.close(fd)


def _owner(db: Path, task: str, incarnation: str) -> dict:
    info = db.stat()
    return {
        "db": str(db),
        "device": info.st_dev,
        "inode": info.st_ino,
        "task": task,
        "incarnation": incarnation,
    }


def _read_owner(directory: int, name: str) -> dict:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        _private_file(file.fileno())
        value = json.load(file)
    if not isinstance(value, dict):
        raise LaneRefused("invalid native lane reservation")
    return value


def _check_owner(state: int, owner: dict, *, reserve=False, name=_OWNER) -> None:
    temp = name + ".tmp"
    if reserve:
        # Enrollment holds the state runner lock. Clean up a temporary link
        # left by an interrupted enrollment without removing its reservation.
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=state)
    try:
        actual = _read_owner(state, name)
    except FileNotFoundError:
        if not reserve:
            raise LaneRefused("native lane state has no owner reservation") from None
    else:
        if actual != owner:
            raise LaneRefused(
                "native provisioning is reserved by another database, task, or incarnation"
            )
        if reserve:
            os.fsync(state)
        return
    # Publish without ever replacing an extant reservation.
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=state)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(owner, file)
            file.flush()
            os.fsync(file.fileno())
        os.link(temp, name, src_dir_fd=state, dst_dir_fd=state, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=state)
    os.fsync(state)


def _account_home() -> Path:
    import pwd

    try:
        path = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError as error:
        raise LaneRefused(
            "native registry requires an operating-system account"
        ) from error
    if path.anchor != "/" or len(path.parts) == 1 or ".." in path.parts:
        raise LaneRefused("native registry requires an absolute account home")
    return path


def _registry_path() -> Path:
    return _account_home().joinpath(*_REGISTRY_PARTS)


@contextmanager
def _registry(*, create: bool, path: Path | None = None):
    if path is None:
        path = _registry_path()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    uid = os.geteuid()
    with ExitStack() as stack:
        parent = os.open(path.anchor, flags | os.O_PATH)
        stack.callback(os.close, parent)
        home_depth = len(path.parts) - len(_REGISTRY_PARTS) - 1
        for depth, name in enumerate(path.parts[1:], start=1):
            account_owned = depth >= home_depth
            if create and depth > home_depth:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent)
                # Also persist a directory just installed by another process.
                os.fsync(parent)
            try:
                access = os.O_RDONLY if account_owned else os.O_PATH
                child = os.open(name, flags | access, dir_fd=parent)
            except FileNotFoundError as error:
                if depth <= home_depth:
                    raise LaneRefused(
                        "native registry account home is unavailable"
                    ) from error
                raise
            stack.callback(os.close, child)
            info = os.fstat(child)
            # A sticky ancestor allows a private account directory below /tmp;
            # neither its owner nor any intervening directory may be untrusted.
            sticky_ancestor = not account_owned and info.st_mode & stat.S_ISVTX
            if (info.st_uid != uid and (account_owned or info.st_uid != 0)) or (
                info.st_mode & 0o022 and not sticky_ancestor
            ):
                raise LaneRefused(
                    "native registry path has an unsafe owner or permissions"
                )
            parent = child
        if info.st_mode & 0o077:
            raise LaneRefused("native registry directory must be private")
        yield parent


def _workspace_key(workspace: str | Path) -> str:
    path = Path(workspace)
    identity = path.lstat()
    if not stat.S_ISDIR(identity.st_mode) or path.resolve(strict=True) != path:
        raise LaneRefused(
            "native workspace is no longer the enrolled canonical directory"
        )
    return f"workspace-{identity.st_dev}-{identity.st_ino}.json"


def _registry_paths(registry: int, *, except_key: str | None = None):
    for name in os.listdir(registry):
        if name == except_key or not (
            name.startswith("workspace-") and name.endswith(".json")
        ):
            continue
        paths = _read_owner(registry, name).get("locations")
        if not (
            isinstance(paths, list)
            and len(paths) == 3
            and all(
                isinstance(path, str) and Path(path).is_absolute() for path in paths
            )
        ):
            raise LaneRefused("invalid native workspace reservation")
        yield from map(Path, paths)


def reserved_native_workspace(path: Path) -> bool:
    """Check the account's persistent native reservations without creating them."""
    if sys.platform != "linux" or os.geteuid() == 0:
        return False
    try:
        registry_path = _registry_path()
        # Probe for absence before enforcing the native layout. An ordinary
        # account home need not be suitable for storing native reservations.
        # lstat follows ancestors for this probe only, not the registry entry.
        if not _exists(registry_path):
            return False
        with _registry(create=False, path=registry_path) as registry:
            path = path.resolve()
            return any(_overlap(path, bound) for bound in _registry_paths(registry))
    except (OSError, ValueError):
        # Even disappearance after the presence probe cannot authorize use.
        return True


def _check_registry_separation(locations) -> None:
    registry_path = _registry_path()
    if any(_overlap(Path(path), registry_path) for path in locations):
        raise LaneRefused("native provisioning overlaps its reservation registry")


def _check_registry(owner: dict, locations, *, reserve=False) -> None:
    _check_registry_separation(locations)
    key = _workspace_key(locations[0])
    record = {**owner, "locations": list(map(str, locations))}
    with _registry(create=reserve) as registry:
        if not reserve:
            _check_owner(registry, record, name=key)
            return
        with _runner_lock(registry) as lock:
            if lock is None:
                raise LaneRefused("another native workspace enrollment is in progress")
            for name in os.listdir(registry):
                if name.startswith("workspace-") and name.endswith(".json.tmp"):
                    # No other process publishes a registry entry under this lock.
                    os.unlink(name, dir_fd=registry)
            if any(
                _overlap(Path(path), bound)
                for bound in _registry_paths(registry, except_key=key)
                for path in locations
            ):
                raise LaneRefused(
                    "native provisioning overlaps a reserved workspace, state, or cgroup"
                )
            _check_owner(registry, record, reserve=True, name=key)


def _verify_job_owner(state: int, db: Path, job: sqlite3.Row) -> None:
    owner = _owner(db, job["task_id"], job["incarnation"])
    _check_owner(state, owner)
    _check_registry(owner, (job["workspace"], job["state"], job["cgroup"]))


def _snapshot(conn: sqlite3.Connection, task: str) -> tuple[sqlite3.Row, sqlite3.Row]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
    if row is None or row["status"] != "blocked" or row["assignee"] != "human":
        raise LaneRefused("enrollment requires an existing blocked/human task")
    board = conn.execute(
        "SELECT * FROM boards WHERE slug = ?", (row["board_slug"],)
    ).fetchone()
    if board is None or not row["board_slug"]:
        raise LaneRefused("enrollment requires an existing board")
    return row, board


def _pristine(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    from .config import _paths

    raw_meta = row["metadata"]
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else None
    task = row["id"]
    placeholder = row["branch_name"] == f"task/{task}"
    reason = row["blocked_reason"]
    if not (
        isinstance(meta, dict)
        and meta.keys() <= {"blocked_reason", "blocked_reason_type", "category"}
        and ("category" not in meta or meta["category"] == "bug-fix")
        and meta.get("blocked_reason_type", "human-gate") == "human-gate"
        and ("blocked_reason" not in meta or isinstance(meta["blocked_reason"], str))
        and ("blocked_reason" not in meta or meta["blocked_reason"] == reason)
        and (reason is None or isinstance(reason, str))
        and _paths.normalize_blocked_reason_type(reason) == "human-gate"
        and not row["tenant"]
        and row["workspace_kind"] in (None, "worktree")
        and (row["branch_name"] is None or placeholder)
        and all(
            row[key] is None
            for key in ("workspace_path", "pr_url", "worker_pid", "started_at")
        )
    ):
        raise LaneRefused("task has legacy identity, metadata, or workspace state")
    if conn.execute(
        "SELECT 1 FROM task_links WHERE parent_id = ? OR child_id = ? LIMIT 1",
        (task, task),
    ).fetchone():
        raise LaneRefused("native enrollment does not accept linked tasks")
    for table in (
        "task_pr_observations",
        "superseded_worker_stops",
        "zf_checkout_fences",
    ):
        if (
            _has_table(conn.cursor(), table)
            and conn.execute(
                f"SELECT 1 FROM {table} WHERE task_id = ? LIMIT 1", (task,)
            ).fetchone()
        ):
            raise LaneRefused("task has legacy execution or review records")
    if placeholder:
        # Dashboard task creation supplies task/<id> even when it never creates
        # a Git ref. Only a direct, unused operator hold can shed that default.
        creation = conn.execute(
            "SELECT actor, action, details FROM task_activity WHERE task_id = ? "
            "ORDER BY id LIMIT 3",
            (task,),
        ).fetchall()
        if (
            len(creation) != 2
            or tuple(creation[0])[1:] != ("create", "Task created in blocked")
            or creation[0]["actor"] not in ("user", "human")
            or tuple(creation[1])[:2] != (creation[0]["actor"], "blocked")
            or creation[1]["details"]
            != ("No reason provided" if reason is None else reason)
            or row["created_at"] != row["updated_at"]
        ):
            raise LaneRefused(
                "only a freshly created dashboard hold can clear its default branch placeholder"
            )
        return
    if conn.execute(
        "SELECT 1 FROM task_activity WHERE task_id = ? AND ("
        "actor IN ('user', 'human') AND (action IN ('blocked', 'comment') "
        "OR (action = 'create' AND details IN ('Task created in blocked', 'Task created in triage', 'Task created in todo')) "
        "OR (action = 'status_change' AND details IN ('triage -> blocked', 'todo -> blocked')))) IS NOT TRUE LIMIT 1",
        (task,),
    ).fetchone():
        raise LaneRefused("task has non-pristine activity history")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _board_repos(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT board_slug, repo_alias, git_url FROM board_repositories ORDER BY id"
    ).fetchall()


def _legacy_checkouts(row, repos, roots, locations) -> None:
    from .worktree import _validate_worktree_component

    board = _validate_worktree_component(row["board_slug"], "board slug")
    task = _validate_worktree_component(row["id"], "task ID")
    workspace = locations[0]
    legacy = {
        candidate.resolve(strict=True)
        for _, _, url in repos
        if (candidate := Path(url)).is_dir() and (candidate / ".git").exists()
    }
    for root in roots:
        if _exists(root / board / "worktrees" / task):
            raise LaneRefused("task already has a managed checkout path")
        for slug, alias, _ in repos:
            slug = _validate_worktree_component(slug, "board slug")
            name = _validate_worktree_component(alias, "repository alias")
            checkout = root / slug / "repos" / name
            if checkout.is_dir():
                legacy.add(checkout.resolve())
    if any(_overlap(path, checkout) for path in locations for checkout in legacy):
        raise LaneRefused("native provisioning overlaps a configured legacy checkout")

    # Probe local refs, never remote or repository-configured Git commands.
    # A symbolic ref can exist even if its target is missing.
    env = dict(_ENV, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
    for checkout in legacy | {workspace}:
        for ref in (f"refs/heads/task/{task}", f"refs/remotes/origin/task/{task}"):
            for arguments in (
                ("symbolic-ref", "--quiet", "--no-recurse"),
                ("show-ref", "--verify", "--quiet"),
            ):
                status = subprocess.run(
                    ["/usr/bin/git", *arguments, ref],
                    cwd=checkout,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                ).returncode
                if status != 1:
                    raise LaneRefused(
                        "task already has a legacy Git ref or its absence could not be verified"
                    )


def _enroll(conn: sqlite3.Connection, db: Path, args: argparse.Namespace) -> dict:
    from .worktree import _checkout_file_lock, _task_checkout_lock_path

    task = args.task
    if _archived(conn, task):
        raise LaneRefused("task has already retired from the native lane")
    before = _snapshot(conn, task)
    board = before[0]["board_slug"]
    repos = _board_repos(conn)
    _pristine(conn, before[0])
    locations = workspace, state, cgroup = tuple(
        path.resolve(strict=True) for path in (args.workspace, args.state, args.cgroup)
    )
    roots = {_managed_root(), (Path.home() / ".zerofactory" / "workspaces").resolve()}
    _check_registry_separation(locations)
    if any(_overlap(path, root) for path in locations for root in (*roots, db, _ROOT)):
        raise LaneRefused(
            "native paths must be separate from managed workspaces, the database, and the runtime"
        )
    git = workspace / ".git"
    objects = git / "objects"
    if (
        git.is_symlink()
        or not git.is_dir()
        or objects.is_symlink()
        or not objects.is_dir()
        or not stat.S_ISREG((git / "HEAD").lstat().st_mode)
        or (objects / "info").is_symlink()
        or any(
            _exists(path)
            for path in (
                git / "commondir",
                objects / "info" / "alternates",
                objects / "info" / "http-alternates",
            )
        )
    ):
        raise LaneRefused(
            "native enrollment requires an independent ordinary Git clone"
        )
    checkout_lock = _task_checkout_lock_path(conn, db, task)
    with (
        _checkout_file_lock(checkout_lock) as legacy_lock,
        _state_dir(state) as state_fd,
        _runner_lock(state_fd) as lock,
    ):
        if legacy_lock is None or lock is None:
            raise LaneRefused("task checkout or native pipeline is already in use")
        _legacy_checkouts(before[0], repos, roots, locations)
        incarnation, number, phase = _ticket(
            workspace, state, cgroup, "status", lock=lock
        )
        if (number, phase) != (1, "ready"):
            raise LaneRefused(
                "native enrollment requires an exact ready generation-1 pipeline"
            )
        with _write(conn):
            if _archived(conn, task):
                raise LaneRefused("task has already retired from the native lane")
            current = _snapshot(conn, task)
            if current != before or _board_repos(conn) != repos:
                raise LaneRefused("task or board changed during native enrollment")
            _pristine(conn, current[0])
            if native_owned(conn.cursor(), task):
                raise LaneRefused("task is already enrolled in the native lane")
            if any(
                native_workspace_conflicts(conn.cursor(), path) for path in locations
            ):
                raise LaneRefused("native provisioning overlaps another enrolled job")
            owner = _owner(db, task, incarnation)
            _check_registry(owner, locations, reserve=True)
            _check_owner(state_fd, owner, reserve=True)
            if current[0]["branch_name"] is not None:
                conn.execute(
                    "UPDATE tasks SET branch_name = NULL WHERE id = ?", (task,)
                )
            conn.execute(
                "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, incarnation, "
                "generation, builder_argv, check_argv, phase, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
                (
                    task,
                    board,
                    *map(str, locations),
                    incarnation,
                    number,
                    json.dumps(args.builder_argv),
                    json.dumps(args.check_argv),
                    time.time_ns(),
                ),
            )
    return {"task_id": task, "phase": "queued"}


def _finish(
    conn: sqlite3.Connection,
    task: str,
    phase: str,
    reason=None,
    *,
    drained=False,
    cancelling=False,
):
    with conn:
        conn.execute(
            "UPDATE native_jobs SET phase = ?, reason = ?, drained = ? "
            "WHERE task_id = ? AND cancel_requested = ? AND phase = ?",
            (
                phase,
                reason,
                int(drained),
                task,
                int(cancelling),
                "held" if cancelling else "running",
            ),
        )


def _reconcile(conn: sqlite3.Connection, job: sqlite3.Row, lock: int, reason: str):
    try:
        _, number, phase = _pipeline(job, "status", lock=lock)
    except _BROKER_ERRORS:
        number, phase = 0, "unknown"
    lane_phase = _DRAINED_PHASES.get((number, phase))
    _finish(
        conn,
        job["task_id"],
        lane_phase or "held",
        reason if lane_phase in (None, "held") else None,
        drained=lane_phase is not None,
    )


def _run(conn: sqlite3.Connection, db: Path, task: str) -> None:
    job = _job(conn, task)
    if job["phase"] not in ("starting", "running"):
        return
    try:
        with _state_dir(job["state"]) as state, _runner_lock(state) as lock:
            if lock is None:
                return
            with _write(conn):
                won = (
                    conn.execute(
                        "UPDATE native_jobs SET phase = 'running' WHERE task_id = ? "
                        "AND phase = 'starting' AND cancel_requested = 0",
                        (task,),
                    ).rowcount
                    == 1
                )
                job = _job(conn, task)
            if job["phase"] != "running":
                return
            _verify_job_owner(state, db, job)
            if not won:
                _reconcile(conn, job, lock, "interrupted")
                return
            if _job(conn, task)["phase"] != "running":
                return
            ticket = job["incarnation"], job["generation"]
            stage = "builder_failed"
            try:
                _, number, phase = _pipeline(
                    job, "dispatch", ticket, json.loads(job["builder_argv"]), lock=lock
                )
                if (number, phase) != (1, "built"):
                    raise LaneRefused("missing exact builder result")
                stage = "packager_failed"
                if _job(conn, task)["phase"] != "running":
                    return
                _pipeline(
                    job, "package", ticket, json.loads(job["check_argv"]), lock=lock
                )
            except _BROKER_ERRORS:
                _reconcile(conn, job, lock, stage)
            else:
                _reconcile(conn, job, lock, "package_receipt_unconfirmed")
    except (OSError, ValueError):
        with conn:
            conn.execute(
                "UPDATE native_jobs SET phase = 'held', reason = 'runner_binding_unavailable' "
                "WHERE task_id = ? AND phase IN ('starting', 'running') AND cancel_requested = 0",
                (task,),
            )
        raise


def _cancel(conn: sqlite3.Connection, db: Path, task: str) -> dict:
    with _write(conn):
        job = _job(conn, task)
        if job["phase"] == "packaged":
            raise LaneRefused("job already has a durable local package")
        if job["phase"] == "cancelled":
            return {"task_id": task, "phase": "cancelled"}
        conn.execute(
            "UPDATE native_jobs SET phase = 'held', cancel_requested = 1, reason = 'cancel_pending' "
            "WHERE task_id = ?",
            (task,),
        )
    with _state_dir(job["state"]) as state:
        _verify_job_owner(state, db, job)
        receipt = _pipeline(job, "status")
        # A supervisor already in the broker may advance once between status
        # and cancel. Only retry against a strictly newer exact ticket.
        while receipt[1:] not in ((2, "cancelled"), (3, "cancelled")):
            incarnation, number, phase = receipt
            if (number, phase) == (3, "packaged"):
                _finish(conn, task, "packaged", drained=True, cancelling=True)
                raise LaneRefused("job already has a durable local package")
            if (number, phase) == (3, "incomplete"):
                _finish(
                    conn,
                    task,
                    "held",
                    "already_drained_without_package",
                    drained=True,
                    cancelling=True,
                )
                raise LaneRefused(
                    "pipeline already drained without a package or cancellation receipt"
                )
            try:
                _pipeline(job, "cancel", (incarnation, number))
            except _BROKER_ERRORS as error:
                receipt = _pipeline(job, "status")
                if receipt[1] <= number:
                    if receipt[1:] == (2, "build_failed"):
                        # Retirement can finalize the drained failure before
                        # this cancellation advances it. Do not latch pending.
                        _finish(
                            conn,
                            task,
                            "held",
                            "already_drained_without_package",
                            drained=True,
                            cancelling=True,
                        )
                        raise LaneRefused(
                            "pipeline already drained without a package or cancellation receipt"
                        ) from error
                    raise LaneRefused(
                        "broker could not prove cancellation; job remains held"
                    ) from error
            else:
                receipt = _pipeline(job, "status")
                if receipt[1] <= number:
                    raise LaneRefused(
                        "broker could not prove cancellation; job remains held"
                    )
    _finish(conn, task, "cancelled", drained=True, cancelling=True)
    return {"task_id": task, "phase": "cancelled"}


def _archive_native_job(
    conn: sqlite3.Connection, job: sqlite3.Row, broker_number: int, broker_phase: str
) -> None:
    """Archive and release a revalidated job in the caller's locked write transaction."""
    conn.execute(
        "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, "
        "state, cgroup, incarnation, generation, builder_argv, check_argv, "
        "phase, cancel_requested, drained, reason, created_at, "
        "broker_number, broker_phase, retired_at) "
        "VALUES (:task_id, :board_slug, :workspace, :state, :cgroup, :incarnation, "
        ":generation, :builder_argv, :check_argv, :phase, :cancel_requested, "
        ":drained, :reason, :created_at, :broker_number, :broker_phase, :retired_at)",
        {
            **dict(job),
            "broker_number": broker_number,
            "broker_phase": broker_phase,
            "retired_at": time.time_ns(),
        },
    )
    conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (job["task_id"],))


def _retire(conn: sqlite3.Connection, db: Path, task: str) -> dict:
    from .worktree import _checkout_file_lock, _task_checkout_lock_path

    if not _has_table(conn.cursor(), "native_retired_jobs"):
        raise LaneRefused("native retirement requires migration 0004")
    result = {"task_id": task, "phase": "retired"}
    if not native_owned(conn.cursor(), task) and _archived(conn, task):
        return result

    checkout_lock = _task_checkout_lock_path(conn, db, task)
    with _checkout_file_lock(checkout_lock) as legacy_lock:
        if legacy_lock is None:
            raise LaneRefused("task checkout is already in use")
        if not native_owned(conn.cursor(), task) and _archived(conn, task):
            return result
        job = _job(conn, task)
        if not job["drained"] or job["reason"] == "cancel_pending":
            raise LaneRefused("native job has not finished draining")
        with _state_dir(job["state"]) as state, _runner_lock(state) as lock:
            if lock is None:
                raise LaneRefused("native pipeline is already in use")
            _verify_job_owner(state, db, job)
            receipt = _pipeline(job, "status", lock=lock)
            incarnation, number, phase = receipt
            if _DRAINED_PHASES.get((number, phase)) != job["phase"]:
                raise LaneRefused("native job does not match a drained broker phase")
            if _pipeline(job, "finalize", (incarnation, number), lock=lock) != receipt:
                raise LaneRefused(
                    "native broker did not finalize the exact terminal phase"
                )
            with _write(conn):
                if _job(conn, task) != job:
                    raise LaneRefused("native job changed during retirement")
                if not (
                    os.path.samestat(
                        os.fstat(state), os.stat(job["state"], follow_symlinks=False)
                    )
                    and os.path.samestat(
                        os.fstat(lock),
                        os.stat(_LOCK, dir_fd=state, follow_symlinks=False),
                    )
                ):
                    raise LaneRefused(
                        "native state or runner lock changed during retirement"
                    )
                if not conn.execute(
                    "SELECT 1 FROM tasks WHERE id = ? AND board_slug = ? "
                    "AND status = 'blocked' AND assignee = 'human' "
                    "AND workspace_path IS NULL AND branch_name IS NULL AND pr_url IS NULL "
                    "AND worker_pid IS NULL AND started_at IS NULL",
                    (task, job["board_slug"]),
                ).fetchone():
                    raise LaneRefused("native task is not an unbound human hold")
                _archive_native_job(conn, job, number, phase)
    return result


def _status(conn: sqlite3.Connection, task: str) -> dict:
    try:
        job = _job(conn, task)
    except LaneRefused:
        if _archived(conn, task):
            return {"task_id": task, "phase": "retired"}
        raise
    return {key: job[key] for key in ("task_id", "phase", "reason")}


def _argv(value: str) -> list[str]:
    try:
        argv = json.loads(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a JSON argv array") from error
    if (
        not isinstance(argv, list)
        or not argv
        or not argv[0]
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
    ):
        raise argparse.ArgumentTypeError("expected a nonempty JSON string argv array")
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("enroll", "cancel", "retire", "status", "_run"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("--db", required=True, type=Path)
        sub.add_argument("--task", required=True)
        if action == "enroll":
            for location in ("workspace", "state", "cgroup"):
                sub.add_argument(f"--{location}", required=True, type=Path)
            for command in ("builder", "check"):
                sub.add_argument(
                    f"--{command}-argv",
                    required=True,
                    type=_argv,
                    help="trusted sandbox argv as JSON; do not include secrets",
                )
    args = parser.parse_args(argv)
    if not args.task or "\0" in args.task:
        parser.error("--task requires a nonempty task identifier")
    try:
        if args.action != "status" and (sys.platform != "linux" or os.geteuid() == 0):
            raise LaneRefused("native lane requires an unprivileged Linux user")
        db = args.db.resolve(strict=True)
        with closing(_connect(db)) as conn:
            if args.action == "_run":
                _run(conn, db, args.task)
                return 0
            if args.action == "enroll":
                result = _enroll(conn, db, args)
            elif args.action == "cancel":
                result = _cancel(conn, db, args.task)
            elif args.action == "retire":
                result = _retire(conn, db, args.task)
            else:
                result = _status(conn, args.task)
        print(json.dumps(result))
        return 0
    except subprocess.SubprocessError:
        print(
            "native_lane: native pipeline refused or did not complete the requested operation",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"native_lane: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
