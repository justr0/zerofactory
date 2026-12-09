"""Task comments and local notices for Hermes' protected-instruction write gate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, suppress
from pathlib import Path
from typing import TypeGuard
from unicodedata import normalize

from .config import _paths
from .worker_handoff import token_from_prompt

_NOTICE_TASK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_PROTECTED_KEY = "protected_instruction_file"
_KNOWN_BASENAMES = {
    name.lower(): name for name in ("AGENTS.md", "CLAUDE.md", "SOUL.md", ".cursorrules")
}
_NO_CHANNEL_PREFIX = "BLOCKED: write to protected agent-instruction file(s) ("
_NO_CHANNEL_SUFFIX = (
    ") requires approval but no interactive user or gateway is present to approve it. "
    "The user has NOT consented to this write. Do NOT retry it or attempt the same "
    "edit via another path (terminal, execute_code, etc.)."
)
_REQUEST = "Native interactive Hermes approval is required; this notice cannot approve the write."
_UNAVAILABLE = (
    "No interactive Hermes approval channel was available. The write was not approved."
)
_RESOLUTIONS = {
    "once": "Hermes approved this write once.",
    "session": "Hermes approved this write once.",
    "always": "Hermes approved this write once.",
    "deny": "Hermes denied the write.",
    "timeout": "Hermes approval timed out. The write was not approved.",
    "cancelled": "Hermes approval was cancelled. The write was not approved.",
}


def _notify_desktop(task_id: str, message: str) -> None:
    if not sys.platform.startswith("linux"):
        return
    uid = os.getuid()
    # Detached workers don't inherit the session address. Pin the per-user Unix
    # socket instead of trusting an inherited address or D-Bus autolaunch.
    bus = Path(f"/run/user/{uid}/bus")
    info = bus.lstat()
    if info.st_uid != uid or not stat.S_ISSOCK(info.st_mode):
        return
    subprocess.run(
        [
            "/usr/bin/notify-send",
            "--app-name=ZeroFactory",
            f"ZeroFactory {task_id}",
            message,
        ],
        env={"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=1,
        check=False,
    )


def _target_labels(targets: str):
    # Hermes joins multiple targets with ', '. Never display that raw field:
    # even a valid protected-file event can contain arbitrary paths or names.
    for target in targets.split(", "):
        basename = target.replace("\\", "/").rsplit("/", 1)[-1]
        label = _KNOWN_BASENAMES.get(normalize("NFC", basename.casefold()))
        if label is None:
            yield target, "protected instruction file"
        else:
            # The guard reports a bare basename for built-in protected names.
            yield target if target != basename else label, label


def approval_binding_path(task_id: str, group_token: str) -> Path:
    # The dispatcher and worker profile can have different homes.
    shared = _paths.get_zerofactory_stop_marker_root().parent
    return shared / "logs" / f"worker_{task_id}.{group_token}.approval"


def approval_binding_payload(
    profile: str, workdir: Path, db: Path, prompt: str
) -> bytes:
    return json.dumps(
        [profile, str(workdir.resolve()), str(db), _prompt_digest(prompt)]
    ).encode()


def _prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.strip().encode()).hexdigest()


def _session_binding(session_id: str) -> tuple[str, str, str, Path] | None:
    profile = _paths.get_active_profile()
    if not profile or not _paths.is_zerofactory_profile(profile):
        return None
    # Hermes persists the inbound prompt before running its tools. Only the
    # session's first user message can match a dispatcher launch; later turns
    # and gateway process environment carry no authority for this observer.
    state = _paths.get_hermes_home() / "state.db"
    with closing(
        sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=0.15)
    ) as conn:
        row = conn.execute(
            "SELECT m.content, s.cwd FROM messages m JOIN sessions s ON s.id = m.session_id "
            "WHERE m.session_id = ? AND m.role = 'user' ORDER BY m.rowid LIMIT 1",
            (session_id,),
        ).fetchone()
    if row is None:
        return None
    prompt, cwd = row
    execution_id = token_from_prompt(prompt)
    if not execution_id or not isinstance(prompt, str) or not cwd:
        return None
    lines = prompt.split("\n", 4)
    if len(lines) < 4 or not lines[3].startswith("Task ID: "):
        return None
    task_id = lines[3].removeprefix("Task ID: ")
    if not _NOTICE_TASK_ID.fullmatch(task_id):
        return None
    digest = _prompt_digest(prompt)
    cwd = str(Path(cwd).resolve())
    match = None
    locator = approval_binding_path(task_id, "*")
    for path in locator.parent.glob(locator.name):
        with suppress(OSError, TypeError, ValueError):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or (
                os.name == "posix"
                and (info.st_uid != os.getuid() or info.st_mode & 0o077)
            ):
                continue
            owner, workspace, database, fingerprint = json.loads(path.read_bytes())
            if (owner, workspace, fingerprint) != (profile, cwd, digest):
                continue
            db = Path(database)
            if not db.is_absolute() or db != db.resolve():
                continue
            _paths.validate_zerofactory_db_path(db, resolved_db=db)
            if match is not None:
                return None
            match = (task_id, profile, execution_id, db)
    return match


def _has_operation_ids(
    ids: tuple[object, object, object],
) -> TypeGuard[tuple[str, str, str]]:
    return all(isinstance(value, str) and value for value in ids)


def _record(
    stage: str, targets: str, outcome: str, correlation: dict[str, object]
) -> None:
    operation = (
        correlation.get("session_id"),
        correlation.get("turn_id"),
        correlation.get("tool_call_id"),
    )
    if not _has_operation_ids(operation):
        return
    # A notice must never disrupt the native approval or tool lifecycle.
    with suppress(Exception):
        binding = _session_binding(operation[0])
        if binding is not None:
            _publish(binding, operation, stage, targets, outcome)


def _publish(
    binding: tuple[str, str, str, Path],
    operation: tuple[str, str, str],
    stage: str,
    targets: str,
    outcome: str,
) -> None:
    task_id, profile, execution_id, db = binding
    # No normal dashboard connection here: that can create the board and wait
    # for a busy writer. This observer is opportunistic and never initializes it.
    with closing(
        sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=0.15)
    ) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT CASE WHEN json_valid(metadata) THEN metadata END FROM tasks "
                "WHERE id = ? AND assignee = ? AND status = 'running'",
                (task_id, profile),
            ).fetchone()
            metadata = json.loads((row and row[0]) or "{}")
            if metadata.get("worker_execution_id") != execution_id or metadata.get(
                "awaiting_pr"
            ):
                return
            now = int(time.time())
            action = f"worker_approval_{stage}"
            published = []
            for target, label in _target_labels(targets):
                message = f"Protected write ({label}): {outcome}"
                # The comment survives activity retention. Keep only an opaque
                # dedupe reference, never the execution token or the raw path.
                ref = hashlib.sha256(
                    json.dumps([execution_id, *operation, action, target]).encode()
                ).hexdigest()[:24]
                marker = f"\n\nNotice ref: {ref}"
                inserted = conn.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) "
                    "SELECT ?, 'zf-dispatcher', ?, ? WHERE NOT EXISTS ("
                    "SELECT 1 FROM task_comments WHERE task_id = ? AND "
                    "author = 'zf-dispatcher' AND body LIKE ?)",
                    (task_id, message + marker, now, task_id, "%" + marker),
                ).rowcount
                if not inserted:
                    continue
                conn.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'dispatcher', ?, ?, ?)",
                    (task_id, action, message, now),
                )
                published.append(message)

    for message in published:
        with suppress(OSError, subprocess.SubprocessError):
            _notify_desktop(task_id, message)


def _command_targets(command: object) -> str:
    if (
        isinstance(command, str)
        and command.startswith("<write to ")
        and command.endswith(">")
    ):
        return command[len("<write to ") : -1]
    return ""


def _pre_approval_request(*, pattern_key=None, command=None, **correlation) -> None:
    if pattern_key == _PROTECTED_KEY:
        _record("requested", _command_targets(command), _REQUEST, correlation)


def _post_approval_response(
    *, pattern_key=None, command=None, choice=None, **correlation
) -> None:
    if pattern_key != _PROTECTED_KEY:
        return
    if choice == "notify_failed":
        _record("unavailable", _command_targets(command), _UNAVAILABLE, correlation)
    elif isinstance(choice, str) and (outcome := _RESOLUTIONS.get(choice)):
        _record("resolved", _command_targets(command), outcome, correlation)


def _post_tool_call(*, tool_name=None, result=None, status=None, **correlation) -> None:
    if tool_name not in ("patch", "write_file") or status not in (
        None,
        "error",
        "blocked",
    ):
        return
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return
    if not isinstance(result, dict) or result.keys() != {"error"}:
        return
    error = result["error"]
    if (
        isinstance(error, str)
        and error.startswith(_NO_CHANNEL_PREFIX)
        and error.endswith(_NO_CHANNEL_SUFFIX)
    ):
        targets = error[len(_NO_CHANNEL_PREFIX) : -len(_NO_CHANNEL_SUFFIX)]
        # Do not accept an entire nested result, log excerpt or multiline text
        # as the target embedded inside the guard's error envelope.
        if targets and not any(c in targets for c in "\r\n\x00"):
            _record("unavailable", targets, _UNAVAILABLE, correlation)


def register_approval_notices(ctx) -> None:
    """Register observers only; never request, grant, or change approvals."""
    for event, callback in (
        ("pre_approval_request", _pre_approval_request),
        ("post_approval_response", _post_approval_response),
        ("post_tool_call", _post_tool_call),
    ):
        # Older Hermes versions may lack individual hooks.
        with suppress(Exception):
            ctx.register_hook(event, callback)
