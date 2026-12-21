"""Exercise native publication using real sandboxed packaging and offline Git."""

import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from dispatcher import native_lane, native_publication
from migrations.runner import run_migrations
from native_pipeline import PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.test_native_lane import (
    _PAYLOAD,
    _insert_holds,
    _phases,
    disposable_cgroup as disposable_cgroup,
    native_reservations as native_reservations,
    provisioned as provisioned,
)
from tests.unit.test_native_pipeline import _git, _state
from tests.unit.test_native_worker import native_broker_pins as native_broker_pins


_DEPLOYED_RELEASE = "94d7fca250cacf831552aa4f20cfd9c0a6f05c82"
_TASK = "native"
_REPOSITORY = "example/native-publication"
_REMOTE = f"https://github.com/{_REPOSITORY}.git"
_TARGET_REF = "refs/remotes/origin/main"
_TASK_REF = f"refs/heads/task/{_TASK}"


@dataclass(frozen=True)
class _Packaged:
    db: Path
    workspace: Path
    trusted: Path
    base: str
    bundle: Path


def _unexpected_remote(*args, **kwargs):
    pytest.fail("native publication unexpectedly reached a remote operation")


@pytest.fixture
def packaged(initialized_db, provisioned, tmp_path, monkeypatch):
    for name in ("_github", "_remote_head", "_push"):
        monkeypatch.setattr(native_publication, name, _unexpected_remote)
    source, workspace, _, pipeline, enroll = provisioned
    db = initialized_db
    root = tmp_path / "legacy-workspaces"
    trusted = root / "test" / "repos" / "native"
    trusted.parent.mkdir(parents=True)
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(root))
    _git(tmp_path, "clone", "-q", "--no-local", str(source), str(trusted))
    _git(trusted, "remote", "set-url", "origin", _REMOTE)
    base = _git(trusted, "rev-parse", "HEAD")
    _git(trusted, "update-ref", _TARGET_REF, base)
    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, _TASK)
        conn.execute(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, target_branch, created_at, updated_at) "
            "VALUES ('test', 'native', ?, 'main', 1, 1)",
            (_REMOTE,),
        )
    result = enroll(_TASK)
    assert result.returncode == 0, (result.stdout, result.stderr)
    (workspace / ".git/release-builder").touch()
    with closing(sqlite3.connect(db)) as conn, conn:
        # Claim the isolated fixture job synchronously; the runner still runs
        # both phases through the real broker, sandbox and cgroup fence.
        conn.execute(
            "UPDATE native_jobs SET phase = 'starting' WHERE task_id = ?", (_TASK,)
        )
    runner = [
        "_run",
        "--db",
        str(db),
        "--task",
        _TASK,
        "--incarnation",
        _state(pipeline)["incarnation"],
    ]
    assert native_lane.main(runner) == 0
    receipt = _state(pipeline)
    assert (receipt["number"], receipt["phase"]) == (3, "packaged")
    assert _phases(db, _TASK) == {_TASK: "packaged"}
    return _Packaged(
        db, workspace, trusted, base, workspace / ".git" / PACKAGE_BUNDLE_NAME
    )


def _assert_board_held(package):
    with closing(sqlite3.connect(package.db)) as conn:
        assert conn.execute(
            "SELECT status, assignee, branch_name, workspace_path, pr_url "
            "FROM tasks WHERE id = ?",
            (_TASK,),
        ).fetchone() == ("blocked", "human", None, None, None)
    assert _phases(package.db, _TASK) == {_TASK: "packaged"}


def _assert_still_held(package):
    _assert_board_held(package)
    heads = _git(package.trusted, "for-each-ref", "--format=%(refname)", "refs/heads")
    assert _TASK_REF not in heads.splitlines()
    assert _git(package.trusted, "rev-parse", "HEAD") == package.base
    assert _git(package.trusted, "status", "--porcelain") == ""
    assert (package.trusted / "result").read_text() == "baseline\n"


