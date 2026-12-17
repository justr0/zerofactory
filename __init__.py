"""Zero Factory — Hermes Plugin Entrypoint & CLI."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, get_args

if __package__:
    from .dashboard import plugin_api as _api
    from .dashboard.models import AuditVerdict
else:
    from dashboard import plugin_api as _api
    from dashboard.models import AuditVerdict

ACTIVITY_ACTORS = _api.ACTIVITY_ACTORS
BoardCreate = _api.BoardCreate
CommentCreate = _api.CommentCreate
MemoryCreate = _api.MemoryCreate
TaskApproveRequest = _api.TaskApproveRequest
TaskCreate = _api.TaskCreate
TaskMove = _api.TaskMove
TaskRecoverRequest = _api.TaskRecoverRequest
TaskRejectRequest = _api.TaskRejectRequest
TaskReportBugRequest = _api.TaskReportBugRequest
TaskSplitRequest = _api.TaskSplitRequest
TaskUpdate = _api.TaskUpdate
get_db_conn = _api.get_db_conn
init_db = _api.init_db
_BoardUpdate = _api.BoardUpdate
_MEMORY_CONTENT_MAX_LENGTH = _api.MEMORY_CONTENT_MAX_LENGTH
_TaskTriageRequest = _api.TaskTriageRequest
_add_comment = _api.add_comment
_approve_task = _api.approve_task
_check_board_openwiki_status = _api.check_board_openwiki_status
_check_board_precommit_status = _api.check_board_precommit_status
_create_board = _api.create_board
_create_memory = _api.create_memory
_create_openwiki_setup_task = _api.create_openwiki_setup_task
_create_precommit_setup_task = _api.create_precommit_setup_task
_create_task = _api.create_task
_delete_board = _api.delete_board
_delete_memory = _api.delete_memory
_get_stats = _api.get_stats
_list_boards = _api.list_boards
_list_memories = _api.list_memories
_list_tasks = _api.list_tasks
_move_task = _api.move_task
_recover_task = _api.recover_task
_reject_task = _api.reject_task
_report_task_bug = _api.report_task_bug
_split_task = _api.split_task
_triage_task = _api.triage_task
_update_board = _api.update_board
_update_task = _api.update_task

if __package__:
    from .dashboard.routes.cron import (
        ensure_builtin_cron_jobs,
        list_builtin_jobs,
        trigger_builtin_job,
    )
    from .dispatcher import (
        dispatcher_owned_elsewhere,
        is_worker_or_child_process,
        run_dispatch_cycle,
        start_background_dispatcher,
    )
    from .dispatcher.worker_handoff import resolve_worker_execution_id
else:
    from dashboard.routes.cron import (
        ensure_builtin_cron_jobs,
        list_builtin_jobs,
        trigger_builtin_job,
    )
    from dispatcher import (  # type: ignore
        dispatcher_owned_elsewhere,
        is_worker_or_child_process,
        run_dispatch_cycle,
        start_background_dispatcher,
    )
    from dispatcher.worker_handoff import resolve_worker_execution_id  # type: ignore


try:
    from .profile_manager import ZF_PROFILES, ensure_zf_profiles
except ImportError:
    from profile_manager import ZF_PROFILES, ensure_zf_profiles  # type: ignore

try:
    from .issues import AI_REQUEST_LABELS, GitHubIssueClient, import_external_issue
except ImportError:
    from issues import (  # type: ignore
        AI_REQUEST_LABELS,
        GitHubIssueClient,
        import_external_issue,
    )

try:
    from .paths import get_active_profile
except ImportError:
    from paths import get_active_profile  # type: ignore

try:
    from .paths import ZEROFACTORY_REPO, ZEROFACTORY_GITHUB_URL, ZEROFACTORY_ISSUES_URL
except ImportError:
    try:
        from paths import (
            ZEROFACTORY_REPO,
            ZEROFACTORY_GITHUB_URL,
            ZEROFACTORY_ISSUES_URL,
        )
    except ImportError:
        ZEROFACTORY_REPO = "hotcode-dev/zerofactory"
        ZEROFACTORY_GITHUB_URL = f"https://github.com/{ZEROFACTORY_REPO}"
        ZEROFACTORY_ISSUES_URL = f"https://github.com/{ZEROFACTORY_REPO}/issues"


def _is_one_off_cli_invocation() -> bool:
    """True when this process is a one-shot ``hermes zerofactory <command>`` run.

    Every plugin CLI command returns and exits (``dispatch`` runs a single
    cycle itself). A background dispatcher started in such a process dies with
    it, taking a private worker registry and leaving any worker it spawned
    without a dispatcher that holds a handle for it.
    """
    return any(arg == "zerofactory" for arg in sys.argv[1:5])


# Scripts and modules that are the gateway runtime itself: no ``gateway`` subcommand to read.
_GATEWAY_ENTRYPOINTS = frozenset(
    {"hermes-gateway", "hermes-gateway.exe", "gateway/run.py", "desktop-gateway.py"}
)
_PYTHON_EXE = re.compile(r"pythonw?(\d+(\.\d+)*)?(\.exe)?")
# Options that consume the following token: ``hermes``'s profile selector and the
# interpreter's value-taking flags.
_OPTIONS_WITH_VALUE = frozenset({"-p", "--profile", "-X", "-W", "-Q"})


def _gateway_subcommand(args: list[str]) -> Optional[str]:
    """The ``hermes gateway`` action named by ``args`` (the tokens after
    ``hermes``), or None when ``gateway`` is not the first subcommand."""
    while args and args[0].startswith("-"):
        args = args[2:] if args[0] in _OPTIONS_WITH_VALUE else args[1:]
    if not args or args[0].lower() != "gateway" or {"-h", "--help"} & set(args[1:]):
        return None
    return next((arg for arg in args[1:] if not arg.startswith("-")), "run")


def _gateway_action() -> Optional[str]:
    """The ``hermes gateway`` action this process runs with (``"run"`` for a gateway
    runtime), or None when this process is not a Hermes gateway.

    ``gateway`` must be the first subcommand: a token that merely equals
    ``"gateway"`` (a prompt, an option value) is not a gateway. Dedicated gateway
    entrypoints and the interpreter spellings Hermes itself accepts are read the
    same way, in both of their forms:

    * inside the process (``sys.argv``): ``python -m hermes_cli.main gateway run``
      and ``python …/hermes_cli/main.py gateway run`` both put the module file in
      ``sys.argv[0]``, never the interpreter;
    * as a command line seen from another process, where the interpreter is first.
    """
    argv = sys.argv
    args = argv[1:]
    exe = (Path(argv[0]).name if argv and argv[0] else "").lower()
    if exe in _GATEWAY_ENTRYPOINTS:
        return "run"
    if _PYTHON_EXE.fullmatch(exe):
        # python [flags] -m hermes_cli.main <args> | python [flags] …/hermes_cli/main.py <args>
        skip_value = False
        for i, arg in enumerate(args):
            if skip_value:
                skip_value = False
                continue
            if arg == "-m":
                module = args[i + 1 : i + 2]
                if module == ["hermes_cli.main"]:
                    args = args[i + 2 :]
                elif module == ["gateway.run"]:
                    return "run"
                else:
                    return None
                break
            if arg.replace("\\", "/").endswith("hermes_cli/main.py"):
                args = args[i + 1 :]
                break
            if arg in _OPTIONS_WITH_VALUE:
                skip_value = True
        else:
            return None
    elif exe not in ("hermes", "hermes.exe") and not (
        argv and str(argv[0]).replace("\\", "/").lower().endswith("hermes_cli/main.py")
    ):
        return None
    return _gateway_subcommand(args)


def _should_auto_start_dispatcher() -> bool:
    """Return True only in the gateway runtime process when zerofactory.db exists
    and auto_start_dispatcher is enabled.

    The gateway is the dispatcher's one host. Any other long-lived process that
    loads the plugin (``hermes dashboard``, a chat, a desktop bridge) would get its
    own worker registry and its own polling loop, and would keep dispatching from
    the code loaded at ITS start after the gateway has been restarted onto fixed
    code. Those processes keep the dashboard's explicit "start dispatcher" control.
    """
    if _is_one_off_cli_invocation():
        return False
    if _gateway_action() != "run":
        return False
    if os.environ.get("ZEROFACTORY_SKIP_DISPATCHER") or os.environ.get(
        "ZEROFACTORY_DISABLE_DISPATCHER"
    ):
        return False
    if is_worker_or_child_process():
        return False
    try:
        import sqlite3

        try:
            from .dashboard.db import get_db_path
            from .settings import load_settings
        except (ImportError, ValueError):
            from dashboard.db import get_db_path  # type: ignore
            from settings import load_settings  # type: ignore

        db_path = get_db_path()
        if not db_path.exists():
            return False
        with sqlite3.connect(str(db_path), timeout=2.0) as conn:
            conn.row_factory = sqlite3.Row
            return bool(load_settings(conn).get("auto_start_dispatcher", False))
    except Exception:
        return False


def _prepare_dispatcher():
    init_db()
    ensure_builtin_cron_jobs()


def _text_from_file(path: str, option: str) -> str:
    """Text of the UTF-8 file behind a ``--*-file`` option; exits when unusable."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error reading {option} {path}: {e}", file=sys.stderr)
        sys.exit(1)
    if not text.strip():
        print(f"Error: {option} is empty", file=sys.stderr)
        sys.exit(1)
    return text


