"""Unit tests for dispatcher/worker_spawner.py worker spawning and session isolation."""

import contextlib
import errno
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

import dispatcher.process_manager as process_manager
import dispatcher.worker_spawner as worker_spawner
from dispatcher import _worker_wrapper
from dispatcher.worker_handoff import execution_token_line, token_from_prompt
from dispatcher.worker_spawner import WorkerSpawnRejected, spawn_agent_worker
import zf_wincompat
from zf_wincompat import detached_popen_kwargs


TRIAGE_COMMENT_HEADINGS = [
    ("zf-orchestrator", "### 💬 Previous Discussion & Human Responses:"),
    ("zf-goldfish", "### 💬 Previous Discussion & Revision History:"),
]


def _prompt_from_spawn(mock_popen) -> str:
    """Read the private file supplied to native Hermes as stdin."""
    cmd = mock_popen.call_args.args[0]
    assert cmd[cmd.index("--query-file") + 1] == "-"
    stdin = mock_popen.call_args.kwargs["stdin"]
    assert stdin.mode == "rb"
    assert stdin.closed
    return Path(stdin.name).read_bytes().decode("utf-8")


def _seed_dispatch_claim(db_path, task_id, assignee, token):
    """Model the dispatcher-persisted claim required before a worker launch."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS tasks(id, status, assignee, metadata)")
        conn.execute(
            "INSERT OR REPLACE INTO tasks VALUES (?, 'running', ?, ?)",
            (task_id, assignee, json.dumps({"worker_execution_id": token})),
        )


@pytest.fixture(autouse=True)
def _assume_managed_identity_backend(monkeypatch):
    monkeypatch.setattr(worker_spawner, "IS_WINDOWS", False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.setattr(
        worker_spawner, "worker_identity_capture_supported", lambda: True
    )

    def capture_test_identity(proc, db_path, token):
        pid = proc.pid
        if type(pid) is not int or pid <= 1:
            return None
        if worker_spawner.IS_WINDOWS:
            return {
                "version": process_manager._WORKER_WINDOWS_IDENTITY_VERSION,
                "platform": "windows",
                "db_path": str(Path(db_path).resolve()),
                "pid": pid,
                "creation_time": 7,
                "boot_id": "0000000000000001",
                "token": token,
            }
        return {
            "version": process_manager._WORKER_IDENTITY_VERSION,
            "db_path": str(Path(db_path).resolve()),
            "pid": pid,
            "pgid": pid,
            "start_time": 7,
            "boot_id": "test-boot",
            "pid_namespace": [1, 7],
            "token": token,
        }

    monkeypatch.setattr(
        worker_spawner, "_worker_identity_for_process", capture_test_identity
    )
    with patch.dict(process_manager._active_workers):
        yield


def _spawn_triage_prompt(
    tmp_path: Path,
    role: str,
    monkeypatch: pytest.MonkeyPatch,
    comments: list[tuple[str, str, int]] | None = None,
    *,
    create_comments_table: bool = True,
    metadata: dict | None = None,
) -> tuple[str, MagicMock]:
    """Spawn a triage worker using an isolated comment database and return its prompt/log."""
    db_path = tmp_path / f"{role}.db"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_ARGS", raising=False)
    with sqlite3.connect(db_path) as conn:
        if create_comments_table:
            conn.execute(
                "CREATE TABLE task_comments "
                "(id INTEGER PRIMARY KEY, task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
            )
            conn.executemany(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('task-context', ?, ?, ?)",
                comments or [],
            )
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('other-task', 'human', ?, 5)",
                ("Unrelated task comment",),
            )

    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        digest_reviewer_git_context=lambda *args, **kwargs: "",
    )
    hermes_home = tmp_path / "hermes"

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value=sys.executable),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(worker_spawner, "build_minimal_child_env", return_value={}),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(
            worker_spawner,
            "build_shell_wrapper",
            side_effect=lambda cmd, _prefix, **_kwargs: cmd,
        ),
        patch.object(worker_spawner._log, "debug") as debug_log,
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("profile_manager.ensure_plugin_symlinks"),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {"ZEROFACTORY_DB": str(db_path)}, clear=False),
        patch.dict(worker_spawner._active_workers),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        metadata = metadata or dict(
            egm=True, specification="Draft specification", revision_count=1
        )
        if metadata.get("worker_execution_id"):
            _seed_dispatch_claim(
                db_path, "task-context", role, metadata["worker_execution_id"]
            )
        spawn_agent_worker(
            task_id="task-context",
            title="Context task",
            description="Task description",
            priority="P1",
            assignee=role,
            workspace_path=str(tmp_path),
            branch_name="task/context",
            metadata=json.dumps(metadata),
        )
        prompt = _prompt_from_spawn(mock_popen)
    return prompt, debug_log


@pytest.mark.parametrize(("role", "heading"), TRIAGE_COMMENT_HEADINGS)
def test_triage_prompts_include_ordered_task_comments(
    tmp_path, monkeypatch, role, heading
):
    prompt, _ = _spawn_triage_prompt(
        tmp_path,
        role,
        monkeypatch,
        [
            ("human", "Later response", 20),
            ("zf-orchestrator", "Earlier question", 10),
        ],
    )

    expected = (
        f"{heading}\n"
        "### Comment #1 (by @zf-orchestrator):\nEarlier question\n\n"
        "### Comment #2 (by @human):\nLater response\n\n"
    )
    assert expected in prompt
    assert "Unrelated task comment" not in prompt


_ORCHESTRATOR_FILES = {
    "interview": "interview",
    "spec": "spec",
    "memory": "memory",
    "guidance": "guidance",
    "bug_title": "bug-title",
    "bug_body": "bug-body",
    "reason": "reason",
}

ORCHESTRATOR_COMMANDS = {
    "drafting": (
        {"egm": True, "revision_count": 0},
        (
            "hermes zerofactory comment task-context --body-file {interview} "
            "--interview-question --author zf-orchestrator{flag}",
            "hermes zerofactory update task-context --specification-file {spec}{flag}",
            "hermes zerofactory memory add --board default --content-file {memory} "
            "--category decision",
            "hermes zerofactory move task-context triage --assignee human "
            "--actor zf-orchestrator{flag}",
        ),
    ),
    "grill": (
        {"triage_mode": "grill"},
        (
            "hermes zerofactory comment task-context --body-file {interview}",
            "hermes zerofactory memory add --board default --content-file {memory} "
            "--category decision",
            "hermes zerofactory update task-context --description-file {spec}",
        ),
    ),
    "recovery": (
        {"triage_phase": "recovery"},
        (
            "hermes zerofactory recover task-context --guidance-file {guidance}",
            "hermes zerofactory report-bug --task task-context --title-file {bug_title} "
            "--body-file {bug_body}",
            "hermes zerofactory block task-context --reason-file {reason}{flag}",
        ),
    ),
}

INLINE_WORKER_TEXT = (
    '"<question and optional choices>"',
    '"<full specification markdown>"',
    '"<rule or decision>"',
    '"<formatted interview question>"',
    '"<comprehensive specification & acceptance criteria>"',
    '--guidance "<',
    "--root-cause",
    '--reason "<',
    '"<rule>"',
)


def _scratch_files(tmp_path: Path) -> dict[str, Path]:
    """The orchestrator's scratch files under the home `_spawn_triage_prompt` patches."""
    with patch("paths.get_hermes_home", return_value=tmp_path / "hermes"):
        scratch = (
            worker_spawner._paths.get_hermes_profiles_root()
            / "zf-orchestrator"
            / "cache"
            / "scratch"
        )
    return {
        name: scratch / f"zf-orchestrator-{part}-task-context.md"
        for name, part in _ORCHESTRATOR_FILES.items()
    }


@pytest.mark.parametrize("token", [None, "e" * 32])
@pytest.mark.parametrize("variant", sorted(ORCHESTRATOR_COMMANDS))
def test_orchestrator_passes_text_through_files(tmp_path, monkeypatch, variant, token):
    """Model-authored text goes through a file; the dispatch token is spelled out."""
    metadata, commands = ORCHESTRATOR_COMMANDS[variant]
    prompt, _ = _spawn_triage_prompt(
        tmp_path,
        "zf-orchestrator",
        monkeypatch,
        metadata={**metadata, "worker_execution_id": token},
    )
    flag = f" --execution-id {token}" if token else ""

    for command in commands:
        assert command.format(**_scratch_files(tmp_path), flag=flag) in prompt
    for inline in INLINE_WORKER_TEXT:
        assert inline not in prompt, inline
    expected = {"drafting": 3, "recovery": 1}.get(variant, 0) if token else 0
    assert prompt.count(f"--execution-id {token}") == expected


