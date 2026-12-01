"""Unit tests for dispatcher/worker_spawner.py worker spawning and session isolation."""

import contextlib

import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest

import dispatcher.process_manager as process_manager
import dispatcher.worker_spawner as worker_spawner
from dispatcher.worker_spawner import spawn_agent_worker
from dispatcher.worker_handoff import execution_token_line, token_from_prompt
import zf_wincompat
from zf_wincompat import detached_popen_kwargs


TRIAGE_COMMENT_HEADINGS = [
    ("zf-orchestrator", "### 💬 Previous Discussion & Human Responses:"),
    ("zf-goldfish", "### 💬 Previous Discussion & Revision History:"),
]


def _stdin_payload_from_proc(mock_proc: MagicMock) -> bytes:
    """Return all prompt bytes written to a native worker's stdin pipe."""
    reader = mock_proc._prompt_reader
    reader.join(timeout=5)
    assert not reader.is_alive(), "mock prompt pipe reader did not finish"
    return b"".join(mock_proc._prompt_chunks)


def _stdin_payload_from_spawn(mock_popen) -> bytes:
    return _stdin_payload_from_proc(mock_popen.return_value)


def _prompt_from_spawn(mock_popen) -> str:
    """Read the prompt through the native Hermes transport."""
    cmd = mock_popen.call_args.args[0]
    query_file = cmd[cmd.index("--query-file") + 1]
    assert query_file == "-"
    if worker_spawner.IS_WINDOWS:
        stdin_file = mock_popen.call_args.kwargs["stdin"]
        assert stdin_file is not None and stdin_file.mode == "rb"
        return Path(stdin_file.name).read_bytes().decode("utf-8")
    mock_popen.return_value.stdin.close.assert_called_once_with()
    return _stdin_payload_from_spawn(mock_popen).decode("utf-8")


