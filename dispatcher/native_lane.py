"""Trusted, opt-in scheduler lane for offline native build and local packaging."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

if __package__ == "dispatcher":
    import native_broker_registry as _pins
else:
    from .. import native_broker_registry as _pins

LaneRefused = _pins.LaneRefused
_LOCK = _pins._LOCK
_overlap = _pins._overlap
_runner_lock = _pins._runner_lock


_ROOT = Path(__file__).resolve().parents[1]
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent"}
_DRAINED_PHASES = {
    (3, "packaged"): "packaged",
    (2, "cancelled"): "cancelled",
    (3, "cancelled"): "cancelled",
    (2, "build_failed"): "held",
    (3, "incomplete"): "held",
}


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
    return _native_conflicts(cursor, path)


def _native_conflicts(
    cursor: sqlite3.Cursor, path: Path, *, except_task: str | None = None
) -> bool:
    path = path.resolve()
    return any(
        _overlap(path, Path(bound))
        for table in ("native_jobs", "native_retired_jobs")
        if _has_table(cursor, table)
        for task, *bounds in cursor.execute(
            f"SELECT task_id, workspace, state, cgroup FROM main.{table}"
        )
        if task != except_task
        for bound in bounds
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


def _ticket(
    workspace,
    state,
    cgroup,
    action,
    ticket=(),
    argv=(),
    *,
    lock=None,
    intake_lock=None,
    checkout_lock=None,
    state_lock=None,
    registry_lock=None,
    intake_id=None,
):
    command = [
        *_spawn_args("native_pipeline"),
        "--workspace",
        str(workspace),
        "--state",
        str(state),
        "--cgroup",
        str(cgroup),
    ]
    if (registry_lock is None) != (intake_id is None):
        raise LaneRefused("native intake identity and registry lock must be paired")
    if registry_lock is not None:
        if action != "init":
            raise LaneRefused("only native pipeline init may borrow the registry lock")
        command.extend(
            ("--registry-lock-fd", str(registry_lock), "--intake-id", intake_id)
        )
    command.extend((action, *(str(value) for value in ticket)))
    if argv:
        command.extend(("--", *argv))
    result = subprocess.run(
        command,
        cwd=_ROOT,
        env=_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=None if intake_lock is not None else subprocess.DEVNULL,
        check=True,
        timeout=None if action in ("dispatch", "package") else 15,
        pass_fds=tuple(
            fd
            for fd in (lock, intake_lock, checkout_lock, state_lock, registry_lock)
            if fd is not None
        ),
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


def _verify_intake_db(
    conn: sqlite3.Connection, db: Path, fd: int, sqlite_fd: int
) -> None:
    main = next(
        (
            name
            for _, schema, name in conn.execute("PRAGMA database_list")
            if schema == "main"
        ),
        "",
    )
    try:
        info = db.lstat()
        canonical = db.resolve(strict=True)
        pinned = os.fstat(fd)
        opened = os.fstat(sqlite_fd)
    except OSError as error:
        raise LaneRefused("native intake database identity changed") from error
    if (
        not main
        or Path(main) != db
        or canonical != db
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not os.path.samestat(info, pinned)
        or not os.path.samestat(opened, pinned)
    ):
        raise LaneRefused("native intake database identity changed")


def _owner(db: Path, task: str, incarnation: str, *, db_fd: int | None = None) -> dict:
    info = db.stat() if db_fd is None else os.fstat(db_fd)
    return {
        "db": str(db),
        "device": info.st_dev,
        "inode": info.st_ino,
        "task": task,
        "incarnation": incarnation,
    }


def reserved_native_workspace(path: Path) -> bool:
    """Check the account's persistent native reservations without creating them."""
    if sys.platform != "linux" or os.geteuid() == 0:
        return False
    try:
        registry_path = _pins._registry_path()
        # Probe for absence before enforcing the native layout. An ordinary
        # account home need not be suitable for storing native reservations.
        # lstat follows ancestors for this probe only, not the registry entry.
        if not _exists(registry_path):
            return False
        with _pins._registry(create=False, path=registry_path) as registry:
            _pins._check_registry_overlaps(registry, (path.resolve(),))
    except (OSError, ValueError):
        # Even disappearance after the presence probe cannot authorize use.
        return True
    return False