def test_reviewer_records_rules_through_a_file(tmp_path, monkeypatch):
    prompt, _ = _spawn_triage_prompt(tmp_path, "zf-reviewer", monkeypatch)
    with patch("paths.get_hermes_home", return_value=tmp_path / "hermes"):
        rule_file = (
            worker_spawner._paths.get_hermes_profiles_root()
            / "zf-reviewer"
            / "cache"
            / "scratch"
            / "zf-reviewer-memory-task-context.md"
        )
    assert (
        f"- Or write the rule to {rule_file} and run: `hermes zerofactory memory add "
        f"--board default --content-file {rule_file} --category <gotcha|convention>`.\n"
    ) in prompt
    for inline in INLINE_WORKER_TEXT:
        assert inline not in prompt, inline


STALE_FILES = {
    "zf-orchestrator": (
        {"egm": True, "revision_count": 0},
        [
            f"zf-orchestrator-{part}-task-context.md"
            for part in _ORCHESTRATOR_FILES.values()
        ],
    ),
    "zf-reviewer": (None, ["zf-reviewer-memory-task-context.md"]),
    "zf-goldfish": ({"egm": True}, ["zf-goldfish-audit-task-context.md"]),
}


@pytest.mark.parametrize("role", sorted(STALE_FILES))
def test_spawn_drops_the_previous_dispatch_files(tmp_path, monkeypatch, role):
    """A command run without a fresh write fails on the missing file."""
    metadata, names = STALE_FILES[role]
    with patch("paths.get_hermes_home", return_value=tmp_path / "hermes"):
        scratch = (
            worker_spawner._paths.get_hermes_profiles_root()
            / role
            / "cache"
            / "scratch"
        )
    scratch.mkdir(parents=True)
    for name in names:
        (scratch / name).write_text("Previous round", encoding="utf-8")

    _spawn_triage_prompt(tmp_path, role, monkeypatch, metadata=metadata)

    assert [path.name for path in scratch.iterdir()] == []


HISTORY_ENTRIES = tuple(
    ("user", f"History entry {i:03d}\n" + "history " * 90, i + 2) for i in range(80)
)


@pytest.mark.parametrize(
    ("metadata", "protocol"),
    [
        ({}, "Grill-with-Docs Triage Protocol"),
        (
            {
                "triage_phase": "recovery",
                "egm": True,
                "approved_at": 1,
                "spec_revision_comment_id": 2,
            },
            "Autonomous Stuck-Task Recovery & Bug Reporting Protocol",
        ),
    ],
)
def test_non_drafting_orchestrator_preserves_full_discussion(
    tmp_path, monkeypatch, metadata, protocol
):
    first_answer = (
        "🎯 **[Grill-with-Docs Human Response]**\n**Selection:** Keep the public API"
        "\n\n**Additional Notes / Constraints:**\n" + "π" * 6_000 + "  "
    )
    second_answer = (
        "🎯 **[Grill-with-Docs Human Response]**\n**Selection:** Retain stable keys"
    )
    comments = [
        ("user", "Newest ordinary note", 100),
        ("human", first_answer, 1),
        ("zf-orchestrator", "Earlier question", 0),
        ("human", second_answer, 2),
        *HISTORY_ENTRIES,
    ]
    reply = dict(selection="Retain stable keys", notes="", replied_at=2)
    metadata = dict(metadata, last_interview_reply=reply)
    prompt, _ = _spawn_triage_prompt(
        tmp_path, "zf-orchestrator", monkeypatch, comments, metadata=metadata
    )

    history = prompt.split("### 💬 Previous Discussion & Human Responses:\n", 1)[1]
    history = history.split(f"Your goal as Orchestrator ({protocol}):\n", 1)[0]
    expected = "".join(
        f"### Comment #{idx} (by @{author}):\n{body}\n\n"
        for idx, (author, body, _) in enumerate(
            sorted(comments, key=lambda comment: comment[2]), 1
        )
    )
    assert history == expected


@pytest.mark.parametrize(("role", "heading"), TRIAGE_COMMENT_HEADINGS)
def test_triage_prompts_limit_recent_discussion_without_displacing_accepted_feedback(
    tmp_path, monkeypatch, role, heading
):
    feedback = (
        "  Accepted revision feedback:\n" + "π" * 20_000 + "\n  Final requirement.  "
    )
    interview = (
        "🎯 **[Grill-with-Docs Human Response]**\n**Selection:** Keep the current API"
    )
    oversized = "Oversized recent note: " + "λ" * 100_000 + " hidden end"
    comments = [
        ("human", feedback, 0),
        ("human", interview, 1),
        *HISTORY_ENTRIES,
        ("user", oversized, 90),
        ("user", "Ordinary note at the same time", 90),
        ("user", "Newest ordinary note", 91),
    ]
    reply = dict(selection="Keep the current API", notes="No migration", replied_at=1)
    metadata = dict(
        egm=True,
        specification="Draft",
        revision_count=1,
        spec_revision_comment_id=1,
        last_interview_reply=reply,
    )
    prompt, _ = _spawn_triage_prompt(
        tmp_path, role, monkeypatch, comments, metadata=metadata
    )

    discussion = prompt.split(f"{heading}\n", 1)[1]
    timestamp_tie = discussion.index("Ordinary note at the same time")
    assert discussion.startswith(
        "### Comment #1 (by @human) — Latest accepted human revision feedback:\n"
        f"{feedback}\n\n"
    )
    assert prompt.count(feedback) == 1
    assert (
        discussion.index("History entry 079")
        < discussion.index("Oversized recent note:")
        < timestamp_tie
        < discussion.index("Newest ordinary note")
    )
    assert "History entry 000" not in discussion
    assert "hidden end" not in discussion
    discussion, remainder = discussion.split(
        "[Some discussion was omitted or truncated.]", 1
    )
    assert len(discussion) - len(feedback) < 16_500
    assert (
        "Latest recorded human interview response:\nKeep the current API" in remainder
    )
    assert "Additional notes:\nNo migration" in remainder
    with sqlite3.connect(tmp_path / f"{role}.db") as conn:
        stored_comments = conn.execute(
            "SELECT author, body, created_at FROM task_comments "
            "WHERE task_id = 'task-context' ORDER BY id"
        ).fetchall()
    assert stored_comments == comments


@pytest.mark.parametrize(("role", "_heading"), TRIAGE_COMMENT_HEADINGS)
def test_triage_prompts_do_not_pin_feedback_from_another_task(
    tmp_path, monkeypatch, role, _heading
):
    comments = [("human", "Same-task comment", 1)]
    metadata = dict(egm=True, spec_revision_comment_id=2)
    prompt, _ = _spawn_triage_prompt(
        tmp_path, role, monkeypatch, comments, metadata=metadata
    )
    assert "Same-task comment" in prompt
    assert "Latest accepted human revision feedback" not in prompt
    assert "Unrelated task comment" not in prompt


@pytest.mark.parametrize(("role", "heading"), TRIAGE_COMMENT_HEADINGS)
def test_triage_prompts_omit_context_for_empty_comment_set(
    tmp_path, monkeypatch, role, heading
):
    prompt, _ = _spawn_triage_prompt(tmp_path, role, monkeypatch)

    assert heading not in prompt
    # No worker_execution_id in the task metadata: the prompt goes out untouched.
    assert token_from_prompt(prompt) is None


@pytest.mark.parametrize(("role", "_heading"), TRIAGE_COMMENT_HEADINGS)
def test_triage_comment_lookup_failure_is_nonfatal_and_role_logged(
    tmp_path, monkeypatch, role, _heading
):
    prompt, debug_log = _spawn_triage_prompt(
        tmp_path, role, monkeypatch, create_comments_table=False
    )

    assert f"Assigned Role: {role}" in prompt
    debug_log.assert_any_call(
        f"Could not inspect task_comments for {role.removeprefix('zf-')} prompt: %s",
        ANY,
    )


def test_recovery_prompt_prefers_current_block_reason_over_saved_summary(
    tmp_path, monkeypatch
):
    stale_summary = "Merge conflict resolution exceeded 3 attempts in: src/old.py"
    current_summary = "Deterministic precommit failed after 3 attempts"
    prompt, _ = _spawn_triage_prompt(
        tmp_path,
        "zf-orchestrator",
        monkeypatch,
        metadata={
            "triage_phase": "recovery",
            "failure_summary": stale_summary,
            "blocked_reason": current_summary,
        },
    )

    assert f"- Failure Summary: {current_summary}" in prompt
    assert stale_summary not in prompt


def test_detached_popen_kwargs_platform_contract():
    """Verify both native detached-process options without requiring Windows."""
    with patch.object(zf_wincompat, "IS_WINDOWS", False):
        assert detached_popen_kwargs() == {"start_new_session": True}

    with (
        patch.object(zf_wincompat, "IS_WINDOWS", True),
        patch.object(zf_wincompat.subprocess, "CREATE_NO_WINDOW", 0x01, create=True),
        patch.object(
            zf_wincompat.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x02, create=True
        ),
    ):
        assert detached_popen_kwargs() == {"creationflags": 0x03}


