"""Trusted, opt-in scheduler lane for offline native build and local packaging."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

from . import native_intake_systemd
from .native_db_identity import (
    NativeDatabasePin,
    NativeDatabaseRefused,
    native_dispatch_enabled,
)

if __package__ == "dispatcher":
    import native_broker_registry as _pins
else:
    from .. import native_broker_registry as _pins

LaneRefused = _pins.LaneRefused
_LOCK = _pins._LOCK
_overlap = _pins._overlap
_runner_lock = _pins._runner_lock


class _UnsupportedIntakeMetadata(LaneRefused):
    def __init__(self, message: str, keys: set[str]) -> None:
        super().__init__(message)
        self.keys = sorted(keys)


_ROOT = Path(__file__).resolve().parents[1]
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent"}
_LOG = logging.getLogger(__name__)
_RUNNER_START_GRACE_NS = 30_000_000_000
_RUNNER_START_MIGRATION = "0006_native_runner_start_intent"
_RUNNER_INTENT_COLUMNS = frozenset({"runner_start_deadline_ns", "runner_start_lock"})
_RUNNER_ADMISSION_COLUMNS = _RUNNER_INTENT_COLUMNS | {"runner_admission_version"}
_RUNNER_LOCK_TOKEN_BYTES = 16
_RUNNER_LOCK_TOKEN = re.compile(rb"[0-9a-f]{32}")
_MANAGED_WORKSPACE_RESOLUTION_FAILED = "managed_workspace_resolution_failed"
_PREVIOUS_BOOT = "native_previous_boot"
_PACKAGED_BINDING_LOST = "native_packaged_binding_lost"
_BOOT_HOLD_REASONS = (_PREVIOUS_BOOT, _PACKAGED_BINDING_LOST)
_RunnerLockIdentity = tuple[int, int, bytes | None]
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


def _runner_start_schema_ready(
    conn: sqlite3.Connection, columns: frozenset[str]
) -> bool:
    return (
        _has_table(conn.cursor(), "schema_migrations")
        and conn.execute(
            "SELECT 1 FROM main.schema_migrations WHERE version = ?",
            (_RUNNER_START_MIGRATION,),
        ).fetchone()
        is not None
        and columns.issubset(
            row[1] for row in conn.execute("PRAGMA main.table_info(native_jobs)")
        )
    )


def _runner_admission_ready(conn: sqlite3.Connection) -> bool:
    # Require both the receipt and the admission columns: a historical 0006
    # draft can authenticate start intents, but cannot admit new runners.
    return _runner_start_schema_ready(conn, _RUNNER_ADMISSION_COLUMNS)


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


def native_facts(
    cursor: sqlite3.Cursor, task_ids: tuple[str, ...]
) -> dict[str, tuple[str, str | None]]:
    facts: dict[str, tuple[str, str | None]] = {}
    for start in range(0, len(task_ids), 500):
        batch = task_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        try:
            facts.update(
                (task, (phase, reason))
                for task, phase, reason in cursor.execute(
                    f"SELECT task_id, phase, reason FROM main.native_jobs "
                    f"WHERE task_id IN ({placeholders})",
                    batch,
                )
            )
        except sqlite3.OperationalError as error:
            if str(error) != "no such table: main.native_jobs":
                raise
            return {}
    return facts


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


@contextmanager
def _scheduled_write(conn: sqlite3.Connection, db: Path, pin: NativeDatabasePin):
    pin.check(db)
    with _write(conn):
        yield
        pin.check(db)
    pin.check(db)


def _spawn_args(module: str) -> list[str]:
    return [sys.executable, "-B", "-E", "-s", "-m", module]


def _managed_root() -> Path:
    if __package__ == "dispatcher":
        from paths import get_workspaces_root
    else:
        from ..paths import get_workspaces_root
    return get_workspaces_root().resolve()


def _spawn_runner(command: list[str]) -> None:
    subprocess.Popen(
        command,
        cwd=_ROOT,
        env=_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        umask=0o077,
    )


def _managed_workspace_overlap(job: sqlite3.Row, managed: Path) -> bool:
    resolved_managed = managed.resolve()
    for key in ("workspace", "state", "cgroup"):
        path = Path(job[key])
        if _overlap(path, managed) or _overlap(path.resolve(), resolved_managed):
            return True
    return False


def _managed_workspace_refusal(job: sqlite3.Row, managed: Path | None) -> str | None:
    try:
        if managed is None:
            managed = _managed_root()
        if _managed_workspace_overlap(job, managed):
            return "managed_workspace_overlap"
    except (OSError, RuntimeError):
        return _MANAGED_WORKSPACE_RESOLUTION_FAILED
    return None


def _current_start(conn, db, pin, job, state, lock, expected=None) -> bool:
    _check_runner_lock(job["state"], state, lock, expected)
    pin.check(db)
    return (
        conn.execute(
            "SELECT * FROM native_jobs WHERE task_id = ? AND incarnation = ? "
            "AND phase = 'starting' AND cancel_requested = 0",
            (job["task_id"], job["incarnation"]),
        ).fetchone()
        == job
    )


def _hold_starting(conn, job, reason) -> None:
    conn.execute(
        "UPDATE native_jobs SET phase = 'held', reason = ? WHERE task_id = ? "
        "AND incarnation = ? AND phase = 'starting' AND cancel_requested = 0 "
        "AND runner_start_deadline_ns IS ?",
        (reason, job["task_id"], job["incarnation"], job["runner_start_deadline_ns"]),
    )


def _park_starting_launch(conn, db, pin, job, state, lock, expected=None) -> None:
    with _scheduled_write(conn, db, pin):
        if _current_start(conn, db, pin, job, state, lock, expected):
            _hold_starting(conn, job, "scheduler_launch_failed")


def _pending_start_expired(launch_boot: str, deadline: int) -> bool:
    return (
        launch_boot != native_intake_systemd.boot_id()
        or time.monotonic_ns() >= deadline
    )


def _launch_starting_runner(conn, db, pin, job, command, managed, boot) -> None:
    task, incarnation = job["task_id"], job["incarnation"]
    deadline = job["runner_start_deadline_ns"]
    launch_boot, lock_identity = (
        _runner_start_lock(job) if deadline is not None else (None, None)
    )
    if deadline is not None and not _pending_start_expired(launch_boot, deadline):
        # Ordinary observation must not contend with the one outstanding runner.
        return
    with _state_dir(job["state"]) as state:
        with _existing_runner_lock(state, expected=lock_identity) as lock:
            if lock is None:
                return
            if deadline is not None:
                with _scheduled_write(conn, db, pin):
                    if _current_start(
                        conn, db, pin, job, state, lock, lock_identity
                    ) and _pending_start_expired(launch_boot, deadline):
                        _hold_starting(conn, job, "runner_start_unconfirmed")
                return
            if not _current_start(conn, db, pin, job, state, lock):
                return
            lock_identity = (*_pins._identity(os.fstat(lock)), None)
            try:
                broker = _runner_binding(state, db, job)
                if broker.get("boot_id") != boot:
                    raise LaneRefused(
                        "native runner broker is not from the current boot"
                    )
                automated = "intake_id" in broker
                if automated:
                    with _runner_keeper(state, broker), _scheduled_write(conn, db, pin):
                        if not _current_start(conn, db, pin, job, state, lock):
                            return
                        if reason := _managed_workspace_refusal(job, managed):
                            _hold_starting(conn, job, reason)
                            return
                        lock_identity = _prepare_runner_lock(job["state"], state, lock)
                        device, inode, token = lock_identity
                        deadline = time.monotonic_ns() + _RUNNER_START_GRACE_NS
                        if not conn.execute(
                            "UPDATE native_jobs SET runner_start_deadline_ns = ?, "
                            "runner_start_lock = ? WHERE task_id = ? AND incarnation = ? "
                            "AND phase = 'starting' "
                            "AND cancel_requested = 0 AND runner_start_deadline_ns IS NULL",
                            (
                                deadline,
                                json.dumps(
                                    (
                                        broker["boot_id"],
                                        device,
                                        inode,
                                        token.decode("ascii"),
                                    )
                                ),
                                task,
                                incarnation,
                            ),
                        ).rowcount:
                            return
                        job = _job(conn, task)
            except NativeDatabaseRefused:
                raise
            except _BROKER_ERRORS:
                _park_starting_launch(conn, db, pin, job, state, lock, lock_identity)
                return

        # The original runner must be able to take the lock as soon as it
        # starts. Neither a lost response nor a crash here allows a resend.
        pin.check(db)
        try:
            if automated:
                native_intake_systemd.launch_runner(
                    incarnation,
                    [*command, f"--start-deadline-ns={deadline}"],
                    cwd=_ROOT,
                    environment=_ENV,
                )
            else:
                _spawn_runner(command)
        except native_intake_systemd.RunnerLaunchUnconfirmed:
            return
        except _BROKER_ERRORS:
            with _existing_runner_lock(state, expected=lock_identity) as lock:
                if lock is not None:
                    _park_starting_launch(
                        conn, db, pin, job, state, lock, lock_identity
                    )


def _valid_boot_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and native_intake_systemd._BOOT.fullmatch(value) is not None
        and bool(value.strip("0-"))
    )


def _runner_start_lock(job: sqlite3.Row) -> tuple[str, _RunnerLockIdentity]:
    payload = job["runner_start_lock"]
    fields = json.loads(payload) if isinstance(payload, str) else None
    if not isinstance(fields, list) or len(fields) != 4:
        raise LaneRefused("invalid native runner start lock identity")
    boot, device, inode, token = fields
    if not (
        _valid_boot_id(boot)
        and type(device) is int
        and device >= 0
        and type(inode) is int
        and inode >= 0
        and isinstance(token, str)
        and token.isascii()
        and _RUNNER_LOCK_TOKEN.fullmatch(token_bytes := token.encode("ascii"))
    ):
        raise LaneRefused("invalid native runner start lock identity")
    return boot, (device, inode, token_bytes)


def _scheduled_db(conn: sqlite3.Connection, db_path: Path) -> Path:
    """Check SQLite's reported main pathname in addition to the descriptor pin."""
    db = db_path.resolve(strict=True)
    main_file = next(
        name
        for _, schema, name in conn.execute("PRAGMA database_list")
        if schema == "main"
    )
    if not main_file or Path(main_file).resolve(strict=True) != db:
        raise LaneRefused(
            "scheduler connection does not identify the supplied native lane database"
        )
    return db


