"""The legacy reviewer may adopt only the Git head approved for native publication."""

import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest

import dispatcher
from dispatcher import native_lane, scheduler


_TASK = "native-review"
_BOARD = "pin-test"
_ALIAS = "review"
_REPOSITORY = "example/native-review-pin"
_ORIGIN = f"https://github.com/{_REPOSITORY}.git"
_PR = f"https://github.com/{_REPOSITORY}/pull/42"
_BRANCH = f"task/{_TASK}"
_REF = f"refs/heads/{_BRANCH}"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=5
    ).stdout.strip()


@dataclass(frozen=True)
class _Publication:
    db: Path
    repo: Path
    workspace: Path
    base: str
    head: str

    def setup(self) -> str | None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return dispatcher.setup_worktree(
                conn.cursor(),
                _TASK,
                "Review native publication",
                "zf-reviewer",
                None,
                self.db,
                board_slug=_BOARD,
                repo_alias=_ALIAS,
            )

    def task(self) -> dict:
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (_TASK,)).fetchone()
            return dict(row)


@pytest.fixture
def publication(initialized_db, git_repo, tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    repo = root / _BOARD / "repos" / _ALIAS
    workspace = root / _BOARD / "worktrees" / _TASK / _ALIAS
    repo.parent.mkdir(parents=True)
    git_repo.rename(repo)
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(root))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delenv("ZEROFACTORY_SKIP_GIT", raising=False)
    monkeypatch.setattr(
        dispatcher, "sync_repo_main", lambda _, default_branch: default_branch
    )
    _git(repo, "remote", "add", "origin", _ORIGIN)
    base = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    head = _git(repo, "commit-tree", tree, "-p", base, "-m", "Approved artifact")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    _git(repo, "update-ref", _REF, head)
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES (?, 1, 1)",
            (_BOARD,),
        )
        conn.execute(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, "
            "target_branch, created_at, updated_at) VALUES (?, ?, ?, 'main', 1, 1)",
            (_BOARD, _ALIAS, _ORIGIN),
        )
        conn.execute(
            "INSERT INTO tasks (id, title, board_slug, status, assignee, tenant, "
            "created_at, updated_at) "
            "VALUES (?, 'Review native publication', ?, 'blocked', 'human', NULL, 1, 1)",
            (_TASK, _BOARD),
        )
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, drained, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'incarnation', 1, '[]', '[]', 'packaged', 1, 1)",
            (
                _TASK,
                _BOARD,
                str(tmp_path / "sandbox"),
                str(tmp_path / "state"),
                str(tmp_path / "cgroup"),
            ),
        )
        job = conn.execute(
            "SELECT * FROM native_jobs WHERE task_id = ?", (_TASK,)
        ).fetchone()
        native_lane._archive_native_job(conn, job, 3, "packaged")
        conn.execute(
            "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', "
            "repo_alias = ?, branch_name = ?, pr_url = ?, tags = '[\"hitl\"]' WHERE id = ?",
            (_ALIAS, _BRANCH, _PR, _TASK),
        )
        conn.execute(
            "INSERT INTO native_publications (task_id, board_slug, repo_alias, "
            "repository, target_branch, task_branch, base_sha, head_sha, artifact_sha256, pr_url) "
            "VALUES (?, ?, ?, ?, 'main', ?, ?, ?, ?, ?)",
            (_TASK, _BOARD, _ALIAS, _REPOSITORY, _BRANCH, base, head, "a" * 64, _PR),
        )
    return _Publication(initialized_db, repo, workspace, base, head)


def _change_ref(publication, change):
    if change == "moved":
        _git(publication.repo, "update-ref", _REF, publication.base, publication.head)
        return publication.base
    if change == "deleted":
        _git(publication.repo, "update-ref", "-d", _REF, publication.head)
        return ""
    if change == "symbolic":
        exact_alias = "refs/heads/approved-but-not-task"
        _git(publication.repo, "update-ref", exact_alias, publication.head)
        _git(publication.repo, "symbolic-ref", _REF, exact_alias)
        return publication.head
    assert change == "detached"
    _git(publication.workspace, "checkout", "--detach", publication.head)
    return publication.head


@pytest.mark.parametrize("change", ["moved", "deleted", "symbolic"])
def test_setup_never_substitutes_a_changed_publication_ref(publication, change):
    expected_ref = _change_ref(publication, change)

    assert publication.setup() is None

    assert not publication.workspace.exists()
    assert publication.task()["workspace_path"] is None
    assert (
        _git(publication.repo, "for-each-ref", "--format=%(objectname)", _REF)
        == expected_ref
    )
    if change == "symbolic":
        assert (
            _git(publication.repo, "symbolic-ref", _REF)
            == "refs/heads/approved-but-not-task"
        )


def _dispatch(publication, monkeypatch):
    spawn = Mock(return_value=(None, None))
    monkeypatch.setattr(dispatcher, "spawn_agent_worker", spawn)
    monkeypatch.setattr(
        scheduler, "_poll_pr_and_route_review", lambda *args, **kwargs: False
    )
    result = dispatcher.run_dispatch_cycle(publication.db)
    assert result["ok"] and not result.get("skipped"), result
    return spawn


def test_dispatch_passes_the_approved_attached_checkout_to_reviewer(
    publication, monkeypatch
):
    spawn = _dispatch(publication, monkeypatch)

    spawn.assert_called_once()
    args = spawn.call_args.args
    assert args[0] == _TASK
    assert args[4:] == ("zf-reviewer", str(publication.workspace), _BRANCH)
    assert _git(publication.workspace, "symbolic-ref", "HEAD") == _REF
    assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head