def test_spawn_agent_worker_skip_env():
    """When ZEROFACTORY_SKIP_WORKER_SPAWN is set, spawn returns None immediately."""
    with patch.dict(os.environ, {"ZEROFACTORY_SKIP_WORKER_SPAWN": "1"}):
        pid, sess = spawn_agent_worker(
            "t1", "Title", "Desc", "P1", "zf-builder", "/tmp", "task/t1"
        )
        assert pid is None
        assert sess is None


def test_large_native_prompt_spawn_returns_before_stdin_is_read(tmp_path, monkeypatch):
    large_description = "private-native-prompt π\r\n\x00" + "x" * 300_000
    hermes_home = tmp_path / "hermes"
    received = {}
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )

    def fake_popen(cmd, **kwargs):
        received["cmd"] = cmd
        stdin = kwargs["stdin"]
        assert stdin.mode == "rb"
        received["stdin_arg"] = stdin
        # Model the inherited child descriptor, but don't read it until after
        # the worker is registered and spawn returns.
        received["worker_stdin"] = inherited.enter_context(
            os.fdopen(os.dup(stdin.fileno()), "rb")
        )
        received["token"] = kwargs["env"][process_manager._WORKER_GROUP_TOKEN_ENV]
        proc = MagicMock()
        proc.pid = 777
        proc.poll.return_value = None
        proc.stdin = None  # No parent-side pipe capable of accepting writes.
        prefix = hermes_home / "logs" / f"worker_large-prompt.{received['token']}"
        Path(f"{prefix}.spawn").write_text('{"started": true}', encoding="utf-8")
        received["proc"] = proc
        return proc

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    db_path = tmp_path / "missing.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    _seed_dispatch_claim(db_path, "large-prompt", "zf-builder", "exec-large-prompt")
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    with (
        contextlib.ExitStack() as inherited,
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner,
            "build_shell_wrapper",
            side_effect=lambda cmd, _prefix, **_kwargs: cmd,
        ),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        pid, _session = spawn_agent_worker(
            task_id="large-prompt",
            title="Large task",
            description=large_description,
            priority="P1",
            assignee="zf-builder",
            workspace_path=str(tmp_path),
            branch_name="task/large-prompt",
            metadata='{"worker_execution_id": "exec-large-prompt"}',
        )

        assert pid == 777
        assert worker_spawner._active_workers["large-prompt"] is received["proc"]
        cmd = received["cmd"]
        assert cmd[cmd.index("--query-file") + 1] == "-"
        prefix = hermes_home / "logs" / f"worker_large-prompt.{received['token']}"
        prompt_path = Path(f"{prefix}.prompt")
        assert Path(received["stdin_arg"].name) == prompt_path
        assert received["stdin_arg"].closed
        payload = prompt_path.read_bytes()
        assert len(payload) > 131_072
        assert all("private-native-prompt" not in arg for arg in cmd)
        assert str(prompt_path) not in cmd
        assert large_description.encode("utf-8") in payload
        assert b"ZF_WORKER_STATUS: BLOCKED - <brief reason>" in payload
        assert received["worker_stdin"].read() == payload
        worker_log = hermes_home / "logs" / "worker_large-prompt.log"
        assert (
            f"{worker_spawner.WORKER_LOG_DISPATCH_SEPARATOR} exec-large-prompt"
            in worker_log.read_text()
        )
    if os.name == "posix":
        assert prompt_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform != "linux", reason="MAX_ARG_STRLEN is Linux-specific")
@pytest.mark.parametrize("assignee", ["zf-builder", "zf-reviewer"])
def test_real_spawn_with_large_builder_comments_and_reviewer_digest_context(
    tmp_path, monkeypatch, assignee
):
    page_size = os.sysconf("SC_PAGE_SIZE")
    max_arg_strlen = 32 * page_size
    task_id = "large-review-context"
    db_path = tmp_path / "kanban.db"
    builder_comments = [
        "Builder review comment one: " + "R" * (max_arg_strlen // 2),
        "Builder review comment two: " + "S" * (max_arg_strlen // 2),
    ]
    reviewer_context = "Reviewer pre-digested diff context: " + "D" * (
        max_arg_strlen + 1024
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE task_comments "
            "(id INTEGER PRIMARY KEY, task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
        )
        if assignee == "zf-builder":
            conn.executemany(
                "INSERT INTO task_comments VALUES (?, ?, 'zf-reviewer', ?, ?)",
                [
                    (index, task_id, body, index)
                    for index, body in enumerate(builder_comments, 1)
                ],
            )
    if assignee == "zf-builder":
        assert all(
            len(comment.encode("utf-8")) < max_arg_strlen
            for comment in builder_comments
        )
        assert (
            sum(len(comment.encode("utf-8")) for comment in builder_comments)
            > max_arg_strlen
        )

    hermes_home = tmp_path / "hermes"
    fake_hermes = tmp_path / "fake-hermes"
    fake_hermes.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "assert sys.argv[sys.argv.index('--query-file') + 1] == '-'\n"
        "print(len(sys.stdin.buffer.read()))\n",
        encoding="utf-8",
    )
    fake_hermes.chmod(0o700)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        digest_reviewer_git_context=lambda *args, **kwargs: (
            reviewer_context if assignee == "zf-reviewer" else ""
        ),
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )
    real_popen = subprocess.Popen
    children = []

    def recording_popen(cmd, **kwargs):
        proc = real_popen(cmd, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_ARGS", raising=False)
    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(
            worker_spawner, "resolve_hermes_bin", return_value=str(fake_hermes)
        ),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch.object(process_manager, "get_hermes_home", return_value=hermes_home),
        patch.object(
            worker_spawner.subprocess, "Popen", side_effect=recording_popen
        ) as popen,
        patch.dict(worker_spawner._active_workers),
    ):
        import dispatcher

        with patch.object(
            dispatcher, "check_unresolved_conflicts_safe", return_value=(True, [], "")
        ):
            pid, _ = spawn_agent_worker(
                task_id=task_id,
                title="Large review context",
                description="Inspect the PR review diff"
                if assignee == "zf-reviewer"
                else "Address the review feedback",
                priority="P1",
                assignee=assignee,
                workspace_path=str(tmp_path),
                branch_name=f"task/{task_id}",
            )

        assert pid is not None
        (proc,) = children
        try:
            assert proc.wait(timeout=10) == 0
            prompt_path = Path(popen.call_args.kwargs["stdin"].name)
            prompt = prompt_path.read_text(encoding="utf-8")
            assert len(prompt.encode("utf-8")) > max_arg_strlen
            expected_context = (
                [reviewer_context] if assignee == "zf-reviewer" else builder_comments
            )
            assert all(context in prompt for context in expected_context)
            assert all(
                context not in arg
                for context in expected_context
                for arg in popen.call_args.args[0]
            )
            log_path = Path(popen.call_args.kwargs["stdout"].name)
            assert str(len(prompt.encode("utf-8"))) in log_path.read_text().splitlines()
        finally:
            if proc.poll() is None:
                process_manager.terminate_process_group(proc, proc.pid, grace=1)
                proc.wait(timeout=5)


def test_e2big_diagnostic_logs_sizes_without_argv_or_environment_values(
    tmp_path, monkeypatch
):
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )
    spawn_error = OSError(errno.E2BIG, "Argument list too long")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(
            worker_spawner,
            "build_minimal_child_env",
            return_value={"SENSITIVE_ENV_VALUE": "never-log-env-value"},
        ),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner,
            "build_shell_wrapper",
            side_effect=lambda cmd, _prefix, **_kwargs: cmd,
        ),
        patch("paths.get_hermes_home", return_value=tmp_path / "hermes"),
        patch("subprocess.Popen", side_effect=spawn_error),
        patch.object(worker_spawner._log, "error") as error_log,
    ):
        with pytest.raises(OSError) as raised:
            spawn_agent_worker(
                task_id="e2big",
                title="Private prompt text",
                description="private prompt contents",
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path),
                branch_name="task/e2big",
            )

    assert raised.value is spawn_error
    metrics = next(
        call
        for call in error_log.call_args_list
        if "Worker E2BIG size diagnostics:" in call.args[0]
    )
    assert all(isinstance(value, int) for value in metrics.args[1:])
    logged = repr(error_log.call_args_list)
    assert "never-log-env-value" not in logged
    assert "private prompt contents" not in logged
    assert "Private prompt text" not in logged
    assert not list((tmp_path / "hermes" / "logs").glob("worker_e2big.*.prompt"))