def _boot_hold_reason(
    db: Path, db_info: os.stat_result, job: sqlite3.Row, boot: str, intent_ready: bool
) -> str | None:
    fields = job.keys()
    deadline = (
        job["runner_start_deadline_ns"]
        if "runner_start_deadline_ns" in fields
        else None
    )
    start_lock = job["runner_start_lock"] if "runner_start_lock" in fields else None
    if deadline is not None or start_lock is not None:
        # A visible but uncommitted migration does not authenticate the intent.
        # A corrupt intent cannot be quietly replaced by weaker evidence.
        if (
            not intent_ready
            or type(deadline) is not int
            or deadline <= 0
            or start_lock is None
        ):
            return None
        try:
            launch_boot, _ = _runner_start_lock(job)
        except (ValueError, RecursionError):
            return None
        if launch_boot != boot:
            return _PREVIOUS_BOOT
    else:
        launch_boot = None

    packaged = job["phase"] == "packaged" and job["drained"] == 1
    if launch_boot is not None and not packaged:
        return None

    try:
        broker = _boot_broker_pin(db, db_info, job)
    except (OSError, ValueError, RecursionError):
        return None
    if broker is None:
        return None
    broker_boot = broker["boot_id"]
    if launch_boot is not None and broker_boot != launch_boot:
        return None
    if broker_boot != boot:
        return _PREVIOUS_BOOT
    if not packaged:
        return None

    path, device, inode = broker["cgroup"]
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return _PACKAGED_BINDING_LOST
    except OSError:
        return None
    if not stat.S_ISDIR(current.st_mode) or (device, inode) != _pins._identity(current):
        return _PACKAGED_BINDING_LOST
    return None