def _command(action, db):
    return [action, "--db", str(db), "--task", _TASK, "--repo-alias", "native"]


def _prepare(package, capsys):
    status = native_publication.main(_command("prepare", package.db))
    output = capsys.readouterr()
    assert status == 0, output.err
    return json.loads(output.out)


def _approval(db, prepared, **overrides):
    fields = {
        "artifact-sha256": prepared["artifact_sha256"],
        "head": prepared["head"],
        "base": prepared["base"],
        "destination": prepared["repo"],
        "base-branch": prepared["target_branch"],
    }
    fields.update(overrides)
    return _command("publish", db) + [
        arg for name, value in fields.items() for arg in (f"--{name}", value)
    ]


@pytest.fixture
def legacy_packaged(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[3] / "migrations"
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for path in source.glob("000[1-5]_*.sql"):
        (migrations / path.name).write_bytes(path.read_bytes())

    db = tmp_path / "legacy.db"
    with closing(sqlite3.connect(db)) as conn:
        applied = run_migrations(conn, migrations_dir=migrations)
        assert applied[-1] == "0005_native_publications"
        with conn:
            _insert_holds(conn, _TASK)
            conn.execute(
                "INSERT INTO board_repositories "
                "(board_slug, repo_alias, git_url, target_branch, created_at, updated_at) "
                "VALUES ('test', 'native', ?, 'main', 1, 1)",
                (_REMOTE,),
            )
            conn.execute(
                "INSERT INTO native_jobs "
                "(task_id, board_slug, workspace, state, cgroup, incarnation, generation, "
                "builder_argv, check_argv, phase, drained, created_at) "
                "VALUES (?, 'test', ?, ?, ?, ?, 1, '[]', '[]', 'packaged', 1, 1)",
                (
                    _TASK,
                    str(tmp_path / "ws"),
                    str(tmp_path / "state"),
                    str(tmp_path / "cgroup"),
                    "a" * 32,
                ),
            )

    def unexpected_operation(*args, **kwargs):
        pytest.fail("publication reached a broker or Git operation with 0006 pending")

    monkeypatch.setattr(native_lane, "_pipeline", unexpected_operation)
    for name in ("_git", "_github", "_remote_head", "_push"):
        monkeypatch.setattr(native_publication, name, unexpected_operation)
    return db, {
        "repo": _REPOSITORY,
        "target_branch": "main",
        "base": "1" * 40,
        "head": "2" * 40,
        "artifact_sha256": "3" * 64,
    }


@pytest.mark.parametrize("action", ["prepare", "publish"])
def test_fresh_publication_requires_0006_before_side_effects(
    legacy_packaged, capsys, action
):
    db, approved = legacy_packaged
    command = _command(action, db) if action == "prepare" else _approval(db, approved)

    assert native_publication.main(command) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "requires database migration 0006" in output.err
    assert _phases(db, _TASK) == {_TASK: "packaged"}
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT status, assignee, pr_url FROM tasks WHERE id = ?", (_TASK,)
        ).fetchone() == ("blocked", "human", None)
        assert conn.execute("SELECT 1 FROM native_retired_jobs").fetchone() is None
        assert conn.execute("SELECT 1 FROM native_publications").fetchone() is None


def _load_deployed_module(name):
    root = Path(__file__).resolve().parents[3]
    path = f"dispatcher/{name}.py"
    # Read the exact deployed code from local objects, without checkout or fetch.
    source = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "--no-replace-objects",
            "-c",
            "protocol.allow=never",
            "show",
            f"{_DEPLOYED_RELEASE}:{path}",
        ],
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout
    module = ModuleType(f"dispatcher._deployed_{name}")
    module.__package__ = "dispatcher"
    module.__file__ = str(root / path)
    exec(compile(source, f"{_DEPLOYED_RELEASE}:{path}", "exec"), module.__dict__)
    return module