def _accept_mock_pipe_writes(mock_proc: MagicMock) -> None:
    if worker_spawner.IS_WINDOWS:
        mock_proc.stdin = None
        return
    read_fd, write_fd = os.pipe()
    payload: list[bytes] = []

    def drain_pipe() -> None:
        try:
            while chunk := os.read(read_fd, 65_536):
                payload.append(chunk)
        finally:
            os.close(read_fd)

    reader = threading.Thread(
        target=drain_pipe, name="test-worker-prompt-reader", daemon=True
    )
    mock_proc.stdin.fileno.return_value = write_fd
    mock_proc.stdin.close.side_effect = lambda: os.close(write_fd)
    mock_proc._prompt_chunks = payload
    mock_proc._prompt_reader = reader
    reader.start()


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
                "(task_id TEXT, author TEXT, body TEXT, created_at INTEGER)"
            )
            conn.executemany(
                "INSERT INTO task_comments VALUES ('task-context', ?, ?, ?)",
                comments or [],
            )
            conn.execute(
                "INSERT INTO task_comments VALUES ('other-task', 'human', ?, 5)",
                ("Unrelated task comment",),
            )

    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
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
        patch.object(worker_spawner, "cleanup_process_artifacts"),
        patch.object(worker_spawner._log, "debug") as debug_log,
        patch("paths.get_hermes_home", return_value=tmp_path / "hermes"),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {"ZEROFACTORY_DB": str(db_path)}, clear=False),
        patch.dict(worker_spawner._active_workers),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        _accept_mock_pipe_writes(mock_proc)
        mock_popen.return_value = mock_proc
        spawn_agent_worker(
            task_id="task-context",
            title="Context task",
            description="Task description",
            priority="P1",
            assignee=role,
            workspace_path=str(tmp_path),
            branch_name="task/context",
            metadata=json.dumps(
                metadata
                or {"specification": "Draft specification", "revision_count": 1}
            ),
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


def test_prompt_file_preserves_crlf_bytes(tmp_path):
    prompt_path = tmp_path / "worker.prompt"
    prompt = "first line\r\nsecond line\r\n"
    payload = prompt.encode("utf-8")

    worker_spawner._write_prompt_file(prompt_path, payload)

    assert prompt_path.read_bytes() == payload
    assert prompt_path.read_bytes().decode("utf-8") == prompt


def test_large_prompt_is_readable_without_being_in_worker_argv(tmp_path, monkeypatch):
    large_description = "x" * 300_000
    hermes_home = tmp_path / "hermes"
    received: dict[str, bytes | list[str]] = {}
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )

    def fake_popen(cmd, **kwargs):
        received["cmd"] = cmd
        received["stdin_arg"] = kwargs["stdin"]
        proc = MagicMock()
        proc.pid = 777
        proc.poll.return_value = None
        _accept_mock_pipe_writes(proc)
        received["proc"] = proc
        return proc

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "build_minimal_child_env", return_value={}),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner,
            "build_shell_wrapper",
            side_effect=lambda cmd, _prefix, **_kwargs: cmd,
        ),
        patch.object(worker_spawner, "cleanup_process_artifacts"),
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
        )

    assert pid == 777
    cmd = received["cmd"]
    assert isinstance(cmd, list)
    assert cmd[cmd.index("--query-file") + 1] == "-"
    prompt_path = hermes_home / "logs" / "worker_large-prompt.prompt"
    full_prompt = prompt_path.read_text(encoding="utf-8")
    assert len(full_prompt.encode("utf-8")) > 131_072
    assert all(full_prompt not in arg for arg in cmd)
    proc = received["proc"]
    assert isinstance(proc, MagicMock)
    if worker_spawner.IS_WINDOWS:
        assert proc.stdin is None
        stdin_file = received["stdin_arg"]
        assert stdin_file.mode == "rb"
        assert Path(stdin_file.name).read_bytes() == prompt_path.read_bytes()
    else:
        stdin_payload = _stdin_payload_from_proc(proc)
        assert received["stdin_arg"] == subprocess.PIPE
        assert stdin_payload == prompt_path.read_bytes()
    if os.name == "posix":
        assert prompt_path.stat().st_mode & 0o777 == 0o600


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
        patch.object(worker_spawner, "cleanup_process_artifacts"),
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


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX stdin pipe")
def test_prompt_pipe_handles_early_exit_and_propagates_unrelated_errors():
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.stdin = os.fdopen(write_fd, "wb")

    with pytest.raises(OSError) as raised:
        worker_spawner._write_prompt_to_stdin(proc, b"prompt")

    assert raised.value.errno == errno.EPIPE
    assert not proc.stdin.closed
    proc.stdin.close()

    read_fd, write_fd = os.pipe()
    proc = MagicMock()
    proc.stdin = os.fdopen(write_fd, "wb")
    try:
        with patch.object(
            worker_spawner.os, "write", side_effect=ValueError("unrelated pipe failure")
        ):
            with pytest.raises(ValueError, match="unrelated pipe failure"):
                worker_spawner._write_prompt_to_stdin(proc, b"prompt")
        assert not proc.stdin.closed
        proc.stdin.close()
    finally:
        os.close(read_fd)