def _reconcile_boot_holds(
    conn: sqlite3.Connection, db: Path, pin: NativeDatabasePin, boot: str
) -> set[str]:
    from .worktree import _checkout_file_lock, _task_checkout_lock_path

    db_info = pin.check(db)
    intent_ready = _runner_start_schema_ready(conn, _RUNNER_INTENT_COLUMNS)
    jobs = conn.execute(
        "SELECT * FROM main.native_jobs WHERE phase IN ('queued', 'starting', 'running', 'packaged') "
        "OR (phase = 'held' AND reason IS NOT ? AND reason IS NOT ?)",
        _BOOT_HOLD_REASONS,
    ).fetchall()
    deferred: set[str] = set()
    for job in jobs:
        reason = _boot_hold_reason(db, db_info, job, boot, intent_ready)
        if reason is None:
            continue
        task = job["task_id"]
        # Publication uses this lock across remote effects. Take it before
        # opening a writer transaction, without touching the legacy task row.
        with _checkout_file_lock(_task_checkout_lock_path(conn, db, task)) as lock:
            if lock is None:
                deferred.add(task)
                continue
            with _scheduled_write(conn, db, pin):
                # The file lock may be on a replacement inode. A durable
                # publication fence still blocks reconciliation in that case.
                if (
                    _has_table(conn.cursor(), "zf_checkout_fences")
                    and conn.execute(
                        "SELECT 1 FROM main.zf_checkout_fences WHERE task_id = ?",
                        (task,),
                    ).fetchone()
                    is not None
                ):
                    deferred.add(task)
                    continue
                current = conn.execute(
                    "SELECT * FROM main.native_jobs WHERE task_id = ?", (task,)
                ).fetchone()
                if (
                    current is None
                    or current != job
                    or _boot_hold_reason(
                        db,
                        db_info,
                        current,
                        boot,
                        _runner_start_schema_ready(conn, _RUNNER_INTENT_COLUMNS),
                    )
                    != reason
                ):
                    deferred.add(task)
                    continue
                pin.check(db)
                # Neither proof establishes a broker outcome, drains a
                # generation, or transfers it.
                conn.execute(
                    "UPDATE main.native_jobs SET phase = 'held', reason = ? "
                    "WHERE task_id = ? AND incarnation = ?",
                    (reason, task, job["incarnation"]),
                )
    return deferred


