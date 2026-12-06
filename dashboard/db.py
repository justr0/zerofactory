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

# Ensure zerofactory plugin root is in sys.path for direct module imports
_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

try:
    from ..git_url import parse_git_url as parse_git_url  # type: ignore
    from ..paths import derive_task_stage, derive_ui_column  # type: ignore
    from ..settings import (  # type: ignore
        DEFAULT_ACTIVITY_RETENTION_DAYS,
        DEFAULT_SETTING_VALUES,
        load_settings,
    )
except (ImportError, ValueError):
    from git_url import parse_git_url as parse_git_url  # type: ignore
    from paths import derive_task_stage, derive_ui_column  # type: ignore
    from settings import (  # type: ignore
        DEFAULT_ACTIVITY_RETENTION_DAYS,
        DEFAULT_SETTING_VALUES,
        load_settings,
    )

_log = logging.getLogger(__name__)

# Projection and retention must agree on the newest outcome or lifecycle fence,
# including when audit ID order differs from wall-clock order.
TERMINAL_ACTIVITY_ID_SQL = """
    SELECT MAX(id) FROM task_activity WHERE task_id = t.id AND (
        (actor = 'dispatcher' AND action IN ('merged', 'automerged', 'closed', 'completed_no_diff'))
        OR action IN ('status_change', 'move', 'manual_done', 'recover_task',
                      'triage_dispatched', 'triage_split', 'approve_spec', 'reject_spec')
    )
"""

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
        try:
            from ..paths import get_hermes_home
        except (ImportError, ValueError):
            from paths import get_hermes_home  # type: ignore
        state_file = get_hermes_home() / "scanner_state.json"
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


def get_db_path() -> Path:
    try:
        from ..paths import get_zerofactory_db_path
    except (ImportError, ValueError):
        from paths import get_zerofactory_db_path  # type: ignore
    return get_zerofactory_db_path()


def _validate_database_path(db_path: str | Path) -> None:
    """Reject SQLite files that overlap the reserved worker-marker tree."""
    try:
        from ..paths import get_zerofactory_stop_marker_root  # type: ignore
    except (ImportError, ValueError):
        from paths import get_zerofactory_stop_marker_root  # type: ignore

    requested = Path(db_path).expanduser().absolute()
    resolved = requested.resolve()
    marker_root = get_zerofactory_stop_marker_root().expanduser().absolute()
    resolved_marker_root = marker_root.resolve()
    for candidate in (requested, resolved):
        for root in (marker_root, resolved_marker_root):
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            raise ValueError(
                "Database path is inside the reserved stop-marker directory: "
                f"{root}"
            )


@contextmanager
def get_db_conn():
    # If get_db_conn is mocked on dashboard.plugin_api, defer to that mock
    disp = sys.modules.get("dashboard.plugin_api") or sys.modules.get("plugin_api")
    if disp is not None:
        target = getattr(disp, "get_db_conn", None)
        if target is not None and target is not get_db_conn:
            with target() as c:
                yield c
            return

    db_path = Path(get_db_path()).expanduser()
    _validate_database_path(db_path)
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
    """Delete expired activity, preserving the audit rows needed by current state."""
    _close = False
    if conn is None:
        db_path = Path(get_db_path()).expanduser()
        _validate_database_path(db_path)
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
        # Keep the same single terminal outcome or fence that projection reads.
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
            "GROUP BY activity.task_id) "
            "AND id NOT IN (SELECT a.id FROM tasks AS t JOIN task_activity AS a "
            f"ON a.id = ({TERMINAL_ACTIVITY_ID_SQL}) WHERE t.status = 'done')",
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
    global _DB_INITIALIZED_PATHS
    db_path = Path(get_db_path()).expanduser()
    _validate_database_path(db_path)
    if not force and db_path in _DB_INITIALIZED_PATHS:
        return
    with get_db_conn() as conn:
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            pass
        with conn:
            from migrations import run_migrations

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