def test_spawn_returns_while_real_worker_is_running_and_stop_cleans_tree(
    tmp_path, monkeypatch
):
    hermes_home = tmp_path / "hermes"
    ready = tmp_path / "worker-ready"
    release = tmp_path / "worker-release"
    task_id = "launch-handshake"
    worker_code = (
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ready, release = map(pathlib.Path, sys.argv[1:])\n"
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
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", sys.executable)
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS",
        json.dumps(["-c", worker_code, str(ready), str(release)]),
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
            )
            assert pid is not None
            proc = worker_spawner._active_workers[task_id]
            assert proc.poll() is None
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            child_pid = int(ready.read_text(encoding="utf-8"))
            assert process_manager.is_pid_alive(child_pid)

            process_manager.stop_task_worker(task_id)

            assert proc.poll() is not None
            deadline = time.monotonic() + 3
            while (
                process_manager.is_pid_alive(child_pid) and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert not process_manager.is_pid_alive(child_pid)

        finally:
            release.touch(exist_ok=True)
            process_manager.stop_task_worker(task_id)


def test_worker_exits_126_and_127_are_not_exec_failures(tmp_path):
    for exit_code in (126, 127):
        prefix = tmp_path / f"worker-{exit_code}"
        cmd = [sys.executable, "-c", f"raise SystemExit({exit_code})"]
        result = subprocess.run(
            process_manager.build_shell_wrapper(cmd, prefix, report_launch=True)
        )
        assert result.returncode == exit_code
        assert json.loads(Path(f"{prefix}.spawn").read_text()) == {"started": True}


@pytest.mark.parametrize(
    ("report", "expected_errno", "is_exec_failure"),
    [
        ('{"started":true}', None, False),
        (f'{{"started":false,"errno":{errno.ENOENT}}}', errno.ENOENT, True),
        ('{"errno":null}', errno.EIO, False),
        ('{"started":false}', errno.EIO, False),
        ('{"started":true,"errno":2}', errno.EIO, False),
        ('{"started":false,"errno":true}', errno.EIO, False),
        ('{"started":true,"extra":"unknown"}', errno.EIO, False),
        ('{"started":false,"errno":2,"extra":true}', errno.EIO, False),
        ('{"started":true,"started":false,"errno":2}', errno.EIO, False),
    ],
)
def test_worker_launch_report_requires_explicit_valid_state(
    tmp_path, report, expected_errno, is_exec_failure
):
    status_path = tmp_path / "worker.spawn"
    status_path.write_text(report, encoding="utf-8")
    proc = MagicMock()

    try:
        worker_spawner._wait_for_worker_launch(status_path, proc)
    except OSError as exc:
        assert expected_errno is not None
        assert exc.errno == expected_errno
        assert isinstance(exc, worker_spawner._WorkerExecFailure) is is_exec_failure
    else:
        assert expected_errno is None

    assert proc.wait.call_count == int(is_exec_failure)


def test_worker_launch_report_rejects_duplicate_keys_on_race_reread(
    tmp_path, monkeypatch
):
    status_path = tmp_path / "worker.spawn"
    reads = 0
    real_read_text = Path.read_text

    def read_status_with_race(path, *args, **kwargs):
        nonlocal reads
        if path == status_path:
            reads += 1
            if reads == 1:
                raise FileNotFoundError(status_path)
            return '{"started":true,"started":false,"errno":2}'
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_status_with_race)
    proc = MagicMock()
    proc.poll.return_value = 1

    with pytest.raises(OSError) as raised:
        worker_spawner._wait_for_worker_launch(status_path, proc)

    assert reads == 2
    assert raised.value.errno == errno.EIO
    assert not isinstance(raised.value, worker_spawner._WorkerExecFailure)
    proc.wait.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize(
    "report_payload",
    [None, '{"errno":null}', '{"started":false}', '{"started":true,"errno":2}'],
    ids=["missing", "null-errno", "missing-errno", "conflicting"],
)
def test_invalid_launch_report_terminates_live_worker_process_group(
    tmp_path, monkeypatch, report_payload
):
    ready = tmp_path / "invalid-report-worker.pid"
    hermes_home = tmp_path / "hermes-home"
    worker_code = (
        "import os, pathlib, sys, time\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()))\n"
        "temporary.replace(ready)\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "invalid.db"))
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", sys.executable)
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS", json.dumps(["-c", worker_code, str(ready)])
    )
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    real_wait_for_launch = worker_spawner._wait_for_worker_launch

    def corrupt_launch_report(status_path, proc):
        real_wait_for_launch(status_path, proc)
        deadline = time.monotonic() + 3
        while (
            not ready.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "worker did not start before its report was corrupted"
        if report_payload is None:
            status_path.unlink()
            raise OSError(errno.EIO, "simulated missing worker launch report")
        status_path.write_text(report_payload, encoding="utf-8")
        real_wait_for_launch(status_path, proc)

    real_popen = subprocess.Popen
    spawned = []

    def capture_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    try:
        with (
            patch.object(worker_spawner, "_d", return_value=digest),
            patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
            patch("paths.get_hermes_home", return_value=hermes_home),
            patch.object(
                worker_spawner,
                "_wait_for_worker_launch",
                side_effect=corrupt_launch_report,
            ),
            patch.object(
                worker_spawner,
                "_terminate_detached_worker_group",
                wraps=worker_spawner._terminate_detached_worker_group,
            ) as terminate_tree,
            patch.object(worker_spawner.subprocess, "Popen", side_effect=capture_popen),
            patch.dict(worker_spawner._active_workers, clear=True),
        ):
            with pytest.raises(OSError) as raised:
                spawn_agent_worker(
                    task_id="invalid-launch-report",
                    title="Invalid launch report",
                    description="Unknown launch state must not orphan a worker",
                    priority="P1",
                    assignee="zf-builder",
                    workspace_path=str(tmp_path),
                    branch_name="task/invalid-launch-report",
                )

            assert raised.value.errno == errno.EIO
            assert len(spawned) == 1
            proc = spawned[0]
            terminate_tree.assert_called_once_with(proc.pid, proc)
            assert "invalid-launch-report" not in worker_spawner._active_workers
    finally:
        if spawned:
            proc = spawned[0]
            if proc.poll() is None:
                process_manager.terminate_process_group(None, proc.pid, grace=0)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    child_pid = int(ready.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 3
    while process_manager.is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not process_manager.is_pid_alive(child_pid)


def test_missing_native_executable_preserves_enoent_for_large_prompt(
    tmp_path, monkeypatch
):
    hermes_home = tmp_path / "hermes"
    large_description = "x" * 300_000
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
        check_unresolved_conflicts_safe=lambda *args, **kwargs: (True, [], ""),
    )
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_ARGS", raising=False)

    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen] = []

    def capture_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "build_minimal_child_env", return_value={}),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch.object(
            worker_spawner,
            "resolve_hermes_bin",
            return_value=str(tmp_path / "missing-hermes"),
        ),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch.object(
            worker_spawner, "_terminate_detached_worker_group"
        ) as terminate_tree,
        patch.object(worker_spawner.subprocess, "Popen", side_effect=capture_popen),
    ):
        with pytest.raises(OSError) as raised:
            spawn_agent_worker(
                task_id="missing-native",
                title="Missing native executable",
                description=large_description,
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path),
                branch_name="task/missing-native",
            )

    assert len(large_description.encode("utf-8")) > 131_072
    assert raised.value.errno == errno.ENOENT
    terminate_tree.assert_not_called()
    status_path = hermes_home / "logs" / "worker_missing-native.spawn"
    assert json.loads(status_path.read_text(encoding="utf-8")) == {
        "started": False,
        "errno": errno.ENOENT,
    }
    assert len(spawned) == 1
    assert spawned[0].poll() is not None
    if worker_spawner.IS_WINDOWS:
        assert spawned[0].stdin is None
    else:
        assert spawned[0].stdin is not None and spawned[0].stdin.closed


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_missing_launch_report_terminates_live_worker_process_group(
    tmp_path, monkeypatch
):
    ready = tmp_path / "missing-report-worker.pid"
    hermes_home = tmp_path / "hermes-home"
    worker_code = (
        "import os, pathlib, sys, time\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()))\n"
        "temporary.replace(ready)\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", sys.executable)
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS", json.dumps(["-c", worker_code, str(ready)])
    )
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)

    real_wait_for_launch = worker_spawner._wait_for_worker_launch

    def remove_launch_report(status_path, proc):
        real_wait_for_launch(status_path, proc)
        deadline = time.monotonic() + 3
        while (
            not ready.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "worker did not start before its report was removed"
        status_path.unlink()
        raise OSError(errno.EIO, "simulated missing worker launch report")

    real_popen = subprocess.Popen
    spawned = []

    def capture_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    try:
        with (
            patch.object(worker_spawner, "_d", return_value=digest),
            patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
            patch("paths.get_hermes_home", return_value=hermes_home),
            patch.object(
                worker_spawner,
                "_wait_for_worker_launch",
                side_effect=remove_launch_report,
            ),
            patch.object(
                worker_spawner,
                "_terminate_detached_worker_group",
                wraps=worker_spawner._terminate_detached_worker_group,
            ) as terminate_tree,
            patch.object(worker_spawner.subprocess, "Popen", side_effect=capture_popen),
            patch.dict(worker_spawner._active_workers, clear=True),
        ):
            with pytest.raises(OSError, match="simulated missing worker launch report"):
                spawn_agent_worker(
                    task_id="missing-launch-report",
                    title="Missing launch report",
                    description="The wrapper must not orphan this worker",
                    priority="P1",
                    assignee="zf-builder",
                    workspace_path=str(tmp_path),
                    branch_name="task/missing-launch-report",
                )

            assert len(spawned) == 1
            proc = spawned[0]
            terminate_tree.assert_called_once_with(proc.pid, proc)
            assert proc.poll() is not None
            assert "missing-launch-report" not in worker_spawner._active_workers
    finally:
        if spawned:
            proc = spawned[0]
            if proc.poll() is None:
                process_manager.terminate_process_group(None, proc.pid, grace=0)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    child_pid = int(ready.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 3
    while process_manager.is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not process_manager.is_pid_alive(child_pid)


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX stdin pipe")
@pytest.mark.parametrize("marker_probe_error", [False, True])
def test_prompt_epipe_exit_marker_preserves_or_cleans_worker(
    tmp_path, monkeypatch, marker_probe_error
):
    hermes_home = tmp_path / "hermes-home"
    digest = SimpleNamespace(
        digest_board_memories_context=lambda *args, **kwargs: "",
        digest_board_architecture_context=lambda *args, **kwargs: "",
        digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
    )
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_ARGS", raising=False)

    proc = MagicMock()
    proc.pid = 777
    proc.poll.return_value = None
    exit_marker = hermes_home / "logs" / "worker_prompt-epipe-exit-marker.exit"

    def publish_exit_marker(status_path, _proc):
        status_path.write_text('{"started":true}', encoding="utf-8")
        status_path.with_suffix(".exit").write_text("1", encoding="utf-8")

    def broken_pipe(proc, _prompt):
        assert proc.poll() is None
        proc.stdin.close()
        if marker_probe_error:
            real_exists = Path.exists

            def fail_exit_marker_probe(path):
                if path == exit_marker:
                    raise OSError(errno.EIO, "simulated exit-marker probe failure")
                return real_exists(path)

            monkeypatch.setattr(Path, "exists", fail_exit_marker_probe)
        raise BrokenPipeError(errno.EPIPE, "worker closed stdin")

    with (
        patch.object(worker_spawner, "_d", return_value=digest),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value=sys.executable),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch("paths.get_hermes_home", return_value=hermes_home),
        patch.object(
            worker_spawner,
            "_wait_for_worker_launch",
            side_effect=publish_exit_marker,
        ),
        patch.object(worker_spawner, "_write_prompt_to_stdin", side_effect=broken_pipe),
        patch.object(
            worker_spawner, "_terminate_detached_worker_group"
        ) as terminate_group,
        patch("subprocess.Popen", return_value=proc),
        patch.dict(worker_spawner._active_workers, clear=True),
    ):

        def launch_worker():
            return spawn_agent_worker(
                task_id="prompt-epipe-exit-marker",
                title="Prompt EPIPE",
                description="Preserve the fast worker exit for the reaper",
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path),
                branch_name="task/prompt-epipe",
            )

        if marker_probe_error:
            with pytest.raises(BrokenPipeError) as raised:
                launch_worker()
            assert raised.value.errno == errno.EPIPE
            assert "prompt-epipe-exit-marker" not in worker_spawner._active_workers
        else:
            pid, _session = launch_worker()
            assert worker_spawner._active_workers["prompt-epipe-exit-marker"] is proc

    assert proc.poll.call_count == 1
    assert exit_marker.read_text(encoding="utf-8") == "1"
    if marker_probe_error:
        terminate_group.assert_called_once_with(proc.pid, proc)
        assert proc.stdin.closed
    else:
        assert pid == proc.pid
        terminate_group.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX stdin pipe")