def tick_native_lane(
    conn: sqlite3.Connection, db_path: Path, pin: NativeDatabasePin | None
) -> int:
    """Reserve one native job or poll its receipt without admitting a builder."""
    if not native_dispatch_enabled():
        return 0
    if pin is None or conn.in_transaction:
        raise LaneRefused(
            "native scheduling requires a pinned database outside a transaction"
        )
    db_info = pin.check(db_path)
    db = _scheduled_db(conn, db_path)
    if not _has_table(conn.cursor(), "native_jobs"):
        return 0
    try:
        boot = native_intake_systemd.boot_id()
    except (OSError, ValueError) as error:
        _LOG.warning("Cannot read native boot identity: %s", error)
        return 0
    if not _valid_boot_id(boot):
        return 0
    deferred = _reconcile_boot_holds(conn, db, pin, boot)
    claimed = 0
    with _scheduled_write(conn, db, pin):
        job = conn.execute(
            "SELECT * FROM main.native_jobs WHERE phase IN ('starting', 'running') LIMIT 1"
        ).fetchone()
        if job is None:
            job = conn.execute(
                "SELECT * FROM main.native_jobs WHERE phase = 'queued' AND NOT EXISTS ("
                "SELECT 1 FROM main.native_jobs WHERE phase = 'held' AND drained = 0 "
                "AND reason IS NOT ?) ORDER BY created_at, task_id LIMIT 1",
                (_PREVIOUS_BOOT,),
            ).fetchone()
        if job is None or job["task_id"] in deferred:
            return 0
        task, phase, incarnation = job["task_id"], job["phase"], job["incarnation"]
        if phase != "running" and not _runner_admission_ready(conn):
            _LOG.warning("Native runner admission requires database migration 0006")
            return 0
        if phase != "running":
            try:
                managed = _managed_root()
            except (OSError, RuntimeError):
                reason = _MANAGED_WORKSPACE_RESOLUTION_FAILED
            else:
                reason = _managed_workspace_refusal(job, managed)
            pin.check(db)
            if phase == "starting" and reason is not None:
                # Revoke admission under the same writer lock used to admit the
                # runner, independently of flock. This proves no drain.
                _hold_starting(conn, job, reason)
                return 0
        if phase == "queued":
            next_phase = "held" if reason is not None else "starting"
            updated = conn.execute(
                "UPDATE native_jobs SET phase = ?, reason = ? WHERE task_id = ? "
                "AND incarnation = ? AND phase = 'queued' AND cancel_requested = 0",
                (next_phase, reason, task, incarnation),
            )
            if reason is not None or not updated.rowcount:
                return 0
            claimed = 1
            job = _job(conn, task)
    command = [
        *_spawn_args("dispatcher.native_lane"),
        "_run",
        "--db",
        str(db),
        f"--db-device={db_info.st_dev}",
        f"--db-inode={db_info.st_ino}",
        f"--task={task}",
        f"--incarnation={incarnation}",
    ]
    if phase == "running":
        pin.check(db)
        try:
            _spawn_runner([*command, "--reconcile-only"])
        except OSError:
            pass
        finally:
            pin.check(db)
        return 0

    command.append(f"--managed-root={managed}")
    try:
        _launch_starting_runner(conn, db, pin, job, command, managed, boot)
    except NativeDatabaseRefused:
        raise
    except _BROKER_ERRORS as error:
        _LOG.warning("Cannot check native runner start for %s: %s", task, error)
        # A missing initial state/lock must not strand an unissued reservation.
        # Never treat an unavailable lock as evidence against a recorded launch.
        if job["runner_start_deadline_ns"] is None:
            with _scheduled_write(conn, db, pin):
                conn.execute(
                    "UPDATE native_jobs SET phase = 'held', reason = 'scheduler_launch_failed' "
                    "WHERE task_id = ? AND incarnation = ? AND phase = 'starting' "
                    "AND cancel_requested = 0 AND runner_start_deadline_ns IS NULL",
                    (task, incarnation),
                )
    finally:
        pin.check(db)
    return claimed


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
    return _owner_record(db, task, incarnation, info)


def _owner_record(db: Path, task: str, incarnation: str, info: os.stat_result) -> dict:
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


def _read_broker_pin(
    registry: int,
    key: str,
    paths: list[str],
    *,
    intake_id: str | None = None,
    discover_intake: bool = False,
) -> dict:
    broker = _pins._read_owner(registry, key)
    if discover_intake:
        intake_id = broker.get("intake_id")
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
    if broker.get("mode") != "pipeline" or broker.get("locations") != paths:
        raise LaneRefused("native broker pin does not match the enrolled pipeline")
    return broker


def _verify_broker_pin(
    registry: int,
    key: str,
    locations,
    *,
    intake_id: str | None = None,
    discover_intake: bool = False,
) -> dict:
    paths = list(map(str, locations))
    broker = _read_broker_pin(
        registry, key, paths, intake_id=intake_id, discover_intake=discover_intake
    )
    for label, path in zip(("workspace", "state", "cgroup"), paths):
        info = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISDIR(info.st_mode)
            or Path(path).resolve(strict=True) != Path(path)
            or broker.get(label) != [path, info.st_dev, info.st_ino]
        ):
            raise LaneRefused("native broker pin does not match the enrolled pipeline")
    return broker


def _registry_record(owner: dict, locations) -> tuple[str, dict]:
    _pins._check_registry_separation(locations)
    return _pins._workspace_key(locations[0]), {
        **owner,
        "locations": list(map(str, locations)),
    }