@pytest.mark.parametrize("change", ["moved", "deleted", "detached"])
def test_dispatch_refuses_to_adopt_an_existing_unapproved_checkout(
    publication, monkeypatch, change
):
    assert publication.setup() == str(publication.workspace)
    _change_ref(publication, change)

    _dispatch(publication, monkeypatch).assert_not_called()

    task = publication.task()
    assert (task["status"], task["assignee"], task["worker_pid"]) == (
        "todo",
        "zf-reviewer",
        None,
    )
    if change == "detached":
        assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head
        assert (
            _git(publication.workspace, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        )


@pytest.mark.parametrize("change", ["moved", "deleted", "detached"])
def test_dispatch_rechecks_the_publication_after_claiming_reviewer(
    publication, monkeypatch, change
):
    assert publication.setup() == str(publication.workspace)
    reserve = scheduler._reserve_superseded_worker_stop_ledger
    changed = False

    def change_after_claim(cursor, *args, **kwargs):
        nonlocal changed
        reserve(cursor, *args, **kwargs)
        status, metadata = cursor.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (_TASK,)
        ).fetchone()
        assert status == "running" and json.loads(metadata)["worker_execution_id"]
        _change_ref(publication, change)
        changed = True

    monkeypatch.setattr(
        scheduler, "_reserve_superseded_worker_stop_ledger", change_after_claim
    )

    _dispatch(publication, monkeypatch).assert_not_called()

    assert changed
    task = publication.task()
    assert (task["status"], task["assignee"], task["worker_pid"]) == (
        "todo",
        "zf-reviewer",
        None,
    )
    assert {"spawning_at", "worker_execution_id"}.isdisjoint(
        json.loads(task["metadata"])
    )


def _record_reviewer_verdict(publication, reason_type, reason):
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'blocked', blocked_reason = ?, updated_at = 2, "
            "metadata = json_set(coalesce(metadata, '{}'), '$.blocked_reason', ?, "
            "'$.blocked_reason_type', ?) WHERE id = ? AND assignee = 'zf-reviewer'",
            (reason, reason, reason_type, _TASK),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'zf-reviewer', 'blocked', ?, 2)",
            (_TASK, reason),
        )


def _poll_publication(publication, monkeypatch, **pr_fields):
    view = {
        "id": "PR_native_publication",
        "url": _PR,
        "headRefOid": publication.head,
        "headRefName": _BRANCH,
        "isCrossRepository": False,
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "CHANGES_REQUESTED",
        **pr_fields,
    }
    view["reviews"] = (
        [
            {
                "id": "PRR_native_publication",
                "state": view["reviewDecision"],
                "submittedAt": "2026-12-16T12:00:00Z",
                "commit": {"oid": view["headRefOid"]},
            }
        ]
        if view["reviewDecision"]
        else []
    )
    run = subprocess.run

    def run_with_pr_response(command, **options):
        if command[0] == "gh":
            assert command[:4] == ["gh", "pr", "view", _PR]
            return subprocess.CompletedProcess(command, 0, json.dumps(view), "")
        return run(command, **options)

    with monkeypatch.context() as scoped:
        scoped.setattr(subprocess, "run", run_with_pr_response)
        scoped.setattr(dispatcher, "fetch_pr_review_comments", lambda **kwargs: [])
        with closing(sqlite3.connect(publication.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM tasks WHERE id = ?", (_TASK,)
            ).fetchone()
            assert scheduler._poll_pr_and_route_review(
                conn,
                cursor,
                row,
                json.loads(row["metadata"] or "{}"),
                row["workspace_path"],
                publication.repo,
                _BOARD,
                None,
                publication.db,
                3,
            )


@pytest.mark.parametrize("mismatch", ["head", "url"])
def test_poll_refuses_feedback_for_other_native_publication_revision(
    publication,
    monkeypatch,
    mismatch,
):
    assert publication.setup() == str(publication.workspace)
    _record_reviewer_verdict(publication, "changes-requested", "Changes requested")
    before = publication.task()
    fields = (
        {"headRefOid": publication.base}
        if mismatch == "head"
        else {"url": _PR.rsplit("/", 1)[0] + "/43"}
    )

    _poll_publication(publication, monkeypatch, **fields)

    assert publication.task() == before
    assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head


@pytest.mark.parametrize(
    ("pr_fields", "reason"),
    [
        ({}, "review changes requested"),
        (
            {"mergeable": "CONFLICTING", "reviewDecision": None},
            "PR has merge conflicts",
        ),
    ],
)
def test_poll_parks_native_feedback_for_operator_without_rewriting_checkout(
    publication,
    monkeypatch,
    pr_fields,
    reason,
):
    assert publication.setup() == str(publication.workspace)
    if pr_fields.get("mergeable") != "CONFLICTING":
        _record_reviewer_verdict(publication, "changes-requested", "Changes requested")

    _poll_publication(publication, monkeypatch, **pr_fields)

    task = publication.task()
    assert (task["status"], task["assignee"]) == ("blocked", "human")
    assert reason in task["blocked_reason"]
    assert json.loads(task["metadata"])["operator_pr_hold"] is True
    assert task["workspace_path"] == str(publication.workspace)
    assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head

    _poll_publication(publication, monkeypatch, **pr_fields)

    assert publication.task() == task


def test_poll_keeps_exact_native_approval_at_human_merge_gate(publication, monkeypatch):
    assert publication.setup() == str(publication.workspace)
    _record_reviewer_verdict(publication, "approved", "Approved")

    _poll_publication(publication, monkeypatch, reviewDecision="APPROVED")

    task = publication.task()
    assert (task["status"], task["assignee"]) == ("blocked", "human")
    assert json.loads(task["metadata"])["blocked_reason_type"] == "approved"
    assert _git(publication.repo, "rev-parse", _REF) == publication.head
