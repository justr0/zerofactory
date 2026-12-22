"""Exercise the operator seed check against real offline Git clones."""

import hashlib
import json

import pytest

from dispatcher import native_intake_seed_check as seed_check
from tests.unit.test_native_pipeline import _git

_PROFILE = "rotation-check"


@pytest.fixture
def seed_rotation(tmp_path, git_repo):
    old_base = _git(git_repo, "rev-parse", "HEAD")
    old_seed = tmp_path / "old-seed"
    _git(tmp_path, "clone", "--no-local", str(git_repo), str(old_seed))

    _git(git_repo, "commit", "--allow-empty", "-m", "rotate seed base")
    new_base = _git(git_repo, "rev-parse", "HEAD")
    rotated_seed = tmp_path / "rotated-seed"
    _git(tmp_path, "clone", "--no-local", str(git_repo), str(rotated_seed))
    return old_seed, rotated_seed, old_base, new_base


@pytest.fixture
def scratch_root(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir(mode=0o700)
    alias = tmp_path / "scratch-alias"
    alias.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(seed_check, "_SCRATCH_ROOT", alias)
    yield root
    assert not list(root.iterdir())


def _write_profile(path, base_sha):
    profile = {
        "board_slug": "test",
        "repo_alias": "code",
        "git_url": "https://example.invalid/private-origin.git",
        "target_branch": "main",
        "base_sha": base_sha,
        "builder_argv": ["/nonexistent/private-builder", "private-builder-argument"],
        "check_argv": ["/nonexistent/private-check", "private-check-argument"],
    }
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(json.dumps({_PROFILE: profile}), encoding="utf-8")
    canonical = json.dumps(profile, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _argv(seed, profiles, digest):
    return [
        "--profiles",
        str(profiles),
        "--profile",
        _PROFILE,
        "--profile-digest",
        digest,
        "--seed",
        str(seed),
    ]


def _snapshot(path):
    return {
        entry.relative_to(path): (
            entry.stat().st_mode,
            entry.stat().st_mtime_ns,
            entry.read_bytes() if entry.is_file() else None,
        )
        for entry in (path, *path.rglob("*"))
    }


def _assert_refused(capsys, reason):
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"native_intake_seed_check: {reason}\n"


def test_rotated_seed_transfers_a_pinned_ancestor(
    tmp_path, capsys, monkeypatch, seed_rotation, scratch_root
):
    _, seed, old_base, new_base = seed_rotation
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, old_base)
    before = _snapshot(seed)
    monkeypatch.setenv("TMPDIR", str(seed))

    assert seed_check.main(_argv(seed, profiles, digest)) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "profile": _PROFILE,
        "base_sha": old_base,
        "status": "verified",
    }
    assert _git(seed, "rev-parse", "HEAD") == new_base
    assert _snapshot(seed) == before


def test_shallow_seed_is_refused_even_when_its_tip_is_pinned(
    tmp_path, capsys, git_repo, scratch_root
):
    _git(git_repo, "commit", "--allow-empty", "-m", "make a shallow boundary")
    seed = tmp_path / "shallow-seed"
    _git(tmp_path, "clone", "--no-local", "--depth=1", str(git_repo), str(seed))
    assert _git(seed, "rev-parse", "--is-shallow-repository") == "true"
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, _git(seed, "rev-parse", "HEAD"))
    before = _snapshot(seed)

    assert seed_check.main(_argv(seed, profiles, digest)) == 1
    _assert_refused(capsys, "offline Git could not clone pinned seed")
    assert _snapshot(seed) == before


def test_old_seed_does_not_transfer_the_rotated_pin(
    tmp_path, capsys, seed_rotation, scratch_root
):
    seed, _, _, new_base = seed_rotation
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, new_base)
    before = _snapshot(seed)

    assert seed_check.main(_argv(seed, profiles, digest)) == 1
    _assert_refused(capsys, "offline Git could not inspect pinned base")
    assert _snapshot(seed) == before


def test_unreferenced_commit_present_only_in_seed_is_not_transferred(
    tmp_path, capsys, seed_rotation, scratch_root
):
    _, seed, _, new_base = seed_rotation
    unreferenced = _git(
        seed,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit-tree",
        f"{new_base}^{{tree}}",
        "-p",
        new_base,
        "-m",
        "unreferenced checkpoint",
    )
    assert _git(seed, "cat-file", "-t", unreferenced) == "commit"
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, unreferenced)

    assert seed_check.main(_argv(seed, profiles, digest)) == 1
    _assert_refused(capsys, "offline Git could not inspect pinned base")


def test_transferred_blob_does_not_pass_as_pinned_commit(
    tmp_path, capsys, seed_rotation, scratch_root
):
    _, seed, _, _ = seed_rotation
    blob = _git(seed, "rev-parse", "HEAD:README.md")
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, blob)

    assert seed_check.main(_argv(seed, profiles, digest)) == 1
    _assert_refused(capsys, "pinned base is not a commit")


def test_old_digest_is_refused_before_seed_access(tmp_path, capsys, seed_rotation):
    _, _, old_base, new_base = seed_rotation
    profiles = tmp_path / "private-profiles.json"
    old_digest = _write_profile(profiles, old_base)
    _write_profile(profiles, new_base)

    assert seed_check.main(_argv(tmp_path / "missing-seed", profiles, old_digest)) == 1
    _assert_refused(capsys, "configured profile digest does not match its pin")


def test_missing_seed_diagnostic_does_not_expose_path(tmp_path, capsys, seed_rotation):
    _, _, _, new_base = seed_rotation
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, new_base)

    assert seed_check.main(_argv(tmp_path / "missing-seed", profiles, digest)) == 1
    _assert_refused(capsys, "cannot verify pinned seed")


def test_refuses_scratch_root_inside_seed(tmp_path, capsys, monkeypatch, seed_rotation):
    _, seed, _, new_base = seed_rotation
    profiles = tmp_path / "private-profiles.json"
    digest = _write_profile(profiles, new_base)
    monkeypatch.setattr(seed_check, "_SCRATCH_ROOT", seed / ".git")
    before = _snapshot(seed)

    assert seed_check.main(_argv(seed, profiles, digest)) == 1
    _assert_refused(capsys, "scratch directory must be outside the seed")
    assert _snapshot(seed) == before


@pytest.mark.parametrize(
    ("argument", "value"),
    [("--seed", "relative"), ("--profiles", "relative"), ("--profile-digest", "f")],
)
def test_invalid_cli_arguments_are_usage_errors(tmp_path, capsys, argument, value):
    args = _argv(tmp_path, tmp_path / "private-profiles.json", "f" * 64)
    args[args.index(argument) + 1] = value

    with pytest.raises(SystemExit) as error:
        seed_check.main(args)
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "usage:" in output.err