def _boot_broker_pin(
    db: Path, db_info: os.stat_result, job: sqlite3.Row
) -> dict | None:
    paths = [job["workspace"], job["state"], job["cgroup"]]
    if any(
        not isinstance(path, str)
        or "\0" in path
        or not Path(path).is_absolute()
        or ".." in Path(path).parts
        or str(Path(path)) != path
        for path in paths
    ):
        return None
    _pins._check_registry_separation(paths)
    owner = {
        **_owner_record(db, job["task_id"], job["incarnation"], db_info),
        "locations": paths,
    }
    # Registry pins outlive the checkout paths. Prefer the exact live workspace
    # key when available, otherwise locate the durable owner without opening
    # the old workspace, private state, cgroup, or any broker receipt.
    prefix = _pins._PREFIXES[0]
    with _pins._registry(create=False) as registry:
        key = None
        try:
            live_key = _pins._workspace_key(paths[0])
            _pins._check_owner(registry, owner, name=live_key)
        except (OSError, ValueError, RuntimeError):
            for name in os.listdir(registry):
                if not name.startswith(prefix) or not name.endswith(".json"):
                    continue
                try:
                    _pins._check_owner(registry, owner, name=name)
                except (OSError, ValueError, RecursionError):
                    continue
                if key is not None:
                    return None
                key = name
        else:
            key = live_key
        if key is None:
            return None
        broker = _read_broker_pin(
            registry, f"broker-{key}", paths, discover_intake=True
        )

    if type(broker.get("version")) is not int or broker["version"] != 1:
        return None
    if not _valid_boot_id(broker.get("boot_id")):
        return None
    for label, path in zip(("workspace", "state", "cgroup"), paths):
        pin = broker.get(label)
        if (
            not isinstance(pin, list)
            or len(pin) != 3
            or pin[0] != path
            or any(type(value) is not int or value < 0 for value in pin[1:])
        ):
            return None
    _, device, inode = broker["workspace"]
    if key != f"{prefix}{device}-{inode}.json":
        return None
    return broker


def _check_registry(
    owner: dict,
    locations,
    *,
    reserve=False,
    job_fd=None,
    before_reserve=None,
    intake_id: str | None = None,
) -> None:
    key, record = _registry_record(owner, locations)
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


def _runner_binding(
    state: int, db: Path, job: sqlite3.Row, *, db_fd: int | None = None
) -> dict:
    locations = job["workspace"], job["state"], job["cgroup"]
    owner = _owner(db, job["task_id"], job["incarnation"], db_fd=db_fd)
    _pins._check_owner(state, owner)
    key, record = _registry_record(owner, locations)
    with _pins._registry(create=False) as registry:
        _pins._check_owner(registry, record, name=key)
        broker = _verify_broker_pin(
            registry, f"broker-{key}", locations, discover_intake=True
        )
    if broker["state"][1:] != list(_pins._identity(os.fstat(state))):
        raise LaneRefused("native runner state directory identity changed")
    return broker