def test_deployed_publish_refuses_migrated_db_before_side_effects(
    legacy_packaged, monkeypatch
):
    db, approved = legacy_packaged
    deployed = _load_deployed_module("native_publication")
    deployed.lane = _load_deployed_module("native_lane")

    def unexpected_operation(*args, **kwargs):
        pytest.fail("deployed publisher advanced past its database preflight")

    for name in ("_snapshot", "_git", "_github", "_remote_head", "_push"):
        monkeypatch.setattr(deployed, name, unexpected_operation)
    monkeypatch.setattr(deployed.lane, "_pipeline", unexpected_operation)
    args = SimpleNamespace(
        action="publish",
        repo_alias="native",
        task=_TASK,
        base=approved["base"],
        head=approved["head"],
        artifact_sha256=approved["artifact_sha256"],
        destination=approved["repo"],
        base_branch=approved["target_branch"],
    )

    with closing(deployed.lane._connect(db)) as conn:
        run_migrations(conn)
        with pytest.raises(deployed.lane.LaneRefused, match="requires migration 0005"):
            deployed._run(conn, db, args)
        task = conn.execute(
            "SELECT status, assignee, pr_url FROM tasks WHERE id = ?", (_TASK,)
        ).fetchone()
        assert tuple(task) == ("blocked", "human", None)
        assert conn.execute("SELECT 1 FROM native_retired_jobs").fetchone() is None
        assert conn.execute("SELECT 1 FROM native_publications").fetchone() is None
    assert _phases(db, _TASK) == {_TASK: "packaged"}


def test_committed_publication_replays_before_and_after_0006(legacy_packaged, capsys):
    db, approved = legacy_packaged
    branch = f"task/{_TASK}"
    pr_url = f"https://github.com/{_REPOSITORY}/pull/7"
    with closing(native_lane._connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO native_retired_jobs "
            "SELECT native_jobs.*, 3, 'packaged', 1 FROM native_jobs WHERE task_id = ?",
            (_TASK,),
        )
        conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (_TASK,))
        conn.execute(
            "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', "
            "repo_alias = 'native', branch_name = ?, pr_url = ? WHERE id = ?",
            (branch, pr_url, _TASK),
        )
        conn.execute(
            "INSERT INTO native_publications (task_id, board_slug, repo_alias, repository, "
            "target_branch, task_branch, base_sha, head_sha, artifact_sha256, pr_url) "
            "VALUES (?, 'test', 'native', ?, ?, ?, ?, ?, ?, ?)",
            (
                _TASK,
                approved["repo"],
                approved["target_branch"],
                branch,
                approved["base"],
                approved["head"],
                approved["artifact_sha256"],
                pr_url,
            ),
        )

    assert native_publication.main(_approval(db, approved)) == 0
    assert json.loads(capsys.readouterr().out) == {**approved, "pr_url": pr_url}

    with closing(sqlite3.connect(db)) as conn:
        run_migrations(conn)
    assert native_publication.main(_approval(db, approved)) == 0
    assert json.loads(capsys.readouterr().out) == {**approved, "pr_url": pr_url}
    assert native_publication.main(_approval(db, approved, head="4" * 40)) == 1
    assert "task already published with a different approval" in capsys.readouterr().err


def _objects(repo):
    listed = _git(
        repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
    )
    return set(listed.splitlines())


def test_prepare_validates_sandbox_bundle_without_changing_trusted_git(
    packaged, capsys, tmp_path
):
    refs = _git(packaged.trusted, "show-ref")
    objects = _objects(packaged.trusted)
    artifact = packaged.bundle.read_bytes()
    prepared = _prepare(packaged, capsys)

    assert prepared["repo"] == _REPOSITORY
    assert prepared["target_branch"] == "main"
    assert prepared["base"] == packaged.base
    assert prepared["artifact_sha256"] == hashlib.sha256(artifact).hexdigest()
    assert packaged.bundle.read_bytes() == artifact
    assert _git(packaged.trusted, "show-ref") == refs
    assert _objects(packaged.trusted) == objects
    _assert_still_held(packaged)

    # Confirm payload and parent from a disposable importer, never by invoking
    # host Git in the native checkout or checking out the candidate.
    importer = tmp_path / "importer"
    _git(tmp_path, "clone", "-q", "--no-local", str(packaged.trusted), str(importer))
    candidate = tmp_path / "candidate.bundle"
    candidate.write_bytes(artifact)
    _git(
        importer,
        "-c",
        "fetch.fsckObjects=true",
        "fetch",
        "--no-tags",
        str(candidate),
        "HEAD",
    )
    assert _git(importer, "rev-parse", "FETCH_HEAD") == prepared["head"]
    assert _git(importer, "show", "-s", "--format=%P", "FETCH_HEAD") == packaged.base
    assert _git(importer, "show", "FETCH_HEAD:result") == f"baseline\n{_PAYLOAD}"


