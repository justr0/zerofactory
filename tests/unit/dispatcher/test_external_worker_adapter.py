import errno
import json
import subprocess
import sys

import pytest

from dispatcher.process_manager import build_shell_wrapper
from dispatcher.worker_spawner import build_worker_command


def test_external_worker_command_expands_protocol_placeholders(monkeypatch):
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", "omp")
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS",
        '["run", "--message", "{prompt}", "--cwd", "{workspace}", "{task_id}", "{role}"]',
    )

    assert build_worker_command("task-1", "/repo", "zf-builder", "/tmp/prompt.txt") == [
        "omp",
        "run",
        "--message",
        "/tmp/prompt.txt",
        "--cwd",
        "/repo",
        "task-1",
        "zf-builder",
    ]


def test_external_worker_command_preserves_literal_braces(monkeypatch):
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", "omp")
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS",
        json.dumps(
            [
                "run",
                "--config",
                '{"model":"x"}',
                "--prompt",
                "{prompt}",
                "--label",
                "literal-{unknown}",
            ]
        ),
    )

    assert build_worker_command("task-1", "/repo", "zf-builder", "/tmp/prompt.txt") == [
        "omp",
        "run",
        "--config",
        '{"model":"x"}',
        "--prompt",
        "/tmp/prompt.txt",
        "--label",
        "literal-{unknown}",
    ]


def test_external_worker_argv_survives_shell_wrapper(tmp_path, monkeypatch):
    payload = b"prompt-data-" * 25_000
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", sys.executable)
    monkeypatch.setenv(
        "ZEROFACTORY_WORKER_ARGS",
        json.dumps(
            [
                "-c",
                "import json, sys; print(json.dumps(sys.argv[1:]), file=sys.stderr); sys.stdout.buffer.write(sys.stdin.buffer.read())",
                '{"model":"x"}',
                "literal-{",
                "--prompt-file={prompt_file}",
            ]
        ),
    )

    command = build_worker_command(
        "task-1", "/repo", "zf-builder", "/tmp/worker-prompt.txt"
    )
    assert command is not None
    exit_prefix = tmp_path / "worker"
    result = subprocess.run(
        build_shell_wrapper(command, exit_prefix, report_launch=True),
        input=payload,
        check=True,
        capture_output=True,
        timeout=10,
    )

    assert result.stdout == payload
    assert json.loads(result.stderr) == [
        '{"model":"x"}',
        "literal-{",
        "--prompt-file=/tmp/worker-prompt.txt",
    ]
    assert int((tmp_path / "worker.exit").read_text()) == 0
    assert json.loads((tmp_path / "worker.spawn").read_text()) == {"started": True}
    assert (tmp_path / "worker.exit").read_text() == "0"


@pytest.mark.parametrize(
    ("worker_args", "message"),
    [
        ("{}", "JSON array"),
        ("not-json", "valid JSON"),
        (json.dumps(["\0"]), "NUL bytes"),
    ],
)
def test_external_worker_command_rejects_invalid_args(
    monkeypatch, worker_args, message
):
    monkeypatch.setenv("ZEROFACTORY_WORKER_COMMAND", "omp")
    monkeypatch.setenv("ZEROFACTORY_WORKER_ARGS", worker_args)
    with pytest.raises(OSError, match=message) as exc_info:
        build_worker_command("task", "/repo", "zf-builder", "/tmp/prompt.txt")
    assert exc_info.value.errno == errno.EINVAL


def test_standalone_dashboard_exposes_ui_and_task_api():
    from dashboard.standalone import app

    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/" in paths
    assert "/api/plugins/zerofactory/tasks" in paths
