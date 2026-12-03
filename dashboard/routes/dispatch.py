"""Zero Factory Dashboard — Dispatcher Controls and Stuck Task Health."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)
_DASHBOARD_ROOT = str(Path(__file__).resolve().parent.parent)
if _DASHBOARD_ROOT not in sys.path:
    sys.path.insert(0, _DASHBOARD_ROOT)

from fastapi import APIRouter, HTTPException

try:
    from ..db import get_db_conn, get_db_path
except (ImportError, ValueError):
    from db import get_db_conn, get_db_path  # type: ignore

_log = logging.getLogger(__name__)

router = APIRouter()


@router.post("/dispatch/run")
def trigger_dispatch():
    """Trigger atomic dependency unblocking, WIP promotion, worktree setup, and PR review routing."""
    try:
        from ...dispatcher import run_dispatch_cycle
    except Exception:
        import sys

        parent_dir = str(Path(__file__).resolve().parent.parent.parent)
        if parent_dir not in sys.path:
            sys.path.insert(0, parent_dir)
        from dispatcher import run_dispatch_cycle  # type: ignore

    return run_dispatch_cycle(get_db_path())


@router.post("/dispatch/start")
def start_dispatcher():
    """Start the in-process background dispatcher polling loop (explicit user opt-in)."""
    try:
        from ...profile_manager import check_setup_status
        from ...dispatcher import (
            dispatcher_owned_elsewhere,
            live_dispatcher_threads,
            start_background_dispatcher,
        )
    except (ImportError, ValueError):
        from profile_manager import check_setup_status  # type: ignore
        from dispatcher import (  # type: ignore
            dispatcher_owned_elsewhere,
            live_dispatcher_threads,
            start_background_dispatcher,
        )

    try:
        from .cron import ensure_builtin_cron_jobs
    except (ImportError, ValueError):
        from routes.cron import ensure_builtin_cron_jobs  # type: ignore

    status = check_setup_status(use_cache=False)
    if not status.get("profiles_ready"):
        missing = ", ".join(status.get("missing_profiles") or [])
        raise HTTPException(
            status_code=400,
            detail=f"Zero Factory profiles are not set up ({missing}). Run 'hermes zerofactory setup' first.",
        )

    ensure_builtin_cron_jobs()
    started = bool(start_background_dispatcher())
    in_process = bool(live_dispatcher_threads())
    owned_elsewhere = not in_process and dispatcher_owned_elsewhere()
    if started:
        message = "Background dispatcher started."
    elif in_process:
        message = "Background dispatcher is already running in this process."
    elif owned_elsewhere:
        message = (
            "A background dispatcher in another process already owns dispatching; "
            "nothing to start here."
        )
    else:
        message = "Background dispatcher could not be started in this process."
    return {
        "ok": True,
        "started": started,
        "dispatcher_running": in_process or owned_elsewhere,
        "dispatcher_in_process": in_process,
        "message": message,
    }


@router.post("/dispatch/stop")
def stop_dispatcher():
    """Stop the in-process background dispatcher polling loop."""
    try:
        from ...dispatcher import (
            dispatcher_owned_elsewhere,
            live_dispatcher_threads,
            stop_background_dispatcher,
        )
    except (ImportError, ValueError):
        from dispatcher import (  # type: ignore
            dispatcher_owned_elsewhere,
            live_dispatcher_threads,
            stop_background_dispatcher,
        )

    stopped = bool(stop_background_dispatcher())
    in_process = bool(live_dispatcher_threads())
    owned_elsewhere = not in_process and dispatcher_owned_elsewhere()
    if stopped:
        message = "Background dispatcher stopped."
    elif owned_elsewhere:
        message = (
            "The background dispatcher runs in another process (for example the "
            "Hermes gateway) and cannot be stopped from here."
        )
    else:
        message = "No in-process background dispatcher was running."
    return {
        "ok": True,
        "stopped": stopped,
        "dispatcher_running": in_process or owned_elsewhere,
        "dispatcher_in_process": in_process,
        "message": message,
    }


@router.get("/setup/status")
def get_setup_status():
    """Read-only prerequisite status for the dashboard Setup Wizard."""
    import os

    if os.name == "nt":
        try:
            import zf_wincompat as fcntl
        except ImportError:
            from ... import zf_wincompat as fcntl  # type: ignore
    else:
        import fcntl

    try:
        from ...profile_manager import check_setup_status
        from ...dispatcher.config import get_dispatcher_lock_path
    except (ImportError, ValueError):
        from profile_manager import check_setup_status  # type: ignore
        from dispatcher.config import get_dispatcher_lock_path  # type: ignore

    status = check_setup_status(use_cache=True)
    dispatcher_running = False
    dispatcher_in_process = False
    try:
        from ...dispatcher import scheduler as _sched
    except (ImportError, ValueError):
        try:
            from dispatcher import scheduler as _sched  # type: ignore
        except Exception:
            _sched = None

    if _sched is not None:
        # Process-wide: a loop started by any copy of the scheduler module counts.
        dispatcher_in_process = bool(_sched.live_dispatcher_threads())
        dispatcher_running = dispatcher_in_process or bool(
            _sched.dispatcher_owned_elsewhere()
        )

    if not dispatcher_running:
        lock_path = get_dispatcher_lock_path()
        if lock_path.exists():
            try:
                with open(lock_path, "a+", encoding="utf-8") as lf:
                    try:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                    except BlockingIOError:
                        dispatcher_running = True
            except OSError:
                pass

    return {
        "ok": True,
        **status,
        "dispatcher_running": dispatcher_running,
        "dispatcher_in_process": dispatcher_in_process,
    }


@router.get("/dispatch/status")
def get_dispatch_status():
    """Get active worktree directories and dispatcher status."""
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, title, assignee, status, workspace_path, branch_name, pr_url, updated_at
            FROM tasks
            WHERE status IN ('running', 'blocked')
            ORDER BY updated_at DESC
        """)
        in_flight = [dict(r) for r in cursor.fetchall()]
        return {"ok": True, "in_flight": in_flight, "count": len(in_flight)}


