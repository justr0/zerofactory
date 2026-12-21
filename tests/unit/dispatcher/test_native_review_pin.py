"""The legacy reviewer may adopt only the Git head approved for native publication."""

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest

import dispatcher
from dispatcher import legacy_checkout_fence, native_lane, scanner, scheduler
from dispatcher.worker_spawner import WorkerSpawnRejected, spawn_agent_worker
from dispatcher.worktree_provision import supports_durable_checkout_add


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

    def task(self, task_id=_TASK) -> dict:
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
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
            "INSERT INTO native_publication_receipts (task_id, board_slug, repo_alias, "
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


def _pr_view(publication, **pr_fields):
    return {
        "id": "PR_native_publication",
        "url": _PR,
        "headRefOid": publication.head,
        "headRefName": _BRANCH,
        "baseRefName": "main",
        "isCrossRepository": False,
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "CHANGES_REQUESTED",
        **pr_fields,
    }


def _stub_exact_pr_view(monkeypatch, view, *, expected_url=_PR):
    run = subprocess.run

    def run_with_pr_response(command, **options):
        if Path(command[0]).name == "gh":
            assert command[:5] == ["gh", "pr", "view", expected_url, "--json"]
            assert len(command) == 6
            if expected_url != _PR:
                assert options["cwd"] is None  # Observation must not use the checkout.
            fields = command[5].split(",")
            response = {field: view[field] for field in fields if field in view}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")
        return run(command, **options)

    monkeypatch.setattr(subprocess, "run", run_with_pr_response)


def _dispatch(publication, monkeypatch, *, view=None, expected_url=_PR):
    spawn = Mock(return_value=(None, None))
    if view is None:
        view = _pr_view(publication, url=expected_url)
    with monkeypatch.context() as scoped:
        _stub_exact_pr_view(scoped, view, expected_url=expected_url)
        scoped.setattr(dispatcher, "spawn_agent_worker", spawn)
        scoped.setattr(
            scheduler, "_poll_pr_and_route_review", lambda *args, **kwargs: False
        )
        result = dispatcher.run_dispatch_cycle(publication.db)
    assert result["ok"] and not result.get("skipped"), result
    return spawn


def test_fenced_native_review_provisions_once_and_never_adopts(
    publication, monkeypatch
):
    if not supports_durable_checkout_add(publication.repo):
        pytest.skip("durable checkout provisioning is unavailable")
    Path(os.environ["HERMES_HOME"]).mkdir(exist_ok=True)
    marker = legacy_checkout_fence.activate()
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, created_at, updated_at) "
            "VALUES ('legacy-running', ?, 'Legacy writer', 'running', 'zf-builder', 1, 1)",
            (_BOARD,),
        )
    hooks = publication.repo / ".git" / "hooks"
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{hooks / 'ran'}'\n", encoding="utf-8")
    hook.chmod(0o700)
    _stub_exact_pr_view(monkeypatch, _pr_view(publication))
    launches = []

    def launch(*args, **kwargs):
        # Run the production guard and stop before a real provider child is started.
        assert spawn_agent_worker(*args, **kwargs) == (None, None)
        launches.append((args, kwargs))
        return None, None

    monkeypatch.setattr(dispatcher, "spawn_agent_worker", launch)
    assert dispatcher.run_dispatch_cycle(publication.db)["ok"]
    assert len(launches) == 1
    args, kwargs = launches[0]
    fresh = Path(args[5])
    assert (
        fresh.parent == publication.workspace.parent and fresh != publication.workspace
    )
    assert _git(fresh, "rev-parse", "HEAD") == publication.head
    assert _git(fresh, "symbolic-ref", "HEAD") == _REF
    task = publication.task()
    assert (task["status"], task["assignee"]) == ("blocked", "human")
    assert task["workspace_path"] == str(fresh)
    assert not (hooks / "ran").exists()
    with closing(sqlite3.connect(publication.db)) as conn:
        assert conn.execute(
            "SELECT status FROM tasks WHERE id = 'legacy-running'"
        ).fetchone() == ("running",)
    with pytest.raises(WorkerSpawnRejected, match="cannot be proven revoked"):
        spawn_agent_worker(*args, **kwargs)

    # Even deleting the local scratch checkout and resetting its row cannot
    # consume another attempt for the same immutable publication.
    _git(publication.repo, "worktree", "remove", str(fresh))
    fresh.parent.rmdir()
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', "
            "workspace_path = NULL, worker_pid = NULL, started_at = NULL, "
            "blocked_reason = NULL, metadata = '{}' WHERE id = ?",
            (_TASK,),
        )
    assert dispatcher.run_dispatch_cycle(publication.db)["ok"]
    assert len(launches) == 1
    assert not fresh.parent.exists()
    (receipt,) = [json.loads(path.read_text()) for path in marker.iterdir()]
    assert (
        receipt["task_id"] == _TASK
        and receipt["publication"]["head"] == publication.head
    )


