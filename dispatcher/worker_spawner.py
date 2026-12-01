"""Agent worker spawning, environment preparation, and session tracking."""

from __future__ import annotations

import errno
import json
import os
import re
import signal
import sqlite3
import subprocess
import time
from contextlib import ExitStack, closing
from pathlib import Path

from .config import (
    _active_workers,
    _d,
    _log,
    StepTracker,
    get_db_path,
    load_settings,
    normalize_assignee,
    resolve_profile_state_db,
)
from .process_manager import (
    build_shell_wrapper,
    cleanup_process_artifacts,
    is_signal_safe_target,
    terminate_process_group,
)
from .worker_handoff import with_execution_token
from . import review_cap_arbitration as _cap_arb

try:
    from zf_wincompat import (
        IS_WINDOWS,
        detached_popen_kwargs,
        resolve_hermes_bin,
    )
except ImportError:  # package-mode import without plugin root on sys.path
    from ..zf_wincompat import (  # type: ignore
        IS_WINDOWS,
        detached_popen_kwargs,
        resolve_hermes_bin,
    )


def _task_comments_context(task_id: str, role: str, heading: str) -> str:
    """Format prior task discussion for triage prompt context."""
    try:
        db_path = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
        if not db_path.exists():
            return ""
        with closing(sqlite3.connect(str(db_path))) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT author, body, created_at FROM task_comments "
                "WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        if not rows:
            return ""
        comment_blocks = [
            f"### Comment #{idx} (by @{row['author']}):\n{row['body']}"
            for idx, row in enumerate(rows, 1)
        ]
        return f"{heading}\n" + "\n\n".join(comment_blocks) + "\n\n"
    except Exception as exc:
        _log.debug(f"Could not inspect task_comments for {role} prompt: %s", exc)
        return ""


def build_worker_command(
    task_id: str,
    workspace: str,
    role: str,
    prompt_file: str | Path,
) -> list[str] | None:
    """Build adapter argv; prompt placeholders expand to the prompt file path."""
    executable = os.environ.get("ZEROFACTORY_WORKER_COMMAND")
    if not executable:
        return None
    raw_args = os.environ.get(
        "ZEROFACTORY_WORKER_ARGS",
        '["--prompt-file", "{prompt_file}"]',
    )
    try:
        args = json.loads(raw_args)
    except (ValueError, RecursionError) as exc:
        raise OSError(
            errno.EINVAL, "ZEROFACTORY_WORKER_ARGS must be valid JSON"
        ) from exc
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise OSError(
            errno.EINVAL,
            "ZEROFACTORY_WORKER_ARGS must be a JSON array of strings",
        )
    placeholders = {
        # ``{prompt}`` remains a legacy alias, but prompt text is never embedded
        # in argv. Both names now resolve to the UTF-8 prompt file path.
        "prompt": str(prompt_file),
        "prompt_file": str(prompt_file),
        "task_id": task_id,
        "workspace": workspace,
        "role": role,
    }
    command = [
        executable,
        *(
            re.sub(
                r"\{(prompt_file|prompt|task_id|workspace|role)\}",
                lambda match: placeholders[match.group(1)],
                arg,
            )
            for arg in args
        ),
    ]
    if any("\0" in arg for arg in command):
        raise OSError(
            errno.EINVAL,
            "External worker command arguments cannot contain NUL bytes",
        )
    try:
        for arg in command:
            os.fsencode(arg)
    except UnicodeEncodeError as exc:
        raise OSError(
            errno.EINVAL,
            "External worker command arguments cannot be encoded by the platform",
        ) from exc
    return command


def _write_prompt_file(prompt_path: Path, prompt: bytes) -> None:
    try:
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_fd = os.open(prompt_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(prompt_fd, "wb") as prompt_file:
            prompt_file.write(prompt)
    except OSError as exc:
        raise OSError(errno.EIO, str(exc)) from exc


_PROMPT_STDIN_DELIVERY_TIMEOUT_SECONDS = 5


def _terminate_detached_worker_group(pgid: int, proc: subprocess.Popen) -> None:
    """Terminate only the detached launch group, never a recycled leader PID."""
    if not is_signal_safe_target(pgid):
        _log.warning(
            "Refusing to terminate worker launch with unsafe process group %r", pgid
        )
        return
    if IS_WINDOWS:
        terminate_process_group(None, pgid)
        return

    try:
        own_pgid = os.getpgrp()
    except OSError:
        own_pgid = None
    if own_pgid == pgid:
        _log.warning(
            "Refusing to terminate worker launch in own process group %s", pgid
        )
        return

    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return
    except OSError as exc:
        _log.debug("Could not probe worker process group %s: %s", pgid, exc)
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, OSError) as exc:
        _log.debug("Could not send SIGTERM to worker process group %s: %s", pgid, exc)
        return

    grace_deadline = time.monotonic() + 2.0
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass

    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            break
        remaining = grace_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))

    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError) as exc:
        _log.debug("Could not send SIGKILL to worker process group %s: %s", pgid, exc)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _read_worker_launch_status(status_path: Path):
    return json.loads(
        status_path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_json_keys,
    )


def _write_prompt_to_stdin(proc: subprocess.Popen, prompt: bytes) -> None:
    """Write exact prompt bytes to a launched native worker, with a hard timeout."""
    stream = proc.stdin
    if stream is None:
        raise OSError(errno.EIO, "Worker stdin pipe was not created")

    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
    except (AttributeError, OSError, NotImplementedError) as exc:
        raise OSError(
            errno.EIO, f"Worker stdin cannot be made nonblocking: {exc}"
        ) from exc

    deadline = time.monotonic() + _PROMPT_STDIN_DELIVERY_TIMEOUT_SECONDS
    view = memoryview(prompt)
    offset = 0
    failure: BaseException | None = None
    try:
        while offset < len(view):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = OSError(
                    errno.ETIMEDOUT, "Timed out delivering worker prompt on stdin"
                )
                break
            try:
                written = os.write(fd, view[offset:])
            except BlockingIOError:
                time.sleep(min(0.01, remaining))
                continue
            except BrokenPipeError as exc:
                if proc.poll() is not None:
                    failure = OSError(
                        errno.EPIPE, "Worker exited before receiving the full prompt"
                    )
                    failure.__cause__ = exc
                else:
                    failure = exc
                break
            if written is None or written <= 0 or written > len(view) - offset:
                failure = OSError(
                    errno.EIO, "Worker stdin accepted an invalid prompt write"
                )
                break
            offset += written
    except BaseException as exc:
        failure = exc

    if failure is None:
        try:
            stream.close()
        except BrokenPipeError as exc:
            if proc.poll() is not None:
                failure = OSError(
                    errno.EPIPE, "Worker exited while closing prompt stdin"
                )
                failure.__cause__ = exc
            else:
                failure = exc
        except BaseException as exc:
            failure = exc

    if failure is not None:
        raise failure


