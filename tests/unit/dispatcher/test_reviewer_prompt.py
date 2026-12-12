"""Reviewer prompt contract: the dispatcher owns the review-round budget.

A reviewer worker must be able to resolve every round statement on the PR from the
``Review Round`` header alone, and must have a verdict for a clean PR that does not
send the task back to the builder when a human has to authorise the merge.
"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dispatcher import process_manager, worker_spawner
from dispatcher.worker_spawner import spawn_agent_worker


def mock_worker_identity(pid: int, db_path: Path, token: str) -> dict:
    return {
        "version": process_manager._WORKER_IDENTITY_VERSION,
        "db_path": str(db_path.resolve()),
        "pid": pid,
        "pgid": pid,
        "start_time": 7,
        "boot_id": "test-boot",
        "pid_namespace": [1, 7],
        "token": token,
    }


@contextmanager
def mock_native_worker(db_path: Path, *, pid: int = 1234):
    """Use real prompt construction, transport and registration with a mock child."""
    proc = MagicMock(pid=pid)
    proc.poll.return_value = None
    prompts = []
    proc.delivered_prompts = prompts

    def capture_prompt(_argv, *, stdin, **_kwargs):
        prompts.append(stdin.read())
        return proc

    with (
        patch.dict(
            os.environ,
            {
                "ZEROFACTORY_DB": str(db_path),
                "HERMES_HOME": str(db_path.parent / "hermes"),
            },
        ),
        patch.dict(process_manager._active_workers, clear=True),
        # The temporary workspace has no Git context; keep its probe out of Popen.
        patch("dispatcher.digest_reviewer_git_context", return_value=""),
        patch("subprocess.Popen", return_value=proc, side_effect=capture_prompt) as popen,
        patch.object(worker_spawner, "IS_WINDOWS", False),
        patch.object(worker_spawner, "_wait_for_worker_launch"),
        patch.object(
            worker_spawner, "worker_identity_capture_supported", return_value=True
        ),
        patch.object(
            worker_spawner,
            "_worker_identity_for_process",
            side_effect=lambda proc, db, token: mock_worker_identity(proc.pid, db, token),
        ),
        patch("dispatcher.resolve_profile_state_db", return_value=None),
    ):
        os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
        os.environ.pop("ZEROFACTORY_WORKER_COMMAND", None)
        yield popen


def prompt_from_native_worker(popen) -> str:
    popen.assert_called_once()
    argv = popen.call_args.args[0]
    assert argv[argv.index("--query-file") + 1] == "-"
    (prompt,) = popen.return_value.delivered_prompts
    return prompt.decode()


def _reviewer_prompt(
    tmp_path, monkeypatch, *, automerge, metadata=None, max_rounds=None
):
    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE boards (slug TEXT PRIMARY KEY, automerge INTEGER)")
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, assignee TEXT, "
        "tags TEXT, metadata TEXT, repo_alias TEXT)"
    )
    conn.execute(
        "INSERT INTO boards VALUES ('test-board', ?)", (1 if automerge else 0,)
    )
    # The dispatcher's claim stores the execution identity before the spawn.
    conn.execute(
        "INSERT INTO tasks VALUES ('t1', 'running', 'zf-reviewer', '[]', ?, 'main-repo')",
        (__import__("json").dumps(metadata or {}),),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    if max_rounds is None:
        monkeypatch.delenv("ZEROFACTORY_MAX_REVIEW_ROUNDS", raising=False)
    else:
        monkeypatch.setenv("ZEROFACTORY_MAX_REVIEW_ROUNDS", str(max_rounds))

    with (
        mock_native_worker(db_file) as mock_popen,
        patch(
            "dispatcher.check_unresolved_conflicts_safe", return_value=(True, [], "")
        ),
    ):
        spawn_agent_worker(
            task_id="t1",
            title="Fix bug",
            description="Fixing something",
            priority="P1",
            assignee="zf-reviewer",
            workspace_path=str(tmp_path),
            branch_name="task/t1",
            board_slug="test-board",
            metadata=__import__("json").dumps(metadata or {}),
        )
    return prompt_from_native_worker(mock_popen)


def test_header_is_the_only_round_count(tmp_path, monkeypatch):
    """The prompt tells the reviewer that older round statements on the PR are superseded."""
    prompt = _reviewer_prompt(
        tmp_path, monkeypatch, automerge=False, metadata={"review_round": 1}
    )
    assert "Review Round: Round 2 of 2\n" in prompt
    assert (
        "The `Review Round` header above is the only round count that applies" in prompt
    )
    assert "superseded" in prompt


def test_default_budget_is_two_rounds(tmp_path, monkeypatch):
    """No env override: the header reports a budget of two rounds."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=False)
    assert "Review Round: Round 1 of 2\n" in prompt