@router.get("/health/stuck-tasks")
def get_stuck_tasks():
    """Inspect all currently running tasks and report running/idle duration and stuckness."""
    try:
        from ...dispatcher import check_stuck_tasks
    except Exception:
        import sys

        parent_dir = str(Path(__file__).resolve().parent.parent.parent)
        if parent_dir not in sys.path:
            sys.path.insert(0, parent_dir)
        from dispatcher import check_stuck_tasks  # type: ignore

    tasks = check_stuck_tasks(db_path=get_db_path())
    stuck_tasks = [t for t in tasks if t["is_stuck"]]
    return {
        "ok": True,
        "running_count": len(tasks),
        "stuck_count": len(stuck_tasks),
        "tasks": tasks,
        "stuck_tasks": stuck_tasks,
    }


@router.post("/health/reap-stuck")
def reap_all_stuck_tasks():
    """Reap all stuck running tasks, terminating processes and moving tasks to blocked."""
    try:
        from ...dispatcher import reap_stuck_tasks
    except Exception:
        import sys

        parent_dir = str(Path(__file__).resolve().parent.parent.parent)
        if parent_dir not in sys.path:
            sys.path.insert(0, parent_dir)
        from dispatcher import reap_stuck_tasks  # type: ignore

    return reap_stuck_tasks(db_path=get_db_path())


@router.post("/tasks/{task_id}/reap")
def reap_single_task(task_id: str):
    """Manually reap/terminate a specific running task and move it to blocked."""
    try:
        from ...dispatcher import reap_stuck_tasks
    except Exception:
        import sys

        parent_dir = str(Path(__file__).resolve().parent.parent.parent)
        if parent_dir not in sys.path:
            sys.path.insert(0, parent_dir)
        from dispatcher import reap_stuck_tasks  # type: ignore

    res = reap_stuck_tasks(task_id=task_id, db_path=get_db_path())
    if not res.get("reaped_tasks"):
        deferred = next(
            (
                item
                for item in res.get("deferred_tasks", [])
                if item.get("id") == task_id
            ),
            None,
        )
        if deferred is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "status": "deferred",
                    "task_id": task_id,
                    "reason": deferred.get("reason")
                    or "Worker termination could not be confirmed",
                },
            )
        raise HTTPException(
            status_code=404,
            detail=f"Task {task_id} is not currently running or could not be reaped",
        )
    return {"ok": True, "reaped": True, "task": res["reaped_tasks"][0]}
