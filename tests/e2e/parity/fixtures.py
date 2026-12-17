from __future__ import annotations

import json
import os
import secrets
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

BOARD = "parity"
REPO_ALIAS = "main"
TODO_ID = "zf-parity-todo"
STOP_ID = "zf-parity-stoppable"
STOP_TITLE = "Parity stoppable task"
QUEUED_TITLE = "Parity queued task"
BLOCKED_ID = "zf-parity-blocked"
SESSION_ID = "zf-parity-review-session"
SESSION_TITLE = "Parity fixture review session"
SESSION_PROFILE = "zf-reviewer"
PROFILE_MARKER_ID = "zf-parity-second-only"
PROFILE_MARKER_TITLE = "Parity second-profile task"


def _insert_profile_session(conn: sqlite3.Connection, run_dir: Path, now: int) -> None:
    cwd = run_dir / "state" / "workspaces" / BOARD / BLOCKED_ID
    conn.execute(
        """INSERT INTO sessions (
            id, source, model, started_at, ended_at, last_activity_at,
            last_activity_description, message_count, tool_call_count,
            cwd, title, profile_name
        ) VALUES (?, 'cli', 'parity-review-model', ?, ?, ?, 'Reviewed sample changes',
                  2, 0, ?, ?, ?)""",
        (
            SESSION_ID,
            now - 90,
            now - 30,
            now - 30,
            str(cwd),
            SESSION_TITLE,
            SESSION_PROFILE,
        ),
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        (
            (SESSION_ID, "user", "Review the sample changes.", now - 90),
            (SESSION_ID, "assistant", "Reviewed the sample changes.", now - 30),
        ),
    )


def _seed_profile_session(run_dir: Path, now: int) -> None:
    state_db = run_dir / "home" / "profiles" / SESSION_PROFILE / "state.db"
    state_db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(state_db)) as conn, conn:
        conn.execute(
            """CREATE TABLE sessions (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, started_at REAL,
                ended_at REAL, last_activity_at REAL, last_activity_description TEXT,
                message_count INTEGER, tool_call_count INTEGER, cwd TEXT, title TEXT,
                profile_name TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE messages (
                id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, tool_name TEXT,
                tool_calls TEXT, content TEXT, reasoning_content TEXT, timestamp REAL
            )"""
        )
        _insert_profile_session(conn, run_dir, now)


def seed_webapp_session(home: Path, run_dir: Path) -> None:
    # Hermes has already opened the served profile store. Never let SQLite
    # create a file or let harness DDL substitute for the gateway's schema.
    state_db = home / "profiles" / SESSION_PROFILE / "state.db"
    try:
        with (
            closing(
                sqlite3.connect(f"{state_db.as_uri()}?mode=rw", uri=True, timeout=2)
            ) as conn,
            conn,
        ):
            _insert_profile_session(conn, run_dir, int(time.time()))
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"could not seed the scratch Webapp session store {state_db}: {exc}"
        ) from exc


def seed_database(db_path: Path) -> None:
    os.environ["ZEROFACTORY_DB"] = str(db_path)
    from dashboard.db import init_db  # lazy: needs the plugin tree on sys.path
    from dispatcher.scheduler import _ensure_superseded_worker_stop_table

    init_db()
    now = int(time.time())
    with sqlite3.connect(str(db_path)) as conn:
        _ensure_superseded_worker_stop_table(conn.cursor())
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) "
            "VALUES ('max_active_tasks', '17', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES (?, ?, ?)",
            (BOARD, now, now),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES (?, ?, 'https://example.com/parity.git', ?, ?)",
            (BOARD, REPO_ALIAS, now, now),
        )
        # Link the session explicitly: the run directory itself starts with zf-parity-
        # and would win the session discovery fallback's first task-like path match.
        tasks = (
            (TODO_ID, QUEUED_TITLE, "todo", "zf-builder", "P2", "{}"),
            (
                BLOCKED_ID,
                "Parity blocked task",
                "blocked",
                "human",
                "P3",
                json.dumps({"session_id": SESSION_ID}),
            ),
        )
        conn.executemany(
            "INSERT INTO tasks (id, board_slug, repo_alias, title, status, assignee, priority, "
            "tags, metadata, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)",
            [(*task[:1], BOARD, REPO_ALIAS, *task[1:], now, now) for task in tasks],
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', 'comment', 'Parity fixture activity', ?)",
            (TODO_ID, now),
        )
    _seed_profile_session(db_path.parent, now)


def seed_webapp_profile_board(db_path: Path, profile_db: Path) -> None:
    try:
        with (
            closing(
                sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            ) as source,
            closing(sqlite3.connect(profile_db)) as profile,
        ):
            source.backup(profile)
            now = int(time.time())
            with profile:
                profile.execute(
                    "INSERT INTO tasks (id, board_slug, repo_alias, title, status, assignee, "
                    "priority, tags, metadata, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'todo', 'zf-builder', 'P2', '[]', '{}', ?, ?)",
                    (
                        PROFILE_MARKER_ID,
                        BOARD,
                        REPO_ALIAS,
                        PROFILE_MARKER_TITLE,
                        now,
                        now,
                    ),
                )
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"could not seed the scratch Webapp profile board {profile_db}: {exc}"
        ) from exc


@dataclass
class FakeWorker:
    process: subprocess.Popen
    identity: dict
    execution_id: str


def spawn_fake_worker(
    db_path: Path, hermes_home: Path, execution_id: str
) -> FakeWorker:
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
    from dispatcher.process_manager import _worker_identity_for_process

    deadline = time.monotonic() + 5
    while True:
        identity = _worker_identity_for_process(process, db_path, token)
        if identity is not None:
            identity["job_membership_confirmed"] = True
            break
        if time.monotonic() > deadline or process.poll() is not None:
            raise RuntimeError("could not capture fake worker identity")
        time.sleep(0.05)
    return FakeWorker(process=process, identity=identity, execution_id=execution_id)


def track_running_task(db_path: Path, worker: FakeWorker) -> None:
    now = int(time.time())
    metadata = {
        "worker_execution_id": worker.execution_id,
        "worker_pid": worker.process.pid,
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
                worker.process.pid,
                now,
                json.dumps(metadata),
                now,
                now,
            ),
        )
