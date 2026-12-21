"""Exercise native publication using real sandboxed packaging and offline Git."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

from dispatcher import native_lane, native_publication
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


def _command(action, package):
    return [action, "--db", str(package.db), "--task", _TASK, "--repo-alias", "native"]


def _prepare(package, capsys):
    status = native_publication.main(_command("prepare", package))
    output = capsys.readouterr()
    assert status == 0, output.err
    return json.loads(output.out)


def _approval(package, prepared, **overrides):
    fields = {
        "artifact-sha256": prepared["artifact_sha256"],
        "head": prepared["head"],
        "base": prepared["base"],
        "destination": prepared["repo"],
        "base-branch": prepared["target_branch"],
    }
    fields.update(overrides)
    return _command("publish", package) + [
        arg for name, value in fields.items() for arg in (f"--{name}", value)
    ]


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

    assert native_publication.main(_command("prepare", packaged)) == 1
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

    assert native_publication.main(_command("prepare", packaged)) == 1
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
            native_publication.main(_approval(packaged, prepared, **override)) == 1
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

    assert native_publication.main(_approval(packaged, prepared)) == 1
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
    assert native_publication.main(_approval(packaged, prepared)) == 1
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

    assert native_publication.main(_approval(packaged, prepared)) == 1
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
    assert native_publication.main(_approval(packaged, prepared)) == 1
    assert remote.refs["main"] != packaged.base
    assert not remote.writes
    _assert_board_held(packaged)


def test_approved_publication_routes_the_exact_pr_and_replays_committed_receipt(
    packaged, capsys, monkeypatch
):
    prepared = _prepare(packaged, capsys)
    remote = _OfflineRemote(monkeypatch, prepared)
    approval = _approval(packaged, prepared)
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
            _approval(packaged, prepared, **{"artifact-sha256": "0" * 64})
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