def test_fenced_native_review_refuses_replaced_git_registration(
    publication, monkeypatch
):
    if not supports_durable_checkout_add(publication.repo):
        pytest.skip("durable checkout provisioning is unavailable")
    Path(os.environ["HERMES_HOME"]).mkdir(exist_ok=True)
    legacy_checkout_fence.activate()
    _stub_exact_pr_view(monkeypatch, _pr_view(publication))
    rejected = []

    def replace_registration(*args, **kwargs):
        gitfile = Path(args[5]) / ".git"
        replacement = gitfile.with_name("same-gitfile-bytes")
        replacement.write_bytes(gitfile.read_bytes())
        replacement.replace(gitfile)
        try:
            return spawn_agent_worker(*args, **kwargs)
        except WorkerSpawnRejected as error:
            rejected.append(str(error))
            raise

    monkeypatch.setattr(dispatcher, "spawn_agent_worker", replace_registration)
    assert dispatcher.run_dispatch_cycle(publication.db)["ok"]
    assert rejected == [legacy_checkout_fence.REFUSAL]
    task = publication.task()
    assert (task["status"], task["assignee"], task["blocked_reason"]) == (
        "blocked",
        "human",
        legacy_checkout_fence.REFUSAL,
    )


def _activate_fence():
    Path(os.environ["HERMES_HOME"]).mkdir(exist_ok=True)
    return legacy_checkout_fence.activate()


def _refusals(publication):
    with closing(sqlite3.connect(publication.db)) as conn:
        return conn.execute(
            "SELECT task_id, action, details FROM task_activity WHERE action = 'dispatch_refused'"
        ).fetchall()


def _assert_parked(publication, detail):
    task = publication.task()
    reason = f"{legacy_checkout_fence.REFUSAL} {detail}"
    assert (task["status"], task["assignee"], task["blocked_reason"]) == (
        "blocked",
        "human",
        reason,
    )
    assert _refusals(publication) == [(_TASK, "dispatch_refused", reason)]
    return task