def test_prepare_rejects_a_valid_package_with_the_wrong_parent(packaged, capsys):
    _prepare(packaged, capsys)
    other_base = _git(
        packaged.trusted,
        "-c",
        "user.name=Publication test",
        "-c",
        "user.email=publication@example.invalid",
        "commit-tree",
        f"{packaged.base}^{{tree}}",
        "-p",
        packaged.base,
        "-m",
        "Advance target independently",
    )
    _git(packaged.trusted, "update-ref", _TARGET_REF, other_base)
    refs = _git(packaged.trusted, "show-ref")

    assert native_publication.main(_command("prepare", packaged.db)) == 1
    assert _git(packaged.trusted, "show-ref") == refs
    _assert_still_held(packaged)


@pytest.mark.parametrize("replacement", ["malformed", "gitfile", "symlink"])
def test_prepare_rejects_invalid_artifact_sources(packaged, capsys, replacement):
    _prepare(packaged, capsys)
    refs = _git(packaged.trusted, "show-ref")
    if replacement == "malformed":
        packaged.bundle.write_bytes(b"not a Git bundle\n")
    else:
        git = packaged.workspace / ".git"
        saved = git.with_name("moved-git")
        git.rename(saved)
        if replacement == "gitfile":
            git.write_text(f"gitdir: {saved}\n")
        else:
            git.symlink_to(saved, target_is_directory=True)

    assert native_publication.main(_command("prepare", packaged.db)) == 1
    assert _git(packaged.trusted, "show-ref") == refs
    _assert_still_held(packaged)


def test_publish_rejects_digest_drift_and_unapproved_values(
    packaged, capsys, monkeypatch
):
    prepared = _prepare(packaged, capsys)
    refs = _git(packaged.trusted, "show-ref")

    def target(destination, branch, *, locks):
        assert destination == _REPOSITORY
        assert branch in ("main", f"task/{_TASK}")
        return packaged.base if branch == "main" else None

    monkeypatch.setattr(native_publication, "_remote_head", target)
    for override in (
        {"destination": "example/not-approved"},
        {"base-branch": "not-main"},
        {"base": prepared["head"]},
        {"head": prepared["base"]},
        {"artifact-sha256": "0" * 64},
    ):
        assert (
            native_publication.main(_approval(packaged.db, prepared, **override)) == 1
        ), (
            override,
            capsys.readouterr(),
        )

    # A bundle prerequisite's display comment is not part of the commit graph.
    # Change the bytes without corrupting the bundle or substituting a commit.
    header, separator, data = packaged.bundle.read_bytes().partition(b"\n\n")
    prerequisites = [line for line in header.splitlines() if line.startswith(b"-")]
    assert separator and len(prerequisites) == 1
    prerequisite = prerequisites[0]
    changed = header.replace(
        prerequisite, prerequisite.split(b" ", 1)[0] + b" different display comment"
    )
    packaged.bundle.write_bytes(changed + separator + data)
    current = _prepare(packaged, capsys)
    assert (current["head"], current["base"]) == (prepared["head"], prepared["base"])
    assert current["artifact_sha256"] != prepared["artifact_sha256"]

    assert native_publication.main(_approval(packaged.db, prepared)) == 1
    assert _git(packaged.trusted, "show-ref") == refs
    _assert_still_held(packaged)