@contextmanager
def _runner_keeper(state: int, broker: dict, *, expected=None):
    from . import native_intake as intake

    state_path = Path(broker["state"][0])
    parent = state_path.parent
    unit = f"zerofactory-native-intake-{broker['intake_id']}.service"
    with _state_dir(parent) as directory:
        fd = os.open(
            intake._KEEPER,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
        # Keep this fd pinned across the build so a replaced receipt cannot
        # reuse its inode and be mistaken for the admitted keeper.
        with os.fdopen(fd, "rb") as receipt:
            info = os.fstat(fd)
            _pins._check_private_file(info)
            keeper = json.load(receipt)
            binding = keeper, _pins._identity(info)
            if (
                not isinstance(keeper, dict)
                or (expected is not None and binding != expected)
                or state_path.name != intake._STATE
                or keeper.get("unit") != unit
                or keeper.get("boot_id") != broker.get("boot_id")
                or keeper.get("boot_id") != native_intake_systemd.boot_id()
                or keeper.get("job_dir") != str(parent)
                or keeper.get("job_dir_inode")
                != list(_pins._identity(os.fstat(directory)))
                or keeper.get("cgroup") != broker["cgroup"][0]
                or keeper.get("cgroup_inode") != broker["cgroup"][1:]
                or not os.path.samestat(
                    os.fstat(state),
                    os.stat(intake._STATE, dir_fd=directory, follow_symlinks=False),
                )
            ):
                raise LaneRefused(
                    "native runner keeper does not match the enrolled intake"
                )
            native_intake_systemd.verify(unit, keeper)
            current = os.fstat(fd)
            _pins._check_private_file(current)
            if (
                current.st_ctime_ns != info.st_ctime_ns
                or current.st_mtime_ns != info.st_mtime_ns
                or not os.path.samestat(current, (parent / intake._KEEPER).lstat())
            ):
                raise LaneRefused("native runner keeper receipt identity changed")
            yield binding


def _read_runner_lock_token(fd: int) -> bytes:
    return os.pread(fd, 2 * _RUNNER_LOCK_TOKEN_BYTES + 1, 0)


def _verify_runner_lock_identity(fd: int, expected: _RunnerLockIdentity) -> None:
    device, inode, token = expected
    if _pins._identity(os.fstat(fd)) != (device, inode) or (
        token is not None and _read_runner_lock_token(fd) != token
    ):
        raise LaneRefused("native runner start no longer has its original lock")


def _check_runner_lock(
    path: str, state: int, lock: int, expected: _RunnerLockIdentity | None = None
) -> None:
    if not os.path.samestat(os.fstat(state), os.stat(path, follow_symlinks=False)):
        raise LaneRefused("native runner state directory identity changed")
    _pins._check_inherited_lock(state, lock)
    if expected is not None:
        _verify_runner_lock_identity(lock, expected)


def _prepare_runner_lock(path: str, state: int, lock: int) -> tuple[int, int, bytes]:
    # Only issuance needs a writable fd, and never creates a new lock. The
    # read-only descriptor continues to hold the original flock.
    writable = os.open(_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
    try:
        _pins._check_inherited_lock(state, writable)
        original = os.fstat(lock)
        if not os.path.samestat(original, os.fstat(writable)):
            raise LaneRefused("native runner start no longer has its original lock")
        token = _read_runner_lock_token(lock)
        if not token:
            token = secrets.token_hex(_RUNNER_LOCK_TOKEN_BYTES).encode("ascii")
            if os.pwrite(writable, token, 0) != len(token):
                raise LaneRefused(
                    "native runner start lock identity write was incomplete"
                )
        elif not _RUNNER_LOCK_TOKEN.fullmatch(token):
            raise LaneRefused("invalid native runner start lock identity")
        # Re-establish durability even if a prior issuer initialized the file
        # and crashed before committing its launch intent.
        os.fsync(writable)
        expected = (*_pins._identity(original), token)
        _check_runner_lock(path, state, lock, expected)
        return expected
    finally:
        os.close(writable)


@contextmanager
def _existing_runner_lock(
    state: int, *, expected: _RunnerLockIdentity | None = None, retry_delay=None
):
    fd = os.open(_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
    try:
        if expected is not None and _pins._identity(os.fstat(fd)) != expected[:2]:
            raise LaneRefused("native runner start no longer has its original lock")
        while True:
            with _runner_lock(state, inherited_fd=fd) as lock:
                if lock is not None:
                    if expected is not None:
                        _verify_runner_lock_identity(lock, expected)
                    yield lock
                    return
            if retry_delay is None or not (delay := retry_delay()):
                break
            time.sleep(delay)
            if not retry_delay():
                break
        yield None
    finally:
        os.close(fd)


def _verify_job_owner(
    state: int, db: Path, job: sqlite3.Row, *, db_fd: int | None = None
) -> None:
    owner = _owner(db, job["task_id"], job["incarnation"], db_fd=db_fd)
    _pins._check_owner(state, owner)
    _check_registry(owner, (job["workspace"], job["state"], job["cgroup"]))


def _task_board(
    conn: sqlite3.Connection, row: sqlite3.Row, *, intake: bool
) -> sqlite3.Row:
    board = conn.execute(
        "SELECT * FROM boards WHERE slug = ?", (row["board_slug"],)
    ).fetchone()
    if board is None or not row["board_slug"]:
        raise LaneRefused("enrollment requires an existing board")
    if intake and board["automerge"] != 0:
        raise LaneRefused("board auto-merge must be off for native intake")
    return board


def _snapshot(
    conn: sqlite3.Connection, task: str, *, intake: bool = False
) -> tuple[sqlite3.Row, sqlite3.Row]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
    if row is None or row["status"] != "blocked" or row["assignee"] != "human":
        raise LaneRefused("enrollment requires an existing blocked/human task")
    return row, _task_board(conn, row, intake=intake)


def _pristine_identity(conn: sqlite3.Connection, row: sqlite3.Row, meta) -> None:
    from .config import _paths

    task = row["id"]
    reason = row["blocked_reason"]
    allowed_metadata = {"blocked_reason", "blocked_reason_type", "category"}
    if not (
        isinstance(meta, dict)
        and meta.keys() <= allowed_metadata
        and ("category" not in meta or meta["category"] == "bug-fix")
        and meta.get("blocked_reason_type", "human-gate") == "human-gate"
        and ("blocked_reason" not in meta or isinstance(meta["blocked_reason"], str))
        and ("blocked_reason" not in meta or meta["blocked_reason"] == reason)
        and (reason is None or isinstance(reason, str))
        and _paths.normalize_blocked_reason_type(reason) == "human-gate"
        and not row["tenant"]
        and row["workspace_kind"] in (None, "worktree")
        and row["branch_name"] in (None, f"task/{task}")
        and all(
            row[key] is None
            for key in ("workspace_path", "pr_url", "worker_pid", "started_at")
        )
    ):
        message = "task has legacy identity, metadata, or workspace state"
        if isinstance(meta, dict) and (unsupported := meta.keys() - allowed_metadata):
            raise _UnsupportedIntakeMetadata(message, unsupported)
        raise LaneRefused(message)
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


def _pristine(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    raw_meta = row["metadata"]
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else None
    _pristine_identity(conn, row, meta)
    task = row["id"]
    if row["branch_name"] is not None:
        reason = row["blocked_reason"]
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
    snapshot = _snapshot(conn, task, intake=intake)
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
    job: sqlite3.Row,
    phase: str,
    reason=None,
    *,
    drained=False,
    cancelling=False,
):
    with conn:
        conn.execute(
            "UPDATE native_jobs SET phase = ?, reason = ?, drained = ? "
            "WHERE task_id = ? AND incarnation = ? AND cancel_requested = ? AND phase = ? "
            "AND (phase = 'running' OR reason = 'cancel_pending')",
            (
                phase,
                reason,
                int(drained),
                job["task_id"],
                job["incarnation"],
                int(cancelling),
                "held" if cancelling else "running",
            ),
        )


def _settle_packaged(conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    # An exact package receipt defeats a cancellation that lost at the broker.
    # Publishability and removal of its pending cancellation are one DB write.
    with conn:
        conn.execute(
            "UPDATE native_jobs SET phase = 'packaged', reason = NULL, drained = 1, "
            "cancel_requested = 0 WHERE task_id = ? AND incarnation = ? AND ("
            "(phase = 'running' AND cancel_requested = 0) OR "
            "(phase = 'held' AND cancel_requested = 1 AND reason = 'cancel_pending'))",
            (job["task_id"], job["incarnation"]),
        )


def _reconcile(
    conn: sqlite3.Connection, job: sqlite3.Row, lock: int, reason: str, check_receipt
) -> None:
    try:
        _, number, phase = _pipeline(job, "status", lock=lock)
    except _BROKER_ERRORS:
        number, phase = 0, "unknown"
    check_receipt()
    if (number, phase) == (3, "packaged"):
        _settle_packaged(conn, job)
        return
    lane_phase = _DRAINED_PHASES.get((number, phase))
    _finish(
        conn,
        job,
        lane_phase or "held",
        reason if lane_phase in (None, "held") else None,
        drained=lane_phase is not None,
    )


def _run(
    conn: sqlite3.Connection,
    db: Path,
    task: str,
    *,
    incarnation: str,
    reconcile_only: bool = False,
    db_fds: tuple[int, int] | None = None,
    managed_root: Path | None = None,
    start_deadline_ns: int | None = None,
) -> None:
    lane_phase = "running" if reconcile_only else "starting"

    def check_db():
        if db_fds is not None:
            _verify_intake_db(conn, db, *db_fds)

    def current_job():
        check_db()
        return conn.execute(
            "SELECT * FROM native_jobs WHERE task_id = ? AND incarnation = ? "
            "AND phase = ? AND cancel_requested = 0",
            (task, incarnation, lane_phase),
        ).fetchone()

    job = current_job()
    if job is None:
        return
    if not reconcile_only:
        if not _runner_admission_ready(conn):
            raise LaneRefused(
                "native runner admission requires database migration 0006"
            )
        boot = native_intake_systemd.boot_id()
        if not _valid_boot_id(boot):
            raise LaneRefused("invalid host boot ID")
    deadline = (
        job["runner_start_deadline_ns"] if "runner_start_lock" in job.keys() else None
    )
    if not reconcile_only and start_deadline_ns != deadline:
        return
    launch_boot, lock_identity = (
        _runner_start_lock(job) if deadline is not None else (None, None)
    )

    pending_start = not reconcile_only and deadline is not None

    def start_remaining() -> int:
        if deadline is None or launch_boot != native_intake_systemd.boot_id():
            return 0
        return max(0, deadline - time.monotonic_ns())

    def retry_delay() -> float:
        if current_job() != job:
            return 0
        return min(0.02, start_remaining() / 1_000_000_000)

    def current_attempt() -> bool:
        return current_job() == job and (not pending_start or start_remaining() > 0)

    # Only a command matching the committed automated intent can wait for the
    # lock. Manual runners and receipt reconciliation stay nonblocking.
    retry = retry_delay if pending_start else None
    if pending_start and not start_remaining():
        return

    db_fd = db_fds[0] if db_fds is not None else None
    lock = None
    with ExitStack() as stack:
        try:
            state = stack.enter_context(_state_dir(job["state"]))
            lock = stack.enter_context(
                _existing_runner_lock(state, expected=lock_identity, retry_delay=retry)
            )
            if lock is None or not current_attempt():
                return
            broker = _runner_binding(state, db, job, db_fd=db_fd)

            def check_binding():
                if _runner_binding(state, db, job, db_fd=db_fd) != broker:
                    raise LaneRefused("native runner intake binding changed")
                _check_runner_lock(job["state"], state, lock, lock_identity)
                check_db()

            check_receipt = check_binding if lock_identity is not None else check_db
            if reconcile_only:
                if current_job() == job:
                    _reconcile(conn, job, lock, "interrupted", check_receipt)
                return

            if broker.get("boot_id") != boot:
                return
            automated = "intake_id" in broker
            if automated != (deadline is not None):
                return
            keeper = None
            if automated:
                if launch_boot != broker.get("boot_id"):
                    return
                keeper = stack.enter_context(_runner_keeper(state, broker))
            with _write(conn):
                _check_runner_lock(job["state"], state, lock, lock_identity)
                if not current_attempt():
                    return
                if reason := _managed_workspace_refusal(job, managed_root):
                    _hold_starting(conn, job, reason)
                    return
                check_binding()
                if pending_start and not start_remaining():
                    return
                if not conn.execute(
                    "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
                    "WHERE task_id = ? AND incarnation = ? AND phase = 'starting' "
                    "AND cancel_requested = 0 AND runner_admission_version = 0 "
                    "AND runner_start_deadline_ns IS ?",
                    (task, incarnation, deadline),
                ).rowcount:
                    return
                lane_phase = "running"
                job = current_job()
            if job is None or current_job() != job:
                return
            if automated:
                with _runner_keeper(state, broker, expected=keeper):
                    check_binding()
            else:
                check_binding()
            if current_job() != job:
                return
            ticket = incarnation, job["generation"]
            try:
                _, number, phase = _pipeline(
                    job, "dispatch", ticket, json.loads(job["builder_argv"]), lock=lock
                )
                if (number, phase) != (1, "built"):
                    raise LaneRefused("missing exact builder result")
            except _BROKER_ERRORS:
                check_receipt()
                _reconcile(conn, job, lock, "builder_failed", check_receipt)
                return
            if automated:
                if current_job() != job:
                    return
                with _runner_keeper(state, broker, expected=keeper):
                    check_binding()
            if current_job() != job:
                return
            reason = "package_receipt_unconfirmed"
            try:
                _pipeline(
                    job, "package", ticket, json.loads(job["check_argv"]), lock=lock
                )
            except _BROKER_ERRORS:
                reason = "packager_failed"
            check_receipt()
            _reconcile(conn, job, lock, reason, check_receipt)
        except _BROKER_ERRORS:
            # An outstanding launch belongs to expiry; an admitted runner
            # with an unavailable lock cannot be assumed to have exited.
            if deadline is None or (lane_phase == "running" and lock is not None):
                check_db()
                with _write(conn):
                    if current_job() == job:
                        conn.execute(
                            "UPDATE native_jobs SET phase = 'held', "
                            "reason = 'runner_binding_unavailable' WHERE task_id = ? "
                            "AND incarnation = ? AND phase = ? AND cancel_requested = 0",
                            (task, incarnation, lane_phase),
                        )
            raise


def _refuse_boot_hold(job: sqlite3.Row) -> None:
    if job["phase"] == "held" and job["reason"] in _BOOT_HOLD_REASONS:
        raise LaneRefused(f"native job remains held: {job['reason']}")


def _cancel(conn: sqlite3.Connection, db: Path, task: str) -> dict:
    with _write(conn):
        job = _job(conn, task)
        _refuse_boot_hold(job)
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
                _settle_packaged(conn, job)
                raise LaneRefused("job already has a durable local package")
            if (number, phase) == (3, "incomplete"):
                _finish(
                    conn,
                    job,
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
                            job,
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
    _finish(conn, job, "cancelled", drained=True, cancelling=True)
    return {"task_id": task, "phase": "cancelled"}


def _archive_native_job(
    conn: sqlite3.Connection, job: sqlite3.Row, broker_number: int, broker_phase: str
) -> None:
    """Archive and release a revalidated job in the caller's locked write transaction."""
    if not _runner_admission_ready(conn):
        raise LaneRefused("native retirement requires database migration 0006")
    conn.execute(
        "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, "
        "state, cgroup, incarnation, generation, builder_argv, check_argv, "
        "phase, cancel_requested, drained, reason, created_at, "
        "runner_start_deadline_ns, runner_start_lock, runner_admission_version, "
        "broker_number, broker_phase, retired_at) "
        "VALUES (:task_id, :board_slug, :workspace, :state, :cgroup, :incarnation, "
        ":generation, :builder_argv, :check_argv, :phase, :cancel_requested, "
        ":drained, :reason, :created_at, :runner_start_deadline_ns, :runner_start_lock, "
        ":runner_admission_version, :broker_number, :broker_phase, :retired_at)",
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
    if not _runner_admission_ready(conn):
        raise LaneRefused("native retirement requires database migration 0006")

    checkout_lock = _task_checkout_lock_path(conn, db, task)
    with _checkout_file_lock(checkout_lock) as legacy_lock:
        if legacy_lock is None:
            raise LaneRefused("task checkout is already in use")
        if not native_owned(conn.cursor(), task) and _archived(conn, task):
            return result
        job = _job(conn, task)
        _refuse_boot_hold(job)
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
        elif action == "_run":
            sub.add_argument("--incarnation", required=True)
            sub.add_argument("--reconcile-only", action="store_true")
            sub.add_argument("--db-device", type=int)
            sub.add_argument("--db-inode", type=int)
            sub.add_argument("--managed-root", type=Path)
            sub.add_argument("--start-deadline-ns", type=int)
    args = parser.parse_args(argv)
    if not args.task or "\0" in args.task:
        parser.error("--task requires a nonempty task identifier")
    if args.action == "_run":
        if re.fullmatch(r"[0-9a-f]{32}", args.incarnation) is None:
            parser.error("--incarnation must identify an exact native pipeline")
        if (args.db_device is None) != (args.db_inode is None):
            parser.error("--db-device and --db-inode must be paired")
        if args.managed_root is not None and not args.managed_root.is_absolute():
            parser.error("--managed-root must be an absolute path")
    try:
        if args.action != "status" and (sys.platform != "linux" or os.geteuid() == 0):
            raise LaneRefused("native lane requires an unprivileged Linux user")
        db = args.db.resolve(strict=True)
        if args.action in ("enroll", "_run"):
            from .native_intake import _open_intake_db, _pin_db

            with _pin_db(db) as db_fd, _open_intake_db(db, db_fd) as (conn, sqlite_fd):
                if args.action == "_run":
                    if args.db_device is not None and _pins._identity(
                        os.fstat(db_fd)
                    ) != (args.db_device, args.db_inode):
                        raise LaneRefused("scheduled native database identity changed")
                    _run(
                        conn,
                        db,
                        args.task,
                        incarnation=args.incarnation,
                        reconcile_only=args.reconcile_only,
                        db_fds=(db_fd, sqlite_fd),
                        managed_root=args.managed_root,
                        start_deadline_ns=args.start_deadline_ns,
                    )
                    return 0
                result = _enroll(conn, db, args, db_fds=(db_fd, sqlite_fd))
        else:
            with closing(_connect(db)) as conn:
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