def _spawn_size_metrics(
    argv: list[str], env: dict[str, str]
) -> tuple[int, int, int, int, int, int]:
    """Return size-only exec diagnostics without exposing arguments or env values."""
    argv_sizes = [len(os.fsencode(arg)) for arg in argv]
    env_sizes = [len(os.fsencode(f"{key}={value}")) for key, value in env.items()]
    return (
        len(argv_sizes),
        sum(argv_sizes),
        max(argv_sizes, default=0),
        len(env_sizes),
        sum(env_sizes),
        max(env_sizes, default=0),
    )


class _WorkerExecFailure(OSError):
    """A valid launch report explicitly says the worker exec failed."""


def _wait_for_worker_launch(status_path: Path, proc: subprocess.Popen) -> None:
    """Wait until the wrapper reports the actual worker exec result."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            status = _read_worker_launch_status(status_path)
            break
        except FileNotFoundError:
            if proc.poll() is not None:
                # The wrapper may publish the marker between our first read
                # and observing its exit. Re-read before treating that race as
                # a missing launch report.
                try:
                    status = _read_worker_launch_status(status_path)
                    break
                except FileNotFoundError:
                    raise OSError(
                        errno.EIO,
                        "Worker wrapper exited without reporting launch status",
                    ) from None
                except (OSError, ValueError) as exc:
                    raise OSError(
                        errno.EIO,
                        f"Worker launch status could not be read: {exc}",
                    ) from exc
            time.sleep(0.01)
        except (OSError, ValueError) as exc:
            raise OSError(
                errno.EIO,
                f"Worker launch status could not be read: {exc}",
            ) from exc
    else:
        raise OSError(errno.EIO, "Timed out waiting for worker launch status")

    if isinstance(status, dict):
        if len(status) == 1 and status.get("started") is True:
            return
        error_number = status.get("errno")
        if (
            len(status) == 2
            and status.get("started") is False
            and isinstance(error_number, int)
            and not isinstance(error_number, bool)
            and error_number > 0
        ):
            proc.wait(timeout=5)
            raise _WorkerExecFailure(
                error_number, "worker executable could not be launched"
            )
    raise OSError(errno.EIO, "Worker launch status was malformed or unknown")


def build_minimal_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal whitelisted environment for spawned Hermes child processes."""
    from paths import get_hermes_home

    env: dict[str, str] = {}
    for key in (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "SSH_AUTH_SOCK",
        "XDG_CONFIG_HOME",
        # Windows: child hermes resolves home via USERPROFILE; without the
        # APPDATA/LOCALAPPDATA/SYSTEMROOT trio child processes misbehave.
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "ComSpec",
    ):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    for key, val in os.environ.items():
        if key.startswith("ZEROFACTORY_"):
            env[key] = val
    env["HERMES_HOME"] = str(get_hermes_home())
    env["PYTHONUNBUFFERED"] = "1"
    try:
        db_path = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
        if db_path.exists():
            env["ZEROFACTORY_DB"] = str(db_path)
    except Exception:
        pass
    if extra:
        env.update(extra)
    return env


def is_unattended_approvals_enabled() -> bool:
    """Return True only when allow_unattended_approvals is explicitly enabled in settings."""
    try:
        db_path = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
        if db_path.exists():
            with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn, conn:
                conn.row_factory = sqlite3.Row
                return bool(
                    load_settings(conn).get("allow_unattended_approvals", False)
                )
    except Exception:
        pass
    return False