def test_wrapper_reports_exec_before_child_reads_inherited_prompt(tmp_path):
    prefix = tmp_path / "worker"
    status_path = Path(f"{prefix}.spawn")
    prompt_path = Path(f"{prefix}.prompt")
    prompt_path.write_bytes("π\r\n\x00".encode("utf-8") * 80_000)
    release = tmp_path / "release"
    child = (
        "import pathlib, sys, time\n"
        "release, prompt = map(pathlib.Path, sys.argv[1:])\n"
        "deadline = time.monotonic() + 5\n"
        "while not release.exists():\n"
        "    assert time.monotonic() < deadline\n"
        "    time.sleep(0.01)\n"
        "assert sys.stdin.buffer.read() == prompt.read_bytes()\n"
    )
    cmd = [sys.executable, "-c", child, str(release), str(prompt_path)]
    with prompt_path.open("rb") as stdin:
        proc = subprocess.Popen(
            process_manager.build_shell_wrapper(cmd, prefix, report_launch=True),
            stdin=stdin,
        )
    try:
        worker_spawner._wait_for_worker_launch(status_path, proc)
        assert proc.poll() is None
        assert not Path(f"{prefix}.exit").exists()
    finally:
        release.touch()
        returncode = proc.wait(timeout=5)
    assert returncode == 0
    assert Path(f"{prefix}.exit").read_text(encoding="utf-8") == "0"


@pytest.mark.skipif(sys.platform != "linux", reason="needs real Linux worker identity")
def test_spawn_returns_while_real_worker_is_running_and_stop_cleans_tree(
    tmp_path, monkeypatch
):
    hermes_home = tmp_path / "hermes"
    ready = tmp_path / "worker-ready"
    release = tmp_path / "worker-release"
    task_id = "launch-handshake"
    execution_id = "live-handshake-execution"
    if not process_manager.worker_identity_capture_supported():
        pytest.skip("needs verified Linux procfs namespace")
    monkeypatch.setattr(
        worker_spawner,
        "_worker_identity_for_process",
        process_manager._worker_identity_for_process,
    )
    worker_code = (
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ready, release, prompt = map(pathlib.Path, sys.argv[1:])\n"
        "assert sys.stdin.buffer.read() == prompt.read_bytes()\n"
        "ready.write_text(str(os.getpid()))\n"
        "while not release.exists():\n"
        "    time.sleep(0.01)\n"
    )
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        is_task_automerge_enabled=lambda *args, **kwargs: False,
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    db_path = tmp_path / "missing.db"
    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    _seed_dispatch_claim(db_path, task_id, "zf-builder", execution_id)
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", sys.executable)
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS",
        json.dumps(["-c", worker_code, str(ready), str(release), "{prompt_file}"]),
    )
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch.object(process_manager, "get_hermes_home", return_value=hermes_home),
        patch.dict(worker_spawner._active_workers),
    ):
        try:
            pid, _ = spawn_agent_worker(
                task_id=task_id,
                title="Handshake test",
                description="Keep the worker alive until stopped",
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path),
                branch_name="task/handshake",
                metadata=json.dumps({"worker_execution_id": execution_id}),
            )
            assert pid is not None
            proc = worker_spawner._active_workers[task_id]
            assert proc.poll() is None
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            child_pid = int(ready.read_text(encoding="utf-8"))
            identity = process_manager.get_worker_process_identity(task_id)
            assert identity is not None
            prefix = hermes_home / "logs" / f"worker_{task_id}.{identity['token']}"
            prompt_path = Path(f"{prefix}.prompt")
            assert "Keep the worker alive until stopped" in prompt_path.read_text(
                encoding="utf-8"
            )
            assert Path(f"{prefix}.spawn").exists()
            assert process_manager.is_pid_alive(child_pid)

            assert process_manager.stop_task_worker(task_id, execution_id=execution_id)
            assert not prompt_path.exists()
            assert not Path(f"{prefix}.spawn").exists()

            assert proc.poll() is not None
            deadline = time.monotonic() + 3
            while (
                process_manager.is_pid_alive(child_pid) and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert not process_manager.is_pid_alive(child_pid)

        finally:
            release.touch(exist_ok=True)
            process_manager.stop_task_worker(task_id, execution_id=execution_id)


def test_worker_exits_126_and_127_are_not_exec_failures(tmp_path):
    for exit_code in (126, 127):
        prefix = tmp_path / f"worker-{exit_code}"
        cmd = [sys.executable, "-c", f"raise SystemExit({exit_code})"]
        result = subprocess.run(
            process_manager.build_shell_wrapper(cmd, prefix, report_launch=True),
            timeout=5,
        )
        assert result.returncode == exit_code
        assert json.loads(Path(f"{prefix}.spawn").read_text()) == {"started": True}


def test_worker_wrapper_explicitly_acknowledges_os_launch_rejection(tmp_path):
    prefix = tmp_path / "worker"
    result = subprocess.run(
        process_manager.build_shell_wrapper(
            [str(tmp_path / "missing-executable")], prefix, report_launch=True
        ),
        timeout=5,
    )
    assert result.returncode == 127
    status = json.loads(Path(f"{prefix}.spawn").read_text(encoding="utf-8"))
    assert status["started"] is False
    assert status["errno"] == errno.ENOENT
    assert status["error"]
    assert Path(f"{prefix}.exit").read_text(encoding="utf-8") == "127"


def test_wrapper_plumbing_error_is_not_a_negative_ack(tmp_path, monkeypatch):
    prefix = tmp_path / "worker"
    monkeypatch.setattr(
        sys, "argv", ["_worker_wrapper.py", str(prefix), "--report-launch", "worker"]
    )
    error = OSError(errno.EIO, "error reading subprocess pipe")
    with (
        patch.object(_worker_wrapper.subprocess, "Popen", side_effect=error),
        pytest.raises(OSError) as raised,
    ):
        _worker_wrapper.main()

    assert raised.value is error
    assert not Path(f"{prefix}.spawn").exists()


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_scanner_wrapper_reports_launch_before_waiting_for_windows_job(
    tmp_path, monkeypatch, platform
):
    prefix = tmp_path / "scanner"
    proc = MagicMock()
    proc.wait.return_value = 17
    monkeypatch.setattr(
        _worker_wrapper,
        "sys",
        SimpleNamespace(
            argv=["_worker_wrapper.py", str(prefix), "--report-launch", "scanner"],
            stdin=object(),
            stderr=sys.stderr,
        ),
    )
    monkeypatch.setattr(
        _worker_wrapper,
        "os",
        SimpleNamespace(name=platform, environ=os.environ, replace=os.replace),
    )
    monkeypatch.setenv(_worker_wrapper._JOB_HANDLE_ENV, "42")
    monkeypatch.setenv(_worker_wrapper._WAIT_JOB_IDLE_ENV, "1")

    def launch(cmd, **kwargs):
        assert cmd == ["scanner"]
        assert kwargs == ({"stdin": 0} if platform == "nt" else {})
        assert _worker_wrapper._JOB_HANDLE_ENV not in os.environ
        assert _worker_wrapper._WAIT_JOB_IDLE_ENV not in os.environ
        return proc

    def check_artifacts(handle):
        assert handle == 42
        proc.wait.assert_called_once_with()
        assert json.loads(Path(f"{prefix}.spawn").read_text()) == {"started": True}
        assert not Path(f"{prefix}.exit").exists()

    monkeypatch.setattr(_worker_wrapper.subprocess, "Popen", launch)
    monkeypatch.setattr(
        _worker_wrapper, "_wait_for_job_to_empty_except_wrapper", check_artifacts
    )
    assert _worker_wrapper.main() == 17
    assert Path(f"{prefix}.exit").read_text() == "17"


def test_spawn_refuses_unsupported_identity_backend_before_popen(monkeypatch):
    monkeypatch.setattr(
        worker_spawner, "worker_identity_capture_supported", lambda: False
    )
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    with (
        patch("dispatcher.worker_spawner.subprocess.Popen") as popen,
        patch.object(worker_spawner, "_spawn_windows_job_process") as windows_spawn,
        pytest.raises(WorkerSpawnRejected, match="identity capture is unavailable"),
    ):
        spawn_agent_worker(
            "t-no-identity",
            "Title",
            "Description",
            "P1",
            "zf-orchestrator",
            None,
            None,
        )

    popen.assert_not_called()
    windows_spawn.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="checks non-Linux POSIX rejection")
def test_non_linux_posix_launch_is_rejected_before_popen(monkeypatch):
    monkeypatch.setattr(process_manager.sys, "platform", "darwin")
    monkeypatch.setattr(
        worker_spawner,
        "worker_identity_capture_supported",
        process_manager.worker_identity_capture_supported,
    )
    assert worker_spawner.worker_identity_capture_supported() is False
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    with (
        patch("dispatcher.worker_spawner.subprocess.Popen") as popen,
        pytest.raises(WorkerSpawnRejected),
    ):
        spawn_agent_worker(
            "t-unsupported-posix",
            "Title",
            "Description",
            "P1",
            "zf-orchestrator",
            None,
            None,
        )

    popen.assert_not_called()