def _verify_broker_pin(
    registry: int, key: str, locations, *, intake_id: str | None = None
) -> None:
    broker = _pins._read_owner(registry, key)
    matches_intake = (
        "intake_id" not in broker
        if intake_id is None
        else (
            isinstance(intake_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", intake_id) is not None
            and broker.get("intake_id") == intake_id
        )
    )
    if not matches_intake:
        raise LaneRefused("native broker pin does not match the intake reservation")
    paths = list(map(str, locations))
    if broker.get("mode") != "pipeline" or broker.get("locations") != paths:
        raise LaneRefused("native broker pin does not match the enrolled pipeline")
    for label, path in zip(("workspace", "state", "cgroup"), paths):
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or broker.get(label) != [
            path,
            info.st_dev,
            info.st_ino,
        ]:
            raise LaneRefused("native broker pin does not match the enrolled pipeline")


def _check_registry(
    owner: dict,
    locations,
    *,
    reserve=False,
    job_fd=None,
    before_reserve=None,
    intake_id: str | None = None,
) -> None:
    _pins._check_registry_separation(locations)
    key = _pins._workspace_key(locations[0])
    paths = list(map(str, locations))
    record = {**owner, "locations": paths}
    with _pins._registry(create=reserve) as registry:
        if not reserve:
            _pins._check_owner(registry, record, name=key)
            return
        with _runner_lock(registry) as lock:
            if lock is None:
                raise LaneRefused("another native workspace enrollment is in progress")
            _pins._clean_registry_temps(registry)
            broker_key = f"broker-{key}"
            # Status authenticated the pipeline; do not exempt a different pin.
            _verify_broker_pin(registry, broker_key, locations, intake_id=intake_id)
            if job_fd is None:
                candidates, fds = locations, None
            else:
                job_dir = Path(locations[1]).parent
                candidates, fds = (*locations, job_dir), {job_dir: job_fd}
            _pins._check_registry_overlaps(
                registry, candidates, except_keys=(key, broker_key), directory_fds=fds
            )
            if before_reserve is not None:
                before_reserve()
            _pins._check_owner(registry, record, reserve=True, name=key)


def _verify_job_owner(
    state: int, db: Path, job: sqlite3.Row, *, db_fd: int | None = None
) -> None:
    owner = _owner(db, job["task_id"], job["incarnation"], db_fd=db_fd)
    _pins._check_owner(state, owner)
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


def _legacy_checkouts(row, repos, roots, locations, *, check_refs=True) -> None:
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
        task_checkout = root / board / "worktrees" / task
        if _exists(task_checkout):
            if check_refs:
                raise LaneRefused("task already has a managed checkout path")
            legacy.add(task_checkout.resolve())
        for slug, alias, _ in repos:
            slug = _validate_worktree_component(slug, "board slug")
            name = _validate_worktree_component(alias, "repository alias")
            checkout = root / slug / "repos" / name
            if checkout.is_dir():
                legacy.add(checkout.resolve())
    if any(_overlap(path, checkout) for path in locations for checkout in legacy):
        raise LaneRefused("native provisioning overlaps a configured legacy checkout")
    if not check_refs:
        return

    # Probe local refs, never remote or repository-configured Git commands.
    # A symbolic ref can exist even if its target is missing.
    env = dict(
        _ENV,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
    )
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


def _enrollment_task(conn: sqlite3.Connection, task: str, *, intake=False):
    if _archived(conn, task):
        raise LaneRefused("task has already retired from the native lane")
    snapshot = _snapshot(conn, task)
    if intake and snapshot[1]["automerge"] != 0:
        raise LaneRefused("board auto-merge must be off for native intake")
    _pristine(conn, snapshot[0])
    return snapshot


def _intake_repo(conn: sqlite3.Connection, task: sqlite3.Row) -> dict:
    link = conn.execute(
        "SELECT * FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
        (task["board_slug"], task["repo_alias"]),
    ).fetchone()
    if not task["repo_alias"] or link is None:
        raise LaneRefused(
            "native intake requires an explicit repository linked to the task board"
        )
    return dict(link)


def _enrollment_paths(db: Path, locations: tuple[Path, ...]) -> set[Path]:
    roots = {_managed_root(), (Path.home() / ".zerofactory" / "workspaces").resolve()}
    _pins._check_registry_separation(locations)
    if any(_overlap(path, root) for path in locations for root in (*roots, db, _ROOT)):
        raise LaneRefused(
            "native paths must be separate from managed workspaces, the database, and the runtime"
        )
    return roots


def _ordinary_workspace(workspace: Path) -> None:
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


def _intake_pin_path(checkout_lock: Path) -> Path:
    return checkout_lock.with_name(checkout_lock.name + ".native-intake.json")


def _verify_checkout_fd(path: Path, fd: int) -> None:
    _pins._private_file(fd)
    if not os.path.samestat(os.fstat(fd), path.lstat()):
        raise LaneRefused("native intake task checkout lock identity changed")


def _enroll(
    conn: sqlite3.Connection,
    db: Path,
    args: argparse.Namespace,
    *,
    db_fds: tuple[int, int],
    intake_lock: int | None = None,
    expected_incarnation: str | None = None,
    intake_repo: dict | None = None,
    checkout_fd: int | None = None,
    runner_fd: int | None = None,
    intake_check=None,
    intake_id: str | None = None,
) -> dict:
    """Enroll while holding the checkout lock, borrowing it for intake callers."""
    from .worktree import _checkout_file_lock, _task_checkout_lock_path

    intake_context = (
        intake_lock,
        expected_incarnation,
        intake_repo,
        checkout_fd,
        runner_fd,
        intake_check,
    )
    if not all((value is None) == (intake_id is None) for value in intake_context):
        raise LaneRefused("native enrollment requires the complete intake reservation")
    _verify_intake_db(conn, db, *db_fds)
    task = args.task
    before = _enrollment_task(conn, task, intake=intake_repo is not None)
    if intake_repo is not None and _intake_repo(conn, before[0]) != intake_repo:
        raise LaneRefused("task repository link changed before native enrollment")
    repos = _board_repos(conn)
    locations = workspace, state, cgroup = tuple(
        path.resolve(strict=True) for path in (args.workspace, args.state, args.cgroup)
    )
    roots = _enrollment_paths(db, locations)
    _ordinary_workspace(workspace)
    checkout_lock = _task_checkout_lock_path(conn, db, task)
    if checkout_fd is None:
        checkout_guard = _checkout_file_lock(checkout_lock)
        candidates = locations
    else:
        checkout_guard = nullcontext(checkout_fd)
        candidates = (*locations, args.job_dir)
    with checkout_guard as legacy_lock, ExitStack() as stack:
        if legacy_lock is None:
            raise LaneRefused("task checkout or native pipeline is already in use")
        if checkout_fd is None and _exists(_intake_pin_path(checkout_lock)):
            raise LaneRefused("task has a durable native intake reservation")
        state_fd = stack.enter_context(_state_dir(state))
        lock = (
            runner_fd
            if runner_fd is not None
            else stack.enter_context(_runner_lock(state_fd))
        )
        if lock is None:
            raise LaneRefused("task checkout or native pipeline is already in use")
        _legacy_checkouts(before[0], repos, roots, candidates)
        fds = (
            {"checkout_lock": checkout_fd, "state_lock": state_fd}
            if checkout_fd is not None
            else {}
        )
        incarnation, number, phase = _ticket(
            workspace,
            state,
            cgroup,
            "status",
            lock=lock,
            intake_lock=intake_lock,
            **fds,
        )
        if expected_incarnation is not None and incarnation != expected_incarnation:
            raise LaneRefused("native pipeline incarnation changed before enrollment")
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
            if (
                intake_repo is not None
                and _intake_repo(conn, current[0]) != intake_repo
            ):
                raise LaneRefused(
                    "task repository link changed during native enrollment"
                )
            _pristine(conn, current[0])
            if native_owned(conn.cursor(), task):
                raise LaneRefused("task is already enrolled in the native lane")
            if any(
                native_workspace_conflicts(conn.cursor(), path) for path in candidates
            ):
                raise LaneRefused("native provisioning overlaps another enrolled job")

            def before_reserve():
                if checkout_fd is not None:
                    _verify_checkout_fd(checkout_lock, checkout_fd)
                    _verify_checkout_fd(state / _LOCK, runner_fd)
                    intake_check(state_fd)
                _verify_intake_db(conn, db, *db_fds)

            owner = _owner(db, task, incarnation, db_fd=db_fds[0])
            _check_registry(
                owner,
                locations,
                reserve=True,
                job_fd=intake_lock,
                before_reserve=before_reserve,
                intake_id=intake_id,
            )
            _verify_intake_db(conn, db, *db_fds)
            _pins._check_owner(state_fd, owner, reserve=True)
            if current[0]["branch_name"] is not None:
                conn.execute(
                    "UPDATE tasks SET branch_name = NULL WHERE id = ?", (task,)
                )
            _verify_intake_db(conn, db, *db_fds)
            conn.execute(
                "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, incarnation, "
                "generation, builder_argv, check_argv, phase, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
                (
                    task,
                    before[0]["board_slug"],
                    *map(str, locations),
                    incarnation,
                    number,
                    json.dumps(args.builder_argv),
                    json.dumps(args.check_argv),
                    time.time_ns(),
                ),
            )
            _verify_intake_db(conn, db, *db_fds)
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


def _settle_packaged(conn: sqlite3.Connection, task: str) -> None:
    # An exact package receipt defeats a cancellation that lost at the broker.
    # Publishability and removal of its pending cancellation are one DB write.
    with conn:
        conn.execute(
            "UPDATE native_jobs SET phase = 'packaged', reason = NULL, drained = 1, "
            "cancel_requested = 0 WHERE task_id = ? AND ("
            "(phase = 'running' AND cancel_requested = 0) OR "
            "(phase = 'held' AND cancel_requested = 1 AND reason = 'cancel_pending'))",
            (task,),
        )


def _reconcile(conn: sqlite3.Connection, job: sqlite3.Row, lock: int, reason: str):
    try:
        _, number, phase = _pipeline(job, "status", lock=lock)
    except _BROKER_ERRORS:
        number, phase = 0, "unknown"
    if (number, phase) == (3, "packaged"):
        _settle_packaged(conn, job["task_id"])
        return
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
                _settle_packaged(conn, task)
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
        if args.action == "enroll":
            from .native_intake import _open_intake_db, _pin_db

            with _pin_db(db) as db_fd, _open_intake_db(db, db_fd) as (conn, sqlite_fd):
                result = _enroll(conn, db, args, db_fds=(db_fd, sqlite_fd))
        else:
            with closing(_connect(db)) as conn:
                if args.action == "_run":
                    _run(conn, db, args.task)
                    return 0
                if args.action == "cancel":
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
