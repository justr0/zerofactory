"""Zero Factory — Backend API Routes & Durable SQLite Layer.

Mounted at /api/plugins/zerofactory/ in the Hermes Dashboard.
Provides a durable, rock-solid, multi-board task management engine specifically
crafted for Zero Factory multi-agent coordination.
"""

from __future__ import annotations

import logging
import os
import sys
from hashlib import sha256
from importlib import import_module
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from pathlib import Path


def _load_file_api():
    """Bind a Hermes file import to this checkout, not the ambient import path."""
    api_file = Path(__file__).resolve()
    # Hermes may already have loaded the CLI plugin under a profile-scoped
    # package name. Reuse its actual API so the dispatcher registry is shared.
    root = api_file.parent.parent
    names = []
    for name, module in sys.modules.copy().items():
        if not name.endswith(".dashboard"):
            continue
        parent = sys.modules.get(name.removesuffix(".dashboard"))
        if not any(
            Path(path).resolve() == root for path in getattr(parent, "__path__", ())
        ):
            continue
        if not any(
            Path(path).resolve() == api_file.parent
            for path in getattr(module, "__path__", ())
        ):
            continue
        qualified = f"{name}.plugin_api"
        loaded = sys.modules.get(qualified)
        if loaded is None or (
            (filename := getattr(loaded, "__file__", None))
            and Path(filename).resolve() == api_file
        ):
            names.append(qualified)
    if names:
        name = min(
            names, key=lambda name: (not name.startswith("hermes_plugins."), name)
        )
        return import_module(name)

    # In a dashboard-only process, use a private package rooted at the file.
    # Do not execute the CLI entrypoint merely to give relative imports a root.
    name = f"_zerofactory_dashboard_{sha256(os.fsencode(root)).hexdigest()}"
    if name not in sys.modules:
        spec = ModuleSpec(name, loader=None, is_package=True)
        spec.submodule_search_locations = [str(root)]
        sys.modules[name] = module_from_spec(spec)
    return import_module(f"{name}.dashboard.plugin_api")


if not __package__:
    _file_api = _load_file_api()
    # Keep the flat entry's direct exports, including the private compatibility
    # exports used by the Python CLI, without replacing the loader's module.
    globals().update(
        (name, value)
        for name, value in vars(_file_api).items()
        if not name.startswith("__")
    )