def test_spawn_agent_worker_cmd_and_session_isolation(tmp_path, monkeypatch):
    """Verify platform-specific argv, detach options, and session matching."""
    tmp_ws = tmp_path / "workspace"
    tmp_ws.mkdir()
    hermes_home = tmp_path / "hermes"
    monkeypatch.setitem(process_manager._active_workers, "zf-mine", None)

    for windows in (False, True):
        process_manager._active_workers.pop("zf-mine", None)
        db_path = tmp_path / f"profile-state-{windows}.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                cwd TEXT,
                started_at REAL
            )
            """
        )
        now = time.time()
        # Concurrent session from other task
        conn.execute(
            "INSERT INTO sessions VALUES ('sess-other', 'Task ID: zf-other', '/ws/other', ?)",
            (now + 0.1,),
        )
        # Session for target task
        conn.execute(
            "INSERT INTO sessions VALUES ('sess-mine', 'Task ID: zf-mine', ?, ?)",
            (str(tmp_ws), now),
        )
        conn.commit()
        conn.close()
        _seed_dispatch_claim(db_path, "zf-mine", "zf-reviewer", "exec-current")

        import dispatcher

        with (
            patch.object(zf_wincompat, "IS_WINDOWS", windows),
            patch.object(process_manager, "IS_WINDOWS", windows),
            patch.object(worker_spawner, "IS_WINDOWS", windows),
            patch.object(
                zf_wincompat.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True
            ),
            patch.object(
                zf_wincompat.subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                0x00000200,
                create=True,
            ),
            patch.object(dispatcher, "resolve_profile_state_db", return_value=db_path),
            patch.object(dispatcher, "digest_reviewer_git_context", return_value=""),
            patch(
                "dispatcher.worker_spawner.build_worker_command", return_value=None
            ) as mock_build_command,
            patch.object(
                worker_spawner, "resolve_hermes_bin", return_value=sys.executable
            ),
            patch.object(
                worker_spawner, "is_unattended_approvals_enabled", return_value=False
            ),
            patch.object(worker_spawner, "_wait_for_worker_launch"),
            patch("paths.get_hermes_home", return_value=hermes_home),
            patch("profile_manager.ensure_plugin_symlinks"),
            patch("subprocess.Popen") as mock_popen,
            patch.object(
                worker_spawner, "_spawn_windows_job_process"
            ) as mock_windows_spawn,
            patch.dict(os.environ, {"ZEROFACTORY_DB": str(db_path)}, clear=False),
        ):
            os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
            mock_proc = MagicMock()
            mock_proc.pid = 99999
            mock_proc.poll.return_value = None
            mock_popen.return_value = mock_proc
            mock_windows_spawn.return_value = mock_proc

            pid, sess = spawn_agent_worker(
                task_id="zf-mine",
                title="My Task",
                assignee="zf-reviewer",
                priority="P0",
                description="Test isolation",
                workspace_path=str(tmp_ws),
                branch_name="task/zf-mine",
                metadata=json.dumps({"worker_execution_id": "exec-current"}),
            )

            assert pid == 99999
            assert sess == "sess-mine"
            assert mock_proc._zerofactory_worker_db_path == str(
                process_manager._effective_marker_db_path(db_path)
            )
            launch = mock_windows_spawn if windows else mock_popen
            if windows:
                mock_popen.assert_not_called()
            else:
                mock_windows_spawn.assert_not_called()
            args, kwargs = launch.call_args
            spawn_env = kwargs["env"]
            token = spawn_env[process_manager._WORKER_GROUP_TOKEN_ENV]
            exit_prefix = hermes_home / "logs" / f"worker_zf-mine.{token}"
            prompt_file_path = Path(f"{exit_prefix}.prompt")
            prompt = prompt_file_path.read_text(encoding="utf-8")
            assert _prompt_from_spawn(launch) == prompt
            approval_path = worker_spawner.approval_binding_path("zf-mine", token)
            assert (
                approval_path.read_bytes()
                == worker_spawner.approval_binding_payload(
                    "zf-reviewer", tmp_ws, db_path.resolve(), prompt
                )
            )
            if os.name == "posix":
                assert approval_path.stat().st_mode & 0o077 == 0
            mock_build_command.assert_called_once_with(
                "zf-mine", str(tmp_ws), "zf-reviewer", prompt_file_path
            )
            # The prompt is the other half of the handoff token (worker_handoff): a
            # worker's shell commands never see the env injected below.
            assert prompt.splitlines()[:2] == [
                "Handoff token for this dispatch: pass it as `--execution-id` to every "
                "`hermes zerofactory move` you run.",
                execution_token_line("exec-current"),
            ]
            native_cmd = [
                sys.executable,
                "-p",
                "zf-reviewer",
                "--cli",
                "chat",
                "--query-file",
                "-",
            ]
            cmd = args[0]
            assert all(prompt not in arg for arg in cmd)
            assert Path(kwargs["stdin"].name) == prompt_file_path
            if windows:
                assert cmd == [
                    sys.executable,
                    str(Path(worker_spawner.__file__).with_name("_worker_wrapper.py")),
                    str(exit_prefix),
                    "--report-launch",
                    *native_cmd,
                ]
                assert (
                    kwargs["token"]
                    == spawn_env[process_manager._WORKER_GROUP_TOKEN_ENV]
                )
                assert kwargs["creationflags"] == 0x08000200
                expected_isolation = {"creationflags": 0x08000200}
            else:
                expected_wrapper = process_manager.build_shell_wrapper(
                    native_cmd, exit_prefix, report_launch=True
                )
                assert cmd == expected_wrapper
                assert cmd == [
                    sys.executable,
                    str(Path(process_manager.__file__).with_name("_worker_wrapper.py")),
                    str(exit_prefix),
                    "--report-launch",
                    *native_cmd,
                ]
                expected_isolation = {"start_new_session": True}

            env = spawn_env

            isolation_kwargs = {
                key: kwargs[key]
                for key in ("start_new_session", "creationflags")
                if key in kwargs
            }
            assert isolation_kwargs == expected_isolation
            assert isolation_kwargs == detached_popen_kwargs()
            assert env.get("HERMES_PROFILE") == "zf-reviewer"
            assert env.get("ZEROFACTORY_WORKER_EXECUTION_ID") == "exec-current"

            if windows:
                from dispatcher.process_manager import WorkerTeardownUnconfirmed

                process_manager._active_workers.pop("zf-mine", None)

                def fail_after_unconfirmed_setup(*_args, **failed_kwargs):
                    child_identity = worker_spawner._worker_identity_for_process(
                        mock_proc,
                        failed_kwargs["db_path"],
                        failed_kwargs["token"],
                    )
                    mock_proc._zerofactory_worker_job_handle = 0x1234
                    raise WorkerTeardownUnconfirmed(
                        "Windows job setup teardown is unconfirmed",
                        pid=mock_proc.pid,
                        identity=child_identity,
                        db_path=failed_kwargs["db_path"],
                        process=mock_proc,
                    )

                mock_windows_spawn.side_effect = fail_after_unconfirmed_setup
                try:
                    with pytest.raises(WorkerTeardownUnconfirmed) as raised:
                        spawn_agent_worker(
                            task_id="zf-mine",
                            title="My Task",
                            assignee="zf-reviewer",
                            priority="P0",
                            description="Test unconfirmed Windows setup",
                            workspace_path=str(tmp_ws),
                            branch_name="task/zf-mine",
                            metadata=json.dumps(
                                {"worker_execution_id": "exec-current"}
                            ),
                        )
                    assert raised.value.process is mock_proc
                    assert process_manager._active_workers["zf-mine"] is mock_proc
                    assert (
                        getattr(mock_proc, "_zerofactory_worker_job_handle") == 0x1234
                    )
                    failed_prefix = (
                        hermes_home
                        / "logs"
                        / (f"worker_zf-mine.{raised.value.identity['token']}")
                    )
                    assert Path(f"{failed_prefix}.prompt").exists()
                finally:
                    process_manager._active_workers.pop("zf-mine", None)


def test_spawn_agent_worker_uses_explicit_db_for_child_and_registry(
    tmp_path, monkeypatch
):
    """An explicit cycle DB wins over the environment for worker ownership."""
    explicit_db = tmp_path / "explicit.sqlite"
    environment_db = tmp_path / "environment.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )

    def identity_for(_proc, db_path, token):
        return {
            "version": process_manager._WORKER_IDENTITY_VERSION,
            "db_path": str(Path(db_path).resolve()),
            "pid": 43210,
            "pgid": 43210,
            "start_time": 7,
            "pid_namespace": [1, 7],
            "boot_id": "test-boot",
            "token": token,
        }

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner, "_worker_identity_for_process", side_effect=identity_for
        ),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(
            os.environ,
            {"ZEROFACTORY_DB": str(environment_db)},
            clear=False,
        ),
        patch.dict(worker_spawner._active_workers),
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 43210
        mock_proc.poll.return_value = 0
        mock_popen.return_value = mock_proc
        pid, _session_id = spawn_agent_worker(
            "explicit-db-task",
            "Explicit DB",
            "Description",
            "P1",
            "zf-orchestrator",
            None,
            None,
            db_path=explicit_db,
        )

        assert pid == 43210
        child_env = mock_popen.call_args.kwargs["env"]
        effective_db = explicit_db.resolve()
        assert child_env["ZEROFACTORY_DB"] == str(effective_db)
        assert child_env[process_manager._WORKER_GROUP_TOKEN_ENV]
        identity = process_manager.get_worker_process_identity(
            "explicit-db-task", db_path=explicit_db
        )
        assert identity is not None
        assert identity["db_path"] == str(effective_db)
        assert identity["token"] == child_env[process_manager._WORKER_GROUP_TOKEN_ENV]
        assert mock_proc._zerofactory_worker_db_path == str(effective_db)
        assert mock_proc._zerofactory_worker_process_identity == identity


def test_profile_state_discovery_failure_preserves_registered_child(
    tmp_path, monkeypatch
):
    explicit_db = tmp_path / "explicit.sqlite"
    environment_db = tmp_path / "environment.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        digest_reviewer_git_context=lambda *args, **kwargs: "",
    )
    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(
            worker_spawner,
            "resolve_profile_state_db",
            side_effect=RuntimeError("profile database discovery failed"),
        ),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {"ZEROFACTORY_DB": str(environment_db)}, clear=False),
        patch.dict(worker_spawner._active_workers),
    ):
        proc = MagicMock()
        proc.pid = 43211
        proc.poll.return_value = None
        mock_popen.return_value = proc
        _seed_dispatch_claim(
            explicit_db,
            "profile-discovery-task",
            "zf-reviewer",
            "exec-profile-discovery",
        )
        pid, session_id = spawn_agent_worker(
            "profile-discovery-task",
            "Profile discovery",
            "Late state discovery failure",
            "P1",
            "zf-reviewer",
            None,
            None,
            metadata=json.dumps({"worker_execution_id": "exec-profile-discovery"}),
            db_path=explicit_db,
        )

        assert pid == 43211
        assert session_id is None
        assert worker_spawner._active_workers["profile-discovery-task"] is proc
        assert proc._zerofactory_worker_execution_id
        assert proc._zerofactory_worker_db_path == str(explicit_db.resolve())
        identity = process_manager.get_worker_process_identity(
            "profile-discovery-task", db_path=explicit_db
        )
        assert identity is not None
        assert identity["pid"] == 43211
        assert identity["db_path"] == str(explicit_db.resolve())


def test_spawn_registration_collision_preserves_unconfirmed_worker(
    tmp_path, monkeypatch
):
    explicit_db = tmp_path / "explicit.sqlite"
    environment_db = tmp_path / "environment.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
    identity = {
        "version": process_manager._WORKER_IDENTITY_VERSION,
        "db_path": str(explicit_db.resolve()),
        "pid": 43210,
        "pgid": 43210,
        "start_time": 7,
        "pid_namespace": [1, 7],
        "boot_id": "test-boot",
        "token": "a" * 32,
    }

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner, "_worker_identity_for_process", return_value=identity
        ),
        patch.object(worker_spawner, "_register_active_worker", return_value=False),
        patch.object(worker_spawner, "terminate_worker_process", return_value=False),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {"ZEROFACTORY_DB": str(environment_db)}, clear=False),
        patch.dict(worker_spawner._active_workers),
        pytest.raises(process_manager.WorkerTeardownUnconfirmed) as raised,
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 43210
        mock_popen.return_value = mock_proc
        spawn_agent_worker(
            "collision-task",
            "Collision",
            "Worker might still be live",
            "P1",
            "zf-orchestrator",
            None,
            None,
            db_path=explicit_db,
        )

    assert raised.value.task_id == "collision-task"
    assert raised.value.pid == 43210
    assert raised.value.identity == identity
    assert raised.value.db_path == str(explicit_db.resolve())
    assert raised.value.is_worker_teardown_unconfirmed is True


def test_spawn_identity_capture_failure_stops_child_and_rejects(tmp_path, monkeypatch):
    explicit_db = tmp_path / "explicit.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(worker_spawner, "_worker_identity_for_process", return_value=None),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(worker_spawner, "_register_active_worker") as register,
        patch.object(
            worker_spawner, "terminate_unidentified_spawned_process", return_value=True
        ) as stop,
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(worker_spawner._active_workers),
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 43210
        mock_popen.return_value = mock_proc

        with pytest.raises(
            WorkerSpawnRejected, match="Could not capture managed identity"
        ):
            spawn_agent_worker(
                "identity-failure-task",
                "Identity failure",
                "Must not become an active worker",
                "P1",
                "zf-orchestrator",
                None,
                None,
                db_path=explicit_db,
            )

        register.assert_not_called()
        stop.assert_called_once()
        assert stop.call_args.args == (mock_proc,)
        assert stop.call_args.kwargs["db_path"] == explicit_db.resolve()
        assert len(stop.call_args.kwargs["token"]) == 32
        assert "identity-failure-task" not in worker_spawner._active_workers


def test_spawn_identity_capture_failure_preserves_unknown_worker(tmp_path, monkeypatch):
    explicit_db = tmp_path / "explicit.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(worker_spawner, "_worker_identity_for_process", return_value=None),
        patch.object(worker_spawner, "_register_active_worker") as register,
        patch.object(
            worker_spawner,
            "terminate_unidentified_spawned_process",
            return_value=False,
        ) as stop,
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(worker_spawner._active_workers),
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 43211
        mock_popen.return_value = mock_proc

        with pytest.raises(process_manager.WorkerTeardownUnconfirmed) as raised:
            spawn_agent_worker(
                "unknown-identity-task",
                "Unknown identity",
                "Cleanup cannot be confirmed",
                "P1",
                "zf-orchestrator",
                None,
                None,
                db_path=explicit_db,
            )

        assert raised.value.task_id == "unknown-identity-task"
        assert raised.value.pid == 43211
        assert raised.value.identity is None
        assert raised.value.db_path == str(explicit_db.resolve())
        assert raised.value.is_worker_teardown_unconfirmed is True
        register.assert_not_called()
        stop.assert_called_once()
        assert stop.call_args.args == (mock_proc,)
        assert stop.call_args.kwargs["db_path"] == explicit_db.resolve()
        assert "unknown-identity-task" not in worker_spawner._active_workers


def test_spawn_registration_collision_rejects_after_confirmed_cleanup(
    tmp_path, monkeypatch
):
    explicit_db = tmp_path / "explicit.sqlite"
    hermes_home = tmp_path / "hermes"
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
    identity = {
        "version": process_manager._WORKER_IDENTITY_VERSION,
        "db_path": str(explicit_db.resolve()),
        "pid": 43212,
        "pgid": 43212,
        "start_time": 7,
        "pid_namespace": [1, 7],
        "boot_id": "test-boot",
        "token": "b" * 32,
    }

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value="hermes-test"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner, "_worker_identity_for_process", return_value=identity
        ),
        patch.object(
            worker_spawner, "_register_active_worker", return_value=False
        ) as register,
        patch.object(
            worker_spawner, "terminate_worker_process", return_value=True
        ) as stop,
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(worker_spawner._active_workers),
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 43212
        mock_popen.return_value = mock_proc

        with pytest.raises(WorkerSpawnRejected, match="existing worker handle"):
            spawn_agent_worker(
                "collision-cleaned-task",
                "Registration collision",
                "Child was stopped",
                "P1",
                "zf-orchestrator",
                None,
                None,
                db_path=explicit_db,
            )

        register.assert_called_once()
        stop.assert_called_once()
        assert stop.call_args.args[:2] == (mock_proc, 43212)
        assert stop.call_args.kwargs["identity"] == identity
        assert "collision-cleaned-task" not in worker_spawner._active_workers


@pytest.mark.parametrize(
    ("outcome", "stopped"),
    [
        ("reaped", True),
        ("wait-timeout", True),
        ("wait-timeout", False),
        ("ambiguous", True),
        ("ambiguous", False),
        ("missing", False),
        ("ack-timeout", False),
    ],
)
@pytest.mark.parametrize("capture_identity", [True, False])
def test_failed_exec_cleans_only_its_owned_launch_artifacts(
    tmp_path, monkeypatch, outcome, stopped, capture_identity
):
    hermes_home = tmp_path / "hermes"
    logs = hermes_home / "logs"
    logs.mkdir(parents=True)
    foreign_prompt = logs / "worker_exec-failed.foreign.prompt"
    foreign_prompt.write_text("other worker's prompt", encoding="utf-8")
    db_path = tmp_path / "board.db"
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    if not capture_identity:
        monkeypatch.setattr(
            worker_spawner, "_worker_identity_for_process", lambda *_: None
        )
    proc = MagicMock()
    proc.pid = 23456
    proc.stdin = None
    proc.poll.return_value = 127
    proc.wait.return_value = 127
    if outcome == "wait-timeout":
        proc.wait.side_effect = [subprocess.TimeoutExpired("worker-wrapper", 5), 127]
    if outcome == "ack-timeout":
        monkeypatch.setattr(
            worker_spawner,
            "time",
            SimpleNamespace(time=time.time, monotonic=iter([0, 5]).__next__),
        )

    def fail_exec(_argv, **kwargs):
        token = kwargs["env"][process_manager._WORKER_GROUP_TOKEN_ENV]
        prefix = logs / f"worker_exec-failed.{token}"
        if outcome not in {"missing", "ack-timeout"}:
            Path(f"{prefix}.spawn").write_text(
                json.dumps(
                    {
                        "started": outcome == "ambiguous",
                        "errno": errno.ENOENT,
                        "error": "missing executable",
                    }
                ),
                encoding="utf-8",
            )
        Path(f"{prefix}.exit").write_text("127", encoding="utf-8")
        return proc

    expected_error = OSError if stopped else process_manager.WorkerTeardownUnconfirmed
    with (
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch.object(
            worker_spawner, "resolve_hermes_bin", return_value="missing-hermes"
        ),
        patch.object(worker_spawner, "_close_windows_job_for_process") as close_job,
        patch.object(
            worker_spawner, "terminate_process_group", return_value=stopped
        ) as stop,
        patch.object(
            worker_spawner,
            "terminate_unidentified_spawned_process",
            return_value=stopped,
        ) as provisional_stop,
        patch("subprocess.Popen", side_effect=fail_exec) as popen,
        pytest.raises(expected_error) as raised,
    ):
        spawn_agent_worker(
            "exec-failed",
            "Missing worker",
            "Sensitive prompt",
            "P1",
            "zf-orchestrator",
            None,
            None,
            db_path=db_path,
        )

    assert popen.call_args.kwargs["stdin"].closed
    token = popen.call_args.kwargs["env"][process_manager._WORKER_GROUP_TOKEN_ENV]
    identity = None
    if outcome == "reaped":
        provisional_stop.assert_not_called()
        stop.assert_not_called()
        proc.wait.assert_called_once_with(timeout=5)
        close_job.assert_called_once_with(proc, wait_for_guardian=True)
    elif capture_identity:
        provisional_stop.assert_not_called()
        stop.assert_called_once()
        assert stop.call_args.args == (proc, proc.pid)
        identity = stop.call_args.kwargs["identity"]
        assert identity["db_path"] == str(db_path)
        assert identity["pid"] == proc.pid
        assert identity["token"] == token
    else:
        stop.assert_not_called()
        assert proc.poll.call_count == (2 if outcome == "missing" else 1)
        provisional_stop.assert_called_once_with(proc, token=token, db_path=db_path)
    if outcome != "reaped":
        close_job.assert_not_called()
    assert "exec-failed" not in worker_spawner._active_workers
    prefix = logs / f"worker_exec-failed.{token}"
    for suffix in (".prompt", ".exit"):
        assert Path(f"{prefix}{suffix}").exists() is not stopped
    assert Path(f"{prefix}.spawn").exists() == (
        not stopped and outcome not in {"missing", "ack-timeout"}
    )
    assert foreign_prompt.read_text(encoding="utf-8") == "other worker's prompt"
    if stopped:
        if outcome == "ambiguous":
            assert raised.value.errno == errno.EIO
            assert "invalid launch status" in str(raised.value)
        else:
            assert raised.value.errno == errno.ENOENT
            assert "missing executable" in str(raised.value)
    else:
        assert raised.value.identity == identity
        assert raised.value.pid == proc.pid


def _spawn_builder_with_comment(body: str, task_id: str) -> str:
    """Spawn zf-builder against a temp DB holding one task_comments row; return the prompt."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "kanban.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE task_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                author TEXT,
                body TEXT,
                created_at INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'zf-reviewer', ?, 1)",
            (task_id, body),
        )
        conn.commit()
        conn.close()

        import dispatcher

        with (
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
            patch.object(worker_spawner, "_wait_for_worker_launch"),
            patch("subprocess.Popen") as mock_popen,
            patch.dict(os.environ, {"ZEROFACTORY_DB": str(db_path)}),
        ):
            os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
            mock_proc = MagicMock()
            mock_proc.pid = 42424
            mock_proc.poll.return_value = None
            mock_popen.return_value = mock_proc

            pid, _sess = spawn_agent_worker(
                task_id=task_id,
                title="Fix Task",
                description="desc",
                priority="P1",
                assignee="zf-builder",
                workspace_path=os.getcwd(),
                branch_name=f"task/{task_id}",
            )

        assert pid == 42424
        return _prompt_from_spawn(mock_popen)


