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


@pytest.mark.parametrize("name", ["line\u2028separator", os.fsdecode(b"raw-\xff")])
def test_checkout_proof_round_trips_git_path_bytes(
    git_repo: Path, tmp_path: Path, name: str
):
    checkout = tmp_path / name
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


@pytest.mark.parametrize("owner_entry", [False, True])
def test_partial_locked_git_registration_recovers_only_without_owner_entries(
    git_repo: Path, tmp_path: Path, owner_entry: bool
):
    checkout = tmp_path / "checkout"
    args = ["-b", _BRANCH, _branch_oid(git_repo)]
    intent = provision.prepare_checkout_add(
        git_repo, checkout, _REF, _NONCE, new_branch_from="HEAD"
    )
    proof = provision.add_locked_checkout(intent, args)
    admin = Path(proof.git_dir)
    # Simulate the admin files and reciprocal .git link Git writes before
    # installing the index and tracked checkout contents.
    (admin / "index").unlink()
    tracked = checkout / "README.md"
    tracked.unlink()
    pointer = (checkout / ".git").read_bytes()
    lock = admin / "locked"
    reason = lock.read_bytes()
    owner_file = checkout / "keep.txt"
    if owner_entry:
        owner_file.write_bytes(b"manual addition")

    mutations = []

    def record_recovery(command, **kwargs):
        if command[:2] in (["git", "read-tree"], ["git", "worktree"]):
            mutations.append(command[1:])
        return subprocess.run(command, **kwargs)

    if owner_entry:
        with pytest.raises((OSError, ValueError)):
            provision.add_locked_checkout(intent, args, run_git=record_recovery)
        assert mutations == []
        assert owner_file.read_bytes() == b"manual addition"
        assert not tracked.exists()
        assert not (admin / "index").exists()
    else:
        recovered = provision.add_locked_checkout(intent, args, run_git=record_recovery)
        assert mutations == [["read-tree", "-m", "-u", "HEAD"]]
        assert recovered == proof and recovered.locked
        assert tracked.read_bytes().startswith(b"# Test Repo")
        assert (admin / "index").is_file()
    assert (checkout / ".git").read_bytes() == pointer
    assert lock.read_bytes() == reason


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