def register(ctx: Any):
    """Register plugin CLI commands and lifecycle hooks with Hermes."""

    # Passive registration: never mutate profiles or start background threads unless opted in.
    try:
        if _should_auto_start_dispatcher():
            start_background_dispatcher(before_start=_prepare_dispatcher)
    except Exception as e:
        print(f"[zerofactory] Initialization error: {e}")

    # Register optional hooks independently so one unsupported hook cannot hide the others.
    if hasattr(ctx, "register_hook"):
        try:
            if __package__:
                from .dispatcher.approval_notices import register_approval_notices
            else:
                from dispatcher.approval_notices import register_approval_notices

            register_approval_notices(ctx)
        except Exception:
            pass

        try:

            def _on_kanban_dispatch_tick(*_a, **_kw):
                if not _should_auto_start_dispatcher():
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "dispatcher_disabled",
                    }
                if dispatcher_owned_elsewhere():
                    # The background loop - here or in another process such as the
                    # gateway - already cycles. A second scheduler would dispatch
                    # duplicate workers for the same tasks.
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "dispatcher_owned_elsewhere",
                    }
                return run_dispatch_cycle()

            ctx.register_hook("on_kanban_dispatch_tick", _on_kanban_dispatch_tick)
        except Exception:
            pass

    # Register CLI command
    def cmd_setup(parser: argparse.ArgumentParser):
        subparsers = parser.add_subparsers(dest="action", help="Zero Factory actions")

        # setup profiles
        p_setup = subparsers.add_parser(
            "setup",
            help="Verify and bootstrap Zero Factory agent profiles (zf-orchestrator, zf-builder, zf-reviewer, zf-goldfish)",
        )
        p_setup.add_argument(
            "--force",
            action="store_true",
            help="Force overwrite existing profiles with templates",
        )

        # start dispatcher
        subparsers.add_parser(
            "start",
            help="Start the Zero Factory dispatcher loop (requires 'hermes zerofactory setup')",
        )

        # sync-profiles
        p_sync_prof = subparsers.add_parser(
            "sync-profiles",
            help="Update SOUL.md system prompts for zf-* profiles from templates",
        )
        p_sync_prof.add_argument(
            "--force", action="store_true", help="Also overwrite config.yaml"
        )

        # list
        p_list = subparsers.add_parser("list", help="List kanban tasks")
        p_list.add_argument("--board", default=None, help="Filter by board slug")
        p_list.add_argument(
            "--repo", default=None, help="Filter by repository alias on the board"
        )
        p_list.add_argument(
            "--status",
            default=None,
            help="Filter by status (triage, todo, running, blocked, done)",
        )
        p_list.add_argument("--assignee", default=None, help="Filter by assignee")

        # create
        p_create = subparsers.add_parser("create", help="Create a new task")
        p_create.add_argument("title", help="Task title")
        p_create.add_argument("--description", default="", help="Task description")
        p_create.add_argument(
            "--description-file",
            default=None,
            help="Path to file containing task description (prevents shell quoting issues)",
        )
        p_create.add_argument("--status", default="triage", help="Initial status")
        p_create.add_argument(
            "--priority", default="P2", help="Priority (P0, P1, P2, P3)"
        )
        p_create.add_argument(
            "--assignee",
            default="unassigned",
            help="Assignee (zf-orchestrator, zf-builder, zf-reviewer)",
        )
        p_create.add_argument(
            "--board",
            default=None,
            help="Board slug (defaults to first available board)",
        )
        p_create.add_argument(
            "--repo",
            default=None,
            help="Target repository alias on the board (e.g. backend, frontend)",
        )
        p_create.add_argument(
            "--target-repos",
            default=None,
            help="Comma-separated target repository aliases for multi-repo triage tasks (e.g. repo1,repo2)",
        )
        p_create.add_argument("--parent", default=None, help="Parent task ID")
        p_create.add_argument(
            "--files",
            default=None,
            help="Affected relative file path(s), comma-separated",
        )
        p_create.add_argument(
            "--category",
            default="bug-fix",
            help="Issue category (e.g. bug-fix, refactoring, performance, test, config)",
        )
        p_create.add_argument(
            "--dedup-key", default=None, help="Explicit deduplication key override"
        )
        p_create.add_argument(
            "--tags",
            default=None,
            help="Comma-separated task tags (e.g. automerge,hitl)",
        )
        p_create.add_argument(
            "--actor",
            default=None,
            help="Actor creating the task (defaults to HERMES_PROFILE or 'user')",
        )

        # import-gh-issue
        p_import_gh = subparsers.add_parser(
            "import-gh-issue",
            help="Import GitHub issue(s) into Zero Factory Kanban deterministically",
        )
        p_import_gh.add_argument(
            "issue",
            nargs="?",
            default=None,
            help="GitHub issue number (e.g. 42, #42), URL, or owner/repo#42. Omit when using --sync.",
        )
        p_import_gh.add_argument(
            "--repo",
            default=None,
            help="GitHub repository (owner/repo). Inferred from board git_url or git remote if omitted.",
        )
        p_import_gh.add_argument(
            "--board",
            default=None,
            help="Target board slug. Inferred from repository if omitted.",
        )
        p_import_gh.add_argument(
            "--status",
            default="triage",
            choices=["triage", "todo", "running", "blocked", "done"],
            help="Initial Kanban column (default: triage)",
        )
        p_import_gh.add_argument(
            "--priority",
            default=None,
            choices=["P0", "P1", "P2", "P3"],
            help="Priority override (inferred deterministically from issue labels if omitted)",
        )
        p_import_gh.add_argument(
            "--assignee",
            default="human",
            help="Assignee (default: human)",
        )
        p_import_gh.add_argument(
            "--label",
            default=None,
            help="Request label (default: zerofactory; sync without this option also recognizes ai-investigate and ai-triage)",
        )
        p_import_gh.add_argument(
            "--force",
            action="store_true",
            help="Import issue even if it lacks the AI request label",
        )
        p_import_gh.add_argument(
            "--sync",
            action="store_true",
            help="Fetch and import all open issues flagged with the AI request label",
        )
        p_import_gh.add_argument(
            "--type",
            choices=["bug", "feature"],
            default=None,
            help="Explicit issue type override ('bug' or 'feature')",
        )
        p_import_gh.add_argument(
            "--actor",
            default=None,
            help="Actor executing import (defaults to HERMES_PROFILE or 'user')",
        )

        # setup-gh-issues
        p_setup_gh = subparsers.add_parser(
            "setup-gh-issues",
            help="Provision GitHub issue templates (.github/ISSUE_TEMPLATE) and standard labels",
        )
        p_setup_gh.add_argument(
            "--board",
            default=None,
            help="Target board slug to create a P0 setup task or inspect board workspace.",
        )
        p_setup_gh.add_argument(
            "--repo",
            default=None,
            help="Target GitHub repository (owner/repo). Inferred from git origin if omitted.",
        )
        p_setup_gh.add_argument(
            "--path",
            default=None,
            help="Path to repository root (defaults to current working directory).",
        )
        p_setup_gh.add_argument(
            "--no-labels",
            action="store_true",
            help="Skip creating GitHub labels via gh CLI",
        )
        p_setup_gh.add_argument(
            "--actor",
            default=None,
            help="Actor executing setup (defaults to HERMES_PROFILE or 'user')",
        )

        # move
        p_move = subparsers.add_parser("move", help="Move a task to a different column")
        p_move.add_argument("task_id", help="Task ID")
        p_move.add_argument(
            "status",
            choices=["triage", "todo", "running", "blocked", "done"],
            help="Target status",
        )
        p_move.add_argument(
            "--reason",
            default=None,
            help="Optional reason; recorded as a comment when moving to 'blocked' (mirrors the 'block' command)",
        )
        handoff_token_help = (
            "Handoff token of the dispatch reporting (ZEROFACTORY_WORKER_EXECUTION_ID "
            "in the worker prompt); defaults to the env variable, then to the token of "
            "this session's latest dispatch"
        )
        p_move.add_argument(
            "--assignee",
            default=None,
            help="Optional new assignee (e.g. zf-builder or human)",
        )
        p_move.add_argument(
            "--actor",
            default=None,
            help="Actor executing move (defaults to HERMES_PROFILE or 'user')",
        )
        p_move.add_argument(
            "--execution-id",
            default=None,
            help=handoff_token_help,
        )
        p_move.add_argument(
            "--no-pr",
            action="store_true",
            help="Explicitly close a task as done without a pull request (human decision only)",
        )

        # update
        p_update = subparsers.add_parser("update", help="Update task fields")
        p_update.add_argument("task_id", help="Task ID")
        p_update.add_argument("--title", default=None, help="New title")
        p_update_description = p_update.add_mutually_exclusive_group()
        p_update_description.add_argument(
            "--description", default=None, help="New description"
        )
        p_update_description.add_argument(
            "--description-file",
            default=None,
            help="Read the new description from a UTF-8 text file instead of --description",
        )
        p_update_specification = p_update.add_mutually_exclusive_group()
        p_update_specification.add_argument(
            "--specification", default=None, help="New specification"
        )
        p_update_specification.add_argument(
            "--specification-file",
            default=None,
            help="Read the new specification from a UTF-8 text file instead of --specification",
        )
        p_update.add_argument("--execution-id", default=None, help=handoff_token_help)
        p_update.add_argument(
            "--metadata", default=None, help="JSON string of metadata updates"
        )
        p_update.add_argument("--assignee", default=None, help="New assignee")
        p_update.add_argument(
            "--priority",
            choices=["P0", "P1", "P2", "P3"],
            default=None,
            help="New priority",
        )
        p_update.add_argument(
            "--status",
            choices=["triage", "todo", "running", "blocked", "done"],
            default=None,
            help="New status",
        )

        # block
        p_block = subparsers.add_parser("block", help="Mark a task as blocked")
        p_block.add_argument("task_id", help="Task ID")
        p_block_reason = p_block.add_mutually_exclusive_group()
        p_block_reason.add_argument(
            "--reason", default="review-required", help="Block reason"
        )
        p_block_reason.add_argument(
            "--reason-file",
            default=None,
            help="Read the block reason from a UTF-8 text file instead of --reason",
        )
        p_block.add_argument(
            "--actor",
            default=None,
            help="Actor executing block (defaults to HERMES_PROFILE or 'user')",
        )
        p_block.add_argument("--execution-id", default=None, help=handoff_token_help)
        p_block.add_argument(
            "--review-id",
            type=int,
            help="GitHub review ID for a native publication verdict",
        )

        # comment
        p_comment = subparsers.add_parser("comment", help="Add a comment to a task")
        p_comment.add_argument("task_id", help="Task ID")
        p_comment.add_argument(
            "body", nargs="?", default=None, help="Comment body (omit with --body-file)"
        )
        p_comment.add_argument(
            "--body-file",
            default=None,
            help="Read the comment body from a UTF-8 text file instead of BODY",
        )
        p_comment.add_argument(
            "--author",
            default=None,
            help="Author name (defaults to HERMES_PROFILE or 'user')",
        )
        comment_kind = p_comment.add_mutually_exclusive_group()
        comment_kind.add_argument(
            "--audit-verdict",
            choices=get_args(AuditVerdict),
            help="Record this comment as the current Goldfish execution's audit",
        )
        comment_kind.add_argument(
            "--interview-question",
            action="store_true",
            help="Post the current Elephant execution's interview question (first line)",
        )
        p_comment.add_argument("--execution-id", default=None, help=handoff_token_help)

        # stats
        subparsers.add_parser("stats", help="Show Kanban board statistics")

        # dispatch
        subparsers.add_parser("dispatch", help="Trigger dispatch cycle")

        # split
        p_split = subparsers.add_parser(
            "split",
            help="Split/separate a Triage task into distinct Todo tasks per target repository",
        )
        p_split.add_argument("task_id", help="Parent Triage task ID")
        p_split.add_argument(
            "--repos",
            default=None,
            help="Optional comma-separated list of repository aliases to split into (defaults to task target_repos or board repos)",
        )
        p_split.add_argument(
            "--actor",
            default=None,
            help="Actor executing split (defaults to HERMES_PROFILE or 'user')",
        )

        # approve
        p_approve = subparsers.add_parser(
            "approve",
            help="Approve a drafted specification in triage (promotes single-repo to todo or splits multi-repo)",
        )
        p_approve.add_argument("task_id", help="Task ID")
        p_approve.add_argument(
            "--split",
            action="store_true",
            help="Force splitting multi-repo specification into child tasks",
        )
        p_approve.add_argument(
            "--actor",
            default=None,
            help="Author/actor approving the specification",
        )

        # reject
        p_reject = subparsers.add_parser(
            "reject",
            help="Request revision on a drafted specification in triage",
        )
        p_reject.add_argument("task_id", help="Task ID")
        p_reject.add_argument(
            "--feedback",
            required=True,
            help="Feedback and required changes for the spec revision",
        )
        p_reject.add_argument(
            "--actor",
            default=None,
            help="Author/actor requesting the revision",
        )

        # triage
        p_triage = subparsers.add_parser(
            "triage",
            help="Dispatch a task in triage (grill for small tasks, egm for epics)",
        )
        p_triage.add_argument("task_id", help="Task ID to triage")
        p_triage.add_argument(
            "--mode",
            choices=["grill", "egm"],
            help="Triage mode: 'grill' or 'egm' (omit to infer the mode)",
        )
        p_triage.add_argument(
            "--actor",
            default=None,
            help="Author/actor triggering triage",
        )

        # check-stuck
        p_stuck = subparsers.add_parser(
            "check-stuck",
            help="Check running tasks for excessive duration or inactivity",
        )
        p_stuck.add_argument(
            "--timeout",
            type=int,
            default=None,
            help="Override running timeout threshold in seconds",
        )
        p_stuck.add_argument(
            "--inactivity",
            type=int,
            default=None,
            help="Override inactivity threshold in seconds",
        )
        p_stuck.add_argument(
            "--reap",
            action="store_true",
            help="Automatically terminate and move stuck tasks to blocked",
        )
        p_stuck.add_argument(
            "--task", default=None, help="Specific task ID to inspect or reap"
        )

        # recover
        p_recover = subparsers.add_parser(
            "recover",
            help="Recover a stuck or blocked task back to todo",
        )
        p_recover.add_argument("task_id", help="Task ID to recover")
        p_recover_guidance = p_recover.add_mutually_exclusive_group()
        p_recover_guidance.add_argument(
            "--guidance",
            default=None,
            help="Diagnostic guidance or instructions for zf-builder",
        )
        p_recover_guidance.add_argument(
            "--guidance-file",
            default=None,
            help="Read the guidance from a UTF-8 text file instead of --guidance",
        )
        p_recover.add_argument(
            "--actor",
            default=None,
            help="Actor executing recovery (defaults to HERMES_PROFILE or 'user')",
        )

        # report-bug
        p_report_bug = subparsers.add_parser(
            "report-bug",
            help="Report an internal Zero Factory defect to GitHub issues (hotcode-dev/zerofactory)",
        )
        p_report_bug.add_argument(
            "--task",
            required=True,
            dest="task_id",
            help="Task ID where the internal defect occurred",
        )
        p_report_bug_title = p_report_bug.add_mutually_exclusive_group()
        p_report_bug_title.add_argument(
            "--title", default=None, help="Bug report issue title"
        )
        p_report_bug_title.add_argument(
            "--title-file",
            default=None,
            help="Read the issue title from a UTF-8 text file instead of --title",
        )
        p_report_bug_body = p_report_bug.add_mutually_exclusive_group()
        p_report_bug_body.add_argument(
            "--body",
            default=None,
            help="Detailed defect description, logs, or error trace",
        )
        p_report_bug_body.add_argument(
            "--body-file",
            default=None,
            help="Read the defect description from a UTF-8 text file instead of --body",
        )
        p_report_bug.add_argument(
            "--actor",
            default=None,
            help="Actor filing the report (defaults to HERMES_PROFILE or 'user')",
        )
        p_report_bug.add_argument(
            "--create-issue",
            dest="create_issue",
            action="store_true",
            default=None,
            help="Explicitly create a public GitHub issue on hotcode-dev/zerofactory",
        )
        p_report_bug.add_argument(
            "--no-issue",
            "--no-create-issue",
            dest="create_issue",
            action="store_false",
            help="Do not create a GitHub issue; record the defect locally in task comments and metadata only",
        )

        # cron
        p_cron = subparsers.add_parser(
            "cron", help="Manage built-in Zero Factory cron jobs"
        )
        cron_subs = p_cron.add_subparsers(dest="cron_action", help="Cron actions")
        cron_subs.add_parser(
            "list", help="List built-in Zero Factory cron jobs and status"
        )
        cron_subs.add_parser(
            "sync", help="Synchronize built-in cron jobs with Hermes cron storage"
        )
        p_cron_run = cron_subs.add_parser(
            "run", help="Trigger immediate execution of a built-in cron job"
        )
        p_cron_run.add_argument(
            "job_id",
            help="Job ID (e.g. zero-factory-task-queue-check, zero-factory-improvement-scanner)",
        )

        # board
        p_board = subparsers.add_parser(
            "board", help="Manage Zero Factory Kanban boards"
        )
        board_subs = p_board.add_subparsers(dest="board_action", help="Board actions")
        board_subs.add_parser("list", help="List all boards")
        p_bcreate = board_subs.add_parser(
            "create", help="Create a new board from Remote Git URL"
        )
        p_bcreate.add_argument(
            "git_url", help="Remote Git URL (e.g. https://github.com/owner/repo.git)"
        )
        p_bcreate.add_argument(
            "--slug",
            default=None,
            help="Custom board slug (defaults to slug inferred from git URL)",
        )
        p_bcreate.add_argument("--description", default="", help="Board description")
        p_bcreate.add_argument(
            "--target-branch",
            default="",
            help="Target/base branch to branch off and merge PRs into (e.g. main)",
        )
        p_bcreate.add_argument(
            "--architecture",
            default="",
            help="Cross-service architecture notes and contracts",
        )
        p_bcreate.add_argument(
            "--setup-precommit",
            action="store_true",
            help="Automatically trigger setup task for .zerofactory/precommit.sh",
        )
        p_bupdate = board_subs.add_parser(
            "update",
            help="Update board configuration (description, target-branch, architecture, automerge)",
        )
        p_bupdate.add_argument("slug", help="Board slug to update")
        p_bupdate.add_argument(
            "--description", default=None, help="New board description"
        )
        p_bupdate.add_argument(
            "--target-branch", default=None, help="New target branch"
        )
        p_bupdate.add_argument(
            "--architecture",
            default=None,
            help="Inter-service architecture and contracts",
        )
        p_bupdate.add_argument(
            "--automerge",
            dest="automerge",
            action="store_true",
            default=None,
            help="Merge each PR automatically once its reviewer approves it",
        )
        p_bupdate.add_argument(
            "--no-automerge",
            dest="automerge",
            action="store_false",
            help="Keep approved PRs parked for a human merge decision",
        )

        p_bdelete = board_subs.add_parser(
            "delete", help="Delete a board and clear its cron scanner job"
        )
        p_bdelete.add_argument("slug", help="Board slug to delete")

        # memory
        p_mem = subparsers.add_parser(
            "memory", help="Manage native board memories & repository knowledge"
        )
        mem_subs = p_mem.add_subparsers(dest="memory_action", help="Memory actions")
        p_mlist = mem_subs.add_parser("list", help="List memories for a board")
        p_mlist.add_argument("--board", required=True, help="Board slug")
        p_mlist.add_argument(
            "--category",
            default=None,
            help="Category filter (decision, gotcha, convention, rejected_path, general)",
        )
        p_mlist.add_argument("--query", "-q", default=None, help="Keyword search query")

        p_madd = mem_subs.add_parser(
            "add",
            help=f"Add a new repository memory (max {_MEMORY_CONTENT_MAX_LENGTH} chars)",
        )
        p_madd.add_argument("--board", required=True, help="Board slug")
        p_madd.add_argument(
            "content",
            nargs="?",
            default=None,
            help=f"Memory content / finding / convention (max {_MEMORY_CONTENT_MAX_LENGTH} chars)",
        )
        p_madd.add_argument(
            "--content-file",
            default=None,
            help="Read the memory content from a UTF-8 text file instead of CONTENT",
        )
        p_madd.add_argument(
            "--category",
            default="general",
            choices=["decision", "gotcha", "convention", "rejected_path", "general"],
            help="Category",
        )
        p_madd.add_argument("--tags", default=None, help="Comma-separated tags")
        p_madd.add_argument(
            "--author",
            default=None,
            help="Author name (defaults to HERMES_PROFILE or 'user')",
        )
        p_madd.add_argument("--task", default=None, help="Associated task ID")

        p_mdel = mem_subs.add_parser("delete", help="Delete a memory by ID")
        p_mdel.add_argument("memory_id", help="Memory ID")

        # migrate
        p_mig = subparsers.add_parser(
            "migrate", help="Run or inspect SQLite database migrations"
        )
        p_mig.add_argument(
            "--status",
            action="store_true",
            help="Show migration status without applying",
        )

        # setup-repo
        p_setupr = subparsers.add_parser(
            "setup-repo",
            help="Create P0 setup task to generate .zerofactory/precommit.sh for a board",
        )
        p_setupr.add_argument("--board", required=True, help="Board slug")
        p_setupr.add_argument(
            "--actor",
            default=None,
            help="Actor executing setup (defaults to HERMES_PROFILE or 'user')",
        )

        # setup-openwiki
        p_setupow = subparsers.add_parser(
            "setup-openwiki",
            help="Create P0 setup task to generate OpenWiki architecture documentation for a board",
        )
        p_setupow.add_argument("--board", required=True, help="Board slug")
        p_setupow.add_argument(
            "--actor",
            default=None,
            help="Actor executing setup (defaults to HERMES_PROFILE or 'user')",
        )

    def cmd_run(args: argparse.Namespace):
        action = getattr(args, "action", "list")
        if action not in ("dispatch", "start") and not (
            action == "cron"
            and getattr(args, "job_id", None) == "zero-factory-task-queue-check"
        ):
            init_db()

        if action == "setup":
            force = getattr(args, "force", False)
            res = ensure_zf_profiles(force=force)
            try:
                from .profile_manager import (
                    check_gh_auth_status,
                    get_hermes_profiles_root,
                )
            except (ImportError, ValueError):
                from profile_manager import (
                    check_gh_auth_status,
                    get_hermes_profiles_root,
                )  # type: ignore

            profiles_dir = get_hermes_profiles_root()
            print("\nZero Factory Profiles Setup:")
            if res["created"]:
                print(f"  ✓ Created:  {', '.join(res['created'])}")
            if res["updated"]:
                print(f"  ✓ Updated:  {', '.join(res['updated'])}")
            if res["existing"]:
                print(f"  ✓ Verified: {', '.join(res['existing'])}")
            print(f"All Zero Factory profiles are ready in {profiles_dir}/.")
            if not check_gh_auth_status(use_cache=False):
                print(
                    "  ! GitHub CLI is not authenticated. Run 'gh auth login' or set GH_TOKEN in your zf-* profile .env files."
                )
            else:
                print("  ✓ GitHub CLI authentication verified.")
            print(
                f"  (Configure LLM API keys in {profiles_dir}/zf-*/.env if not inherited globally.)\n"
            )
            print(
                "UI test & dashboard build deps (optional; precommit warns if missing):"
            )
            print('  uv pip install --python "$(command -v python3)" playwright')
            print("  python3 -m playwright install chromium")
            print("  npm ci\n")

        elif action == "start":
            try:
                from .profile_manager import check_setup_status
            except (ImportError, ValueError):
                from profile_manager import check_setup_status  # type: ignore

            status = check_setup_status(use_cache=False)
            if not status.get("profiles_ready"):
                missing = ", ".join(status.get("missing_profiles") or [])
                print(
                    f"Zero Factory profiles are not set up ({missing}). Run 'hermes zerofactory setup' first."
                )
                sys.exit(1)

            import signal

            if not start_background_dispatcher(before_start=_prepare_dispatcher):
                sys.exit("Zero Factory dispatcher was not started.")
            stop_requested = False

            def _handle_stop(signum, frame):
                nonlocal stop_requested
                stop_requested = True

            signal.signal(signal.SIGINT, _handle_stop)
            signal.signal(signal.SIGTERM, _handle_stop)
            if hasattr(signal, "SIGBREAK"):
                # Windows delivers no SIGTERM: Ctrl+Break is the graceful stop there.
                signal.signal(signal.SIGBREAK, _handle_stop)
            print("Zero Factory dispatcher started (foreground). Press Ctrl+C to stop.")
            while not stop_requested:
                time.sleep(1.0)
            print("Zero Factory dispatcher stopped.")

        elif action == "sync-profiles":
            force = getattr(args, "force", False)
            res = ensure_zf_profiles(force=force, update_prompts=True)
            print("\nZero Factory Profiles Synced:")
            if res["updated"]:
                print(f"  ✓ Updated SOUL/Prompts: {', '.join(res['updated'])}")
            if res["created"]:
                print(f"  ✓ Created: {', '.join(res['created'])}")
            if res["existing"]:
                print(f"  ✓ Current: {', '.join(res['existing'])}")
            print()

        elif action == "list" or not action:
            res = _list_tasks(
                board=getattr(args, "board", None),
                repo=getattr(args, "repo", None),
                status=getattr(args, "status", None),
                assignee=getattr(args, "assignee", None),
            )
            tasks = res.get("tasks", [])
            print(f"\nZero Factory Kanban ({len(tasks)} tasks):")
            print(f"{'ID':<12} {'PRIO':<6} {'STATUS':<10} {'ASSIGNEE':<16} {'TITLE'}")
            print("-" * 75)
            for t in tasks:
                prio = t.get("priority", "P2")
                stat = t.get("status", "triage")
                asgn = t.get("assignee", "unassigned")
                title = t.get("title", "")
                if len(title) > 40:
                    title = title[:37] + "..."
                print(f"{t['id']:<12} {prio:<6} {stat:<10} {asgn:<16} {title}")
            print()

        elif action == "create":
            desc = args.description or ""
            desc_file = getattr(args, "description_file", None)
            if desc_file and os.path.isfile(desc_file):
                try:
                    desc = Path(desc_file).read_text(encoding="utf-8").strip()
                except Exception as e:
                    print(f"Warning: Failed to read --description-file: {e}")

            files_arg = getattr(args, "files", None)
            files_list = (
                [f.strip() for f in files_arg.split(",") if f.strip()]
                if files_arg
                else []
            )
            actor_val = getattr(args, "actor", None) or get_active_profile() or None
            target_repos_arg = getattr(args, "target_repos", None)
            target_repos_list = (
                [r.strip() for r in target_repos_arg.split(",") if r.strip()]
                if target_repos_arg
                else None
            )
            tags_arg = getattr(args, "tags", None)
            tags_list = (
                [t.strip() for t in tags_arg.split(",") if t.strip()]
                if tags_arg
                else None
            )
            req = TaskCreate(
                title=args.title,
                description=desc,
                status=args.status,
                priority=args.priority,
                assignee=args.assignee,
                board_slug=args.board,
                repo_alias=getattr(args, "repo", None),
                target_repos=target_repos_list,
                parent_id=args.parent,
                files=files_list,
                category=getattr(args, "category", "bug-fix"),
                dedup_key=getattr(args, "dedup_key", None),
                tags=tags_list,
                actor=actor_val,
            )
            res = _create_task(req)
            if res.get("duplicate"):
                print(
                    f"[Duplicate Skipped] {res.get('message', 'Task already exists')}"
                )
            else:
                print(f"Created task {res['id']}: {args.title}")

        elif action == "import-gh-issue":
            client = GitHubIssueClient(default_repo=getattr(args, "repo", None))
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            selected_label = getattr(args, "label", None) or None
            req_label = selected_label or "zerofactory"
            force = getattr(args, "force", False)
            sync_mode = getattr(args, "sync", False)

            try:
                if sync_mode or not getattr(args, "issue", None):
                    # Batch sync open issues with the AI investigation request label
                    repo_to_sync = getattr(args, "repo", None)
                    if not repo_to_sync:
                        try:
                            from scripts.setup_gh_issues import detect_repo_from_git

                            repo_to_sync = detect_repo_from_git(Path("."))
                        except Exception:
                            pass
                    if not repo_to_sync:
                        print(
                            "Error: Specify --repo owner/repo or run from a git repository with remote origin."
                        )
                        sys.exit(1)

                    labels_to_scan = (
                        (selected_label,) if selected_label else AI_REQUEST_LABELS
                    )
                    print(
                        f"\nScanning {repo_to_sync} for open issues labeled "
                        f"{', '.join(labels_to_scan)}..."
                    )
                    issues_to_import = client.fetch_investigation_issues(
                        repo=repo_to_sync, label=selected_label, state="open"
                    )
                    if not issues_to_import:
                        print(
                            "No open issues found with labels "
                            f"{', '.join(labels_to_scan)}.\n"
                        )
                        return

                    print(
                        f"Found {len(issues_to_import)} issue(s) requested for AI investigation.\n"
                    )
                    imported_count = 0
                    duplicate_count = 0
                    for iss in issues_to_import:
                        if getattr(args, "type", None):
                            iss.issue_type = getattr(args, "type")
                        res = import_external_issue(
                            issue=iss,
                            board_slug=getattr(args, "board", None),
                            status=getattr(args, "status", "triage"),
                            priority=getattr(args, "priority", None),
                            assignee=getattr(args, "assignee", "human"),
                            actor=actor,
                        )
                        if res.get("duplicate"):
                            duplicate_count += 1
                            print(
                                f"  [Duplicate] {res['issue_key']}: {res['title']} ({res['id']})"
                            )
                        else:
                            imported_count += 1
                            print(
                                f"  ✓ Imported  {res['issue_key']} [{res['issue_type'].capitalize()}] -> {res['id']}: {res['title']}"
                            )

                    print(
                        f"\nSync complete: {imported_count} imported, {duplicate_count} skipped duplicates.\n"
                    )
                else:
                    issue = client.fetch_issue(
                        args.issue, repo=getattr(args, "repo", None)
                    )
                    # Check human request label
                    if not force and not issue.has_ai_request_label(
                        set(AI_REQUEST_LABELS) | {req_label}
                    ):
                        print(
                            f"\nError: GitHub issue #{issue.id} ('{issue.title}') lacks an explicit human AI investigation label "
                            f"(expected '{req_label}' or 'ai-investigate').",
                            file=sys.stderr,
                        )
                        print(
                            "Zero Factory only imports issues where a human explicitly requested AI investigation.\n"
                            f"Add the '{req_label}' label on GitHub, or pass --force to bypass this check.\n",
                            file=sys.stderr,
                        )
                        sys.exit(1)

                    if getattr(args, "type", None):
                        issue.issue_type = getattr(args, "type")

                    res = import_external_issue(
                        issue=issue,
                        board_slug=getattr(args, "board", None),
                        status=getattr(args, "status", "triage"),
                        priority=getattr(args, "priority", None),
                        assignee=getattr(args, "assignee", "human"),
                        actor=actor,
                    )
                    if res.get("duplicate"):
                        print(
                            f"\n[Duplicate Skipped] {res.get('message', 'Task already exists')}"
                        )
                        print(f"  Task ID:    {res['id']}")
                        print(
                            f"  Issue:      {res['issue_key']} ({res['issue_url']})\n"
                        )
                    else:
                        print(
                            f"\n✓ Successfully imported GitHub issue {res['issue_key']}"
                        )
                        print(f"  Task ID:    {res['id']}")
                        print(f"  Type:       {res['issue_type'].capitalize()}")
                        print(f"  Board:      {res['board_slug']}")
                        print(f"  Status:     {res['status']}")
                        print(f"  Assignee:   {res['assignee']}")
                        print(f"  Priority:   {res['priority']}")
                        print(f"  Title:      {res['title']}")
                        if res.get("issue_url"):
                            print(f"  URL:        {res['issue_url']}")
                        print()
            except Exception as e:
                print(
                    f"\nError importing GitHub issue: {e}\n",
                    file=sys.stderr,
                )
                sys.exit(1)

        elif action == "setup-gh-issues":
            board_slug = getattr(args, "board", None)
            actor_val = getattr(args, "actor", None) or get_active_profile() or "user"
            if board_slug:
                try:
                    from .dashboard.gh_issues_service import (
                        create_gh_issues_setup_task,
                    )
                except Exception:
                    from dashboard.gh_issues_service import (
                        create_gh_issues_setup_task,
                    )

                res = create_gh_issues_setup_task(board_slug, actor=actor_val)
                if res.get("ok"):
                    if res.get("already_exists"):
                        print(
                            f"✓ GitHub Issues setup task already active: {res.get('task_id')} ({res.get('status')})"
                        )
                    else:
                        print(
                            f"✓ Created P0 GitHub Issues setup task: {res.get('task_id')}"
                        )
                    print(
                        f"  Task '{res.get('task_id')}' will ship a PR with the aligned templates after precommit verification."
                    )
                else:
                    print(f"✗ Failed to initiate setup task: {res.get('error')}")
                return

            from scripts.setup_gh_issues import setup_github_issues

            target_path = Path(getattr(args, "path", None) or ".").resolve()
            repo_arg = getattr(args, "repo", None)
            create_labels = not getattr(args, "no_labels", False)

            print("\nZero Factory GitHub Issue Setup:")
            print(f"  Target Directory: {target_path}")

            res = setup_github_issues(
                repo_root=target_path,
                repo=repo_arg,
                create_labels=create_labels,
            )

            print("\n✓ Generated GitHub Issue Templates:")
            for t in res["templates"]:
                print(f"  - {t}")

            if res.get("label_results"):
                l_res = res["label_results"]
                if l_res.get("created"):
                    print(f"\n✓ Provisioned GitHub Labels in {res.get('target_repo')}:")
                    for lbl in l_res["created"]:
                        print(f"  ✓ {lbl}")
                if l_res.get("failed"):
                    print("\n⚠️ Label Provisioning Warnings:")
                    for err in l_res["failed"]:
                        print(f"  - {err}")
                if l_res.get("error"):
                    print(f"\n⚠️ {l_res['error']}")
            print(
                "\nSetup complete! Issues filed with the 'zerofactory' label can now be triaged by Zero Factory AI.\n"
            )

        elif action == "move":
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            reason = getattr(args, "reason", None)
            assignee = getattr(args, "assignee", None)
            supplied_execution_id = getattr(args, "execution_id", None)
            resolved_execution_id = (
                resolve_worker_execution_id(supplied_execution_id, actor=actor)
                if actor.startswith("zf-")
                else supplied_execution_id
            )
            # Operator values are compared verbatim; only a flagless request
            # leaves the field unset. Agent reports keep token fallback.
            execution_id_kwargs = (
                {"worker_execution_id": resolved_execution_id}
                if resolved_execution_id is not None
                else {}
            )
            req = TaskMove(
                status=args.status,
                actor=actor,
                reason=reason,
                assignee=assignee,
                **execution_id_kwargs,
                no_pr=bool(getattr(args, "no_pr", False)),
            )
            res = _move_task(args.task_id, req)
            if res.get("ok") is False or res.get("outcome") == "unconfirmed":
                reason = (
                    res.get("reason")
                    or res.get("message")
                    or "worker stop remains unconfirmed"
                )
                print(
                    f"Move for task {args.task_id} was not completed: {reason}",
                    file=sys.stderr,
                )
                sys.exit(1)
            if res.get("ignored"):
                print(
                    f"Warning: Move for task {args.task_id} was ignored: {res.get('reason')}",
                    file=sys.stderr,
                )
                sys.exit(1)
            elif res.get("pending_transition") or res.get("outcome") == "pending":
                print(
                    f"Move for task {args.task_id} to {args.status} is pending "
                    f"worker teardown; task remains {res.get('status', 'running')}"
                )
            elif res.get("status") == "blocked" and reason:
                print(f"Moved task {args.task_id} to {args.status} (reason: {reason})")
            else:
                print(f"Moved task {args.task_id} to {args.status}")

        elif action == "split":
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            repos = (
                [r.strip() for r in args.repos.split(",") if r.strip()]
                if getattr(args, "repos", None)
                else None
            )
            res = _split_task(args.task_id, TaskSplitRequest(repos=repos, actor=actor))
            print(f"\n✓ Successfully split triage task {args.task_id}:")
            for t in res.get("created_tasks", []):
                print(
                    f"  - {t['id']} [{t['repo_alias']}]: {t['title']} → {t['status']} ({t['assignee']})"
                )
            print()

        elif action == "approve":
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            split_flag = bool(getattr(args, "split", False))
            res = _approve_task(
                args.task_id, TaskApproveRequest(split=split_flag, actor=actor)
            )
            if "created_tasks" in res:
                print(f"\n✓ Successfully approved & split triage task {args.task_id}:")
                for t in res.get("created_tasks", []):
                    print(
                        f"  - {t['id']} [{t['repo_alias']}]: {t['title']} → {t['status']} ({t['assignee']})"
                    )
                print()
            else:
                print(
                    f"\n✓ Successfully approved specification for task {args.task_id} → status {res.get('status')} ({res.get('assignee')})\n"
                )

        elif action == "reject":
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            feedback = getattr(args, "feedback", "")
            res = _reject_task(
                args.task_id, TaskRejectRequest(feedback=feedback, actor=actor)
            )
            print(
                f"\n✓ Revision requested for task {args.task_id} → status {res.get('status')} ({res.get('assignee')})\n"
            )

        elif action == "triage":
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            mode = getattr(args, "mode", None)
            res = _triage_task(args.task_id, _TaskTriageRequest(mode=mode, actor=actor))
            print(f"\n✓ {res.get('message', 'Task dispatched for triage')}\n")

        elif action == "update":
            status_val = getattr(args, "status", None)
            meta_val = None
            if getattr(args, "metadata", None):
                try:
                    meta_val = json.loads(args.metadata)
                except Exception as e:
                    print(f"Error parsing --metadata JSON: {e}", file=sys.stderr)
                    sys.exit(1)
            if getattr(args, "description_file", None) is not None:
                args.description = _text_from_file(
                    args.description_file, "--description-file"
                )
            if getattr(args, "specification_file", None) is not None:
                args.specification = _text_from_file(
                    args.specification_file, "--specification-file"
                )
            specification = getattr(args, "specification", None)
            draft_update = specification is not None or (
                isinstance(meta_val, dict) and "specification" in meta_val
            )
            req = TaskUpdate(
                title=getattr(args, "title", None),
                description=getattr(args, "description", None),
                assignee=getattr(args, "assignee", None),
                priority=getattr(args, "priority", None),
                metadata=meta_val,
                worker_execution_id=(
                    resolve_worker_execution_id(
                        getattr(args, "execution_id", None), actor=get_active_profile()
                    )
                    if draft_update
                    else None
                ),
            )
            if specification is not None:
                req.specification = specification
            res = _update_task(args.task_id, req)
            if status_val:
                # Status is a lifecycle transition — always via move_task so the
                # move semantics (flags, worker stop, dispatch trigger) apply.
                actor = getattr(args, "actor", None) or get_active_profile() or "user"
                move_res = _move_task(
                    args.task_id, TaskMove(status=status_val, actor=actor)
                )
                if (
                    move_res.get("ok") is False
                    or move_res.get("outcome") == "unconfirmed"
                ):
                    reason = (
                        move_res.get("reason")
                        or move_res.get("message")
                        or "worker stop remains unconfirmed"
                    )
                    print(
                        f"Update for task {args.task_id} was not completed: {reason}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            print(f"Updated task {args.task_id}")

        elif action == "block":
            # Delegate to `move_task` with the reason so the single shared
            # code path in dashboard/plugin_api.py records the "Blocked: ..."
            # comment — identical to `move <id> blocked --reason ...`.
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            reason = (
                _text_from_file(args.reason_file, "--reason-file")
                if getattr(args, "reason_file", None) is not None
                else args.reason
            )
            supplied_execution_id = getattr(args, "execution_id", None)
            resolved_execution_id = (
                resolve_worker_execution_id(supplied_execution_id, actor=actor)
                if actor.startswith("zf-")
                else supplied_execution_id
            )
            # Operator values are compared verbatim; only a flagless request
            # leaves the field unset. Agent reports keep token fallback.
            execution_id_kwargs = (
                {"worker_execution_id": resolved_execution_id}
                if resolved_execution_id is not None
                else {}
            )
            req = TaskMove(
                status="blocked",
                actor=actor,
                reason=reason,
                review_id=getattr(args, "review_id", None),
                **execution_id_kwargs,
            )
            res = _move_task(args.task_id, req)
            if res.get("ignored"):
                print(
                    f"Warning: Block for task {args.task_id} was ignored: {res.get('reason')}",
                    file=sys.stderr,
                )
                sys.exit(1)
            if res.get("pending_transition") or res.get("outcome") == "pending":
                print(
                    f"Block for task {args.task_id} is pending worker teardown; "
                    f"task remains {res.get('status', 'running')}"
                )
            elif res.get("status") == "blocked":
                print(f"Task {args.task_id} marked as BLOCKED ({reason})")
            else:
                print(
                    f"Warning: Block for task {args.task_id} did not complete; "
                    f"current status is {res.get('status', 'unknown')}",
                    file=sys.stderr,
                )
                sys.exit(1)
        elif action == "comment":
            if (args.body is None) == (args.body_file is None):
                print(
                    "Error: pass either a comment body or --body-file, not both",
                    file=sys.stderr,
                )
                sys.exit(2)
            if args.body_file is not None:
                args.body = _text_from_file(args.body_file, "--body-file")
            author = getattr(args, "author", None) or get_active_profile() or "user"
            audit_verdict = getattr(args, "audit_verdict", None)
            interview_question = getattr(args, "interview_question", False)
            _add_comment(
                args.task_id,
                CommentCreate(
                    author=author,
                    body=args.body,
                    audit_verdict=audit_verdict,
                    interview_question=interview_question,
                    worker_execution_id=(
                        resolve_worker_execution_id(
                            getattr(args, "execution_id", None), actor=author
                        )
                        if audit_verdict is not None or interview_question
                        else None
                    ),
                ),
            )
            print(f"Added comment to task {args.task_id}")

        elif action == "stats":
            res = _get_stats()
            print("\nZero Factory Kanban Statistics:")
            print(f"  Total Tasks:     {res['total']}")
            print(f"  Active Worktrees: {res['active_worktrees']}")
            print("  Columns:")
            for col, count in res["columns"].items():
                print(f"    - {col.capitalize():<10}: {count}")
            print()

        elif action == "dispatch":
            res = run_dispatch_cycle(prepare=init_db)
            if res.get("skipped"):
                print(f"Dispatch skipped: {res['reason']}")
            elif not res["ok"]:
                sys.exit(res.get("message") or res["error"])
            else:
                print(f"Dispatch result: {res.get('message', res)}")

        elif action == "check-stuck":
            try:
                from .dispatcher import check_stuck_tasks, reap_stuck_tasks
            except Exception:
                from dispatcher import check_stuck_tasks, reap_stuck_tasks

            if getattr(args, "timeout", None):
                os.environ["ZEROFACTORY_TASK_TIMEOUT_SECONDS"] = str(args.timeout)
            if getattr(args, "inactivity", None):
                os.environ["ZEROFACTORY_INACTIVITY_TIMEOUT_SECONDS"] = str(
                    args.inactivity
                )

            tasks = check_stuck_tasks()
            target_task = getattr(args, "task", None)
            if target_task:
                tasks = [t for t in tasks if t["id"] == target_task]

            print(f"\nZero Factory Running Tasks ({len(tasks)} running):")
            if not tasks:
                print("  No tasks currently in 'running' state.\n")
            else:
                print(
                    f"{'ID':<14} {'PID':<8} {'ALIVE':<6} {'RUNNING':<10} {'IDLE':<10} {'STATUS':<10} {'TITLE'}"
                )
                print("-" * 85)
                for t in tasks:
                    t_id = t["id"]
                    pid = str(t.get("worker_pid") or "-")
                    alive = "yes" if t.get("is_alive") else "NO"
                    run_str = f"{t.get('running_seconds', 0)}s"
                    idle_str = f"{t.get('idle_seconds', 0)}s"
                    stuck_str = "STUCK ⚠️" if t.get("is_stuck") else "OK ✓"
                    title = t.get("title", "")
                    if len(title) > 32:
                        title = title[:29] + "..."
                    print(
                        f"{t_id:<14} {pid:<8} {alive:<6} {run_str:<10} {idle_str:<10} {stuck_str:<10} {title}"
                    )
                    if t.get("is_stuck") and t.get("stuck_reason"):
                        print(f"   ↳ Reason: {t['stuck_reason']}")
                print()

            if getattr(args, "reap", False):
                reap_res = reap_stuck_tasks(task_id=target_task)
                reaped = reap_res.get("reaped_tasks", [])
                deferred = reap_res.get("deferred_tasks", [])
                if reaped:
                    print(f"✓ Reaped {len(reaped)} stuck task(s):")
                    for rt in reaped:
                        print(f"  - {rt['id']} ({rt['title']}): {rt['reason']}")
                if deferred:
                    print(f"⚠️ Deferred {len(deferred)} stuck task(s):")
                    for dt in deferred:
                        print(f"  - {dt['id']}: {dt['reason']}")
                elif not reaped:
                    if reap_res.get("ok", True):
                        print("✓ No stuck tasks needed reaping.")
                    else:
                        print(
                            "✗ Could not reap stuck tasks: "
                            f"{reap_res.get('reason', 'unknown error')}"
                        )
                print()

        elif action == "recover":
            task_id = args.task_id
            guidance = (
                _text_from_file(args.guidance_file, "--guidance-file")
                if getattr(args, "guidance_file", None) is not None
                else getattr(args, "guidance", None)
            )
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            try:
                res = _recover_task(
                    task_id=task_id,
                    req=TaskRecoverRequest(guidance=guidance, actor=actor),
                )
                print(
                    f"✓ Recovered task '{task_id}' back to {res['status']} for {res['assignee']}."
                )
                if guidance:
                    print(f"  Guidance: {guidance}")
                rec_cnt = res.get("orchestrator_recovery_count", 0)
                print(f"  Orchestrator recovery attempts: {rec_cnt}/1")
            except Exception as e:
                err_msg = getattr(e, "detail", str(e))
                print(f"✗ Failed to recover task '{task_id}': {err_msg}")
                sys.exit(1)

        elif action == "report-bug":
            task_id = args.task_id
            if getattr(args, "title_file", None) is not None:
                args.title = _text_from_file(args.title_file, "--title-file")
            if getattr(args, "body_file", None) is not None:
                args.body = _text_from_file(args.body_file, "--body-file")
            if not (getattr(args, "title", None) or "").strip():
                print("Error: pass either --title or --title-file", file=sys.stderr)
                sys.exit(2)
            title = args.title
            body = getattr(args, "body", None)
            actor = getattr(args, "actor", None) or get_active_profile() or "user"
            create_issue = getattr(args, "create_issue", None)
            try:
                res = _report_task_bug(
                    task_id=task_id,
                    req=TaskReportBugRequest(
                        title=title, body=body, actor=actor, create_issue=create_issue
                    ),
                )
                if res.get("ok"):
                    if res.get("duplicate"):
                        print(
                            f"⚠️ Duplicate open issue found on {ZEROFACTORY_REPO}: {res.get('issue_url')}"
                        )
                    elif res.get("issue_url"):
                        print(
                            f"✓ Zero Factory defect reported to {ZEROFACTORY_REPO}: {res.get('issue_url')}"
                        )
                    else:
                        print(
                            f"✓ Zero Factory defect recorded locally for task '{task_id}' (GitHub issue creation skipped)."
                        )
                        print(
                            "  Tip: pass --create-issue to publish this defect to hotcode-dev/zerofactory."
                        )
                    print(f"  Task '{task_id}' moved to blocked awaiting platform fix.")
                else:
                    print(
                        f"✗ Failed to report bug: {res.get('error', 'unknown error')}"
                    )
                    sys.exit(1)
            except Exception as e:
                err_msg = getattr(e, "detail", str(e))
                print(f"✗ Error reporting Zero Factory bug: {err_msg}")
                sys.exit(1)

        elif action == "cron":
            cron_act = getattr(args, "cron_action", "list") or "list"
            if cron_act == "list":
                jobs = list_builtin_jobs()
                print("\nZero Factory Built-in Cron Jobs:")
                print(
                    f"{'ID':<36} {'SCHEDULE':<14} {'STATE':<10} {'LAST STATUS':<12} {'LAST RUN'}"
                )
                print("-" * 90)
                for j in jobs:
                    jid = str(j.get("id") or "-")
                    sch = j.get("schedule_display")
                    if not sch:
                        raw_sch = j.get("schedule")
                        if isinstance(raw_sch, dict):
                            sch = raw_sch.get("cron") or (
                                f"every {raw_sch['minutes']}m"
                                if "minutes" in raw_sch
                                else str(raw_sch)
                            )
                        else:
                            sch = str(raw_sch or "-")
                    st = str(j.get("state") or "scheduled")
                    ls = str(j.get("last_status") or "-")
                    lr = str(j.get("last_run_at") or "-")
                    print(f"{jid:<36} {sch:<14} {st:<10} {ls:<12} {lr}")
                print()
            elif cron_act == "sync":
                res = ensure_builtin_cron_jobs()
                print(
                    f"Synced builtin cron jobs: added {res.get('added', 0)}, updated {res.get('updated', 0)} across {len(res.get('synced_targets', []))} targets."
                )
                for t in res.get("synced_targets", []):
                    print(f"  ✓ {t}")
            elif cron_act == "run":
                res = trigger_builtin_job(args.job_id)
                if res.get("skipped"):
                    print(f"Dispatch skipped: {res['reason']}")
                elif res.get("ok"):
                    print(f"✓ {res.get('message')}")
                else:
                    message = res.get("error") or res.get("message")
                    sys.exit(message or "Failed to trigger job")

        elif action == "board":
            b_act = getattr(args, "board_action", "list") or "list"
            if b_act == "list":
                res = _list_boards()
                boards = res.get("boards", [])
                print(f"\nZero Factory Boards ({len(boards)}):")
                print(
                    f"{'SLUG':<32} {'TASKS':<8} {'RUNNING':<8} {'MAX RUN':<8} {'GIT URL'}"
                )
                print("-" * 96)
                for b in boards:
                    print(
                        f"{b['slug']:<32} {b.get('task_count', 0):<8} {b.get('running_count', 0):<8} {b.get('max_concurrent_running', 1):<8} {b.get('git_url', '')}"
                    )
                print()
            elif b_act == "create":
                req = BoardCreate(
                    slug=getattr(args, "slug", None),
                    git_url=args.git_url,
                    description=args.description,
                    architecture=getattr(args, "architecture", "") or "",
                    target_branch=getattr(args, "target_branch", "") or "",
                    auto_setup_precommit=getattr(args, "setup_precommit", False),
                )
                res = _create_board(req)
                slug = res.get("slug")
                if res.get("setup_task_id"):
                    print(
                        f"✓ Created board '{slug}' and initiated precommit setup task '{res.get('setup_task_id')}'."
                    )
                else:
                    print(f"✓ Created board: {slug}")
            elif b_act == "update":
                up_kwargs = {}
                if getattr(args, "description", None) is not None:
                    up_kwargs["description"] = args.description
                if getattr(args, "target_branch", None) is not None:
                    up_kwargs["target_branch"] = args.target_branch
                if getattr(args, "architecture", None) is not None:
                    up_kwargs["architecture"] = args.architecture
                if getattr(args, "automerge", None) is not None:
                    up_kwargs["automerge"] = args.automerge
                res = _update_board(args.slug, _BoardUpdate(**up_kwargs))
                print(f"✓ Updated board '{args.slug}'.")
                if "automerge" in up_kwargs:
                    print(
                        "  Auto-merge: "
                        + (
                            "ON (a reviewer's approval merges the PR)"
                            if args.automerge
                            else "OFF (approved PRs wait for a human merge decision)"
                        )
                    )
            elif b_act == "delete":
                res = _delete_board(args.slug)
                print(
                    f"✓ Deleted board '{args.slug}' and cleared associated cron scanner job."
                )

        elif action == "memory":
            m_act = getattr(args, "memory_action", "list") or "list"
            if m_act == "list":
                res = _list_memories(
                    slug=args.board,
                    category=getattr(args, "category", None),
                    q=getattr(args, "query", None),
                )
                memories = res.get("memories", [])
                print(
                    f"\nRepository Memories for '{args.board}' ({len(memories)} entries):"
                )
                print(f"{'ID':<14} {'CATEGORY':<14} {'AUTHOR':<14} {'CONTENT'}")
                print("-" * 80)
                for m in memories:
                    cat = m.get("category", "general")
                    author = m.get("author", "user")
                    content = m.get("content", "").replace("\n", " ")
                    if len(content) > 45:
                        content = content[:42] + "..."
                    print(f"{m['id']:<14} {cat:<14} {author:<14} {content}")
                print()
            elif m_act == "add":
                tag_list = (
                    [t.strip() for t in args.tags.split(",") if t.strip()]
                    if getattr(args, "tags", None)
                    else []
                )
                author = getattr(args, "author", None) or get_active_profile() or "user"
                if (args.content is None) == (
                    getattr(args, "content_file", None) is None
                ):
                    print(
                        "Error: pass either memory content or --content-file, not both",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                if getattr(args, "content_file", None) is not None:
                    args.content = _text_from_file(args.content_file, "--content-file")
                content = (args.content or "").strip()
                if len(content) > _MEMORY_CONTENT_MAX_LENGTH:
                    print(
                        f"✗ Memory content is {len(content)} chars; "
                        f"the maximum allowed is {_MEMORY_CONTENT_MAX_LENGTH} (API rejects it with 422)."
                    )
                    return
                if not content:
                    print("✗ Memory content must not be empty.")
                    return
                try:
                    req = MemoryCreate(
                        category=args.category,
                        content=args.content,
                        tags=tag_list,
                        author=author,
                        task_id=getattr(args, "task", None),
                    )
                except Exception as e:
                    print(f"✗ Invalid memory payload: {e}")
                    return
                res = _create_memory(args.board, req)
                mem = res.get("memory", {})
                print(
                    f"✓ Added memory {mem.get('id')} to board '{args.board}' [{mem.get('category')}]."
                )
            elif m_act == "delete":
                res = _delete_memory(args.memory_id)
                print(f"✓ Deleted memory '{args.memory_id}'.")

        elif action == "migrate":
            try:
                from .migrations.runner import get_migration_status, run_migrations
            except Exception:
                from migrations.runner import get_migration_status, run_migrations

            if getattr(args, "status", False):
                statuses = get_migration_status()
                print("\nZero Factory Migration Status:")
                print(f"  {'Version':<35} {'Status':<12} {'Applied At'}")
                print("  " + "-" * 65)
                for s in statuses:
                    st = "Applied" if s["applied"] else "Pending"
                    applied_str = (
                        time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(s["applied_at"])
                        )
                        if s["applied_at"]
                        else "-"
                    )
                    print(f"  {s['version']:<35} {st:<12} {applied_str}")
                print()
            else:
                applied = run_migrations()
                if applied:
                    print(f"\nSuccessfully applied {len(applied)} migration(s):")
                    for m in applied:
                        print(f"  ✓ {m}")
                    print()
                else:
                    print("Database is up to date (no pending migrations).")

        elif action == "setup-repo":
            board_slug = getattr(args, "board", None)
            if not board_slug:
                print("Error: --board <slug> is required.")
                return
            actor_val = getattr(args, "actor", None) or get_active_profile() or "user"
            status_info = _check_board_precommit_status(board_slug)
            if status_info.get("has_precommit"):
                print(
                    f"Notice: Board '{board_slug}' already has .zerofactory/precommit.sh at {status_info.get('precommit_path')}."
                )

            res = _create_precommit_setup_task(board_slug, actor=actor_val)
            if res.get("ok"):
                if res.get("already_exists"):
                    print(
                        f"✓ Precommit setup task already active: {res.get('task_id')} ({res.get('status')})"
                    )
                else:
                    print(f"✓ Created P0 precommit setup task: {res.get('task_id')}")
            else:
                print(f"✗ Failed to initiate setup task: {res.get('error')}")

        elif action == "setup-openwiki":
            board_slug = getattr(args, "board", None)
            if not board_slug:
                print("Error: --board <slug> is required.")
                return
            actor_val = getattr(args, "actor", None) or get_active_profile() or "user"
            status_info = _check_board_openwiki_status(board_slug)
            if status_info.get("has_openwiki"):
                print(
                    f"Notice: Board '{board_slug}' already has OpenWiki at {status_info.get('openwiki_path')}."
                )

            res = _create_openwiki_setup_task(board_slug, actor=actor_val)
            if res.get("ok"):
                if res.get("already_exists"):
                    print(
                        f"✓ OpenWiki setup task already active: {res.get('task_id')} ({res.get('status')})"
                    )
                else:
                    print(f"✓ Created P0 OpenWiki setup task: {res.get('task_id')}")
            else:
                print(f"✗ Failed to initiate setup task: {res.get('error')}")

    if hasattr(ctx, "register_cli_command"):
        ctx.register_cli_command(
            name="zerofactory",
            help="Zero Factory multi-agent software factory & Kanban",
            setup_fn=cmd_setup,
            handler_fn=cmd_run,
        )