def test_spawn_builder_precommit_failure_goal():
    """A precommit-failure comment routes the builder to 'Fix Precommit Failures'."""
    prompt = _spawn_builder_with_comment(
        "[github pr] deterministic precommit failed: test suite failed",
        "zf-prefail",
    )
    assert "Your goal as Builder (Fix Precommit Failures)" in prompt
    assert "./.zerofactory/precommit.sh" in prompt
    assert "Your goal as Builder (Fix Review Comments)" not in prompt


def test_spawn_builder_review_comments_goal():
    """A non-precommit review comment routes the builder to 'Fix Review Comments'."""
    prompt = _spawn_builder_with_comment(
        "[github pr] add type hints to the public API",
        "zf-review",
    )
    assert "Your goal as Builder (Fix Review Comments)" in prompt
    assert "Your goal as Builder (Fix Precommit Failures)" not in prompt


def test_spawn_builder_keeps_large_review_comment_context():
    """A builder receives complete review comments rather than a truncated excerpt."""
    comment = "[github pr] " + "full-review-context-" * 8_000 + "comment-tail-marker"
    prompt = _spawn_builder_with_comment(comment, "zf-long-comment")

    assert len(comment.encode("utf-8")) > 131_072
    assert comment in prompt
    assert "comment-tail-marker" in prompt