def test_publish_refuses_an_advanced_remote_target(packaged, capsys, monkeypatch):
    prepared = _prepare(packaged, capsys)
    refs = _git(packaged.trusted, "show-ref")

    def advanced_target(destination, branch, *, locks):
        assert destination == _REPOSITORY
        assert branch in ("main", f"task/{_TASK}")
        return prepared["head"] if branch == "main" else None

    monkeypatch.setattr(native_publication, "_remote_head", advanced_target)
    assert native_publication.main(_approval(packaged.db, prepared)) == 1
    assert _git(packaged.trusted, "show-ref") == refs
    _assert_still_held(packaged)


class _OfflineRemote:
    branch = f"task/{_TASK}"
    endpoint = f"repos/{_REPOSITORY}/pulls"
    url = f"https://github.com/{_REPOSITORY}/pull/7"
    node = "PR_node"

    def __init__(self, monkeypatch, prepared, *, existing=False):
        self.head = prepared["head"]
        self.refs = {"main": prepared["base"]}
        self.pr = {"number": 7} if existing else None
        if existing:
            self.refs[self.branch] = self.head
        self.merge_state = {"autoMergeRequest": None, "mergeQueueEntry": None}
        self.guard_reads = 0
        self.writes = []
        monkeypatch.setattr(native_publication, "_remote_head", self.remote_head)
        monkeypatch.setattr(native_publication, "_push", self.push)
        monkeypatch.setattr(native_publication, "_github", self.github)

    def remote_head(self, destination, name, *, locks):
        assert destination == _REPOSITORY
        assert name in ("main", self.branch)
        return self.refs.get(name)

    def push(self, git_dir, destination, ref, candidate, *, locks):
        assert (destination, ref, candidate) == (_REPOSITORY, _TASK_REF, self.head)
        assert self.branch not in self.refs
        assert _git(
            git_dir, "--git-dir", str(git_dir), "show", f"{candidate}:result"
        ) == (f"baseline\n{_PAYLOAD}")
        self.writes.append(("push", candidate))
        self.refs[self.branch] = candidate

    def github(self, method, path, *, locks, fields=None):
        if (method, path) == ("GET", self.endpoint):
            assert fields["head"] == f"example:{self.branch}"
            return [self.pr] if self.pr is not None else []
        if (method, path) == ("POST", self.endpoint):
            assert self.refs[self.branch] == self.head
            assert fields["head"] in (self.branch, f"example:{self.branch}")
            assert fields["base"] == "main"
            assert self.pr is None
            self.writes.append(("create", self.head))
            self.pr = {"number": 7}
            return self.pr
        if (method, path) == ("POST", "graphql"):
            assert fields["id"] == self.node
            assert "autoMergeRequest" in fields["query"]
            assert "mergeQueueEntry" in fields["query"]
            self.guard_reads += 1
            node = {
                "id": self.node,
                "url": self.url,
                "state": "OPEN",
                "headRefOid": self.head,
                **self.merge_state,
            }
            return {"data": {"node": node}}
        assert (method, path) == ("GET", f"{self.endpoint}/7")
        assert self.pr is not None
        return {
            **self.pr,
            "html_url": self.url,
            "node_id": self.node,
            "state": "open",
            "draft": False,
            "merged": False,
            "auto_merge": None,
            "head": {
                "sha": self.head,
                "ref": self.branch,
                "repo": {"full_name": _REPOSITORY},
            },
            "base": {"ref": "main", "repo": {"full_name": _REPOSITORY}},
        }


@pytest.mark.parametrize("queue_state", ["queued", "unknown"])
def test_publish_routes_only_after_proving_exact_pr_is_not_in_merge_queue(
    packaged, capsys, monkeypatch, queue_state
):
    prepared = _prepare(packaged, capsys)
    remote = _OfflineRemote(monkeypatch, prepared, existing=True)
    if queue_state == "queued":
        remote.merge_state["mergeQueueEntry"] = {"id": "MQ_entry"}
    else:
        del remote.merge_state["mergeQueueEntry"]
    refs = _git(packaged.trusted, "show-ref")

    assert native_publication.main(_approval(packaged.db, prepared)) == 1
    assert remote.guard_reads > 0
    assert not remote.writes
    assert _git(packaged.trusted, "show-ref") == refs
    _assert_still_held(packaged)


