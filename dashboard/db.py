"""Zero Factory Dashboard — Durable SQLite Database & Persistence Layer."""

from __future__ import annotations

import json
import logging
import os

if os.name == "nt":
    try:
        import zf_wincompat as fcntl
    except ImportError:
        from .. import zf_wincompat as fcntl  # type: ignore
else:
    import fcntl
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import HTTPException

# Ensure zerofactory plugin root is in sys.path for direct module imports
_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

try:
    from ..git_url import parse_git_url as parse_git_url  # type: ignore
    from .. import paths as _paths
    from ..paths import derive_task_stage, derive_ui_column  # type: ignore
    from ..settings import (  # type: ignore
        DEFAULT_ACTIVITY_RETENTION_DAYS,
        DEFAULT_SETTING_VALUES,
        load_settings,
    )
except (ImportError, ValueError):
    from git_url import parse_git_url as parse_git_url  # type: ignore
    import paths as _paths
    from paths import derive_task_stage, derive_ui_column  # type: ignore
    from settings import (  # type: ignore
        DEFAULT_ACTIVITY_RETENTION_DAYS,
        DEFAULT_SETTING_VALUES,
        load_settings,
    )

_log = logging.getLogger(__name__)

# --- Scanner state file helpers -----------------------------------------------


def _mark_scanner_task_created(board_slug: str, repo_alias: str | None = None) -> bool:
    """Atomically flag that a task was created for ``board_slug`` in the shared
    scanner state file (flock-guarded read-modify-write + atomic os.replace).
    """
    if not board_slug:
        return False

    state_override = os.environ.get("ZEROFACTORY_SCANNER_STATE")
    if state_override:
        state_file = Path(state_override)
    else:
        state_file = _paths.get_hermes_home() / "scanner_state.json"
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = state_file.with_name(state_file.name + ".lock")
        with open(str(lock_path), "a+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                data = {}
                if state_file.exists():
                    try:
                        parsed = json.loads(state_file.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            data = parsed
                    except Exception:
                        data = {}
                board_state = data.setdefault(board_slug, {})
                if isinstance(board_state, dict):
                    board_state["task_created"] = True
                    board_state["scan_attempts"] = 0
                    if repo_alias:
                        repos_state = board_state.setdefault("repos", {})
                        r_state = repos_state.setdefault(repo_alias, {})
                        r_state["task_created"] = True
                        r_state["scan_attempts"] = 0
                data[board_slug] = board_state
                payload = json.dumps(data, indent=2)
                temp_fd, temp_path = tempfile.mkstemp(
                    dir=str(state_file.parent), prefix="scanner_state_", suffix=".tmp"
                )
                try:
                    with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
                        f.write(payload)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(temp_path, str(state_file))
                except BaseException:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                    raise
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
        return True
    except Exception:
        return False


# --- Database Setup & Connection ---------------------------------------------


_mount_package = sys.modules.get((__package__ or "").rpartition(".")[0])
_MOUNT_SCOPE = getattr(_mount_package, "_zerofactory_hermes_scope", None)


def _db_snapshot() -> _paths._DispatchPaths | None:
    if _MOUNT_SCOPE is None:
        return _paths._dispatch_paths.get()
    try:
        snapshot = _paths._snapshot_dispatch_paths()
    except (OSError, RuntimeError) as exc:
        raise HTTPException(409, detail=_paths._HOME_CHANGED) from exc
    if os.path.normcase(snapshot.home) != _MOUNT_SCOPE:
        raise HTTPException(409, detail=_paths._HOME_CHANGED)
    return snapshot


def get_db_path() -> Path:
    if (snapshot := _db_snapshot()) is not None:
        return snapshot.database
    return _paths.get_zerofactory_db_path()


def _validated_db_path() -> Path:
    if (snapshot := _db_snapshot()) is not None:
        with _paths._use_dispatch_paths(snapshot):
            _paths.validate_zerofactory_db_path(
                snapshot.requested_database, resolved_db=snapshot.database
            )
        return snapshot.database
    db_path = Path(get_db_path()).expanduser()
    _paths.validate_zerofactory_db_path(db_path)
    return db_path


def get_db_conn():
    return _connect_db()


@contextmanager
def _connect_db(db_path: Path | None = None):
    # Honor API-level mocks only within this dashboard package.
    api_name = f"{__package__}.plugin_api" if __package__ else "plugin_api"
    target = getattr(sys.modules.get(api_name), "get_db_conn", None)
    if target is not None and target is not get_db_conn:
        with target() as conn:
            yield conn
        return

    if db_path is None:
        db_path = _validated_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    try:
        yield conn
    finally:
        conn.close()


# Paths already initialized by init_db() in this process. Keyed by the resolved
# DB path (not a bare boolean) so that a later change of ZEROFACTORY_DB to a
# different file still triggers initialization/migration for that new path.
_DB_INITIALIZED_PATHS: set = set()

# Maximum interval between retention prunes when driven by per-request init_db().
ACTIVITY_PRUNE_INTERVAL_SECONDS = 3600


def prune_old_activity(
    conn: sqlite3.Connection | None = None,
    retention_days: int | None = None,
    vacuum: bool = True,
) -> int:
    """Delete expired activity except active recovery journals and checkout lineage cutoffs."""
    _close = False
    if conn is None:
        db_path = _validated_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        _close = True
    deleted = 0
    try:
        if retention_days is not None:
            days = retention_days
        else:
            try:
                days = load_settings(conn).get(
                    "activity_retention_days", DEFAULT_ACTIVITY_RETENTION_DAYS
                )
            except Exception:
                days = DEFAULT_ACTIVITY_RETENTION_DAYS
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = DEFAULT_ACTIVITY_RETENTION_DAYS
        if days <= 0:
            return 0  # retention disabled
        cutoff = int(time.time()) - days * 86400
        # Keep one retirement boundary per task, even before its replacement
        # checkout is provisioned. Older boundaries remain ordinary history.
        cur = conn.execute(
            "DELETE FROM task_activity WHERE created_at < ? AND ("
            "actor IS NOT 'dispatcher' OR NOT EXISTS (SELECT 1 FROM tasks "
            "WHERE tasks.id = task_activity.task_id AND CASE action "
            "WHEN 'review_refresh_checkout_captured' THEN task_activity.id IN ("
            "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, "
            "'$.pending_review_builder_route.checkout_journal_id'), "
            "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, "
            "'$.pr_conflict_checkout_journal.id')) "
            "WHEN 'review_fix_checkout_captured' THEN task_activity.id = "
            "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, "
            "'$.review_fix_checkout_journal.id') END)) "
            "AND id NOT IN (SELECT MAX(activity.id) FROM task_activity AS activity "
            "JOIN tasks ON tasks.id = activity.task_id "
            "WHERE activity.action IN ('review_park_cleanup_retired', 'terminal_checkout_cleanup_retired') "
            "OR (activity.action = 'move' AND activity.details LIKE 'Moved from done to %') "
            "GROUP BY activity.task_id)",
            (cutoff,),
        )
        deleted = cur.rowcount if cur.rowcount is not None else 0
    finally:
        if _close:
            try:
                conn.commit()
            except Exception:
                pass
            if vacuum and deleted > 0:
                try:
                    conn.execute("VACUUM")
                except Exception as _vac_err:
                    _log.debug("post-prune VACUUM skipped: %s", _vac_err)
            conn.close()
    return deleted


def init_db(force: bool = False):
    """Idempotently initialize all database tables for the current DB path."""
    db_path = _validated_db_path()
    if not force and db_path in _DB_INITIALIZED_PATHS:
        return
    with _connect_db(db_path) as conn:
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            pass
        with conn:
            if __package__ in (None, "", "dashboard"):
                from migrations import run_migrations
            else:
                from ..migrations import run_migrations

            run_migrations(conn)

            # Seed default global settings if missing
            now_ts = int(time.time())
            for _key, _value in DEFAULT_SETTING_VALUES.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (_key, _value, now_ts),
                )

            # Retention prune throttled to at most once per hour
            try:
                _last_prune_row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'activity_last_prune'"
                ).fetchone()
                if (
                    _last_prune_row is None
                    or (now_ts - int(_last_prune_row[0]))
                    >= ACTIVITY_PRUNE_INTERVAL_SECONDS
                ):
                    _deleted = prune_old_activity(conn=conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) "
                        "VALUES ('activity_last_prune', ?, ?)",
                        (str(now_ts), now_ts),
                    )
                    if _deleted:
                        _log.debug(
                            "Pruned %d task_activity rows past retention", _deleted
                        )
            except Exception as _prune_err:
                _log.warning("task_activity retention prune skipped: %s", _prune_err)
    _DB_INITIALIZED_PATHS.add(db_path)


