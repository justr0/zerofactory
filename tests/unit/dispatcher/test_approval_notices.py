"""Protected-write notices observe Hermes without changing task or approval state."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from dispatcher import approval_notices

TASK = "t-a1b2c3d4"
EXECUTION = "a1" * 16
REPLACEMENT = "b2" * 16
EXECUTION_ENV = "ZEROFACTORY_WORKER_EXECUTION_ID"
REQUESTED = "worker_approval_requested"
RESOLVED = "worker_approval_resolved"
UNAVAILABLE = "worker_approval_unavailable"
PRIVATE = "private-repository-marker"
NO_CHANNEL = (
    "BLOCKED: write to protected agent-instruction file(s) "
    "(AGENTS.md) requires approval but no interactive "
    "user or gateway is present to approve it. The user has NOT consented to "
    "this write. Do NOT retry it or attempt the same edit via another path "
    "(terminal, execute_code, etc.)."
)


def _approval(target="AGENTS.md", **overrides):
    return {
        "command": f"<write to {target}>",
        "description": (
            f"Write to protected agent-instruction file(s): {target}. "
            "These files steer future agent behavior; approval is always "
            "required (not bypassed by auto-approve)."
        ),
        "pattern_key": "protected_instruction_file",
        "pattern_keys": ["protected_instruction_file"],
        "session_key": f"cli:{PRIVATE}",
        "surface": "cli",
        **overrides,
    }


def _tool_call(tool_name, result, *, error_message=NO_CHANNEL):
    args = {"path": f"/work/{PRIVATE}/AGENTS.md"}
    if tool_name == "patch":
        args.update(old_string="Old instructions", new_string=PRIVATE)
    elif tool_name == "write_file":
        args["content"] = PRIVATE
    else:
        args = {"command": f"echo {PRIVATE}"}
    return {
        "tool_name": tool_name,
        "args": args,
        "result": result,
        "task_id": "hermes-terminal-task-not-the-zero-factory-id",
        "session_id": PRIVATE,
        "tool_call_id": "call-1",
        "turn_id": "turn-1",
        "api_request_id": "",
        "conversation_id": "",
        "duration_ms": 1,
        "status": "error",
        "error_type": "tool_error",
        "error_message": error_message,
        "middleware_trace": [],
    }


def _rows(path, query):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query).fetchall()


def _state(path):
    return (
        _rows(path, "SELECT * FROM tasks ORDER BY id"),
        _rows(path, "SELECT * FROM settings ORDER BY key"),
    )


def _activity(path):
    return _rows(path, "SELECT task_id, action FROM task_activity ORDER BY id")


def _comments(path):
    return _rows(path, "SELECT task_id, body FROM task_comments ORDER BY id")


def _update_worker(path, execution, status="running"):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = ?, metadata = ? WHERE id = ?",
            (status, json.dumps({"worker_execution_id": execution}), TASK),
        )


@pytest.fixture
def active_task(initialized_db, monkeypatch):
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('board', 1, 1)"
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, worker_pid, "
            "started_at, metadata, created_at, updated_at) "
            "VALUES (?, 'board', 'Worker task', 'running', 'zf-builder', 4242, 2, ?, 1, 2)",
            (TASK, json.dumps({"worker_execution_id": EXECUTION})),
        )
    monkeypatch.setenv(EXECUTION_ENV, EXECUTION)
    return initialized_db


@pytest.fixture
def observer(active_task, monkeypatch):
    hooks = {}
    toasts = []

    def toast(task_id, message):
        # These separate connections must see both durable writes by toast time.
        toasts.append(
            (task_id, message, _activity(active_task), len(_comments(active_task)))
        )

    monkeypatch.setattr(approval_notices, "_notify_desktop", toast)
    approval_notices.register_approval_notices(
        SimpleNamespace(register_hook=hooks.__setitem__)
    )
    return hooks, toasts


def _assert_notices(path, toasts, expected):
    activity = [(TASK, stage) for stage, _ in expected]
    assert _activity(path) == activity
    for index, ((task_id, body), toast, (_, target)) in enumerate(
        zip(_comments(path), toasts, expected, strict=True), 1
    ):
        toast_task, message, committed_activity, committed_comments = toast
        assert toast_task == task_id == TASK
        assert committed_activity == activity[:index]
        assert committed_comments == index
        for text in (body, message):
            assert target in text
            assert PRIVATE not in text
            assert "<write to" not in text
            assert "user has NOT consented" not in text


@pytest.mark.parametrize(
    ("choice", "outcome"),
    [
        ("once", "approved this write once"),
        ("deny", "denied"),
        ("timeout", "timed out"),
        ("cancelled", "cancel"),
    ],
)
def test_interactive_request_and_response_are_observed_once(
    active_task, observer, choice, outcome
):
    hooks, toasts = observer
    before = _state(active_task)
    payload = _approval()
    for _ in range(2):
        assert hooks["pre_approval_request"](**payload) is None
    _assert_notices(active_task, toasts, [(REQUESTED, "AGENTS.md")])
    assert "native interactive hermes approval" in toasts[0][1].lower()
    for _ in range(2):
        assert hooks["post_approval_response"](**payload, choice=choice) is None

    _assert_notices(
        active_task, toasts, [(REQUESTED, "AGENTS.md"), (RESOLVED, "AGENTS.md")]
    )
    assert outcome in _comments(active_task)[-1][1].lower()
    assert outcome in toasts[-1][1].lower()
    assert _state(active_task) == before


def test_requests_are_distinct_per_target_and_execution(
    active_task, observer, monkeypatch
):
    hooks, toasts = observer
    request = hooks["pre_approval_request"]
    request(**_approval("AGENTS.md"))
    request(**_approval("SOUL.md"))
    _update_worker(active_task, REPLACEMENT)
    monkeypatch.setenv(EXECUTION_ENV, REPLACEMENT)
    request(**_approval("AGENTS.md"))

    _assert_notices(
        active_task,
        toasts,
        [(REQUESTED, "AGENTS.md"), (REQUESTED, "SOUL.md"), (REQUESTED, "AGENTS.md")],
    )


@pytest.mark.parametrize("tool_name", ["patch", "write_file"])
def test_unavailable_uses_structured_protected_write_error(
    active_task, observer, tool_name
):
    hooks, toasts = observer
    before = _state(active_task)
    payload = _tool_call(tool_name, json.dumps({"error": NO_CHANNEL}))
    for _ in range(2):
        assert hooks["post_tool_call"](**payload) is None

    _assert_notices(active_task, toasts, [(UNAVAILABLE, "AGENTS.md")])
    assert _state(active_task) == before


def test_unrecognized_protected_target_uses_safe_label(active_task, observer):
    hooks, toasts = observer
    target = f"/work/{PRIVATE}/.hermes/custom-instructions.yaml"
    assert hooks["pre_approval_request"](**_approval(target)) is None

    _assert_notices(active_task, toasts, [(REQUESTED, "protected instruction file")])
    assert "custom-instructions.yaml" not in _comments(active_task)[0][1]
    assert "custom-instructions.yaml" not in toasts[0][1]


def test_unrelated_approval_and_untrusted_tool_output_are_ignored(
    active_task, observer
):
    hooks, toasts = observer
    before = _state(active_task)
    unrelated = _approval(
        pattern_key="dangerous_command", pattern_keys=["dangerous_command"]
    )
    assert hooks["pre_approval_request"](**unrelated) is None
    assert hooks["post_approval_response"](**unrelated, choice="once") is None
    for tool_name, error in (
        ("terminal", NO_CHANNEL),
        ("patch", f"Logged output: {NO_CHANNEL}"),
        ("patch", f"{NO_CHANNEL}\nextra output"),
        (
            "write_file",
            NO_CHANNEL.replace(
                "protected agent-instruction file(s)", "ordinary file(s)"
            ),
        ),
    ):
        payload = _tool_call(
            tool_name, json.dumps({"error": error}), error_message=error
        )
        assert hooks["post_tool_call"](**payload) is None
    # A matching error_message from fallback failure detection is not a
    # protected-write rejection unless the tool result carries a top-level error.
    for result in (NO_CHANNEL, json.dumps({"stdout": NO_CHANNEL})):
        assert hooks["post_tool_call"](**_tool_call("patch", result)) is None

    _assert_notices(active_task, toasts, [])
    assert _state(active_task) == before


@pytest.mark.parametrize(
    ("environment_execution", "stored_execution", "status"),
    [
        (None, EXECUTION, "running"),
        (REPLACEMENT, EXECUTION, "running"),
        (f"{EXECUTION}\n", f"{EXECUTION}\n", "running"),
        (EXECUTION, EXECUTION, "todo"),
    ],
    ids=["missing", "stale", "not-whole-token", "no-longer-running"],
)
def test_hooks_ignore_non_current_worker_identity(
    active_task, observer, monkeypatch, environment_execution, stored_execution, status
):
    hooks, toasts = observer
    _update_worker(active_task, stored_execution, status)
    before = _state(active_task)
    if environment_execution is None:
        monkeypatch.delenv(EXECUTION_ENV)
    else:
        monkeypatch.setenv(EXECUTION_ENV, environment_execution)

    assert hooks["pre_approval_request"](**_approval()) is None
    assert hooks["post_approval_response"](**_approval(), choice="once") is None
    assert hooks["post_tool_call"](**_tool_call("patch", {"error": NO_CHANNEL})) is None

    _assert_notices(active_task, toasts, [])
    assert _state(active_task) == before


def test_hooks_do_not_create_the_configured_database(
    active_task, observer, monkeypatch
):
    hooks, toasts = observer
    missing = active_task.with_name("missing.db")
    monkeypatch.setenv("ZEROFACTORY_DB", str(missing))

    assert hooks["pre_approval_request"](**_approval()) is None
    assert hooks["post_approval_response"](**_approval(), choice="once") is None
    assert hooks["post_tool_call"](**_tool_call("patch", {"error": NO_CHANNEL})) is None
    assert not missing.exists()
    assert toasts == []
    assert _activity(active_task) == []
    assert _comments(active_task) == []


def test_desktop_delivery_failure_does_not_undo_notice(
    active_task, observer, monkeypatch
):
    hooks, _ = observer
    attempts = []
    before = _state(active_task)

    def unavailable_bus(task_id, message):
        attempts.append((task_id, message))
        raise OSError("session bus unavailable")

    monkeypatch.setattr(approval_notices, "_notify_desktop", unavailable_bus)
    for _ in range(2):
        assert hooks["pre_approval_request"](**_approval()) is None

    assert _activity(active_task) == [(TASK, REQUESTED)]
    [(comment_task, body)] = _comments(active_task)
    [(toast_task, message)] = attempts
    assert comment_task == toast_task == TASK
    assert "AGENTS.md" in body and "AGENTS.md" in message
    assert _state(active_task) == before