def test_publish_rechecks_remote_base_after_the_final_pr_guard(
    packaged, capsys, monkeypatch
):
    prepared = _prepare(packaged, capsys)
    remote = _OfflineRemote(monkeypatch, prepared, existing=True)

    def advance_base_at_final_guard(method, path, *, locks, fields=None):
        result = remote.github(method, path, locks=locks, fields=fields)
        if (method, path) == ("POST", "graphql") and _git(
            packaged.trusted, "for-each-ref", "--format=%(objectname)", _TASK_REF
        ) == remote.head:
            remote.refs["main"] = remote.head
        return result

    monkeypatch.setattr(native_publication, "_github", advance_base_at_final_guard)
    assert native_publication.main(_approval(packaged.db, prepared)) == 1
    assert remote.refs["main"] != packaged.base
    assert not remote.writes
    _assert_board_held(packaged)


def test_approved_publication_routes_the_exact_pr_and_replays_committed_receipt(
    packaged, capsys, monkeypatch
):
    prepared = _prepare(packaged, capsys)
    remote = _OfflineRemote(monkeypatch, prepared)
    approval = _approval(packaged.db, prepared)
    status = native_publication.main(approval)
    output = capsys.readouterr()
    assert status == 0, output.err
    result = json.loads(output.out)
    assert result == {**prepared, "pr_url": remote.url}
    head = prepared["head"]
    assert remote.writes == [("push", head), ("create", head)]
    assert remote.guard_reads > 0

    # A committed handoff can be returned after the original artifact goes
    # away. Retrying cannot call out to GitHub or push a second time.
    packaged.bundle.unlink()
    for name in ("_github", "_remote_head", "_push"):
        monkeypatch.setattr(native_publication, name, _unexpected_remote)
    status = native_publication.main(approval)
    output = capsys.readouterr()
    assert status == 0, output.err
    assert json.loads(output.out) == result
    assert (
        native_publication.main(
            _approval(packaged.db, prepared, **{"artifact-sha256": "0" * 64})
        )
        == 1
    )

    with closing(sqlite3.connect(packaged.db)) as conn:
        routed = conn.execute(
            "SELECT status, assignee, repo_alias, branch_name, workspace_path, pr_url, tags "
            "FROM tasks WHERE id = ?",
            (_TASK,),
        ).fetchone()
        assert conn.execute(
            "SELECT broker_number, broker_phase FROM native_retired_jobs WHERE task_id = ?",
            (_TASK,),
        ).fetchone() == (3, "packaged")
        assert conn.execute(
            "SELECT head_sha, pr_url FROM native_publication_receipts WHERE task_id = ?",
            (_TASK,),
        ).fetchone() == (head, remote.url)
        assert conn.execute(
            "SELECT count(*) FROM task_activity WHERE task_id = ? AND action = 'native_publication'",
            (_TASK,),
        ).fetchone() == (1,)
    assert routed[:-1] == (
        "todo",
        "zf-reviewer",
        "native",
        remote.branch,
        None,
        remote.url,
    )
    assert "hitl" in json.loads(routed[-1])
    assert _phases(packaged.db, _TASK) == {}
    assert _git(packaged.trusted, "rev-parse", _TASK_REF) == head
    assert _git(packaged.trusted, "rev-parse", "HEAD") == packaged.base
    assert _git(packaged.trusted, "status", "--porcelain") == ""

    with closing(sqlite3.connect(packaged.db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET pr_url = ? WHERE id = ?",
            (f"https://github.com/{_REPOSITORY}/pull/8", _TASK),
        )
    assert native_publication.main(approval) == 1