def _spawn_builder_with_comments(
    comments: list[tuple[str, str]], task_id: str, metadata: dict | None = None
) -> str:
    """Spawn zf-builder against a temp DB holding ``comments`` rows; return the prompt."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "kanban.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE task_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                author TEXT,
                body TEXT,
                created_at INTEGER
            )
            """
        )
        for n, (author, body) in enumerate(comments, 1):
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (task_id, author, body, n),
            )
        conn.commit()
        conn.close()

        import dispatcher

        with (
            patch.object(
                dispatcher,
                "check_unresolved_conflicts_safe",
                return_value=(True, [], ""),
            ),
            patch.object(worker_spawner, "_wait_for_worker_launch"),
            patch("subprocess.Popen") as mock_popen,
            patch.dict(os.environ, {"ZEROFACTORY_DB": str(db_path)}),
        ):
            os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
            mock_proc = MagicMock()
            mock_proc.pid = 42424
            mock_proc.poll.return_value = None
            mock_popen.return_value = mock_proc

            spawn_agent_worker(
                task_id=task_id,
                title="Fix Task",
                description="desc",
                priority="P1",
                assignee="zf-builder",
                workspace_path=os.getcwd(),
                branch_name=f"task/{task_id}",
                metadata=json.dumps(metadata or {}),
            )

        return _prompt_from_spawn(mock_popen)


@pytest.mark.parametrize("accepted_feedback", [False, True])
def test_spawn_conflict_builder_keeps_accepted_review_feedback(accepted_feedback):
    comment = "**[GitHub PR Comment]**\nPlease fix the unchecked result in the loader."
    metadata = {"conflict_retries": 1}
    if accepted_feedback:
        metadata["conflict_review_feedback"] = {
            "pr_url": "https://github.com/example/repo/pull/123",
            "decision": "REVIEW_REQUIRED",
            "approval_id": None,
            "approval_at": None,
            "updated_at": "2026-12-04T12:00:00Z",
        }

    prompt = _spawn_builder_with_comments(
        [("reviewer", comment)], "zf-conflict-builder", metadata
    )

    assert "Your goal as Builder (Conflict Resolution)" in prompt
    assert "Resolve all conflict markers" in prompt
    assert "Your goal as Builder (Fix Review Comments)" not in prompt
    assert ("PULL REQUEST REVIEW COMMENTS TO ADDRESS" in prompt) is accepted_feedback
    assert prompt.count(comment) == int(accepted_feedback)


PRIOR_FINDINGS = [
    (
        "zf-reviewer",
        "[github review] Round 1: rename `refresh()` to `reload()` and split the "
        "helper module; DEFERRED-FINDING-ONE.",
    ),
    (
        "zf-reviewer",
        "[github review] Round 2: add a retry wrapper around the network call; "
        "DEFERRED-FINDING-TWO.",
    ),
]


def _fix_round_metadata(verdict_body: str) -> dict:
    from dispatcher import review_cap_arbitration as arb

    return {
        arb.STATE_KEY: {
            "status": arb.STATUS_FIX_REQUESTED,
            "decision": "FIX",
            "attempts": 1,
            "decision_body": verdict_body,
        }
    }