def test_changes_requested_in_any_round(tmp_path, monkeypatch):
    """Defects are recorded as changes-requested in every round, the last one included."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=False)
    assert (
        "Defects remain (in ANY round, including Round 2): run `hermes zerofactory block t1 "
        "--reason 'changes-requested'`" in prompt
    )
    assert "Never hand a defect to a human yourself" in prompt


@pytest.mark.parametrize("automerge", [True, False])
def test_human_merge_authorization_verdict(tmp_path, monkeypatch, automerge):
    """A clean PR in a repo that requires human merge authorisation gets human-gate, not approved."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=automerge)
    assert "requires a human's explicit merge authorization" in prompt
    assert "hermes zerofactory block t1 --reason 'human-gate'" in prompt
    assert "No code changes requested." in prompt


def test_no_automerge_parks_a_clean_pr_for_human_merge(tmp_path, monkeypatch):
    """With auto-merge off, 'approved' no longer means the dispatcher will merge."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=False)
    assert "🚨 CRITICAL: AUTO-MERGE ACTIVE" not in prompt
    assert "Auto-Merge is ACTIVE" not in prompt
    assert (
        "run `hermes zerofactory block t1 --reason 'approved'` (the task will be assigned to "
        "human for review/merge" in prompt
    )


def test_automerge_on_announces_that_approval_merges(tmp_path, monkeypatch):
    """With auto-merge on, the reviewer is told its approval merges the PR."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=True)
    assert "🚨 CRITICAL: AUTO-MERGE ACTIVE" in prompt
    assert (
        "Auto-Merge is ACTIVE: the dispatcher will automatically merge this PR"
        in prompt
    )


def test_exactly_one_verdict_line_per_outcome(tmp_path, monkeypatch):
    """Three outcomes, three verdict lines; nothing else tells the reviewer to block."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=False)
    assert (
        prompt.count("hermes zerofactory block t1 --reason") == 4
    )  # header + 3 outcomes
    assert prompt.count("record ONE verdict") == 1


def test_verdicts_carry_the_dispatch_token(tmp_path, monkeypatch):
    """Each verdict spells out the token ahead of a stale one in the shell environment."""
    token = "e" * 32
    prompt = _reviewer_prompt(
        tmp_path, monkeypatch, automerge=False, metadata={"worker_execution_id": token}
    )
    for reason in ("changes-requested", "human-gate", "approved"):
        assert prompt.count(f"--reason '{reason}' --execution-id {token}`") == 1


def test_github_writes_are_gated_on_a_tracked_dispatch_probe(tmp_path, monkeypatch):
    """A late background-process notification can revive a retired session; the
    prompt must make it probe the board before its first GitHub write so a
    turn-cap revival can never post a duplicate or contradictory review."""
    prompt = _reviewer_prompt(tmp_path, monkeypatch, automerge=False)
    assert "CONFIRM YOUR DISPATCH IS STILL TRACKED BEFORE ANY GITHUB WRITE" in prompt
    assert "worker_failed" in prompt
    assert "hermes zerofactory move t1 running" in prompt
    assert "no matching dispatcher-tracked worker execution" in prompt
    # The guard is injected before the GitHub-write steps it protects.
    guard_at = prompt.index("CONFIRM YOUR DISPATCH IS STILL TRACKED")
    assert guard_at < prompt.index("4. Submit your review feedback on GitHub")
