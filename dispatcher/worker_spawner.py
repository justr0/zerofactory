"""Agent worker spawning, environment preparation, and session tracking."""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from contextlib import ExitStack, closing, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from .config import (
    _active_workers as _active_workers,
    _d,
    _log,
    _paths,
    StepTracker,
    get_db_path,
    load_settings,
    normalize_assignee,
    resolve_profile_state_db,
)
from .process_manager import (
    IS_WINDOWS,
    _WORKER_GROUP_TOKEN_ENV,
    WorkerTeardownUnconfirmed,
    _close_windows_job_for_process,
    _register_active_worker,
    _spawn_windows_job_process,
    _worker_identity_for_process,
    build_shell_wrapper,
    terminate_process_group,
    terminate_unidentified_spawned_process,
    terminate_worker_process,
    worker_identity_capture_supported,
)
from . import legacy_checkout_fence as _legacy_fence
from . import review_cap_arbitration as _cap_arb

if __package__ == "dispatcher":
    from zf_wincompat import detached_popen_kwargs, resolve_hermes_bin
else:
    from ..zf_wincompat import detached_popen_kwargs, resolve_hermes_bin  # type: ignore
from .approval_notices import approval_binding_path, approval_binding_payload
from .github_pr import NATIVE_REVIEW_VERDICTS, native_review_marker
from .worker_handoff import WORKER_LOG_DISPATCH_SEPARATOR, with_execution_token

if TYPE_CHECKING:
    from .worktree import _NativeReviewPublication


class WorkerSpawnRejected(RuntimeError):
    """A worker spawn was safely rejected, before or after process creation."""


class _WorkerExecFailed(OSError):
    """The wrapper explicitly reported that the worker executable did not start."""


def _stop_owned_spawned_process(
    proc: subprocess.Popen, token: str, db_path: str | Path
) -> bool:
    """Stop and confirm absence of the just-spawned owned process tree."""
    return terminate_unidentified_spawned_process(proc, token=token, db_path=db_path)


_TRIAGE_DISCUSSION_MAX_COMMENTS = 50
_TRIAGE_DISCUSSION_MAX_CHARS = 16_000
_TRIAGE_COMMENT_MAX_CHARS = 4_000
_TRIAGE_AUTHOR_MAX_CHARS = 256


def _task_comments_context(
    task_id: str,
    role: str,
    heading: str,
    db_path: str | Path | None = None,
    *,
    bounded: bool,
    task_meta: dict,
) -> str:
    """Format full triage history or a bounded EGM excerpt with exact context."""
    try:
        db_path = Path(db_path or get_db_path())
        if not db_path.exists():
            return ""
        with closing(sqlite3.connect(str(db_path))) as conn, conn:
            conn.row_factory = sqlite3.Row
            if not bounded:
                rows = conn.execute(
                    "SELECT author, body, created_at FROM task_comments "
                    "WHERE task_id = ? ORDER BY created_at ASC",
                    (task_id,),
                )
                comment_blocks = [
                    f"### Comment #{idx} (by @{row['author']}):\n{row['body']}"
                    for idx, row in enumerate(rows, 1)
                ]
                if not comment_blocks:
                    return ""
                return f"{heading}\n" + "\n\n".join(comment_blocks) + "\n\n"
            conn.execute("BEGIN")
            revision_id = task_meta.get("spec_revision_comment_id")
            pinned_ids = dict.fromkeys(
                (revision_id, *task_meta.get("egm_revision_clarification_ids", ()))
            )
            pinned_ids.pop(None, None)
            exact = {}
            if pinned_ids:
                exact = {
                    row["id"]: row
                    for row in conn.execute(
                        "SELECT id, author, body FROM task_comments "
                        "WHERE task_id = ? AND id IN (SELECT value FROM json_each(?))",
                        (task_id, json.dumps(list(pinned_ids))),
                    )
                }

            # The task/created_at index (with implicit id) supports a reverse
            # index walk. Bound individual projections as well as the row count.
            rows = conn.execute(
                "SELECT substr(author, 1, ?) AS author, substr(body, 1, ?) AS body "
                "FROM task_comments WHERE task_id = ? "
                "AND id NOT IN (SELECT value FROM json_each(?)) "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (
                    _TRIAGE_AUTHOR_MAX_CHARS + 1,
                    _TRIAGE_COMMENT_MAX_CHARS + 1,
                    task_id,
                    json.dumps(list(exact)),
                    _TRIAGE_DISCUSSION_MAX_COMMENTS + 1,
                ),
            )
            recent = []
            remaining = _TRIAGE_DISCUSSION_MAX_CHARS
            max_number = len(exact) + _TRIAGE_DISCUSSION_MAX_COMMENTS
            incomplete = False
            for idx, row in enumerate(rows):
                author, body = row["author"], row["body"]
                if (
                    len(author) > _TRIAGE_AUTHOR_MAX_CHARS
                    or len(body) > _TRIAGE_COMMENT_MAX_CHARS
                ):
                    incomplete = True
                    author = author[:_TRIAGE_AUTHOR_MAX_CHARS]
                    body = body[:_TRIAGE_COMMENT_MAX_CHARS]
                remaining -= (
                    len(f"### Comment #{max_number} (by @{author}):\n") + len(body) + 2
                )
                if idx == _TRIAGE_DISCUSSION_MAX_COMMENTS or remaining < 0:
                    incomplete = True
                    break
                recent.append((author, body))

        comment_blocks = []
        for comment_id in pinned_ids:
            if (row := exact.get(comment_id)) is None:
                continue
            label = (
                " — Latest accepted human revision feedback"
                if comment_id == revision_id
                else ""
            )
            comment_blocks.append(
                f"### Comment #{len(comment_blocks) + 1} (by @{row['author']}){label}:\n{row['body']}"
            )
        comment_blocks.extend(
            f"### Comment #{idx} (by @{author}):\n{body}"
            for idx, (author, body) in enumerate(
                reversed(recent), len(comment_blocks) + 1
            )
        )
        if incomplete:
            comment_blocks.append("[Some discussion was omitted or truncated.]")
            # Preserve decisions recorded before EGM question bindings existed.
            interview_reply = task_meta.get("last_interview_reply")
            if "egm_revision_clarification_ids" not in task_meta and isinstance(
                interview_reply, dict
            ):
                selection = interview_reply.get("selection")
                notes = interview_reply.get("notes")
                if isinstance(selection, str) and selection:
                    reply = f"### Latest recorded human interview response:\n{selection[:2_000]}"
                    if isinstance(notes, str) and notes:
                        reply += f"\n\nAdditional notes:\n{notes[:2_000]}"
                    comment_blocks.append(reply)
        if not comment_blocks:
            return ""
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