def log_activity(
    conn: sqlite3.Connection, task_id: str, actor: str, action: str, details: str = ""
):
    actor = actor or "user"
    now = int(time.time())
    conn.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, actor, action, details, now),
    )


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    if "tags" in d and isinstance(d["tags"], str):
        try:
            d["tags"] = json.loads(d["tags"])
        except Exception:
            d["tags"] = []
    if "metadata" in d and isinstance(d["metadata"], str):
        try:
            d["metadata"] = json.loads(d["metadata"])
        except Exception:
            d["metadata"] = {}
    if "metadata" in d and isinstance(d["metadata"], dict):
        if "target_repos" in d["metadata"] and isinstance(
            d["metadata"]["target_repos"], list
        ):
            d["target_repos"] = d["metadata"]["target_repos"]
        elif d.get("repo_alias"):
            d["target_repos"] = [d["repo_alias"]]
        else:
            d["target_repos"] = []
    if "status" in d and "assignee" in d:
        meta = d["metadata"] if isinstance(d.get("metadata"), dict) else {}
        d["spec_approval_required"] = _paths.is_egm_spec(meta) and not bool(
            meta.get("approved_at")
        )
        d["spec_approval_open"] = _paths.spec_approval_open(d, meta)
        d["stage"] = derive_task_stage(
            d.get("status"),
            d.get("assignee"),
            d.get("pr_url"),
            d.get("metadata") if isinstance(d.get("metadata"), dict) else None,
        )
        d["ui_column"] = derive_ui_column(d.get("status"), d["stage"])
    return d


def derive_board_code(board_slug: str | None) -> str:
    """Extract first characters of the board slug, capped to the last 3 chars max (e.g. ntsd-sdp-compact -> nsc)."""
    if not board_slug:
        return ""
    cleaned = board_slug.strip().lower()
    parts = [p for p in re.split(r"[-_.\s]+", cleaned) if p]
    code = "".join(p[0] for p in parts if p[0].isalnum())
    return code[-3:]


def generate_task_id(board_slug: str | None = None) -> str:
    token = secrets.token_hex(4)
    code = derive_board_code(board_slug)
    if code:
        return f"zf-{code}-{token}"
    return f"zf-{token}"
