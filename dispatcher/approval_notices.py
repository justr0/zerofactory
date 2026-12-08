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
from functools import wraps
from pathlib import Path
from unicodedata import normalize

from .config import _paths
from .worker_handoff import EXECUTION_ID_ENV

_EXECUTION_ID = re.compile(r"[0-9a-f]{32}")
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


def _record(execution_id: str, stage: str, targets: str, outcome: str) -> None:
    requested = _paths.get_zerofactory_db_path()
    db = requested.resolve()
    _paths.validate_zerofactory_db_path(requested, resolved_db=db)
    # No normal dashboard connection here: that can create the board and wait
    # for a busy writer. This observer is opportunistic and never initializes it.
    with closing(
        sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=0.15)
    ) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = 'running' AND "
                "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, "
                "'$.worker_execution_id') = ? LIMIT 2",
                (execution_id,),
            ).fetchall()
            if len(rows) != 1:
                return
            (task_id,) = rows[0]
            now = int(time.time())
            action = f"worker_approval_{stage}"
            published = []
            for target, label in _target_labels(targets):
                message = f"Protected write ({label}): {outcome}"
                # The comment survives activity retention. Keep only an opaque
                # dedupe reference, never the execution token or the raw path.
                ref = hashlib.sha256(
                    f"{execution_id}:{action}:{target}".encode("utf-8", "surrogatepass")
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

    if _NOTICE_TASK_ID.fullmatch(task_id):
        for message in published:
            with suppress(OSError, subprocess.SubprocessError):
                _notify_desktop(task_id, message)


def _observer(callback):
    @wraps(callback)
    def observe(**payload) -> None:
        execution_id = os.environ.get(EXECUTION_ID_ENV)
        if execution_id is not None and _EXECUTION_ID.fullmatch(execution_id):
            # A notice must never disrupt the native approval or tool lifecycle.
            with suppress(Exception):
                callback(execution_id, **payload)

    return observe


def _command_targets(command: object) -> str:
    if (
        isinstance(command, str)
        and command.startswith("<write to ")
        and command.endswith(">")
    ):
        return command[len("<write to ") : -1]
    return ""


@_observer
def _pre_approval_request(
    execution_id: str, /, *, pattern_key=None, command=None, **_
) -> None:
    if pattern_key == _PROTECTED_KEY:
        _record(execution_id, "requested", _command_targets(command), _REQUEST)


@_observer
def _post_approval_response(
    execution_id: str, /, *, pattern_key=None, command=None, choice=None, **_
) -> None:
    if pattern_key != _PROTECTED_KEY:
        return
    if choice == "notify_failed":
        _record(execution_id, "unavailable", _command_targets(command), _UNAVAILABLE)
    elif isinstance(choice, str) and (outcome := _RESOLUTIONS.get(choice)):
        _record(execution_id, "resolved", _command_targets(command), outcome)


@_observer
def _post_tool_call(
    execution_id: str, /, *, tool_name=None, result=None, status=None, **_
) -> None:
    if tool_name not in ("patch", "write_file") or status not in (
        None,
        "error",
        "blocked",
    ):
        return
    if isinstance(result, str):
        result = json.loads(result)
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
            _record(execution_id, "unavailable", targets, _UNAVAILABLE)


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
