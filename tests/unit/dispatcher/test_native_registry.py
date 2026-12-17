"""Legacy checkout access must not depend on an unused native registry layout."""

import os
import sys

import pytest

from dispatcher import native_lane
from paths import resolve_local_git_checkout


@pytest.fixture
def account(tmp_path, monkeypatch):
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("native reservations require an unprivileged Linux user")
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir(mode=0o700)
    checkout = root / "checkout"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(native_lane, "_account_home", lambda: home)
    return home, checkout


@pytest.mark.parametrize("layout", ["writable-home", "symlink-home"])
def test_unsupported_layout_without_registry_allows_legacy_checkout(account, layout):
    home, checkout = account
    if layout == "writable-home":
        home.chmod(0o770)
    else:
        target = home.with_name("real-home")
        home.rename(target)
        home.symlink_to(target, target_is_directory=True)

    assert resolve_local_git_checkout(checkout) == checkout
    with pytest.raises((OSError, native_lane.LaneRefused)):
        with native_lane._registry(create=True):
            pytest.fail("native registry opened beneath an unsafe account home")
    assert not (home / ".local").exists()

    # An existing registry under the same unsafe layout cannot be trusted.
    (home / ".local/state/zerofactory-native").mkdir(parents=True, mode=0o700)
    with pytest.raises(ValueError, match="reserved native checkout"):
        resolve_local_git_checkout(checkout)


def test_unsearchable_parent_does_not_prove_registry_absence(account):
    home, checkout = account
    state = home / ".local/state"
    state.mkdir(parents=True, mode=0o700)
    state.chmod(0o600)
    try:
        with pytest.raises(ValueError, match="reserved native checkout"):
            resolve_local_git_checkout(checkout)
    finally:
        state.chmod(0o700)


@pytest.fixture
def reservation(account):
    home, checkout = account
    state = home / "native-state"
    cgroup = home / "native-cgroup"
    db = home / "board.db"
    state.mkdir()
    cgroup.mkdir()
    db.touch()
    owner = native_lane._owner(db, "native", "a" * 32)
    native_lane._check_registry(owner, (checkout, state, cgroup), reserve=True)

    other = checkout.with_name("unreserved")
    (other / ".git").mkdir(parents=True)
    return home / ".local/state/zerofactory-native", checkout, other


@pytest.mark.parametrize(
    "invalid", ["registry-symlink", "dangling-registry", "owner-symlink", "loose-mode"]
)
def test_invalid_registry_denies_even_unrelated_legacy_checkout(reservation, invalid):
    registry, _, other = reservation
    if invalid in {"registry-symlink", "dangling-registry"}:
        moved = registry.with_name("moved")
        registry.rename(moved)
        target = (
            moved if invalid == "registry-symlink" else registry.with_name("missing")
        )
        registry.symlink_to(target, target_is_directory=True)
    elif invalid == "owner-symlink":
        (owner,) = registry.glob("workspace-*.json")
        moved = registry.parent / owner.name
        owner.rename(moved)
        owner.symlink_to(moved)
    else:
        registry.chmod(0o755)

    with pytest.raises(ValueError, match="reserved native checkout"):
        resolve_local_git_checkout(other)


def test_valid_reservation_denies_only_overlapping_legacy_checkout(reservation):
    _, checkout, other = reservation
    assert resolve_local_git_checkout(other) == other
    with pytest.raises(ValueError, match="reserved native checkout"):
        resolve_local_git_checkout(checkout)