else:
    if __package__ == "dashboard":
        # Standalone and test imports have no enclosing Zero Factory package.
        from paths import (
            HUMAN,
            PROFILE_MAP,
            UNASSIGNED,
            VALID_ASSIGNEES,
            normalize_assignee,
            resolve_profile_state_db,
        )
        from profile_manager import sync_langfuse_profiles
        from settings import (
            DEFAULT_AUTO_CREATE_GITHUB_ISSUES,
            DEFAULT_SETTING_VALUES,
            DEFAULT_ACTIVITY_RETENTION_DAYS,
            DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
            DEFAULT_IDLE_SCAN_MAX_TODO,
            DEFAULT_MAX_ACTIVE_TASKS,
            load_settings,
        )
    else:
        from ..paths import (
            HUMAN,
            PROFILE_MAP,
            UNASSIGNED,
            VALID_ASSIGNEES,
            normalize_assignee,
            resolve_profile_state_db,
        )
        from ..profile_manager import sync_langfuse_profiles
        from ..settings import (
            DEFAULT_AUTO_CREATE_GITHUB_ISSUES,
            DEFAULT_SETTING_VALUES,
            DEFAULT_ACTIVITY_RETENTION_DAYS,
            DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES,
            DEFAULT_IDLE_SCAN_MAX_TODO,
            DEFAULT_MAX_ACTIVE_TASKS,
            load_settings,
        )

    from .db import (
        ACTIVITY_PRUNE_INTERVAL_SECONDS,
        _DB_INITIALIZED_PATHS,
        _mark_scanner_task_created,
        derive_board_code,
        generate_task_id,
        get_db_conn,
        get_db_path,
        init_db,
        log_activity,
        parse_git_url,
        prune_old_activity,
        row_to_dict,
    )
    from .models import (
        ACTIVITY_ACTORS,
        MEMORY_CONTENT_MAX_LENGTH,
        VALID_MEMORY_CATEGORIES,
        VALID_PRIORITIES,
        VALID_STATUSES,
        BoardCreate,
        BoardTestClone,
        BoardUpdate,
        CommentCreate,
        DependencyLink,
        LangfuseTestRequest,
        MemoryCreate,
        MemoryUpdate,
        SettingsUpdate,
        TaskApproveRequest,
        TaskCreate,
        TaskMove,
        TaskRecoverRequest,
        TaskRejectRequest,
        TaskReportBugRequest,
        TaskSplitRequest,
        TaskTriageRequest,
        TaskUpdate,
    )
    from .memory_service import (
        AUTO_MEMORY_PREFIX_REGEX,
        compute_dedup_key,
        extract_and_record_memory,
        normalize_file_path,
        normalize_memory_content,
        record_rejection_memory,
    )
    from .session_service import (
        AGENT_ICONS,
        AGENT_LABELS,
        _compute_stuck_status,
        get_profile_state_db,
        list_all_sessions,
        resolve_task_all_sessions,
        resolve_task_session_progress,
    )
    from .precommit_service import (
        PRECOMMIT_RELATIVE_PATH,
        SETUP_TASK_DEDUP_KEY,
        SETUP_TASK_TITLE,
        build_precommit_setup_task_prompt,
        check_board_precommit_status,
        create_precommit_setup_task,
    )
    from .openwiki_service import (
        OPENWIKI_RELATIVE_DIR,
        SETUP_OPENWIKI_TASK_DEDUP_KEY,
        SETUP_OPENWIKI_TASK_TITLE,
        build_openwiki_setup_task_prompt,
        check_board_openwiki_status,
        create_openwiki_setup_task,
    )
    from .gh_issues_service import (
        GH_ISSUES_RELATIVE_DIR,
        SETUP_GH_ISSUES_TASK_DEDUP_KEY,
        SETUP_GH_ISSUES_TASK_TITLE,
        build_gh_issues_setup_task_prompt,
        check_board_gh_issues_status,
        create_gh_issues_setup_task,
    )
    from .routes import (
        agents_router,
        boards_router,
        cron_router,
        dispatch_router,
        memories_router,
        router,
        settings_router,
        stats_router,
        tasks_router,
    )
    from .routes.agents import get_agents_status
    from .routes.boards import (
        _get_cron_helpers,
        create_board,
        delete_board,
        list_boards,
        test_clone_board,
        update_board,
    )
    from .routes.cron import (
        ensure_builtin_cron_jobs,
        get_builtin_cron_jobs,
        list_builtin_jobs,
        reset_builtin_cron_job,
        run_builtin_cron_job,
        sync_builtin_cron_jobs,
        toggle_builtin_cron_job,
        toggle_cron_scheduler,
        update_builtin_cron_job,
    )
    from .routes.dispatch import (
        get_dispatch_status,
        get_stuck_tasks,
        reap_all_stuck_tasks,
        reap_single_task,
        trigger_dispatch,
    )
    from .routes.memories import (
        create_board_memory,
        create_memory,
        delete_board_memory,
        delete_memory,
        list_board_memories,
        list_memories,
        update_board_memory,
        update_memory,
    )
    from .routes.settings import (
        get_settings,
        sync_profiles,
        test_langfuse_connection,
        update_settings,
    )
    from .routes.stats import (
        count_orchestrator_scans_today,
        get_activities,
        get_orchestrator_scan_activities,
        get_stats,
    )
    from .routes.tasks import (
        add_comment,
        add_dependency,
        approve_task,
        create_task,
        delete_task,
        get_comments,
        get_task,
        get_task_session,
        get_task_sessions,
        list_tasks,
        move_task,
        recover_task,
        reject_task,
        remove_dependency,
        report_task_bug,
        split_task,
        triage_task,
        update_task,
    )

    _log = logging.getLogger(__name__)
    try:
        init_db()
    except Exception as e:
        _log.error("Failed to initialize Zero Factory Kanban database: %s", e)