@pytest.mark.parametrize(
    ("precondition", "detail"),
    [
        ("tracked", "Native review cannot adopt a checkout or intent"),
        ("checked-out", "Native publication branch is already checked out"),
        ("root", "Native review checkout root already exists"),
        ("start", "Native reviewer has already started"),
        ("head", "local task branch is missing or moved from the approved native head"),
        ("unknown", "Cannot verify the existing worktree registrations"),
    ],
)
def test_fenced_native_review_parks_failed_freshness_preconditions(
    publication, monkeypatch, precondition, detail
):
    if not supports_durable_checkout_add(publication.repo):
        pytest.skip("durable checkout provisioning is unavailable")
    root = publication.workspace.parent
    sentinel = None
    if precondition in ("tracked", "checked-out", "root"):
        if precondition == "root":
            root.mkdir(parents=True)
            sentinel = root / "unknown"
        else:
            assert publication.setup() == str(publication.workspace)
            sentinel = publication.workspace / "untracked"
            if precondition == "checked-out":
                with closing(sqlite3.connect(publication.db)) as conn, conn:
                    conn.execute("UPDATE tasks SET workspace_path = NULL")
        sentinel.write_text("keep", encoding="utf-8")
    elif precondition == "start":
        with closing(sqlite3.connect(publication.db)) as conn, conn:
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, created_at) "
                "VALUES (?, 'dispatcher', 'start', 1)",
                (_TASK,),
            )
    elif precondition == "head":
        _change_ref(publication, "moved")
    else:
        run = subprocess.run

        def worktree_inventory_unavailable(command, **options):
            if command == ["git", "worktree", "list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(command, 128, "", "unavailable")
            return run(command, **options)

        monkeypatch.setattr(subprocess, "run", worktree_inventory_unavailable)

    marker = _activate_fence()
    _dispatch(publication, monkeypatch).assert_not_called()

    path = str(publication.workspace) if precondition == "tracked" else None
    assert _assert_parked(publication, detail)["workspace_path"] == path
    assert not list(marker.iterdir())
    if sentinel is not None:
        assert sentinel.read_text(encoding="utf-8") == "keep"
    else:
        assert not root.exists()
    assert _git(publication.repo, "rev-parse", _REF) == (
        publication.base if precondition == "head" else publication.head
    )


@pytest.mark.parametrize("race", [None, "task-rebind", "repository-rebind", "approval"])
def test_fenced_native_review_never_reuses_a_failed_git_add(
    publication, monkeypatch, race
):
    if not supports_durable_checkout_add(publication.repo):
        pytest.skip("durable checkout provisioning is unavailable")
    marker = _activate_fence()
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, created_at, updated_at) "
            "VALUES ('unknown-review', ?, 'Unapproved review', 'todo', 'zf-reviewer', 1, 1)",
            (_BOARD,),
        )
    unknown = publication.task("unknown-review")
    run = subprocess.run
    additions = []
    rebound = None

    def fail_first_add(command, **options):
        nonlocal rebound
        if command[3:5] != ["worktree", "add"]:
            return run(command, **options)
        additions.append(Path(command[command.index("--") + 1]))
        if len(additions) != 1:
            return run(command, **options)
        assert len(list(marker.iterdir())) == 1
        # Git may return an error after writing the working tree and its lock.
        assert run(command, **options).returncode == 0
        with closing(sqlite3.connect(publication.db)) as conn, conn:
            if race == "task-rebind":
                conn.execute(
                    "UPDATE tasks SET pr_url = ? WHERE id = ?", (_PR + "1", _TASK)
                )
            elif race == "repository-rebind":
                conn.execute(
                    "UPDATE board_repositories SET git_url = ?", (_ORIGIN[:-4],)
                )
            elif race == "approval":
                # Simulate receipt replacement underneath the handoff, not a
                # supported mutation of the production publication table.
                conn.execute("DROP TRIGGER native_publications_no_update")
                conn.execute(
                    "UPDATE native_publication_receipts SET artifact_sha256 = ? WHERE task_id = ?",
                    ("b" * 64, _TASK),
                )
        rebound = publication.task()
        raise subprocess.CalledProcessError(1, command, stderr="injected add failure")

    monkeypatch.setattr(subprocess, "run", fail_first_add)
    expected_url = _PR + "1" if race == "task-rebind" else _PR
    _dispatch(publication, monkeypatch, expected_url=expected_url).assert_not_called()

    if race == "task-rebind":
        _dispatch(
            publication, monkeypatch, expected_url=expected_url
        ).assert_not_called()
    if race:
        assert publication.task() == rebound
        assert not _refusals(publication)
    else:
        detail = "Git could not provision the exact fresh native checkout"
        task = _assert_parked(publication, detail)
        assert task["workspace_path"] is None
        assert "pending_checkout_add" not in json.loads(task["metadata"])
        _dispatch(publication, monkeypatch).assert_not_called()
        assert publication.task() == task
        _assert_parked(publication, detail)

    (checkout,) = additions
    assert _git(checkout, "rev-parse", "HEAD") == publication.head
    registration = Path(_git(checkout, "rev-parse", "--absolute-git-dir"))
    assert (registration / "locked").is_file()
    assert len(list(marker.iterdir())) == 1
    assert publication.task("unknown-review") == unknown