def test_nonreading_live_worker_times_out_and_is_cleaned_up(tmp_path, monkeypatch):
    ready = tmp_path / "nonreader-ready"
    worker_code = (
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(ready)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **detached_popen_kwargs(),
    )
    monkeypatch.setattr(worker_spawner, "_PROMPT_STDIN_DELIVERY_TIMEOUT_SECONDS", 0.1)
    try:
        deadline = time.monotonic() + 3
        while (
            not ready.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "non-reading worker did not reach its ready state"

        with pytest.raises(OSError) as raised:
            worker_spawner._write_prompt_to_stdin(proc, b"x" * 300_000)

        assert proc.stdin is not None and not proc.stdin.closed
    finally:
        if proc.poll() is None:
            process_manager.terminate_process_group(proc, proc.pid, grace=0)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_spawn_prompt_timeout_terminates_worker_process_group(tmp_path, monkeypatch):
    ready = tmp_path / "timeout-descendant.pid"
    hermes = tmp_path / "hermes"
    hermes.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    stdin=sys.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"pathlib.Path({str(ready)!r}).write_text(str(child.pid))\n",
    )
    hermes.chmod(0o755)
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_COMMAND", raising=False)
    monkeypatch.delenv("ZEROFACTORY_WORKER_ARGS", raising=False)
    monkeypatch.setattr(worker_spawner, "_PROMPT_STDIN_DELIVERY_TIMEOUT_SECONDS", 0.2)

    real_wait_for_launch = worker_spawner._wait_for_worker_launch

    def wait_for_descendant(status_path, proc):
        real_wait_for_launch(status_path, proc)
        deadline = time.monotonic() + 5
        while (
            not ready.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "Hermes test process did not start its descendant"
        proc.wait(timeout=5)
        assert status_path.with_suffix(".exit").is_file()

    real_popen = subprocess.Popen
    spawned = []

    def capture_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    task_id = "prompt-timeout-tree"
    stdin_open_at_termination = []
    exit_marker = tmp_path / "hermes-home" / "logs" / f"worker_{task_id}.exit"
    exit_marker_probes = []
    real_path_exists = Path.exists

    def tracked_path_exists(path):
        if path == exit_marker:
            exit_marker_probes.append(path)
            raise OSError(errno.EIO, "exit marker must not be probed on timeout")
        return real_path_exists(path)

    real_terminate_group = worker_spawner._terminate_detached_worker_group

    def terminate_and_record_stdin_state(pgid, proc):
        stdin_open_at_termination.append(not spawned[0].stdin.closed)
        return real_terminate_group(pgid, proc)

    with (
        patch.object(
            worker_spawner,
            "_d",
            return_value=SimpleNamespace(
                digest_board_memories_context=lambda *args, **kwargs: "",
                digest_board_architecture_context=lambda *args, **kwargs: "",
                digest_parent_and_peer_tasks_context=lambda *args, **kwargs: "",
            ),
        ),
        patch.object(worker_spawner, "resolve_profile_state_db", return_value=None),
        patch.object(worker_spawner, "resolve_hermes_bin", return_value=str(hermes)),
        patch.object(
            worker_spawner, "is_unattended_approvals_enabled", return_value=False
        ),
        patch("paths.get_hermes_home", return_value=tmp_path / "hermes-home"),
        patch.object(
            worker_spawner,
            "_wait_for_worker_launch",
            side_effect=wait_for_descendant,
        ),
        patch.object(
            worker_spawner,
            "_terminate_detached_worker_group",
            side_effect=terminate_and_record_stdin_state,
        ) as terminate_tree,
        patch.object(worker_spawner, "cleanup_process_artifacts"),
        patch.object(Path, "exists", tracked_path_exists),
        patch.object(worker_spawner.subprocess, "Popen", side_effect=capture_popen),
        patch.dict(worker_spawner._active_workers),
    ):
        with pytest.raises(OSError) as raised:
            spawn_agent_worker(
                task_id=task_id,
                title="Prompt timeout",
                description="x" * 300_000,
                priority="P1",
                assignee="zf-builder",
                workspace_path=str(tmp_path),
                branch_name="task/prompt-timeout",
            )

        assert raised.value.errno == errno.ETIMEDOUT
        assert task_id not in worker_spawner._active_workers

    proc = spawned[0]
    descendant_pid = int(ready.read_text(encoding="utf-8"))
    terminate_tree.assert_called_once_with(proc.pid, proc)
    assert stdin_open_at_termination == [True]
    assert exit_marker_probes == []
    assert proc.poll() is not None
    deadline = time.monotonic() + 3
    while process_manager.is_pid_alive(descendant_pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not process_manager.is_pid_alive(descendant_pid)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_detached_worker_group_cleanup_never_falls_back_to_pid(monkeypatch):
    pgid = 777
    proc = MagicMock()

    with (
        patch.object(worker_spawner.os, "getpgrp", return_value=999),
        patch.object(
            worker_spawner.os, "killpg", side_effect=ProcessLookupError
        ) as kill_group,
        patch.object(worker_spawner.os, "kill") as kill_pid,
    ):
        worker_spawner._terminate_detached_worker_group(pgid, proc)

    kill_group.assert_called_once_with(pgid, 0)
    kill_pid.assert_not_called()
    proc.wait.assert_not_called()
    with (
        patch.object(worker_spawner.os, "killpg") as kill_group,
        patch.object(worker_spawner.os, "kill") as kill_pid,
    ):
        worker_spawner._terminate_detached_worker_group(1, proc)

    kill_group.assert_not_called()
    kill_pid.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX stdin pipe")
def test_prompt_timeout_does_not_leak_writer_when_descendant_inherits_stdin(
    tmp_path, monkeypatch
):
    ready = tmp_path / "inherited-stdin-ready"
    worker_code = (
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=sys.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(ready)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **detached_popen_kwargs(),
    )
    descendant_pid = None
    monkeypatch.setattr(worker_spawner, "_PROMPT_STDIN_DELIVERY_TIMEOUT_SECONDS", 0.2)
    try:
        deadline = time.monotonic() + 3
        while (
            not ready.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "worker did not start its stdin-inheriting descendant"
        proc.wait(timeout=3)
        descendant_pid = int(ready.read_text())
        assert process_manager.is_pid_alive(descendant_pid)

        started = time.monotonic()
        with pytest.raises(OSError) as raised:
            worker_spawner._write_prompt_to_stdin(proc, b"x" * 300_000)
        elapsed = time.monotonic() - started

        assert raised.value.errno == errno.ETIMEDOUT
        assert elapsed < 2
        assert proc.stdin is not None and not proc.stdin.closed
        assert not any(
            thread.name == "worker-prompt-writer" and thread.is_alive()
            for thread in threading.enumerate()
        )
    finally:
        if descendant_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(descendant_pid, signal.SIGTERM)
        if proc.poll() is None:
            process_manager.terminate_process_group(proc, proc.pid, grace=0)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()


def test_spawn_agent_worker_cmd_and_session_isolation(tmp_path):
    """Verify platform-specific argv, detach options, and session matching."""
    tmp_ws = tmp_path / "workspace"
    tmp_ws.mkdir()
    hermes_home = tmp_path / "hermes&home"

    for windows in (False, True) if os.name == "posix" else (True,):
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

        import dispatcher

        with (
            patch.object(worker_spawner, "IS_WINDOWS", windows),
            patch.object(zf_wincompat, "IS_WINDOWS", windows),
            patch.object(process_manager, "IS_WINDOWS", windows),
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
            patch("subprocess.Popen") as mock_popen,
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
            mock_proc = MagicMock()
            mock_proc.pid = 99999
            mock_proc.poll.return_value = None
            _accept_mock_pipe_writes(mock_proc)
            mock_popen.return_value = mock_proc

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
            assert mock_popen.called
            args, kwargs = mock_popen.call_args
            prompt_file_path = hermes_home / "logs" / "worker_zf-mine.prompt"
            prompt = prompt_file_path.read_text(encoding="utf-8")
            # The prompt is the other half of the handoff token (worker_handoff): a
            # worker's shell commands never see the env injected below.
            assert prompt.splitlines()[:2] == [
                "Handoff token for this dispatch: pass it as `--execution-id` to every "
                "`hermes zerofactory move` you run.",
                execution_token_line("exec-current"),
            ]
            query_file = "-"
            native_cmd = [
                sys.executable,
                "-p",
                "zf-reviewer",
                "--cli",
                "chat",
                "--query-file",
                query_file,
            ]
            assert _prompt_from_spawn(mock_popen) == prompt
            exit_prefix = hermes_home / "logs" / "worker_zf-mine"
            cmd = args[0]
            assert all(prompt not in arg for arg in cmd)
            assert str(prompt_file_path) not in cmd
            if windows:
                stdin_file = kwargs["stdin"]
                assert stdin_file.mode == "rb"
                assert (
                    Path(stdin_file.name).read_bytes() == prompt_file_path.read_bytes()
                )
                assert mock_proc.stdin is None
                assert cmd == [
                    sys.executable,
                    str(Path(worker_spawner.__file__).with_name("_worker_wrapper.py")),
                    str(exit_prefix),
                    "--report-launch",
                    *native_cmd,
                ]
                expected_isolation = {"creationflags": 0x08000200}
            else:
                assert kwargs["stdin"] == subprocess.PIPE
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

            env = kwargs.get("env", {})

            isolation_kwargs = {
                key: kwargs[key]
                for key in ("start_new_session", "creationflags")
                if key in kwargs
            }
            assert isolation_kwargs == expected_isolation
            assert isolation_kwargs == detached_popen_kwargs()
            assert env.get("HERMES_PROFILE") == "zf-reviewer"
            assert env.get("ZEROFACTORY_WORKER_EXECUTION_ID") == "exec-current"


def test_spawn_agent_worker_cleans_artifacts():
    """Verify spawn_agent_worker calls cleanup_process_artifacts and builds wrapper."""
    with (
        tempfile.TemporaryDirectory() as tmp_ws,
        patch("dispatcher.worker_spawner.cleanup_process_artifacts") as mock_cleanup,
        patch(
            "dispatcher.worker_spawner.build_shell_wrapper",
            wraps=lambda cmd, prefix, **_kwargs: ["wrapped"] + cmd,
        ) as mock_wrap,
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch("subprocess.Popen") as mock_popen,
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        mock_proc = MagicMock()
        mock_proc.pid = 1111
        mock_proc.poll.return_value = 0
        _accept_mock_pipe_writes(mock_proc)
        mock_popen.return_value = mock_proc

        spawn_agent_worker(
            task_id="t-clean",
            title="Clean test",
            assignee="zf-builder",
            priority="P1",
            description="desc",
            workspace_path=tmp_ws,
            branch_name="task/t-clean",
        )

        mock_cleanup.assert_called_once_with("t-clean")
        assert mock_wrap.called
        args, _ = mock_popen.call_args
        assert args[0][0] == "wrapped"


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
            _accept_mock_pipe_writes(mock_proc)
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
            _accept_mock_pipe_writes(mock_proc)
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
    """A FIX verdict is the builder's whole brief: prior findings it did not
    repeat are deferred and must not be presented as work to do."""
    from dispatcher import review_cap_arbitration as arb

    verdict = (
        "[AI:zf-gatekeeper] ARBITRATION VERDICT: FIX | REQUEST: arbitration|HEAD: x\n"
        "1. Race in `refresh()` when two cycles overlap - repro: run two dispatch "
    )
    prompt = _spawn_builder_with_comments(
        PRIOR_FINDINGS, "zf-arb-fix", _fix_round_metadata(verdict.rstrip() + " cycles.")
    )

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
        _accept_mock_pipe_writes(mock_proc)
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
        args, kwargs = mock_popen.call_args
        cmd = args[0]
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
        _accept_mock_pipe_writes(mock_proc)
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
        args, _ = mock_popen.call_args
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
