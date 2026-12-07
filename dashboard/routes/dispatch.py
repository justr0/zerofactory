"""Zero Factory Dashboard — Dispatcher Controls and Stuck Task Health."""

from __future__ import annotations

import sys
from importlib import import_module
from pathlib import Path

_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)
_DASHBOARD_ROOT = str(Path(__file__).resolve().parent.parent)
if _DASHBOARD_ROOT not in sys.path:
    sys.path.insert(0, _DASHBOARD_ROOT)

from fastapi import APIRouter, HTTPException

if __package__ == "routes":
    from db import get_db_conn, get_db_path  # type: ignore
else:
    from ..db import get_db_conn, get_db_path

_FLAT_IMPORTS = __package__ in ("dashboard.routes", "routes")

router = APIRouter()


def _dispatcher():
    return import_module(
        "dispatcher" if _FLAT_IMPORTS else "...dispatcher", __package__
    )


@router.post("/dispatch/run")
def trigger_dispatch():
    """Trigger atomic dependency unblocking, WIP promotion, worktree setup, and PR review routing."""
    result = _dispatcher().run_dispatch_cycle()
    if not result["ok"]:
        if message := result.get("message"):
            raise HTTPException(409, detail=message)
        raise HTTPException(400, detail=result["error"])
    return result


@router.post("/dispatch/start")
def start_dispatcher():
    """Start the in-process background dispatcher polling loop (explicit user opt-in)."""
    if _FLAT_IMPORTS:
        from profile_manager import check_setup_status  # type: ignore
    else:
        from ...profile_manager import check_setup_status

    from .cron import ensure_builtin_cron_jobs

    def prepare():
        status = check_setup_status(use_cache=False)
        if not status.get("profiles_ready"):
            missing = ", ".join(status.get("missing_profiles") or [])
            raise HTTPException(
                status_code=400,
                detail=f"Zero Factory profiles are not set up ({missing}). Run 'hermes zerofactory setup' first.",
            )
        ensure_builtin_cron_jobs()

    def refuse(message):
        raise HTTPException(409, detail=message)

    dispatcher = _dispatcher()
    started = dispatcher.start_background_dispatcher(
        before_start=prepare, on_home_change=refuse
    )
    in_process = bool(dispatcher.live_dispatcher_threads())
    owned_elsewhere = not in_process and dispatcher.dispatcher_owned_elsewhere()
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
    dispatcher = _dispatcher()
    stopped = bool(dispatcher.stop_background_dispatcher())
    in_process = bool(dispatcher.live_dispatcher_threads())
    owned_elsewhere = not in_process and dispatcher.dispatcher_owned_elsewhere()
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
        if _FLAT_IMPORTS:
            import zf_wincompat as fcntl
        else:
            from ... import zf_wincompat as fcntl
    else:
        import fcntl

    if _FLAT_IMPORTS:
        from dispatcher import scheduler as _sched  # type: ignore
        from dispatcher.config import get_dispatcher_lock_path  # type: ignore
        from profile_manager import check_setup_status  # type: ignore
    else:
        from ...dispatcher import scheduler as _sched
        from ...dispatcher.config import get_dispatcher_lock_path
        from ...profile_manager import check_setup_status

    status = check_setup_status(use_cache=True)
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
    tasks = _dispatcher().check_stuck_tasks(db_path=get_db_path())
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
    return _dispatcher().reap_stuck_tasks(db_path=get_db_path())


@router.post("/tasks/{task_id}/reap")
def reap_single_task(task_id: str):
    """Manually reap/terminate a specific running task and move it to blocked."""
    res = _dispatcher().reap_stuck_tasks(task_id=task_id, db_path=get_db_path())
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