def spawn_agent_worker(
    task_id: str,
    title: str,
    description: str,
    priority: str,
    assignee: str,
    workspace_path: str | None,
    branch_name: str | None,
    board_slug: str | None = None,
    metadata: str | None = None,
    repo_alias: str | None = None,
) -> tuple[int | None, str | None]:
    """Spawn an isolated hermes worker subprocess for the assigned specialist agent."""
    steps = StepTracker(task_id)
    steps.start("worker.spawn", f"agent={assignee}")
    if os.environ.get("ZEROFACTORY_SKIP_WORKER_SPAWN"):
        steps.end("skip", "ZEROFACTORY_SKIP_WORKER_SPAWN enabled")
        return None, None

    assignee = normalize_assignee(assignee)
    worker_command = os.environ.get("ZEROFACTORY_WORKER_COMMAND")

    if assignee in ("zf-builder", "zf-reviewer") and not os.environ.get(
        "ZEROFACTORY_SKIP_GIT"
    ):
        if not workspace_path or not Path(workspace_path).exists():
            steps.end(
                "fail",
                f"missing or nonexistent workspace_path for {assignee}: {workspace_path}",
            )
            _log.error(
                "Refusing to spawn %s for task %s without valid workspace worktree: %s",
                assignee,
                task_id,
                workspace_path,
            )
            return None, None
        workdir = Path(workspace_path)
    else:
        workdir = (
            Path(workspace_path)
            if (workspace_path and Path(workspace_path).exists())
            else Path.cwd()
        )

    if repo_alias is None:
        try:
            _db = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
            if _db.exists():
                with closing(sqlite3.connect(str(_db), timeout=2.0)) as _c, _c:
                    _c.row_factory = sqlite3.Row
                    _r = _c.execute(
                        "SELECT repo_alias FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()
                    if _r and _r["repo_alias"]:
                        repo_alias = str(_r["repo_alias"]).strip()
        except Exception:
            pass

    repo_header = f"Repository: {repo_alias}\n" if repo_alias else ""
    task_context = f"Task: {title}\nDescription: {description or ''}\nRepository: {repo_alias or ''}"
    memories_digest = _d().digest_board_memories_context(
        board_slug, task_context=task_context
    )
    memories_block = f"{memories_digest}\n\n" if memories_digest else ""

    arch_digest = _d().digest_board_architecture_context(
        board_slug, current_repo_alias=repo_alias
    )
    arch_block = f"{arch_digest}\n\n" if arch_digest else ""

    deps_digest = _d().digest_parent_and_peer_tasks_context(task_id)
    deps_block = f"{deps_digest}\n\n" if deps_digest else ""

    automerge_enabled = False
    try:
        _db = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
        if _db.exists():
            with closing(sqlite3.connect(str(_db), timeout=2.0)) as _c, _c:
                _c.row_factory = sqlite3.Row
                _task_r = _c.execute(
                    "SELECT tags, metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                _board_r = (
                    _c.execute(
                        "SELECT automerge FROM boards WHERE slug = ?",
                        (board_slug or "",),
                    ).fetchone()
                    if board_slug
                    else None
                )
                if _task_r:
                    task_dict = {
                        "tags": _task_r["tags"],
                        "metadata": _task_r["metadata"],
                    }
                    board_dict = (
                        {"automerge": _board_r["automerge"]} if _board_r else {}
                    )
                    automerge_enabled = _d().is_task_automerge_enabled(
                        task_dict, board_dict
                    )
    except Exception:
        pass

    task_meta: dict = {}
    try:
        task_meta = (
            json.loads(metadata or "{}")
            if isinstance(metadata, str)
            else dict(metadata or {})
        )
    except Exception:
        task_meta = {}

    if assignee == "zf-reviewer":
        target_branch = ""
        if board_slug:
            try:
                try:
                    from ..dashboard.plugin_api import get_db_conn
                except (ImportError, ValueError):
                    from dashboard.plugin_api import get_db_conn
                with get_db_conn() as conn:
                    row = None
                    if repo_alias:
                        row = conn.execute(
                            "SELECT target_branch FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
                            (board_slug, repo_alias),
                        ).fetchone()
                    if not row or not row[0]:
                        row = conn.execute(
                            "SELECT target_branch FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
                            (board_slug,),
                        ).fetchone()
                    if row and row[0]:
                        target_branch = str(row[0]).strip()
            except Exception:
                pass
        current_review_round = (
            int(task_meta.get("review_round", task_meta.get("commit_review_count", 0)))
            + 1
        )
        max_review_rounds = int(os.environ.get("ZEROFACTORY_MAX_REVIEW_ROUNDS", "2"))
        spec_text = str(task_meta.get("specification") or description or "")
        skip_untested = bool(task_meta.get("skip_untested_check"))
        pre_digested_git = _d().digest_reviewer_git_context(
            Path(workdir),
            target_branch=target_branch or None,
            spec_text=spec_text,
            skip_untested_check=skip_untested,
        )
        pre_digested_block = f"\n{pre_digested_git}\n\n" if pre_digested_git else "\n"
        automerge_reviewer_block = (
            (
                "🚨 CRITICAL: AUTO-MERGE ACTIVE\n"
                "This PR will be automatically merged into the target branch immediately upon your approval without human review.\n"
                "- Strictly scrutinize test coverage: Ensure comprehensive unit/integration tests are included in the diff.\n"
                "- Do NOT approve (`--reason 'approved'`) if test coverage is insufficient or if edge cases are untested.\n"
                "- If tests are inadequate or broken, issue `--reason 'changes-requested'` with specific testing requirements.\n\n"
            )
            if automerge_enabled
            else ""
        )
        reviewer_approved_action = (
            f"run `hermes zerofactory block {task_id} --reason 'approved'` (Auto-Merge is ACTIVE: the dispatcher will automatically merge this PR into the target branch upon your approval; DO NOT mark done yourself)."
            if automerge_enabled
            else f"run `hermes zerofactory block {task_id} --reason 'approved'` (the task will be assigned to human for review/merge, and the dispatcher will automatically move the task to 'done' once merged on GitHub; DO NOT mark done yourself)."
        )
        prompt = (
            f"Task ID: {task_id}\n"
            f"Title: {title}\n"
            f"Priority: {priority}\n"
            f"Assigned Role: {assignee}\n"
            f"Review Round: Round {current_review_round} of {max_review_rounds}\n"
            f"{repo_header}"
            f"\n"
            f"Description:\n{description or 'No description provided.'}\n\n"
            f"Workspace: {workdir}\n"
            f"Git Branch: {branch_name or 'main'}\n\n"
            f"{memories_block}"
            f"{arch_block}"
            f"{deps_block}"
            f"{pre_digested_block}"
            f"{automerge_reviewer_block}"
            f"Your goal as Reviewer:\n"
            f"1. Examine the Pull Request branch changes ({branch_name or 'main'}) for correctness, edge cases, test coverage, and security (review the pre-digested diff above).\n"
            f"2. Apply Ponytail Anti-Overengineering Review (7-Rung Ladder of Laziness) & Diff Hygiene Scorecard:\n"
            f"   - Diff Scope & Hygiene (Rung 7): Check the Diff Hygiene Scorecard above; if the diff preview was truncated, inspect remaining files via `git diff` before approving. Reject drive-by reformatting, unrelated changes, or leftover debug code.\n"
            f"   - Dependency Veto (Rungs 3 & 5): Reject newly added packages if standard library or existing packages suffice.\n"
            f"   - Simplicity & YAGNI (Rungs 1 & 6): Reject premature abstractions, unnecessary wrappers, single-caller factories, tautological mock-only tests, and deep nesting.\n"
            f"3. Run automated test suites and linters in your workspace ({workdir}).\n"
            f'4. Submit your review feedback on GitHub as a comment (`gh pr review --comment -b "[AI:zf-reviewer] [Reviewer Feedback] ..."` or inline via `gh api`). Do not use `--approve` or `--request-changes` as GitHub prevents authors/tokens from approving their own PRs.\n'
            f'   - AI ATTRIBUTION: Every GitHub comment or review you post (review bodies, `gh pr comment`, inline `gh api` comments) MUST begin with `[AI:zf-reviewer]` (e.g. `"[AI:zf-reviewer] [Reviewer Feedback] Round {current_review_round}: ..."`) so humans can distinguish agent output. Do not strip the `[AI:zf-builder]` prefix from the auto-opened PR title or body.\n'
            f"5. Continuous Learning & Repository Knowledge:\n"
            f"   - If you catch a recurring mistake, testing gotcha, or project convention that future tasks should follow, record it!\n"
            f"   - In your review comment or summary, include a line: `GOTCHA: <rule>` or `CONVENTION: <rule>` (the system will auto-record it).\n"
            f'   - Or run: `hermes zerofactory memory add --board {board_slug or "default"} "<rule>" --category <gotcha|convention>`.\n'
            f"6. When finished, record ONE verdict with `hermes zerofactory block {task_id} --reason ...`:\n"
            f"   - Defects remain (in ANY round, including Round {max_review_rounds}): run `hermes zerofactory block {task_id} --reason 'changes-requested'` (never use `--reason 'approved'` while defects remain). The dispatcher owns the round budget: it routes Round 1 back to the builder and, at Round {max_review_rounds}, hands the merge decision to the review-cap arbiter, or parks the task Human blocked when arbitration is off. Never hand a defect to a human yourself.\n"
            f"   - Code passes: {reviewer_approved_action}\n"
            f"   - Code passes, but the repository requires a human's explicit merge authorization (check its AGENTS.md): do not record 'approved'. Post your comment with the sentence `No code changes requested.` and run `hermes zerofactory block {task_id} --reason 'human-gate'`. The task then waits for the human merge decision instead of going back to the builder.\n"
            f"   - The `Review Round` header above is the only round count that applies. Earlier comments on this PR may say 'Round 2 of 2' or 'cap reached'; they were written under an older budget and are superseded.\n"
            f"7. Provide a clear review summary.\n"
        )
    elif assignee == "zf-orchestrator":
        task_comments_context = _task_comments_context(
            task_id,
            "orchestrator",
            "### 💬 Previous Discussion & Human Responses:",
        )

        openwiki_info = ""
        wiki_dir = Path(workdir) / "openwiki"
        if wiki_dir.exists() and wiki_dir.is_dir():
            wiki_files = [f.name for f in wiki_dir.glob("*.md") if f.is_file()]
            if wiki_files:
                openwiki_info = f"Documentation substrate available in openwiki/: {', '.join(sorted(wiki_files))}\n\n"

        target_repos_val = task_meta.get("target_repos") or []
        is_recovery = task_meta.get("triage_phase") == "recovery"
        is_egm = bool(
            task_meta.get("egm")
            or task_meta.get("triage_phase") == "elephant_drafting"
            or (isinstance(target_repos_val, list) and len(target_repos_val) > 1)
            or task_meta.get("category") == "epic"
        )

        if is_recovery:
            failure_info = json.dumps(task_meta.get("last_worker_failure") or {})
            precommit_err = str(task_meta.get("last_precommit_error") or "None")
            failure_summary = str(
                task_meta.get("blocked_reason")
                or task_meta.get("failure_summary")
                or "Unknown failure"
            )
            goal_instructions = (
                f"Your goal as Orchestrator (Autonomous Stuck-Task Recovery & Bug Reporting Protocol):\n"
                f"Task {task_id} failed repeatedly during execution and was routed to you for one autonomous recovery check.\n"
                f"- Failure Summary: {failure_summary}\n"
                f"- Last Worker Failure: {failure_info}\n"
                f"- Last Precommit Error:\n{precommit_err}\n\n"
                f"Diagnose the root cause and execute EXACTLY ONE of the following CLI actions before exiting:\n"
                f"1. RECOVERABLE PROJECT CODE / TEST FAILURE:\n"
                f"   If zf-builder can fix this with concrete diagnostic guidance:\n"
                f'   hermes zerofactory recover {task_id} --guidance "<exact root cause and fix instructions>"\n'
                f"2. ZERO FACTORY INTERNAL PLATFORM BUG:\n"
                f"   If the failure was caused by a defect in Zero Factory itself (dispatcher, worktree, CLI, state machine):\n"
                f'   hermes zerofactory report-bug --task {task_id} --title "<bug summary>" --root-cause "<diagnosis>"\n'
                f"3. EXTERNAL / INFRASTRUCTURE BLOCKER REQUIRING HUMAN:\n"
                f"   If the task requires credentials, external infrastructure, or human intervention:\n"
                f'   hermes zerofactory block {task_id} --reason "<clear explanation for the human operator>"\n'
            )
        elif is_egm:
            goal_instructions = (
                f"Your goal as Orchestrator (Sequential EGM Triage - Elephant Drafting Protocol):\n"
                f"You are the Elephant architect in the Sequential Elephant-Goldfish Model (EGM) triage pipeline.\n"
                f"Your job is to deeply investigate the codebase, resolve ambiguities, and draft an airtight, minimal technical specification.\n"
                f"Zero Factory adheres to 'stateless workers, stateful substrate': all decisions must be recorded in durable documentation (openwiki/, memory, and task metadata) so downstream workers operate without ambiguity.\n\n"
                f"1. GROUND IN DOCUMENTATION & REPOSITORY PATTERNS:\n"
                f"   - Inspect repository documentation (openwiki/, README.md, architecture docs) and code in {workdir}.\n"
                f"   - Ensure proposed designs, APIs, and libraries conform to existing conventions and the Ponytail Ladder of Laziness.\n\n"
                f"2. EVALUATE HUMAN INPUT & AMBIGUITY (GRILL-WITH-DOCS GATE):\n"
                f"   - Check the discussion comments above for any prior questions and human responses.\n"
                f"   - If there are unresolved architectural choices, design trade-offs, scope ambiguities, or missing acceptance criteria:\n"
                f"     * Formulate a structured interview question with clear, mutually exclusive options (Option A, Option B, etc.).\n"
                f"     * Format your comment EXACTLY with this structure so the UI renders interactive selection buttons for the human:\n"
                f"       ### 🎯 Grill-with-Docs: Decision Required\n"
                f"       **Question:** <Clear, targeted question>\n"
                f"       - [ ] **Option A:** <Details, trade-offs, pros/cons>\n"
                f"       - [ ] **Option B:** <Details, trade-offs, pros/cons>\n"
                f"       - [ ] **Option C:** <Details, trade-offs, pros/cons>\n"
                f"       **Documentation Context:** <Citations to openwiki/ or codebase patterns>\n\n"
                f"     * Post the question to the task discussion:\n"
                f'       hermes zerofactory comment {task_id} "<formatted interview question>"\n'
                f"     * Keep the task in Triage awaiting human reply (assign to human so the dashboard displays the interview options and the dispatcher pauses re-dispatch until answered):\n"
                f"       hermes zerofactory move {task_id} triage --assignee human\n"
                f"     * Finish your turn cleanly (DO NOT proceed with spec drafting until answered).\n\n"
                f"3. DRAFT TECHNICAL SPECIFICATION & COMMIT TO SUBSTRATE:\n"
                f"   - If all requirements are clear, draft a comprehensive technical specification including:\n"
                f"     * Exact architectural boundaries, components, and contracts\n"
                f"     * Existing Code to Reuse (exact file paths and symbols to call instead of reinventing utilities)\n"
                f"     * Do Not Touch / Non-Goals (explicit negative scope to prevent drive-by refactors)\n"
                f"     * Step-by-step implementation plan\n"
                f"     * Concrete, testable acceptance criteria\n"
                f"     * YAGNI & Ponytail justification\n"
                f"   - Record the finalized specification:\n"
                f'     hermes zerofactory update {task_id} --specification "<full specification markdown>"\n'
                f"   - Record any new conventions or architectural decisions into board memory:\n"
                f'     hermes zerofactory memory add --board {board_slug or "default"} "<rule or decision>" --category decision\n'
                f"   - DO NOT split the task or move it to todo! Finish your turn cleanly with exit code 0.\n"
                f"     Zero Factory will automatically dispatch zf-goldfish to audit your specification before human approval.\n"
            )
        else:
            goal_instructions = (
                f"Your goal as Orchestrator (Grill-with-Docs Triage Protocol):\n"
                f"Execute the Grill-with-Docs triage protocol to break down this task, resolve architectural trade-offs, and ground all decisions in repository documentation.\n"
                f"Zero Factory adheres to 'stateless workers, stateful substrate': all decisions must be recorded in durable documentation (openwiki/, memory, and task description) so downstream workers (zf-builder) operate without ambiguity.\n\n"
                f"1. GROUND IN DOCUMENTATION & REPOSITORY PATTERNS:\n"
                f"   - Inspect repository documentation (openwiki/, README.md, architecture docs) and code in {workdir}.\n"
                f"   - Ensure proposed designs, APIs, and libraries conform to existing conventions.\n\n"
                f"2. EVALUATE HUMAN INPUT & AMBIGUITY (DECISION GATE):\n"
                f"   - Check the discussion comments above for any prior questions and human responses.\n"
                f"   - If there are unresolved architectural choices, design trade-offs, scope ambiguities, or missing acceptance criteria:\n"
                f"     * Formulate a structured interview question with clear, mutually exclusive options (Option A, Option B, etc.).\n"
                f"     * Format your comment EXACTLY with this structure so the UI renders interactive selection buttons for the human:\n"
                f"       ### 🎯 Grill-with-Docs: Decision Required\n"
                f"       **Question:** <Clear, targeted question>\n"
                f"       - [ ] **Option A:** <Details, trade-offs, pros/cons>\n"
                f"       - [ ] **Option B:** <Details, trade-offs, pros/cons>\n"
                f"       - [ ] **Option C:** <Details, trade-offs, pros/cons>\n"
                f"       **Documentation Context:** <Citations to openwiki/ or codebase patterns>\n\n"
                f"     * Post the question to the task discussion:\n"
                f'       hermes zerofactory comment {task_id} "<formatted interview question>"\n'
                f"     * Keep the task in Triage awaiting human reply (assign to human so the dashboard displays the interview options and the dispatcher pauses re-dispatch until answered):\n"
                f"       hermes zerofactory move {task_id} triage --assignee human\n"
                f"     * Finish your turn cleanly (DO NOT mark blocked, DO NOT write implementation code in worktree, DO NOT open PR).\n\n"
                f"   - If all decisions have been resolved (or the human has replied with their selection in the comments):\n"
                f"     * Record any new conventions or architectural decisions into board memory:\n"
                f'       hermes zerofactory memory add --board {board_slug or "default"} "<rule or decision>" --category decision\n'
                f"     * If needed, update openwiki/ documentation or ADRs in {workdir}.\n"
                f"     * Update the task description with the finalized specification, acceptance criteria, and test plan:\n"
                f'       hermes zerofactory update {task_id} --description "<comprehensive specification & acceptance criteria>"\n'
                f"     * MULTI-REPO DECOMPOSITION (IF TASK TARGETS MULTIPLE REPOSITORIES):\n"
                f"       If this task relates to 2 or more repositories (or target_repos contains multiple repositories), Zero Factory isolates each builder task to a single repo worktree.\n"
                f"       Decompose this triage task into separate Todo tasks per repository:\n"
                f"       hermes zerofactory split {task_id} --repos <repo1,repo2,...>\n"
                f"       This will automatically create linked Todo tasks for each repository, mark this triage task done, and dispatch zf-builder for each.\n"
                f"     * SINGLE-REPO PROMOTION:\n"
                f"       If the task targets only 1 repository:\n"
                f"       hermes zerofactory move {task_id} todo --assignee zf-builder\n"
                f"     * Provide a clear triage summary confirming the handoff to zf-builder.\n"
            )

        prompt = (
            f"Task ID: {task_id}\n"
            f"Title: {title}\n"
            f"Priority: {priority}\n"
            f"Assigned Role: {assignee}\n"
            f"{repo_header}"
            f"\n"
            f"Description / Initial Goal:\n{description or 'No description provided.'}\n\n"
            f"Workspace: {workdir}\n"
            f"Git Branch: {branch_name or 'main'}\n\n"
            f"{memories_block}"
            f"{arch_block}"
            f"{deps_block}"
            f"{openwiki_info}"
            f"{task_comments_context}"
            f"{goal_instructions}"
        )
    elif assignee == "zf-goldfish":
        draft_spec = (
            task_meta.get("specification")
            or description
            or "No specification recorded."
        )
        revision_count = int(task_meta.get("revision_count", 0))

        task_comments_context = _task_comments_context(
            task_id,
            "goldfish",
            "### 💬 Previous Discussion & Revision History:",
        )

        goal_instructions = (
            f"Your role as Spec Auditor (zf-goldfish):\n"
            f"You are the Goldfish Auditor in the Sequential EGM Triage Pipeline (Revision Round {revision_count}).\n"
            f"You have ZERO memory of prior turns. You evaluate the drafted specification with radical skepticism.\n"
            f"You do not write implementation code and do not modify files.\n\n"
            f"### Drafted Specification to Audit:\n"
            f"```markdown\n{draft_spec}\n```\n\n"
            f"### Audit Guidelines (Ponytail 7-Rung Ladder of Laziness & Acceptance Criteria):\n"
            f"1. Rung 1-3 (Do Nothing / Delete / Stdlib): Is this feature truly necessary? Does it re-invent existing standard library or repository utilities? Verify the spec lists **Existing Code to Reuse** with concrete file/symbol references.\n"
            f"2. Negative Scope & Over-engineering: Verify the spec declares **Do Not Touch / Non-Goals** to bound blast radius. Flag speculative abstractions, unnecessary wrapper classes, unused configuration parameters, or premature generalizations.\n"
            f"3. Acceptance Criteria Testability: Are acceptance criteria concrete and mechanically testable? Reject vague statements like 'should be fast' or 'handle errors gracefully'.\n"
            f"4. Interface Boundaries & Multi-Repo Contracts: Are cross-service APIs, endpoints, and schemas explicitly defined without ambiguity?\n"
            f"5. Edge Cases & Concurrency: Flag unhandled failure modes, race conditions, missing timeouts, or security risks.\n\n"
            f"### Required Output:\n"
            f"1. Formulate your audit findings categorized by severity:\n"
            f"   - 🔴 **Blocker**: Critical flaws, missing contracts, or severe over-engineering that must be revised.\n"
            f"   - 🟡 **Major**: Notable design concerns or testing gaps that should be addressed.\n"
            f"   - 🟢 **Nit**: Minor suggestions or style preferences.\n"
            f"2. Conclude with an unambiguous recommendation:\n"
            f"   - `### SPEC AUDIT: APPROVED` (if no Blockers exist)\n"
            f"   - `### SPEC AUDIT: REVISION REQUESTED` (if one or more Blockers exist)\n"
            f"3. Post your audit report directly to the task discussion:\n"
            f'   hermes zerofactory comment {task_id} "<audit report markdown>"\n'
            f"4. Finish your turn cleanly (exit 0). DO NOT move or update the task status; Zero Factory will automatically park the task for human review.\n"
        )

        prompt = (
            f"Task ID: {task_id}\n"
            f"Title: {title}\n"
            f"Priority: {priority}\n"
            f"Assigned Role: {assignee}\n"
            f"{repo_header}\n"
            f"Original Goal / Description:\n{description or 'No description provided.'}\n\n"
            f"Workspace: {workdir}\n\n"
            f"{memories_block}"
            f"{arch_block}"
            f"{task_comments_context}"
            f"{goal_instructions}"
        )
    else:
        # Fail-closed: if the worktree cannot be verified clean, treat it as a
        # potential conflict and route to the conflict-resolution prompt rather
        # than the generic implement prompt (an unverifiable worktree must not
        # be advanced as if it were clean).
        conflict_check_verified = True
        _files: list[str] = []
        _cc_err = ""
        try:
            conflict_check_verified, _files, _cc_err = (
                _d().check_unresolved_conflicts_safe(Path(workdir))
            )
        except Exception as e:  # defensive: safe wrapper should not raise
            conflict_check_verified, _cc_err = False, str(e)
        # Conflict state lives in metadata (conflict_retries set by the
        # conflict handlers); titles carry no state markers.
        has_conflict = (
            int(task_meta.get("conflict_retries") or 0) > 0
            or (not conflict_check_verified and Path(workdir).exists())
            or (conflict_check_verified and Path(workdir).exists() and bool(_files))
        )
        automerge_builder_block = (
            (
                "🚨 CRITICAL: AUTO-MERGE ACTIVE\n"
                "This task is operating in Auto-Merge mode. Upon approval by `zf-reviewer`, this PR will be merged directly into the base branch WITHOUT human review.\n"
                "- You MUST write comprehensive, robust automated tests covering all new logic and edge cases.\n"
                "- You MUST verify that `./.zerofactory/precommit.sh` executes and passes cleanly before completing the task.\n"
                "- Missing tests or unverified changes will be rejected by the reviewer.\n\n"
            )
            if automerge_enabled
            else ""
        )

        if has_conflict:
            if conflict_check_verified and Path(workdir).exists():
                conflicted_files = _files
            elif not conflict_check_verified:
                conflicted_files = []  # unverifiable -> fall back to marker scan / git status
            else:
                conflicted_files = []
            file_list_str = (
                "\n".join(f"- {f}" for f in conflicted_files)
                if conflicted_files
                else "- (Unverifiable or no unmerged files; check `git status` for unmerged files)"
            )
            prompt = (
                f"Task ID: {task_id}\n"
                f"Title: {title}\n"
                f"Priority: {priority}\n"
                f"Assigned Role: {assignee}\n"
                f"{repo_header}"
                f"\n"
                f"Description:\n{description or 'No description provided.'}\n\n"
                f"Workspace: {workdir}\n"
                f"Git Branch: {branch_name or 'main'}\n\n"
                f"{memories_block}"
                f"{arch_block}"
                f"{deps_block}"
                f"{automerge_builder_block}"
                f"🚨 CRITICAL: MERGE CONFLICT DETECTED WITH MAIN BRANCH\n"
                f"The latest changes from the main branch conflict with this task branch.\n"
                f"Conflicted files:\n{file_list_str}\n\n"
                f"Your goal as Builder (Conflict Resolution):\n"
                f"1. Inspect each conflicted file in {workdir}.\n"
                f"2. Resolve all conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`), reconciling incoming changes with your task implementation.\n"
                f"3. Ensure NO conflict markers remain in any files.\n"
                f"4. Apply targeted edits (search/replace or localized chunk edits) rather than rewriting entire files to conserve tokens.\n"
                f"5. Run the repository test suites and linters to verify everything compiles and passes cleanly.\n"
                f"6. Hand off for re-review (marks work finished; the dispatcher re-commits, pushes, and syncs the PR):\n"
                f"   hermes zerofactory move {task_id} done\n\n"
                f"NOTE: Do NOT run git commands (git add/commit/push). The factory dispatcher automatically verifies clean conflict resolution and commits with 'fix(merge): resolve merge conflicts with main' upon handoff.\n"
            )
        else:
            # Check if there are review comments for this task in task_comments
            review_comments_prompt = ""
            is_precommit_fail = False
            _rev_rows: list = []
            try:
                _db = Path(os.environ.get("ZEROFACTORY_DB") or get_db_path())
                if _db.exists():
                    with closing(sqlite3.connect(str(_db))) as _c, _c:
                        _c.row_factory = sqlite3.Row
                        _cur = _c.cursor()
                        _cur.execute(
                            "SELECT author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY created_at ASC",
                            (task_id,),
                        )
                        _rows = _cur.fetchall()
                        # Arbitration protocol records (the request, a recorded
                        # verdict, the dispatcher's fix-round note) are history,
                        # not review work: once the round they belong to is
                        # closed they must not come back as mandatory feedback.
                        # A live verdict reaches the builder as the brief below.
                        _rev_rows = [
                            r
                            for r in _rows
                            if (
                                "[github review" in r["body"].lower()
                                or "[github pr" in r["body"].lower()
                                or r["author"] == "zf-reviewer"
                                or r["author"] != assignee
                            )
                            and not _cap_arb.is_protocol_record(r["author"], r["body"])
                        ]
                        if _rev_rows:
                            _cmt_blocks = []
                            for idx, r in enumerate(_rev_rows, 1):
                                _cmt_blocks.append(
                                    f"### Review Comment #{idx} (by @{r['author']}):\n{r['body']}"
                                )
                            is_precommit_fail = any(
                                "deterministic precommit failed" in r["body"].lower()
                                for r in _rev_rows
                            )
                            if is_precommit_fail:
                                review_comments_prompt = (
                                    "🚨 CRITICAL: DETERMINISTIC PRECOMMIT CHECKS FAILED\n"
                                    "The automated precommit checks (.zerofactory/precommit.sh) failed during auto-commit.\n"
                                    "You must fix the formatting, build/typecheck, or test failures before completing:\n\n"
                                    + "\n\n".join(_cmt_blocks)
                                    + "\n\n"
                                )
                            else:
                                review_comments_prompt = (
                                    "🚨 CRITICAL: PULL REQUEST REVIEW COMMENTS TO ADDRESS\n"
                                    "The reviewer / human has submitted the following review comments on your Pull Request.\n"
                                    "You must address EVERY review comment in your implementation:\n\n"
                                    + "\n\n".join(_cmt_blocks)
                                    + "\n\n"
                                )
            except Exception as e:
                _log.debug("Could not inspect task_comments for worker prompt: %s", e)

            # Arbitration fix round: the accepted FIX verdict is the whole brief
            # for this one pass. Prior review comments the arbiter did not
            # repeat were deferred and must not be re-addressed here.
            arb_brief = _cap_arb.fix_round_brief(task_meta)
            if arb_brief:
                _gate_blocks = [
                    f"### Precommit failure output (by @{r['author']}):\n{r['body']}"
                    for r in _rev_rows
                    if "deterministic precommit failed" in r["body"].lower()
                ]
                review_comments_prompt = (
                    "🚨 CRITICAL: ARBITRATION FIX ROUND - THE VERDICT BELOW IS YOUR ENTIRE SCOPE\n"
                    "The review loop hit its cap and an arbiter reviewed this PR. Their verdict is the "
                    "authoritative brief for exactly ONE bounded fix pass.\n"
                    "- Fix ONLY the defects the verdict lists, with a test or repro for each. Change nothing else.\n"
                    "- Earlier review comments the verdict does not repeat were DEFERRED by the arbiter: "
                    "do NOT address them and do NOT reply to them on GitHub.\n\n"
                    "=== ARBITRATION VERDICT (authoritative brief) ===\n"
                    f"{arb_brief}\n\n"
                    + ("\n".join(_gate_blocks) + "\n\n" if _gate_blocks else "")
                )

            if arb_brief:
                goal_instructions = (
                    "Your goal as Builder (Arbitration Fix Round):\n"
                    f"1. Address exactly the defects listed in the verdict above - nothing more - in your workspace ({workdir}).\n"
                    f"2. Apply targeted, concise code edits rather than rewriting or bloating files.\n"
                    f"3. Run automated tests and linters in your workspace to verify correctness.\n"
                    f"4. When finished, hand off for re-review (marks work finished; the dispatcher re-commits, pushes, and syncs the PR):\n"
                    f"   hermes zerofactory move {task_id} done\n"
                    f"5. Provide a summary of how each verdict item was resolved.\n"
                    f"   - AI ATTRIBUTION: Any GitHub PR comment you post (e.g. `gh pr comment`) MUST begin with `[AI:zf-builder]` so humans can distinguish agent output.\n\n"
                    f"NOTE: Do NOT run git commands (git add/commit/push/checkout). The factory dispatcher automatically stages, commits, and pushes your fixes to the PR upon handoff.\n"
                )
            elif review_comments_prompt and is_precommit_fail:
                goal_instructions = (
                    f"Your goal as Builder (Fix Precommit Failures):\n"
                    f"1. Inspect the precommit failure output above.\n"
                    f"2. Run `./.zerofactory/precommit.sh` in your workspace ({workdir}) to reproduce the failure.\n"
                    f"3. Fix all issues until `./.zerofactory/precommit.sh` exits cleanly with code 0.\n"
                    f"4. When verified clean, mark the task as complete using:\n"
                    f"   hermes zerofactory move {task_id} done\n\n"
                    f"NOTE: Do NOT run git commands (git add/commit/push). The factory dispatcher automatically verifies precommit and commits upon completion.\n"
                )
            elif review_comments_prompt:
                goal_instructions = (
                    f"Your goal as Builder (Fix Review Comments):\n"
                    f"1. Carefully address every review comment listed above in your workspace ({workdir}).\n"
                    f"2. Apply targeted, concise code edits rather than rewriting or bloating files.\n"
                    f"3. Run automated tests and linters in your workspace to verify correctness.\n"
                    f"4. When finished, hand off for re-review (marks work finished; the dispatcher re-commits, pushes, and syncs the PR):\n"
                    f"   hermes zerofactory move {task_id} done\n"
                    f"5. Provide a summary of how each review comment was resolved.\n"
                    f'   - You may also reply to each addressed review comment on GitHub so the discussion thread shows the resolution: for inline review comments use the replies endpoint `gh api repos/<owner>/<repo>/pulls/<pr>/comments/<comment_id>/replies -f body="[AI:zf-builder] <response>" -F commit_id=<head sha>` (the `<comment_id>` is the numeric \'GitHub review comment id\' in each comment\'s footer; the PR number/owner/repo come from `gh pr view <branch> --json number,url`); for plain conversation comments, post `gh pr comment <pr> --body "[AI:zf-builder] <response>"` instead.\n'
                    f"   - AI ATTRIBUTION: Any GitHub PR comment you post (e.g. `gh pr comment`) MUST begin with `[AI:zf-builder]` so humans can distinguish agent output.\n\n"
                    f"NOTE: Do NOT run git commands (git add/commit/push/checkout). The factory dispatcher automatically stages, commits, and pushes your fixes to the PR upon handoff.\n"
                )
            else:
                goal_instructions = (
                    f"Your goal:\n"
                    f"1. Read the task requirements and explore the codebase in your workspace ({workdir}).\n"
                    f"2. Implement the required changes cleanly, adhering to repository patterns.\n"
                    f"   - TOKEN EFFICIENCY: Apply targeted search/replace or hunk edits instead of rewriting entire files.\n"
                    f"3. Verify your changes with tests, linters, or typechecks.\n"
                    f"4. When finished, mark the task as complete using:\n"
                    f"   hermes zerofactory move {task_id} done\n"
                    f"   (or if you are genuinely blocked on human input or external dependencies, run:\n"
                    f'   hermes zerofactory move {task_id} blocked --reason "human-gate")\n'
                    f"5. Provide a summary of your changes.\n"
                    f"   - AI ATTRIBUTION: Any GitHub PR comment you post (e.g. `gh pr comment`) MUST begin with `[AI:zf-builder]` so humans can distinguish agent output.\n\n"
                    f"NOTE: Do NOT run git commands (git add/commit/push/checkout). Your worktree is already synced with latest main. The factory dispatcher automatically stages, commits, and opens PRs upon task completion.\n"
                )

            automerge_builder_block = (
                (
                    "🚨 CRITICAL: AUTO-MERGE ACTIVE\n"
                    "This task is operating in Auto-Merge mode. Upon approval by `zf-reviewer`, this PR will be merged directly into the base branch WITHOUT human review.\n"
                    "- You MUST write comprehensive, robust automated tests covering all new logic and edge cases.\n"
                    "- You MUST verify that `./.zerofactory/precommit.sh` executes and passes cleanly before completing the task.\n"
                    "- Missing tests or unverified changes will be rejected by the reviewer.\n\n"
                )
                if automerge_enabled
                else ""
            )

            prompt = (
                f"Task ID: {task_id}\n"
                f"Title: {title}\n"
                f"Priority: {priority}\n"
                f"Assigned Role: {assignee}\n"
                f"{repo_header}"
                f"\n"
                f"Description:\n{description or 'No description provided.'}\n\n"
                f"Workspace: {workdir}\n"
                f"Git Branch: {branch_name or 'main'}\n\n"
                f"{memories_block}"
                f"{arch_block}"
                f"{deps_block}"
                f"{automerge_builder_block}"
                f"{review_comments_prompt}"
                f"{goal_instructions}"
            )

    from paths import get_hermes_home

    try:
        execution_id = json.loads(metadata or "{}").get("worker_execution_id")
    except (AttributeError, TypeError, ValueError):
        execution_id = None
    # The prompt carries the token as well as the env below: a worker's shell commands
    # run in the Hermes gateway process, which never sees the worker's own environment
    # (dispatcher.worker_handoff). A zombie from an earlier dispatch holds an earlier
    # prompt, so an earlier token.
    prompt = with_execution_token(prompt, execution_id)

    log_dir = get_hermes_home() / "logs"
    log_file_path = log_dir / f"worker_{task_id}.log"
    prompt_file_path = log_dir / f"worker_{task_id}.prompt"
    prompt_payload = prompt.encode("utf-8")
    prompt_bytes = len(prompt_payload)

    env = build_minimal_child_env(
        {
            "HERMES_KANBAN_STOP_NUDGE": "0",
            "HERMES_KANBAN_WORKSPACE": str(workdir),
            "TERMINAL_CWD": str(workdir),
            **({} if worker_command else {"HERMES_PROFILE": assignee}),
        }
    )
    env.pop("ZEROFACTORY_WORKER_EXECUTION_ID", None)
    if execution_id:
        env["ZEROFACTORY_WORKER_EXECUTION_ID"] = str(execution_id)

    proc = None
    spawn_argv: list[str] | None = None
    try:
        cleanup_process_artifacts(task_id)
        _write_prompt_file(prompt_file_path, prompt_payload)

        cmd = build_worker_command(task_id, str(workdir), assignee, prompt_file_path)
        native_hermes = cmd is None
        native_prompt_on_stdin = native_hermes
        if native_hermes:
            hermes_bin = resolve_hermes_bin()
            cmd = [hermes_bin, "-p", assignee]
            if is_unattended_approvals_enabled():
                cmd.extend(["--yolo", "--accept-hooks"])
            cmd.extend(["--cli", "chat", "--query-file", "-"])

        worker_started = False

        exit_prefix = log_dir / f"worker_{task_id}"
        wrapped_cmd = build_shell_wrapper(cmd, exit_prefix, report_launch=True)
        spawn_argv = wrapped_cmd
        spawn_status_path = Path(f"{exit_prefix}.spawn")
        exit_status_path = Path(f"{exit_prefix}.exit")

        with ExitStack() as streams:
            try:
                log_f = streams.enter_context(open(log_file_path, "ab"))
                prompt_f = (
                    None
                    if native_prompt_on_stdin and not IS_WINDOWS
                    else streams.enter_context(prompt_file_path.open("rb"))
                )
            except OSError as exc:
                raise OSError(errno.EIO, f"Worker stream setup failed: {exc}") from exc
            try:
                os.utime(log_file_path, None)
            except Exception:
                pass
            spawn_time = time.time()
            proc = subprocess.Popen(
                wrapped_cmd,
                cwd=str(workdir),
                stdin=(
                    subprocess.PIPE
                    if native_prompt_on_stdin and not IS_WINDOWS
                    else prompt_f
                ),
                stdout=log_f,
                stderr=subprocess.STDOUT,
                env=env,
                **detached_popen_kwargs(),
            )
        try:
            _wait_for_worker_launch(spawn_status_path, proc)
            worker_started = True
            if native_prompt_on_stdin and not IS_WINDOWS:
                _write_prompt_to_stdin(proc, prompt_payload)
        except Exception as exc:
            exit_marker_published = False
            if worker_started and isinstance(exc, OSError) and exc.errno == errno.EPIPE:
                try:
                    exit_marker_published = exit_status_path.exists()
                except OSError:
                    pass
            preserve_for_reaping = exit_marker_published
            if not preserve_for_reaping and not isinstance(exc, _WorkerExecFailure):
                # The detached Popen PID is the known process-group ID on POSIX. Pass
                # it directly: proc may already have been reaped, so never resolve its
                # group with getpgid().
                if is_signal_safe_target(proc.pid):
                    try:
                        _terminate_detached_worker_group(proc.pid, proc)
                    except Exception:
                        _log.exception(
                            "Failed to terminate worker process group after "
                            "launch/prompt failure"
                        )
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if preserve_for_reaping:
                _log.warning(
                    "Worker for task %s exited before/during prompt delivery; "
                    "preserving it for reaping",
                    task_id,
                )
            else:
                try:
                    proc.wait(timeout=0.5)
                except BaseException:
                    try:
                        proc.kill()
                    except BaseException:
                        pass
                    try:
                        proc.wait(timeout=0.5)
                    except BaseException:
                        pass
                proc = None
                raise

        _active_workers[task_id] = proc
        _log.info(
            "Spawned %s worker for task %s (PID: %d, cwd: %s)",
            assignee,
            task_id,
            proc.pid,
            workdir,
        )

        # Detect session_id from profile's state.db (only if started around this spawn).
        # Resolution goes through the shared helper so the dispatcher and the
        # dashboard agree on which state.db a profile owns.
        session_id = None
        state_db_path = (
            None
            if worker_command
            else getattr(_d(), "resolve_profile_state_db", resolve_profile_state_db)(
                assignee
            )
        )
        if state_db_path is not None and state_db_path.exists():
            resolved_state = state_db_path.resolve()
            uri = resolved_state.as_uri() + "?mode=ro"
            # Poll up to 3 seconds for Hermes to initialize and record its session
            poll_attempts = 1 if os.environ.get("ZEROFACTORY_SKIP_WORKER_SPAWN") else 6
            for _ in range(poll_attempts):
                try:
                    try:
                        s_conn = sqlite3.connect(uri, uri=True, timeout=2.0)
                    except Exception:
                        s_conn = sqlite3.connect(str(resolved_state), timeout=2.0)
                    with closing(s_conn) as s_conn:
                        s_cur = s_conn.cursor()
                        # Match sessions started around this spawn that explicitly reference this task_id
                        # in the session title (e.g. "Task ID: zf-...") or working directory to avoid
                        # cross-task contamination when multiple workers run under the same profile.
                        s_cur.execute(
                            """
                            SELECT id FROM sessions
                            WHERE started_at >= ?
                              AND (
                                  (title IS NOT NULL AND title LIKE ?)
                                  OR (cwd IS NOT NULL AND cwd LIKE ?)
                              )
                            ORDER BY started_at DESC LIMIT 1
                            """,
                            (spawn_time - 2.0, f"%{task_id}%", f"%{task_id}%"),
                        )
                        s_row = s_cur.fetchone()
                        if s_row:
                            session_id = s_row[0]
                            break
                except Exception:
                    pass
                if proc.poll() is not None:
                    break
                time.sleep(0.5)

        steps.end("ok", f"pid={proc.pid} session={session_id or 'auto'}")
        return proc.pid, session_id
    except Exception as e:
        steps.end("error", f"{type(e).__name__}: {e}")
        if proc is None:
            try:
                prompt_file_path.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(e, OSError) and e.errno == errno.E2BIG and spawn_argv is not None:
            try:
                argv_lengths = [len(os.fsencode(arg)) for arg in spawn_argv]
                env_lengths = [
                    len(os.fsencode(key)) + len(os.fsencode(value))
                    for key, value in env.items()
                ]
                argv_count = len(spawn_argv)
                argv_bytes = sum(length + 1 for length in argv_lengths)
                argv_max_bytes = max(argv_lengths, default=0)
                env_count = len(env)
                env_bytes = sum(length + 2 for length in env_lengths)
                env_max_bytes = max(env_lengths, default=0)
                _log.error(
                    "Worker E2BIG size diagnostics: argv_count=%d "
                    "argv_bytes=%d argv_max_bytes=%d env_count=%d "
                    "env_bytes=%d env_max_entry_bytes=%d",
                    argv_count,
                    argv_bytes,
                    argv_max_bytes,
                    env_count,
                    env_bytes,
                    env_max_bytes,
                )
            except Exception:
                _log.debug("Could not calculate worker E2BIG size diagnostics")
        if isinstance(e, OSError) and e.errno in (
            errno.E2BIG,
            errno.EINVAL,
            errno.EACCES,
            errno.ENOEXEC,
            errno.ENOENT,
            errno.EIO,
            errno.ETIMEDOUT,
        ):
            _log.error(
                "Deterministic spawn failure for %s worker task %s "
                "(prompt_bytes=%d): %s",
                assignee,
                task_id,
                prompt_bytes,
                e,
            )
        else:
            _log.error(
                "Failed to spawn %s worker for task %s: %s", assignee, task_id, e
            )
        if proc is None:
            raise
        return None, None
