"""Throwaway database seeding and the live fake worker used by scenarios.

Everything here writes only under the harness's temporary directory. The
fake worker is a real, harness-owned ``sleep`` process carrying the worker
group-token and execution-id environment, so the board's pipeline status
accepts it as the task's active worker — the same evidence a real
dispatcher-tracked worker presents.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

BOARD = "parity"
REPO_ALIAS = "main"
TODO_ID = "zf-parity-todo"
STOP_ID = "zf-parity-stoppable"
STOP_TITLE = "Parity stoppable task"
QUEUED_TITLE = "Parity queued task"
BLOCKED_ID = "zf-parity-blocked"


def seed_database(db_path: Path) -> None:
    """Create the schema and the fixture board and tasks in the throwaway DB."""
    os.environ["ZEROFACTORY_DB"] = str(db_path)
    from dashboard.db import (
        init_db,
    )  # imported lazily: needs the plugin tree on sys.path
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    init_db()
    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        # The worker-stop ledger is created by the dispatcher, not by init_db;
        # without it read_facts()'s missing-table fallback treats every task
        # as stopped and no worker can ever be confirmed.
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.commit()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES (?, ?, ?)",
            (BOARD, now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES (?, ?, 'https://example.com/parity.git', ?, ?)",
            (BOARD, REPO_ALIAS, now, now),
        )
        conn.executemany(
            "INSERT INTO tasks (id, board_slug, repo_alias, title, status, assignee, priority, "
            "tags, metadata, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, '[]', '{}', ?, ?)",
            [
                (
                    TODO_ID,
                    BOARD,
                    REPO_ALIAS,
                    QUEUED_TITLE,
                    "todo",
                    "zf-builder",
                    "P2",
                    now,
                    now,
                ),
                (
                    BLOCKED_ID,
                    BOARD,
                    REPO_ALIAS,
                    "Parity blocked task",
                    "blocked",
                    "human",
                    "P3",
                    now,
                    now,
                ),
            ],
        )
        conn.commit()


@dataclass
class FakeWorker:
    process: subprocess.Popen
    identity: dict
    execution_id: str

    @property
    def pid(self) -> int:
        return self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None


def _proc_start_time(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return int(stat[stat.rindex(")") + 2 :].split()[19])


def _pid_namespace(pid: int) -> list[int]:
    stat = os.stat(f"/proc/{pid}/ns/pid")
    return [stat.st_dev, stat.st_ino]


def spawn_fake_worker(
    db_path: Path, hermes_home: Path, execution_id: str
) -> FakeWorker:
    """Start a live process that presents a valid worker group identity.

    The identity mirrors what ``dispatcher.process_manager`` persists for real
    workers: version 2 POSIX process-group identity, verified against
    ``/proc`` (start time, namespace, boot id, group token) by
    ``dashboard.pipeline_status.worker_active``.
    """
    token = secrets.token_hex(16)
    env = os.environ.copy()
    env["ZEROFACTORY_WORKER_GROUP_TOKEN"] = token
    env["ZEROFACTORY_WORKER_EXECUTION_ID"] = execution_id
    env["HERMES_HOME"] = str(hermes_home)
    process = subprocess.Popen(
        ["sleep", "900"],
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while True:
        try:
            identity = {
                "version": 2,
                "pid": process.pid,
                "pgid": process.pid,
                "start_time": _proc_start_time(process.pid),
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "token": token,
                "pid_namespace": _pid_namespace(process.pid),
                "db_path": str(db_path.expanduser().resolve()),
                "job_membership_confirmed": True,
            }
            break
        except (OSError, IndexError, ValueError):
            if time.monotonic() > deadline or process.poll() is not None:
                raise
            time.sleep(0.05)
    return FakeWorker(process=process, identity=identity, execution_id=execution_id)


def track_running_task(db_path: Path, worker: FakeWorker) -> None:
    """Turn the stop-scenario fixture task into a running task on ``worker``."""
    now = int(time.time())
    metadata = {
        "worker_execution_id": worker.execution_id,
        "worker_pid": worker.pid,
        "started_at": now,
        "worker_process_identity": worker.identity,
    }
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO tasks (id, board_slug, repo_alias, title, status, assignee, priority, "
            "worker_pid, started_at, tags, metadata, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, 'running', 'zf-builder', 'P1', ?, ?, '[]', ?, ?, ?)",
            (
                STOP_ID,
                BOARD,
                REPO_ALIAS,
                STOP_TITLE,
                worker.pid,
                now,
                json.dumps(metadata),
                now,
                now,
            ),
        )
        conn.commit()


def kill_fake_worker(worker: FakeWorker) -> None:
    if worker.process.poll() is None:
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            worker.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
