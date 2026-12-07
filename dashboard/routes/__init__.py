"""Zero Factory Dashboard — Route aggregation and master APIRouter."""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)
_DASHBOARD_ROOT = str(Path(__file__).resolve().parent.parent)
if _DASHBOARD_ROOT not in sys.path:
    sys.path.insert(0, _DASHBOARD_ROOT)

from fastapi import APIRouter, Response

from .agents import router as agents_router
from .boards import router as boards_router
from .cron import router as cron_router
from .dispatch import router as dispatch_router
from .memories import router as memories_router
from .settings import router as settings_router
from .stats import router as stats_router
from .tasks import router as tasks_router

router = APIRouter()
router.include_router(boards_router)
router.include_router(tasks_router)
router.include_router(stats_router)
router.include_router(settings_router)
router.include_router(dispatch_router)
router.include_router(memories_router)
router.include_router(agents_router)
router.include_router(cron_router)


@router.options("/")
@router.options("/{full_path:path}")
def global_options_handler(full_path: str = ""):
    """Global OPTIONS handler for browser CORS preflight across all plugin routes."""
    return Response(
        status_code=200,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS, HEAD",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Max-Age": "86400",
        },
    )


__all__ = [
    "agents_router",
    "boards_router",
    "dispatch_router",
    "memories_router",
    "router",
    "settings_router",
    "stats_router",
    "tasks_router",
]