def _write_prompt_file(prompt_path: Path, payload: bytes) -> None:
    try:
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_fd = os.open(prompt_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(prompt_fd, "wb") as prompt_file:
            prompt_file.write(payload)
    except OSError as exc:
        raise OSError(errno.EIO, str(exc)) from exc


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


def _cleanup_failed_spawn_artifacts(
    exit_prefix: Path, approval_path: Path | None
) -> None:
    """Remove only this launch's artifacts once no worker can still use them."""
    for suffix in (".prompt", ".spawn", ".spawn.tmp", ".exit", ".exit.tmp"):
        with suppress(OSError):
            Path(f"{exit_prefix}{suffix}").unlink(missing_ok=True)
    if approval_path is not None:
        with suppress(OSError):
            approval_path.unlink(missing_ok=True)


def _wait_for_worker_launch(status_path: Path, proc: subprocess.Popen) -> None:
    """Wait until the wrapper reports the actual worker exec result."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
            break
        except FileNotFoundError:
            if proc.poll() is not None:
                # The wrapper may publish the marker between our first read
                # and observing its exit. Re-read before treating that race as
                # a missing launch report.
                try:
                    status = json.loads(status_path.read_text(encoding="utf-8"))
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

    if isinstance(status, dict) and (
        status.keys() == {"started", "errno", "error"}
        and status["started"] is False
        and type(status["errno"]) is int
        and status["errno"] > 0
        and isinstance(status["error"], str)
        and status["error"]
    ):
        raise _WorkerExecFailed(status["errno"], status["error"])
    if (
        not isinstance(status, dict)
        or status.keys() != {"started"}
        or status["started"] is not True
    ):
        raise OSError(errno.EIO, "Worker wrapper reported an invalid launch status")


def build_minimal_child_env(
    extra: dict[str, str] | None = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, str]:
    """Build a minimal whitelisted environment for spawned Hermes child processes."""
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
    if (snapshot := _paths._dispatch_paths.get()) is not None:
        env["ZEROFACTORY_WORKSPACES_DIR"] = str(snapshot.workspaces)
        if snapshot.lock_override is None:
            env.pop("ZEROFACTORY_LOCK_PATH", None)
        else:
            env["ZEROFACTORY_LOCK_PATH"] = str(snapshot.lock_override)
    env["HERMES_HOME"] = str(_paths.get_hermes_home())
    env["PYTHONUNBUFFERED"] = "1"
    try:
        selected_db = Path(db_path or get_db_path()).expanduser().resolve()
        if db_path is not None or snapshot is not None or selected_db.exists():
            env["ZEROFACTORY_DB"] = str(selected_db)
    except Exception:
        pass
    if extra:
        env.update(extra)
    return env


def is_unattended_approvals_enabled(
    db_path: str | Path | None = None,
) -> bool:
    """Return True only when allow_unattended_approvals is explicitly enabled in settings."""
    try:
        selected_db = Path(db_path or get_db_path())
        if selected_db.exists():
            with closing(sqlite3.connect(str(selected_db), timeout=5.0)) as conn, conn:
                conn.row_factory = sqlite3.Row
                return bool(
                    load_settings(conn).get("allow_unattended_approvals", False)
                )
    except Exception:
        pass
    return False


def _drop_stale_scratch_files(*files: Path) -> None:
    """Remove a previous dispatch's per-task files.

    The prompts hand worker text over as a file, so a command run without a
    fresh write must fail on the missing file instead of posting the earlier
    round's text under this dispatch's token.
    """
    for file in files:
        with suppress(OSError):
            file.unlink(missing_ok=True)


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
    db_path: str | Path | None = None,
    *,
    native_review: _NativeReviewPublication | None = None,
    _fresh_review: _legacy_fence.FreshNativeReview | None = None,
) -> tuple[int | None, str | None]:
    """Spawn an isolated hermes worker subprocess for the assigned specialist agent."""
    if (_fresh_review is not None or _legacy_fence.active()) and (
        assignee != "zf-reviewer"
        or _fresh_review is None
        or not _fresh_review.consume(task_id, native_review, workspace_path)
    ):
        raise WorkerSpawnRejected(_legacy_fence.REFUSAL)
    steps = StepTracker(task_id)
    steps.start("worker.spawn", f"agent={assignee}")
    if os.environ.get("ZEROFACTORY_SKIP_WORKER_SPAWN"):
        steps.end("skip", "ZEROFACTORY_SKIP_WORKER_SPAWN enabled")
        return None, None
    if not worker_identity_capture_supported():
        message = (
            "managed worker identity capture is unavailable "
            "(unsupported platform or unverifiable procfs namespace)"
        )
        steps.end("fail", message)
        _log.error("Refusing to spawn worker for task %s: %s", task_id, message)
        raise WorkerSpawnRejected(message)

    effective_db_path = Path(db_path or get_db_path()).expanduser().resolve()

    assignee = normalize_assignee(assignee)
    worker_command = os.environ.get("ZEROFACTORY_WORKER_COMMAND")
    plugin_link = (
        _paths.get_hermes_profiles_root() / assignee / "plugins" / "zerofactory"
    )
    if not worker_command and plugin_link.is_symlink() and not plugin_link.exists():
        try:
            if __package__ == "dispatcher":
                from profile_manager import ensure_plugin_symlinks
            else:
                from ..profile_manager import ensure_plugin_symlinks  # type: ignore

            ensure_plugin_symlinks()
            if not (plugin_link / "plugin.yaml").is_file():
                raise RuntimeError(
                    f"Zero Factory plugin is not available to {assignee} at {plugin_link}"
                )
        except Exception as exc:
            steps.end("error", f"Hermes plugin resolution failed: {exc}")
            raise RuntimeError(
                f"Cannot launch {assignee}: repair its Hermes plugin link with `hermes zerofactory setup`"
            ) from exc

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
            _db = effective_db_path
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
        board_slug, task_context=task_context, db_path=str(effective_db_path)
    )
    memories_block = f"{memories_digest}\n\n" if memories_digest else ""

    arch_digest = _d().digest_board_architecture_context(
        board_slug, current_repo_alias=repo_alias, db_path=str(effective_db_path)
    )
    arch_block = f"{arch_digest}\n\n" if arch_digest else ""

    deps_digest = _d().digest_parent_and_peer_tasks_context(
        task_id, db_path=str(effective_db_path)
    )
    deps_block = f"{deps_digest}\n\n" if deps_digest else ""

    automerge_enabled = False
    try:
        _db = effective_db_path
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

    # The gateway that runs a worker's shell commands was started by an earlier
    # worker, so its environment can carry a stale dispatch token. The commands
    # below spell this dispatch's token out themselves.
    execution_flag = (
        f" --execution-id {task_meta['worker_execution_id']}"
        if task_meta.get("worker_execution_id")
        else ""
    )

    if assignee == "zf-reviewer":
        target_branch = native_review.target if native_review is not None else ""
        if native_review is None and board_slug:
            uri = f"{effective_db_path.as_uri()}?mode=ro"
            try:
                with closing(sqlite3.connect(uri, timeout=2, uri=True)) as conn:
                    # Use the worker's selected database, not the dashboard's
                    # ambient database or import-time initialization.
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
            except sqlite3.Error:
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
            db_path=str(effective_db_path),
        )
        pre_digested_block = f"\n{pre_digested_git}\n\n" if pre_digested_git else "\n"
        native_binding = ""
        submit_review = 'Submit your review feedback on GitHub as a comment (`gh pr review --comment -b "[AI:zf-reviewer] [Reviewer Feedback] ..."` or inline via `gh api`). Do not use `--approve` or `--request-changes` as GitHub prevents authors/tokens from approving their own PRs.'
        review_subject = f"Pull Request branch changes ({branch_name or 'main'})"
        tracked_probe = f"Before `gh pr review`, `gh pr comment`, or any `gh api` write, run `hermes zerofactory move {task_id} running`."
        if native_review is not None:
            if not execution_flag:
                raise WorkerSpawnRejected(
                    "native review requires a tracked dispatch token"
                )
            automerge_enabled = False
            host, owner, repo = native_review.repository
            pull = f"repos/{owner}/{repo}/pulls/{native_review.pull_number}"
            markers = "\n".join(
                f"- `{verdict}`: `{native_review_marker(task_meta['worker_execution_id'], native_review.head, verdict)}`"
                for verdict in NATIVE_REVIEW_VERDICTS
            )
            native_binding = (
                "NATIVE REVIEW BINDING — this protocol replaces the legacy GitHub submission and verdict instructions.\n"
                f"Review only {native_review.pr_url}, target {native_review.target}, commit {native_review.head}.\n"
                f"Read PR state, head and base with `gh api --hostname {host} {pull}`. It must be open, "
                f"with head `{native_review.head}` on `{native_review.branch}` and base `{native_review.target}`. "
                f"Both head and base repositories must be `{owner}/{repo}` (case-insensitive). "
                "Check this immediately before submitting; if it does not match, stop without writing or reporting a verdict.\n"
                "Do not discover a PR by branch or make any other GitHub writes. Use only the fixed REST review command below.\n"
                "End the review file with the exact marker for your one verdict, on its own line:\n"
                f"{markers}\n\n"
            )
            review_subject = f"changes at the pinned commit {native_review.head}"
            tracked_probe = f"Before submitting the native REST review, run `hermes zerofactory move {task_id} running --actor zf-reviewer{execution_flag}`."
            submit_review = (
                "Write the attributed feedback and verdict marker to a temporary file outside the checkout. "
                "Set `REVIEW_BODY` to that file's path in the shell that submits it. "
                f"Submit it with `gh api --hostname {host} --method POST {pull}/reviews "
                f'-f event=COMMENT -f commit_id={native_review.head} -F "body=@$REVIEW_BODY"`. '
                f"Use the returned numeric `id` as `REVIEW_ID`, only if `state` is `COMMENTED` and `commit_id` is `{native_review.head}`. "
                f"If the response was unclear, read `gh api --hostname {host} {pull}/reviews --paginate` to find the submitted review with your exact marker before retrying. "
                "Do not report a verdict without that matching review."
            )
        review_proof_flag = (
            " --review-id REVIEW_ID --actor zf-reviewer"
            if native_review is not None
            else ""
        )
        human_gate_action = f"Post your comment with the sentence `No code changes requested.` and run `hermes zerofactory block {task_id} --reason 'human-gate'{execution_flag}{review_proof_flag}`. The task then waits for the human merge decision instead of going back to the builder."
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
            f"run `hermes zerofactory block {task_id} --reason 'approved'{execution_flag}` (Auto-Merge is ACTIVE: the dispatcher will automatically merge this PR into the target branch upon your approval; DO NOT mark done yourself)."
            if automerge_enabled
            else f"run `hermes zerofactory block {task_id} --reason 'approved'{execution_flag}` (the task will be assigned to human for review/merge, and the dispatcher will automatically move the task to 'done' once merged on GitHub; DO NOT mark done yourself)."
        )
        if native_review is not None:
            reviewer_approved_action = (
                "Include `No code changes requested.` in the single review above. "
                f"Then run `hermes zerofactory block {task_id} --reason 'human-gate'"
                f"{execution_flag}{review_proof_flag}` to wait for the human merge decision."
            )
        reviewer_tracked_dispatch_block = (
            "🚨 CRITICAL: CONFIRM YOUR DISPATCH IS STILL TRACKED BEFORE ANY GITHUB WRITE\n"
            "A late background-process notification can revive this session with a fresh turn budget after the dispatcher already retired your dispatch (the turn-cap exit was counted as `worker_failed`, or a newer dispatch owns the task). The board would refuse the revived session's verdict, but a direct `gh` write would still land and create a duplicate or contradictory review.\n"
            f"- {tracked_probe} The board accepts the report only from the dispatcher-tracked execution.\n"
            "- `Moved task ... to running` (exit 0) means you are still tracked; continue the review.\n"
            "- Any refusal (non-zero exit, `Move ... was ignored`, `no matching dispatcher-tracked worker execution`, or an HTTP 409) means you are not the tracked dispatch (a 409 can also mean an operator PR hold or an EGM gate): do not write to GitHub, do not write to the board, and end the turn immediately.\n\n"
        )
        reviewer_fix_routing = (
            ". A native revision requires operator intervention; do not edit or route to a builder yourself."
            if native_review is not None
            else f" (never use `--reason 'approved'` while defects remain). The dispatcher owns the round budget: it routes Round 1 back to the builder and, at Round {max_review_rounds}, hands the merge decision to the review-cap arbiter, or parks the task Human blocked when arbitration is off. Never hand a defect to a human yourself."
        )
        legacy_human_gate = (
            f"   - Code passes, but the repository requires a human's explicit merge authorization (check its AGENTS.md): do not record 'approved'. {human_gate_action}\n"
            if native_review is None
            else ""
        )
        rule_file = (
            _paths.get_hermes_profiles_root()
            / "zf-reviewer"
            / "cache"
            / "scratch"
            / f"zf-reviewer-memory-{task_id}.md"
        )
        _drop_stale_scratch_files(rule_file)
        prompt = (
            f"Task ID: {task_id}\n"
            f"Title: {title}\n"
            f"Priority: {priority}\n"
            f"Assigned Role: {assignee}\n"
            f"Review Round: Round {current_review_round} of {max_review_rounds}\n"
            f"{repo_header}"
            f"\n"
            f"{native_binding}"
            f"Description:\n{description or 'No description provided.'}\n\n"
            f"Workspace: {workdir}\n"
            f"Git Branch: {branch_name or 'main'}\n\n"
            f"{memories_block}"
            f"{arch_block}"
            f"{deps_block}"
            f"{pre_digested_block}"
            f"{automerge_reviewer_block}"
            f"{reviewer_tracked_dispatch_block}"
            f"Your goal as Reviewer:\n"
            f"1. Examine the {review_subject} for correctness, edge cases, test coverage, and security (review the pre-digested diff above).\n"
            f"2. Apply Ponytail Anti-Overengineering Review (7-Rung Ladder of Laziness) & Diff Hygiene Scorecard:\n"
            f"   - Diff Scope & Hygiene (Rung 7): Check the Diff Hygiene Scorecard above; if the diff preview was truncated, inspect remaining files via `git diff` before approving. Reject drive-by reformatting, unrelated changes, or leftover debug code.\n"
            f"   - Dependency Veto (Rungs 3 & 5): Reject newly added packages if standard library or existing packages suffice.\n"
            f"   - Simplicity & YAGNI (Rungs 1 & 6): Reject premature abstractions, unnecessary wrappers, single-caller factories, tautological mock-only tests, and deep nesting.\n"
            f"3. Run automated test suites and linters in your workspace ({workdir}).\n"
            f"4. {submit_review}\n"
            f'   - AI ATTRIBUTION: Every GitHub comment or review you post MUST begin with `[AI:zf-reviewer]` (e.g. `"[AI:zf-reviewer] [Reviewer Feedback] Round {current_review_round}: ..."`) so humans can distinguish agent output. Do not strip the `[AI:zf-builder]` prefix from the auto-opened PR title or body.\n'
            f"5. Continuous Learning & Repository Knowledge:\n"
            f"   - If you catch a recurring mistake, testing gotcha, or project convention that future tasks should follow, record it!\n"
            f"   - In your review comment or summary, include a line: `GOTCHA: <rule>` or `CONVENTION: <rule>` (the system will auto-record it).\n"
            f"   - Or write the rule to {rule_file} and run: `hermes zerofactory memory add --board {board_slug or 'default'} --content-file {rule_file} --category <gotcha|convention>`.\n"
            f"6. When finished, record ONE verdict with `hermes zerofactory block {task_id} --reason ...`:\n"
            f"   - Defects remain (in ANY round, including Round {max_review_rounds}): run `hermes zerofactory block {task_id} --reason 'changes-requested'{execution_flag}{review_proof_flag}`{reviewer_fix_routing}\n"
            f"   - Code passes: {reviewer_approved_action}\n"
            f"{legacy_human_gate}"
            f"   - The `Review Round` header above is the only round count that applies. Earlier comments on this PR may say 'Round 2 of 2' or 'cap reached'; they were written under an older budget and are superseded.\n"
            f"7. Provide a clear review summary.\n"
        )
    elif assignee == "zf-orchestrator":
        openwiki_info = ""
        wiki_dir = Path(workdir) / "openwiki"
        if wiki_dir.exists() and wiki_dir.is_dir():
            wiki_files = [f.name for f in wiki_dir.glob("*.md") if f.is_file()]
            if wiki_files:
                openwiki_info = f"Documentation substrate available in openwiki/: {', '.join(sorted(wiki_files))}\n\n"

        is_recovery = task_meta.get("triage_phase") == "recovery"
        is_egm_drafting = not is_recovery and _paths.should_draft_egm(task_meta)
        task_comments_context = _task_comments_context(
            task_id,
            "orchestrator",
            "### 💬 Previous Discussion & Human Responses:",
            db_path=effective_db_path,
            bounded=is_egm_drafting,
            task_meta=task_meta,
        )

        # Workers hand model-authored text over as a file: inside a shell command
        # a shell would execute the backticks and $(...) that text contains.
        scratch = (
            _paths.get_hermes_profiles_root() / "zf-orchestrator" / "cache" / "scratch"
        )
        interview_file = scratch / f"zf-orchestrator-interview-{task_id}.md"
        spec_file = scratch / f"zf-orchestrator-spec-{task_id}.md"
        memory_file = scratch / f"zf-orchestrator-memory-{task_id}.md"
        guidance_file = scratch / f"zf-orchestrator-guidance-{task_id}.md"
        bug_title_file = scratch / f"zf-orchestrator-bug-title-{task_id}.md"
        bug_body_file = scratch / f"zf-orchestrator-bug-body-{task_id}.md"
        reason_file = scratch / f"zf-orchestrator-reason-{task_id}.md"
        _drop_stale_scratch_files(
            interview_file,
            spec_file,
            memory_file,
            guidance_file,
            bug_title_file,
            bug_body_file,
            reason_file,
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
                f"Write the text to the file with your file tools, then pass the file. Never put that text inside a shell command: a shell would execute backticks and $(...) in it.\n"
                + (
                    "This task has a pending EGM specification. Do not run Recover; only a human can resume drafting or auditing.\n"
                    if task_meta.get("egm") and not task_meta.get("approved_at")
                    else f"For a recoverable project failure: hermes zerofactory recover {task_id} --guidance-file {guidance_file}\n"
                )
                + f"ZERO FACTORY INTERNAL PLATFORM BUG:\n"
                f"   If the failure was caused by a defect in Zero Factory itself (dispatcher, worktree, CLI, state machine):\n"
                f"   hermes zerofactory report-bug --task {task_id} --title-file {bug_title_file} --body-file {bug_body_file}\n"
                f"OTHER FAILURE REQUIRING HUMAN (include your findings):\n"
                f"   If the task requires credentials, external infrastructure, or human intervention:\n"
                f"   hermes zerofactory block {task_id} --reason-file {reason_file}{execution_flag}\n"
            )
        elif is_egm_drafting:
            prior_draft = (
                task_meta.get("specification")
                if task_meta.get("revision_count")
                else None
            )
            goal_instructions = (
                "Your goal as Orchestrator (Sequential EGM Triage - Elephant Drafting Protocol):\n"
                + (
                    f"### Prior draft to revise:\n{prior_draft}\n\n"
                    if prior_draft
                    else ""
                )
                + f"You are the Elephant architect in the Sequential Elephant-Goldfish Model (EGM) triage pipeline.\n"
                f"Your job is to deeply investigate the codebase, resolve ambiguities, and draft an airtight, minimal technical specification.\n"
                f"Zero Factory adheres to 'stateless workers, stateful substrate': all decisions must be recorded in durable documentation (openwiki/, memory, and task metadata) so downstream workers operate without ambiguity.\n\n"
                f"1. GROUND IN DOCUMENTATION & REPOSITORY PATTERNS:\n"
                f"   - Inspect repository documentation (openwiki/, README.md, architecture docs) and code in {workdir}.\n"
                f"   - Ensure proposed designs, APIs, and libraries conform to existing conventions and the Ponytail Ladder of Laziness.\n\n"
                f"2. EVALUATE HUMAN INPUT & AMBIGUITY (GRILL-WITH-DOCS GATE):\n"
                f"   - Check the discussion comments above for any prior questions and human responses.\n"
                f"   - If there are unresolved architectural choices, design trade-offs, scope ambiguities, or missing acceptance criteria:\n"
                f"     * Write the text to the file with your file tools, then pass the file. Never put that text inside a shell command: a shell would execute backticks and $(...) in it.\n"
                f"     * Run hermes zerofactory comment {task_id} --body-file {interview_file} --interview-question --author zf-orchestrator{execution_flag}\n"
                f"       Put a clear, targeted question alone on the first line (no heading or label). On later lines, optionally add clear, mutually exclusive choices as `- [ ] **Option A:** Details`, etc., and `**Documentation Context:**` with relevant citations.\n"
                f"     * Only after the comment succeeds, request the human interview:\n"
                f"       hermes zerofactory move {task_id} triage --assignee human --actor zf-orchestrator{execution_flag}\n"
                f"     * Finish your turn cleanly (DO NOT proceed with spec drafting until answered).\n\n"
                f"3. DRAFT TECHNICAL SPECIFICATION & COMMIT TO SUBSTRATE:\n"
                f"   - If all requirements are clear, draft a comprehensive technical specification including:\n"
                f"     * Exact architectural boundaries, components, and contracts\n"
                f"     * Existing Code to Reuse (exact file paths and symbols to call instead of reinventing utilities)\n"
                f"     * Do Not Touch / Non-Goals (explicit negative scope to prevent drive-by refactors)\n"
                f"     * Step-by-step implementation plan\n"
                f"     * Concrete, testable acceptance criteria\n"
                f"     * YAGNI & Ponytail justification\n"
                f"   - Save the finalized specification on this run, even if it matches the prior draft:\n"
                f"     hermes zerofactory update {task_id} --specification-file {spec_file}{execution_flag}\n"
                f"   - Record any new conventions or architectural decisions into board memory (one run per rule, rewriting the file each time):\n"
                f"     hermes zerofactory memory add --board {board_slug or 'default'} --content-file {memory_file} --category decision\n"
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
                f"       Write the text to the file with your file tools, then pass the file. Never put that text inside a shell command: a shell would execute backticks and $(...) in it.\n"
                f"       hermes zerofactory comment {task_id} --body-file {interview_file}\n"
                f"     * Keep the task in Triage awaiting human reply (assign to human so the dashboard displays the interview options and the dispatcher pauses re-dispatch until answered):\n"
                f"       hermes zerofactory move {task_id} triage --assignee human\n"
                f"     * Finish your turn cleanly (DO NOT mark blocked, DO NOT write implementation code in worktree, DO NOT open PR).\n\n"
                f"   - If all decisions have been resolved (or the human has replied with their selection in the comments):\n"
                f"     * Record any new conventions or architectural decisions into board memory (one run per rule, rewriting the file each time):\n"
                f"       hermes zerofactory memory add --board {board_slug or 'default'} --content-file {memory_file} --category decision\n"
                f"     * If needed, update openwiki/ documentation or ADRs in {workdir}.\n"
                f"     * Update the task description with the finalized specification, acceptance criteria, and test plan:\n"
                f"       hermes zerofactory update {task_id} --description-file {spec_file}\n"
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
            db_path=effective_db_path,
            bounded=True,
            task_meta=task_meta,
        )

        # The report is posted from a file so no part of it is ever parsed by a shell.
        audit_report_path = (
            _paths.get_hermes_profiles_root()
            / "zf-goldfish"
            / "cache"
            / "scratch"
            / f"zf-goldfish-audit-{task_id}.md"
        )
        _drop_stale_scratch_files(audit_report_path)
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
            f"2. Post one audit report with an explicit recommendation. Put your findings in the comment body; no verdict heading is required.\n"
            f"   Write the whole report to {audit_report_path} with your file tools, then post it from that file. Never put report text inside a shell command: the shell would execute backticks and $(...) in it.\n"
            f"   If no Blockers exist:\n"
            f"   hermes zerofactory comment {task_id} --body-file {audit_report_path} --author zf-goldfish --audit-verdict approved{execution_flag}\n"
            f"   If one or more Blockers exist:\n"
            f"   hermes zerofactory comment {task_id} --body-file {audit_report_path} --author zf-goldfish --audit-verdict revision-requested{execution_flag}\n"
            f"3. Finish your turn cleanly (exit 0). DO NOT move or update the task status; Zero Factory will automatically park the task for human review.\n"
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

        review_comments_prompt = ""
        is_precommit_fail = False
        _rev_rows: list = []
        # The poll already imported the accepted feedback before routing the
        # conflict. Read it from task_comments just as an ordinary builder does.
        if not has_conflict or task_meta.get("conflict_review_feedback"):
            try:
                _db = effective_db_path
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
                f"{review_comments_prompt}"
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

    if assignee == "zf-builder":
        prompt += (
            "\n\nBUILDER HANDOFF STATUS CONTRACT:\n"
            "Hermes commands such as `hermes zerofactory move` resolve through the active "
            "worker profile's configured plugin at `$HERMES_HOME/profiles/zf-builder/plugins/zerofactory`; "
            "they do not load from a `.hermes/` directory in this task worktree. If any handoff "
            "command fails, do not claim completion. End your final response with exactly one "
            "machine-readable line: `ZF_WORKER_STATUS: BLOCKED - <brief reason>`. For a successful "
            "implementation handoff, end with `ZF_WORKER_STATUS: COMPLETE`.\n"
        )

    try:
        execution_id = json.loads(metadata or "{}").get("worker_execution_id")
    except (AttributeError, TypeError, ValueError):
        execution_id = None
    # The prompt carries the token as well as the env below: a worker's shell commands
    # run in the Hermes gateway process, which never sees the worker's own environment
    # (dispatcher.worker_handoff). A zombie from an earlier dispatch holds an earlier
    # prompt, so an earlier token.
    prompt = with_execution_token(prompt, execution_id)

    group_token = uuid.uuid4().hex
    log_dir = _paths.get_hermes_home() / "logs"
    log_file_path = log_dir / f"worker_{task_id}.log"
    exit_prefix = log_dir / f"worker_{task_id}.{group_token}"
    prompt_file_path = Path(f"{exit_prefix}.prompt")
    spawn_status_path = Path(f"{exit_prefix}.spawn")
    prompt_payload = prompt.encode("utf-8")
    prompt_bytes = len(prompt_payload)

    env = build_minimal_child_env(
        {
            "HERMES_KANBAN_STOP_NUDGE": "0",
            "HERMES_KANBAN_WORKSPACE": str(workdir),
            "TERMINAL_CWD": str(workdir),
            _WORKER_GROUP_TOKEN_ENV: group_token,
            **({} if worker_command else {"HERMES_PROFILE": assignee}),
        },
        db_path=effective_db_path,
    )
    env.pop("ZEROFACTORY_WORKER_EXECUTION_ID", None)
    if execution_id:
        env["ZEROFACTORY_WORKER_EXECUTION_ID"] = str(execution_id)

    proc = None
    spawn_argv: list[str] | None = None
    identity = None
    session_id = None
    approval_path = None
    try:
        _write_prompt_file(prompt_file_path, prompt_payload)
        cmd = build_worker_command(task_id, str(workdir), assignee, prompt_file_path)
        if cmd is None:
            if execution_id:
                # Observers may run in a different process than the client.
                # Publish the dispatch binding before Hermes can execute tools.
                with suppress(OSError):
                    approval_path = approval_binding_path(task_id, group_token)
                    _write_prompt_file(
                        approval_path,
                        approval_binding_payload(
                            assignee, workdir, effective_db_path, prompt
                        ),
                    )
            hermes_bin = resolve_hermes_bin()
            cmd = [hermes_bin, "-p", assignee]
            if is_unattended_approvals_enabled(effective_db_path):
                cmd.extend(["--yolo", "--accept-hooks"])
            cmd.extend(["--cli", "chat", "--query-file", "-"])

        spawn_argv = build_shell_wrapper(cmd, exit_prefix, report_launch=True)

        with ExitStack() as streams:
            try:
                log_f = streams.enter_context(open(log_file_path, "ab"))
                prompt_f = streams.enter_context(prompt_file_path.open("rb"))
                if assignee == "zf-builder" and execution_id:
                    log_f.write(
                        f"\n{WORKER_LOG_DISPATCH_SEPARATOR} {execution_id}\n".encode(
                            "utf-8"
                        )
                    )
                    log_f.flush()
            except OSError as exc:
                raise OSError(errno.EIO, f"Worker stream setup failed: {exc}") from exc
            try:
                os.utime(log_file_path, None)
            except Exception:
                pass
            spawn_time = time.time()
            popen_kwargs = {
                "cwd": str(workdir),
                # File-backed stdin lets the worker read at its own pace after
                # exec, without delaying acknowledgment or PID registration.
                "stdin": prompt_f,
                "stdout": log_f,
                "stderr": subprocess.STDOUT,
                "env": env,
                **detached_popen_kwargs(),
            }
            if IS_WINDOWS:
                proc = _spawn_windows_job_process(
                    spawn_argv,
                    token=group_token,
                    db_path=effective_db_path,
                    **popen_kwargs,
                )
            else:
                proc = subprocess.Popen(spawn_argv, **popen_kwargs)
        proc._zerofactory_worker_execution_id = execution_id
        proc._zerofactory_worker_db_path = str(effective_db_path)
        identity = _worker_identity_for_process(proc, effective_db_path, group_token)
        try:
            _wait_for_worker_launch(spawn_status_path, proc)
            if identity is None:
                raise WorkerSpawnRejected(
                    f"Could not capture managed identity for worker task {task_id}; "
                    "refusing to register it"
                )
        except Exception as launch_error:
            if isinstance(launch_error, _WorkerExecFailed):
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    # A definitive negative acknowledgment plus reaping our
                    # exact wrapper proves absence without a racy group census.
                    _close_windows_job_for_process(proc, wait_for_guardian=True)
                    proc = None
                    raise
            if identity is None:
                # Reap a possible zombie before the guarded group census.
                proc.poll()
                if not _stop_owned_spawned_process(
                    proc, group_token, effective_db_path
                ):
                    raise WorkerTeardownUnconfirmed(
                        f"Could not confirm teardown of identity-unknown worker for task {task_id}",
                        task_id=task_id,
                        pid=proc.pid,
                        identity=None,
                        db_path=effective_db_path,
                        session_id=None,
                    ) from launch_error
                proc = None
            # This child is not registered yet; don't mark it as deliberately stopped.
            elif terminate_process_group(proc, proc.pid, grace=1, identity=identity):
                proc.wait(timeout=5)
                proc = None
            raise
        if not _register_active_worker(
            task_id, proc, effective_db_path, identity=identity
        ):
            try:
                stopped = terminate_worker_process(
                    proc,
                    proc.pid,
                    task_id=task_id,
                    db_path=effective_db_path,
                    identity=identity,
                    execution_id=execution_id,
                )
            except WorkerTeardownUnconfirmed:
                raise
            except Exception as exc:
                raise WorkerTeardownUnconfirmed(
                    f"Could not safely tear down unregistered worker for task {task_id}",
                    task_id=task_id,
                    pid=proc.pid,
                    identity=identity,
                    db_path=effective_db_path,
                    session_id=None,
                ) from exc
            if not stopped:
                raise WorkerTeardownUnconfirmed(
                    f"Could not confirm teardown of unregistered worker for task {task_id}",
                    task_id=task_id,
                    pid=proc.pid,
                    identity=identity,
                    db_path=effective_db_path,
                    session_id=None,
                )
            proc = None
            raise WorkerSpawnRejected(
                f"Refusing to replace the existing worker handle for {task_id}"
            )
        _log.info(
            "Spawned %s worker for task %s (PID: %d, cwd: %s)",
            assignee,
            task_id,
            proc.pid,
            workdir,
        )

        # Session discovery is best-effort metadata; failure must not hide or
        # discard the already registered child PID and identity.
        resolved_state = None
        state_db_uri = None
        try:
            if not worker_command:
                state_db_path = getattr(
                    _d(), "resolve_profile_state_db", resolve_profile_state_db
                )(assignee)
                if state_db_path is not None and state_db_path.exists():
                    resolved_state = state_db_path.resolve()
                    state_db_uri = resolved_state.as_uri() + "?mode=ro"
        except Exception as discovery_error:
            _log.warning(
                "Could not discover profile session for spawned worker %s (PID %s): %s",
                task_id,
                proc.pid,
                discovery_error,
            )
        if state_db_uri is not None:
            # Poll up to 3 seconds for Hermes to initialize and record its session
            poll_attempts = 1 if os.environ.get("ZEROFACTORY_SKIP_WORKER_SPAWN") else 6
            for _ in range(poll_attempts):
                try:
                    try:
                        s_conn = sqlite3.connect(state_db_uri, uri=True, timeout=2.0)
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
    except WorkerTeardownUnconfirmed as e:
        child = getattr(e, "process", None)
        if proc is None and child is not None:
            proc = child
            proc._zerofactory_worker_execution_id = execution_id
            proc._zerofactory_worker_db_path = str(effective_db_path)
            child_identity = e.identity
            if not _register_active_worker(
                task_id,
                child,
                effective_db_path,
                identity=child_identity,
            ):
                _log.error(
                    "Could not register unconfirmed Windows child for task %s; "
                    "preserving its durable quarantine evidence",
                    task_id,
                )
            e.pid = getattr(child, "pid", e.pid)
            e.worker_pid = e.pid
            e.task_id = task_id
            e.db_path = str(effective_db_path)
            e.session_id = session_id
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.error(
            "Worker teardown is unconfirmed for task %s (PID %s): %s",
            task_id,
            e.pid,
            e,
        )
        raise
    except WorkerSpawnRejected as e:
        if proc is None:
            _cleanup_failed_spawn_artifacts(exit_prefix, approval_path)
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.warning("Worker spawn rejected for task %s: %s", task_id, e)
        raise
    except Exception as e:
        steps.end("error", f"{type(e).__name__}: {e}")
        if proc is None:
            _cleanup_failed_spawn_artifacts(exit_prefix, approval_path)
        if isinstance(e, OSError) and e.errno == errno.E2BIG and spawn_argv is not None:
            try:
                (
                    argv_count,
                    argv_bytes,
                    argv_max_bytes,
                    env_count,
                    env_bytes,
                    env_max_bytes,
                ) = _spawn_size_metrics(spawn_argv, env)
            except Exception:
                _log.error("Worker E2BIG size diagnostics unavailable")
            else:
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
        if isinstance(e, OSError) and e.errno in (
            errno.E2BIG,
            errno.EINVAL,
            errno.EACCES,
            errno.ENOEXEC,
            errno.ENOENT,
            errno.EIO,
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
        raise WorkerTeardownUnconfirmed(
            f"Worker {task_id} was spawned but its state could not be resolved: {e}",
            task_id=task_id,
            pid=proc.pid,
            identity=identity if isinstance(identity, dict) else None,
            db_path=effective_db_path,
            session_id=session_id,
        ) from e