def test_spawn_builder_arbitration_fix_round_prompt_is_the_verdict_only():
    """Only a completed FIX handoff replaces ordinary review feedback."""
    from dispatcher import review_cap_arbitration as arb

    verdict = (
        "[AI:zf-gatekeeper] ARBITRATION VERDICT: FIX | REQUEST: arbitration|HEAD: x\n"
        "1. Race in `refresh()` when two cycles overlap - repro: run two dispatch cycles."
    )
    metadata = _fix_round_metadata(verdict)
    state = metadata[arb.STATE_KEY]
    state["decision_pr_url"] = "https://github.com/org/repo/pull/1"
    state["decision_builder"] = "zf-builder"
    comments = PRIOR_FINDINGS + [
        (
            "zf-dispatcher",
            f"[AI:zf-dispatcher] Arbitration fix round (1/2)\n\n{verdict}",
        )
    ]

    # Recover can requeue the builder without review counters while checkout
    # refresh is still pending. The checkpoint and its audit note are not work.
    pending = _spawn_builder_with_comments(comments, "zf-arb-pending", metadata)
    assert "Your goal as Builder (Fix Review Comments)" in pending
    assert "DEFERRED-FINDING-ONE" in pending
    assert "DEFERRED-FINDING-TWO" in pending
    assert "Arbitration Fix Round" not in pending
    assert verdict not in pending

    # A successful fenced handoff clears the checkpoint and opens the round.
    del state["decision_pr_url"], state["decision_builder"]
    prompt = _spawn_builder_with_comments(comments, "zf-arb-fix", metadata)

    assert "Your goal as Builder (Arbitration Fix Round)" in prompt
    assert "ARBITRATION FIX ROUND - THE VERDICT BELOW IS YOUR ENTIRE SCOPE" in prompt
    # The verdict's own instructions are the brief, verbatim.
    assert "Race in `refresh()` when two cycles overlap" in prompt
    # Not the "address EVERY review comment" instruction, and none of the
    # findings the arbiter left out.
    assert "PULL REQUEST REVIEW COMMENTS TO ADDRESS" not in prompt
    assert "address every review comment" not in prompt
    assert "DEFERRED-FINDING-ONE" not in prompt
    assert "DEFERRED-FINDING-TWO" not in prompt
    assert "were DEFERRED by the arbiter" in prompt
    assert "Your goal as Builder (Fix Review Comments)" not in prompt
    assert "Your goal as Builder (Fix Precommit Failures)" not in prompt

    # Outside a live fix round (reviewer already answered the fix commit, or
    # a MERGE/ESCALATE outcome) the ordinary review-comment prompt is untouched.
    settled = _fix_round_metadata(verdict)
    settled[arb.STATE_KEY]["status"] = arb.STATUS_MERGE_APPROVED
    plain = _spawn_builder_with_comments(PRIOR_FINDINGS, "zf-arb-settled", settled)
    assert "Your goal as Builder (Fix Review Comments)" in plain
    assert "DEFERRED-FINDING-ONE" in plain
    assert "Arbitration Fix Round" not in plain

    answered = _fix_round_metadata(verdict)
    answered["review_round"] = 1
    re_reviewed = _spawn_builder_with_comments(
        PRIOR_FINDINGS, "zf-arb-answered", answered
    )
    assert "Your goal as Builder (Fix Review Comments)" in re_reviewed
    assert "Arbitration Fix Round" not in re_reviewed


def test_spawn_builder_closes_the_board_connections_it_opens():
    """Every board connection the spawn path opens is closed by the time the
    spawn returns. `with sqlite3.connect(...)` commits but never closes, and an
    open handle keeps the board file from being deleted or replaced on Windows."""
    opened = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    with patch.object(sqlite3, "connect", recording_connect):
        # While connections leak, Windows refuses to delete the board file, so
        # the helper's cleanup raises first; let the assertions name the cause.
        with contextlib.suppress(PermissionError):
            _spawn_builder_with_comments(PRIOR_FINDINGS, "zf-close-probe", None)

    # The helper's own writer, plus at least one reader on the spawn path.
    assert len(opened) >= 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_spawn_builder_arbitration_fix_round_keeps_deterministic_gate_failures():
    """A failing deterministic gate is not a deferred opinion: it stays in the prompt."""
    verdict = "[AI:zf-gatekeeper] ARBITRATION VERDICT: FIX | REQUEST: k | HEAD: x\nFix the lock leak."
    gate = (
        "zf-dispatcher",
        "[github pr] Deterministic precommit failed: ruff E501 in dispatcher/x.py",
    )
    prompt = _spawn_builder_with_comments(
        PRIOR_FINDINGS + [gate], "zf-arb-gate", _fix_round_metadata(verdict)
    )

    assert "Your goal as Builder (Arbitration Fix Round)" in prompt
    assert "Precommit failure output" in prompt
    assert "ruff E501 in dispatcher/x.py" in prompt
    assert "Fix the lock leak." in prompt
    assert "DEFERRED-FINDING-ONE" not in prompt


def test_spawn_agent_worker_orchestrator_grill_with_docs():
    """Verify zf-orchestrator spawns with Grill-with-Docs triage protocol prompt."""
    with (
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        pid, sess = spawn_agent_worker(
            task_id="zf-triage-1",
            title="[Triage] [Feature] Implement Webhook Support",
            assignee="zf-orchestrator",
            priority="P1",
            description="Add webhook dispatch on task complete",
            workspace_path="/tmp",
            branch_name="task/zf-triage-1",
        )

        assert pid == 12345
        assert mock_popen.called
        _, kwargs = mock_popen.call_args
        prompt = _prompt_from_spawn(mock_popen)

        assert "Grill-with-Docs Triage Protocol" in prompt
        assert "stateless workers, stateful substrate" in prompt
        assert "### 🎯 Grill-with-Docs: Decision Required" in prompt
        assert "Option A:" in prompt
        assert kwargs.get("env", {}).get("HERMES_PROFILE") == "zf-orchestrator"


def test_spawn_agent_worker_with_repo_alias_and_architecture():
    """Verify repo_alias, architecture context, and dependency context are injected into prompt."""
    import dispatcher

    with (
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("subprocess.Popen") as mock_popen,
        patch.object(
            dispatcher,
            "digest_board_architecture_context",
            return_value="🌐 SYSTEM ARCHITECTURE & MULTI-REPO TOPOLOGY:\n- Active Target Repository: `api-gw`",
        ),
        patch.object(
            dispatcher,
            "digest_parent_and_peer_tasks_context",
            return_value="🔗 TASK DEPENDENCIES & RELATED FEATURES:\n- Upstream Completed Dependencies:\n  * #t-1 [common-lib]: Done",
        ),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        mock_proc = MagicMock()
        mock_proc.pid = 54321
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        pid, sess = spawn_agent_worker(
            task_id="t-99",
            title="Implement Gateway Route",
            assignee="zf-builder",
            priority="P1",
            description="Add new route",
            workspace_path="/tmp",
            branch_name="task/t-99",
            board_slug="my-board",
            repo_alias="api-gw",
        )

        assert pid == 54321
        assert mock_popen.called
        prompt = _prompt_from_spawn(mock_popen)

        assert "Repository: api-gw" in prompt
        assert "SYSTEM ARCHITECTURE & MULTI-REPO TOPOLOGY" in prompt
        assert "TASK DEPENDENCIES & RELATED FEATURES" in prompt


def test_spawn_agent_worker_refuses_without_valid_workspace_path():
    """Verify that zf-builder and zf-reviewer fail-closed if workspace_path is missing or nonexistent."""
    with (
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {"ZEROFACTORY_SKIP_GIT": ""}, clear=False),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)

        # 1. zf-builder with None workspace_path
        pid, sess = spawn_agent_worker(
            task_id="t-fail-1",
            title="Fail Task",
            assignee="zf-builder",
            priority="P1",
            description="No ws",
            workspace_path=None,
            branch_name="task/t-fail-1",
        )
        assert pid is None
        assert sess is None
        assert not mock_popen.called

        # 2. zf-builder with nonexistent workspace_path
        pid, sess = spawn_agent_worker(
            task_id="t-fail-2",
            title="Fail Task",
            assignee="zf-builder",
            priority="P1",
            description="Bad ws",
            workspace_path="/path/does/not/exist/ever/12345",
            branch_name="task/t-fail-2",
        )
        assert pid is None
        assert sess is None
        assert not mock_popen.called

        # 3. zf-reviewer with None workspace_path
        pid, sess = spawn_agent_worker(
            task_id="t-fail-3",
            title="Fail Review",
            assignee="zf-reviewer",
            priority="P1",
            description="No ws",
            workspace_path=None,
            branch_name="task/t-fail-3",
        )
        assert pid is None
        assert sess is None
        assert not mock_popen.called