def test_fenced_scanner_does_not_attempt_a_provider_launch(publication, monkeypatch):
    _activate_fence()
    monkeypatch.delenv("ZEROFACTORY_SKIP_WORKER_SPAWN", raising=False)
    monkeypatch.delenv("ZEROFACTORY_SKIP_SCANNER_SPAWN", raising=False)
    containment_check = Mock(side_effect=AssertionError("scanner launch was attempted"))
    monkeypatch.setattr(
        scanner, "_scanner_containment_platform_supported", containment_check
    )

    assert (
        scanner.spawn_board_scanner(_BOARD, publication.repo, db_path=publication.db)
        is None
    )
    containment_check.assert_not_called()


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


@pytest.mark.parametrize(
    "change", ["moved", "deleted", "detached", "remote-head", "remote-base"]
)
def test_dispatch_rechecks_the_publication_after_claiming_reviewer(
    publication, monkeypatch, change
):
    assert publication.setup() == str(publication.workspace)
    reserve = scheduler._reserve_superseded_worker_stop_ledger
    view = _pr_view(publication)
    changed = False

    def change_after_claim(cursor, *args, **kwargs):
        nonlocal changed
        reserve(cursor, *args, **kwargs)
        status, metadata = cursor.execute(
            "SELECT status, metadata FROM tasks WHERE id = ?", (_TASK,)
        ).fetchone()
        assert status == "running" and json.loads(metadata)["worker_execution_id"]
        if change == "remote-head":
            view["headRefOid"] = publication.base
        elif change == "remote-base":
            view["baseRefName"] = "release"
        else:
            _change_ref(publication, change)
        changed = True

    monkeypatch.setattr(
        scheduler, "_reserve_superseded_worker_stop_ledger", change_after_claim
    )

    _dispatch(publication, monkeypatch, view=view).assert_not_called()

    assert changed
    if change in ("remote-head", "remote-base"):
        assert _git(publication.workspace, "symbolic-ref", "HEAD") == _REF
        assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head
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


def _poll_publication(
    publication, monkeypatch, *, now=3, terminal_only=False, **pr_fields
):
    view = _pr_view(publication, **pr_fields)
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
    with monkeypatch.context() as scoped:
        _stub_exact_pr_view(scoped, view)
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
                now,
                terminal_only=terminal_only,
            )


@pytest.mark.parametrize(
    ("mismatch", "expected_status"),
    [
        (None, "done"),
        ("head", "blocked"),
        ("url", "blocked"),
        ("rebind", "blocked"),
        ("unverified", "blocked"),
        ("hold", "blocked"),
    ],
)
def test_fenced_native_terminal_reconciles_only_reviewed_publication(
    publication,
    monkeypatch,
    mismatch,
    expected_status,
):
    assert publication.setup() == str(publication.workspace)
    _record_reviewer_verdict(publication, "human-gate", "Manual merge required")
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        if mismatch != "unverified":
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'zf-reviewer', 'move', ?, 2)",
                (
                    _TASK,
                    f"Block verdict recorded pending worker teardown; verified GitHub review 78 at {publication.head}",
                ),
            )
        if mismatch == "rebind":
            conn.execute(
                "UPDATE tasks SET repo_alias = 'another-alias' WHERE id = ?", (_TASK,)
            )
        if mismatch == "hold":
            conn.execute(
                "UPDATE tasks SET metadata = json_set(metadata, '$.operator_pr_hold', json('true')) "
                "WHERE id = ?",
                (_TASK,),
            )
    Path(os.environ["HERMES_HOME"]).mkdir(exist_ok=True)
    legacy_checkout_fence.activate()
    sentinel = publication.workspace / "keep-untracked"
    sentinel.write_text("retain this checkout", encoding="utf-8")
    inventory = _git(publication.repo, "worktree", "list", "--porcelain")
    before = publication.task()
    _poll_publication(
        publication,
        monkeypatch,
        state="MERGED",
        headRefOid=publication.base if mismatch == "head" else publication.head,
        url=f"{_PR}1" if mismatch == "url" else _PR,
    )

    task = publication.task()
    assert task["status"] == expected_status
    assert task["workspace_path"] == before["workspace_path"]
    if expected_status == "done":
        assert task["blocked_reason"] is None
        assert json.loads(task["metadata"])["terminal_pr_cleanup"] is False
    else:
        assert task == before
    assert sentinel.read_text(encoding="utf-8") == "retain this checkout"
    assert _git(publication.repo, "worktree", "list", "--porcelain") == inventory
    assert _git(publication.repo, "rev-parse", _REF) == publication.head


