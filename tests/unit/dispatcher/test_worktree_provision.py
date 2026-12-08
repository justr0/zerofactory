"""Real local Git cases for durable linked-checkout provisioning."""

import os
import subprocess
from pathlib import Path

import pytest

from dispatcher import worktree_provision as provision

pytestmark = pytest.mark.skipif(
    not provision.supports_durable_checkout_add(),
    reason="durable checkout requires POSIX directory identity and atomic rename",
)

_BRANCH = "task/durable-add"
_REF = f"refs/heads/{_BRANCH}"
_NONCE = "zerofactory:test-checkout-intent"


class _Interrupted(BaseException):
    pass


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, timeout=5
    ).stdout


def _branch_oid(repo: Path, ref: str = "HEAD") -> str:
    return _git(repo, "rev-parse", "--verify", ref).decode("ascii").strip()


def test_materialize_rejects_copied_stamp_on_empty_stage(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkout = tmp_path / "checkout"
    plan = provision.plan_checkout_add(git_repo, checkout, _REF, _NONCE)
    stage = Path(plan.stage)

    def interrupt_move(*args):
        raise _Interrupted

    with monkeypatch.context() as scoped:
        scoped.setattr(provision, "_move_stage", interrupt_move)
        with pytest.raises(_Interrupted):
            provision.materialize_checkout_add(plan)

    stamps = {
        name: os.getxattr(stage, name)
        for name in os.listxattr(stage)
        if name.startswith("user.zerofactory.")
    }
    assert stamps
    original = stage.with_name("original-stage")
    stage.rename(original)
    stage.mkdir()
    for name, data in stamps.items():
        os.setxattr(stage, name, data)
    replacement = stage.stat()

    with pytest.raises((OSError, ValueError)):
        provision.materialize_checkout_add(plan)

    assert not os.path.lexists(checkout)
    assert os.path.samestat(stage.stat(), replacement)
    assert not tuple(stage.iterdir())
    assert not tuple(original.iterdir())
    assert all(os.getxattr(stage, name) == data for name, data in stamps.items())


@pytest.mark.parametrize("name", ["line\u2028separator", b"raw-\xff"])
def test_checkout_proof_round_trips_git_path_bytes(
    git_repo: Path, tmp_path: Path, name: str | bytes
):
    # Decode only after the platform skip; Windows cannot decode the raw bytes.
    checkout = tmp_path / os.fsdecode(name)
    intent = provision.prepare_checkout_add(
        git_repo, checkout, _REF, _NONCE, new_branch_from="HEAD"
    )
    proof = provision.add_locked_checkout(
        intent, ["-b", _BRANCH, _branch_oid(git_repo)]
    )
    assert proof.locked
    lock = Path(proof.git_dir) / "locked"
    assert lock.is_file()
    assert provision.finish_checkout_add(intent, proof)
    assert not lock.exists()
    recovered = provision.load_checkout_add(intent)
    assert recovered == proof
    assert recovered is not None and not recovered.locked
    assert (checkout / "README.md").read_bytes().startswith(b"# Test Repo")


@pytest.mark.parametrize(
    "cut",
    [
        "before-index",
        "before-admin",
        "empty-common",
        "missing-pointer",
        "empty-pointer",
        "conflicting-pointer",
        "owner-entry",
        "conflicting-head",
        "conflicting-common",
    ],
)
def test_partial_locked_git_registration_recovery(
    git_repo: Path, tmp_path: Path, cut: str
):
    checkout = tmp_path / "checkout"
    args = ["-b", _BRANCH, _branch_oid(git_repo)]
    intent = provision.prepare_checkout_add(
        git_repo, checkout, _REF, _NONCE, new_branch_from="HEAD"
    )
    proof = provision.add_locked_checkout(intent, args)
    admin = Path(proof.git_dir)
    # Keep Git's reciprocal checkout link and nonce lock while stopping
    # before some of Git's remaining admin and checkout writes.
    (admin / "index").unlink()
    tracked = checkout / "README.md"
    tracked.unlink()
    gitfile = checkout / ".git"
    pointer = gitfile.read_bytes()
    unrelated = tmp_path / "unrelated"
    _git(
        git_repo,
        "worktree",
        "add",
        "--detach",
        "--lock",
        "--reason",
        "unrelated owner",
        str(unrelated),
        "HEAD",
    )
    foreign_gitfile = (unrelated / ".git").read_bytes()
    foreign_path = os.fsdecode(foreign_gitfile.removeprefix(b"gitdir: ").rstrip(b"\n"))
    foreign_admin = (unrelated / foreign_path).resolve()
    foreign_lock = (foreign_admin / "locked").read_bytes()
    foreign_link = (foreign_admin / "gitdir").read_bytes()
    lock = admin / "locked"
    reason = lock.read_bytes()
    head = admin / "HEAD"
    common = admin / "commondir"
    original_head = head.read_bytes()
    owner_file = checkout / "keep.txt"
    if cut in {"before-admin", "owner-entry", "missing-pointer", "empty-pointer"}:
        for path in (head, common):
            path.unlink()
    if cut == "missing-pointer":
        gitfile.unlink()
    elif cut == "empty-pointer":
        gitfile.write_bytes(b"")
    elif cut == "empty-common":
        common.write_bytes(b"")
        head.unlink()
    conflict = {
        "conflicting-head": (head, b"ref: refs/heads/main\n"),
        "conflicting-common": (common, b"../unrelated-repo\n"),
        "conflicting-pointer": (gitfile, b"gitdir: ../unrelated-repo\n"),
    }.get(cut)
    if conflict is not None:
        path, data = conflict
        path.write_bytes(data)
    if cut == "owner-entry":
        owner_file.write_bytes(b"manual addition")

    mutations = []

    def record_recovery(command, **kwargs):
        if command[:2] in (["git", "read-tree"], ["git", "worktree"]):
            mutations.append(command[1:])
        return subprocess.run(command, **kwargs)

    if cut in {
        "before-index",
        "before-admin",
        "empty-common",
        "missing-pointer",
        "empty-pointer",
    }:
        recovered = provision.add_locked_checkout(intent, args, run_git=record_recovery)
        assert mutations == [["read-tree", "-m", "-u", "HEAD"]]
        assert recovered.locked and recovered.git_dir_id == proof.git_dir_id
        assert Path(recovered.git_dir) == admin
        assert provision.load_checkout_add(intent) == recovered
        if cut not in {"missing-pointer", "empty-pointer"}:
            assert recovered.git_file_id == proof.git_file_id
            assert gitfile.read_bytes() == pointer
        assert tracked.read_bytes().startswith(b"# Test Repo")
        assert (admin / "index").is_file()
        assert head.read_bytes() == original_head
        assert (
            admin / os.fsdecode(common.read_bytes().removesuffix(b"\n"))
        ).resolve() == (git_repo / ".git").resolve()
    else:
        with pytest.raises((OSError, ValueError)):
            provision.add_locked_checkout(intent, args, run_git=record_recovery)
        assert mutations == []
        assert not tracked.exists()
        assert not (admin / "index").exists()
        if cut == "owner-entry":
            assert not head.exists() and not common.exists()
            assert owner_file.read_bytes() == b"manual addition"
        else:
            assert conflict is not None
            path, data = conflict
            assert path.read_bytes() == data
        if cut != "conflicting-pointer":
            assert gitfile.read_bytes() == pointer
    assert lock.read_bytes() == reason
    assert (unrelated / ".git").read_bytes() == foreign_gitfile
    assert (foreign_admin / "locked").read_bytes() == foreign_lock
    assert (foreign_admin / "gitdir").read_bytes() == foreign_link


def test_detached_checkout_with_head_lock_cannot_be_published(
    git_repo: Path, tmp_path: Path
):
    checkout = tmp_path / "detached"
    pinned = _branch_oid(git_repo)
    intent = provision.prepare_checkout_add(
        git_repo, checkout, "HEAD", _NONCE, detached_oid=pinned
    )
    args = ["--detach", pinned]
    proof = provision.add_locked_checkout(intent, args)
    assert proof.locked
    admin = Path(proof.git_dir)
    head_lock = admin / "HEAD.lock"
    head_lock.write_bytes(b"concurrent Git writer\n")
    files = [admin / "HEAD", head_lock, admin / "locked", checkout / ".git"]
    before = {path: path.read_bytes() for path in files}

    assert provision.load_checkout_add(intent) is None
    assert not provision.finish_checkout_add(intent, proof)
    with pytest.raises((OSError, ValueError)):
        provision.add_locked_checkout(intent, args)

    assert {path: path.read_bytes() for path in files} == before


def test_reftable_rejection_does_not_stage_or_stamp_checkout(tmp_path: Path):
    repo = tmp_path / "reftable"
    init = subprocess.run(
        ["git", "init", "--ref-format=reftable", "-b", "main", str(repo)],
        capture_output=True,
        timeout=5,
        env={**os.environ, "LC_ALL": "C"},
    )
    if b"unknown option" in init.stderr and b"ref-format" in init.stderr:
        pytest.skip("installed Git predates reftable repositories")
    init.check_returncode()
    assert _git(repo, "rev-parse", "--show-ref-format").strip() == b"reftable"
    common = repo / ".git"
    attrs = set(os.listxattr(common))
    checkout = tmp_path / "checkout"

    assert not provision.supports_durable_checkout_add(repo)
    with pytest.raises(ValueError, match="files reference backend"):
        provision.plan_checkout_add(repo, checkout, _REF, _NONCE)

    assert set(tmp_path.iterdir()) == {repo}
    assert set(os.listxattr(common)) == attrs
    assert not (common / "worktrees").exists()


def test_replay_uses_branch_claim_after_atomic_ref_creation(
    git_repo: Path, tmp_path: Path
):
    checkout = tmp_path / "checkout"
    intent = provision.prepare_checkout_add(
        git_repo, checkout, _REF, _NONCE, new_branch_from="HEAD"
    )
    pinned = _branch_oid(git_repo)
    assert intent.start_oid == pinned
    args = ["-b", _BRANCH, pinned]

    def stop_after_ref_claim(command, **kwargs):
        result = subprocess.run(command, **kwargs)
        if command[:2] == ["git", "update-ref"]:
            assert result.returncode == 0
            raise _Interrupted
        return result

    with pytest.raises(_Interrupted):
        provision.add_locked_checkout(intent, args, run_git=stop_after_ref_claim)
    assert not tuple(checkout.iterdir())
    assert _branch_oid(git_repo, _REF) == pinned
    _git(git_repo, "commit", "--allow-empty", "-m", "Advance base after interruption")
    assert _branch_oid(git_repo) != pinned

    commands = []

    def record_replay(command, **kwargs):
        commands.append(command)
        return subprocess.run(command, **kwargs)

    proof = provision.add_locked_checkout(intent, args, run_git=record_replay)
    assert proof.locked
    assert _branch_oid(checkout) == pinned
    worktree_commands = [
        command[:3] for command in commands if command[:2] == ["git", "worktree"]
    ]
    assert worktree_commands == [["git", "worktree", "add"]]
    assert not any(command[:2] == ["git", "update-ref"] for command in commands)


def test_unrelated_branch_at_pinned_commit_cannot_satisfy_add_claim(
    git_repo: Path, tmp_path: Path
):
    checkout = tmp_path / "checkout"
    intent = provision.prepare_checkout_add(
        git_repo, checkout, _REF, _NONCE, new_branch_from="HEAD"
    )
    pinned = _branch_oid(git_repo)
    _git(git_repo, "update-ref", "--create-reflog", "-m", "manual branch", _REF, pinned)
    reflog = _git(git_repo, "reflog", "show", _REF)

    with pytest.raises((OSError, ValueError, subprocess.CalledProcessError)):
        provision.add_locked_checkout(intent, ["-b", _BRANCH, pinned])

    assert not tuple(checkout.iterdir())
    assert _branch_oid(git_repo, _REF) == pinned
    assert _git(git_repo, "reflog", "show", _REF) == reflog