@pytest.mark.parametrize("mismatch", ["head", "base", "url"])
def test_poll_refuses_feedback_for_other_native_publication_revision(
    publication,
    monkeypatch,
    mismatch,
):
    assert publication.setup() == str(publication.workspace)
    _record_reviewer_verdict(publication, "changes-requested", "Changes requested")
    before = publication.task()
    fields = {
        "head": {"headRefOid": publication.base},
        "base": {"baseRefName": "release"},
        "url": {"url": _PR.rsplit("/", 1)[0] + "/43"},
    }

    _poll_publication(publication, monkeypatch, **fields[mismatch])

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


def test_running_native_conflict_detaches_worker_after_stop_and_converges(
    publication, monkeypatch
):
    assert publication.setup() == str(publication.workspace)
    pid = 43210
    session = {
        "session_id": "review-session",
        "agent": "zf-reviewer",
        "status": "ongoing",
        "started_at": 2,
        "ended_at": None,
        "pid": pid,
    }
    instance = {
        "worker_pid": pid,
        "worker_execution_id": "review-execution",
        "worker_process_identity": {
            "version": 2,
            "db_path": str(publication.db.resolve()),
            "pid": pid,
            "pgid": pid,
            "start_time": 123,
            "boot_id": "test-boot",
            "token": "0123456789abcdef0123456789abcdef",
            "pid_namespace": [1, 2],
        },
        "session_id": session["session_id"],
        "started_at": 2,
    }
    with closing(sqlite3.connect(publication.db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status = 'running', started_at = 2, worker_pid = ?, "
            "metadata = ? WHERE id = ?",
            (pid, json.dumps({**instance, "sessions": [session]}), _TASK),
        )
    running = publication.task()
    conflict = {"mergeable": "CONFLICTING", "reviewDecision": None}

    with monkeypatch.context() as scoped:
        stop = Mock(side_effect=[False, True])
        scoped.setattr(dispatcher, "stop_task_worker", stop)

        _poll_publication(publication, monkeypatch, **conflict)
        assert publication.task() == running

        _poll_publication(publication, monkeypatch, now=4, **conflict)
        assert stop.call_args.kwargs["require_target"] is True
        assert stop.call_args.kwargs["worker_teardown_snapshot"] == {
            key: running[key]
            for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        }

    held = publication.task()
    assert (held["status"], held["assignee"]) == ("blocked", "human")
    assert "PR has merge conflicts" in held["blocked_reason"]
    assert held["worker_pid"] is held["started_at"] is None
    held_meta = json.loads(held["metadata"])
    assert held_meta["operator_pr_hold"] is True
    assert set(instance).isdisjoint(held_meta)
    assert held_meta["sessions"] == [dict(session, status="finished", ended_at=4)]

    _poll_publication(
        publication,
        monkeypatch,
        now=5,
        terminal_only=True,
        state="CLOSED",
        reviewDecision=None,
    )

    done = publication.task()
    assert done["status"] == "done"
    assert done["worker_pid"] is done["started_at"] is None
    done_meta = json.loads(done["metadata"])
    assert "operator_pr_hold" not in done_meta
    assert done_meta["terminal_pr_cleanup"] is False
    assert set(instance).isdisjoint(done_meta)
    assert done_meta["sessions"] == held_meta["sessions"]
    assert done["workspace_path"] == str(publication.workspace)
    assert _git(publication.workspace, "symbolic-ref", "HEAD") == _REF
    assert _git(publication.workspace, "rev-parse", "HEAD") == publication.head


def test_poll_keeps_exact_native_approval_at_human_merge_gate(publication, monkeypatch):
    assert publication.setup() == str(publication.workspace)
    _record_reviewer_verdict(publication, "approved", "Approved")

    _poll_publication(publication, monkeypatch, reviewDecision="APPROVED")

    task = publication.task()
    assert (task["status"], task["assignee"]) == ("blocked", "human")
    assert json.loads(task["metadata"])["blocked_reason_type"] == "approved"
    assert _git(publication.repo, "rev-parse", _REF) == publication.head
