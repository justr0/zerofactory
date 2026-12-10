"""Unit tests for the parity-harness safety guards.

Each test proves a refusal with fake "real" paths and no process started.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from tests.e2e.parity.guards import (
    GuardRefused,
    allocate_free_port,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
)


def test_guard_hermes_home_refuses_the_real_default_home(tmp_path: Path) -> None:
    fake_real_home = tmp_path / "fake-real-hermes"
    fake_real_home.mkdir()
    with pytest.raises(GuardRefused, match="real"):
        guard_hermes_home(fake_real_home, fake_real_home)


def test_guard_hermes_home_allows_a_throwaway_home(tmp_path: Path) -> None:
    fake_real_home = tmp_path / "fake-real-hermes"
    throwaway = tmp_path / "run" / "home"
    resolved = guard_hermes_home(throwaway, fake_real_home)
    assert resolved == throwaway.resolve()


def test_guard_database_path_refuses_the_live_factory_database(tmp_path: Path) -> None:
    fake_live_db = tmp_path / "fake-live" / "zerofactory.db"
    with pytest.raises(GuardRefused, match="live"):
        guard_database_path(fake_live_db, fake_live_db)


def test_guard_database_path_allows_the_run_database(tmp_path: Path) -> None:
    fake_live_db = tmp_path / "fake-live" / "zerofactory.db"
    run_db = tmp_path / "run" / "board.db"
    assert guard_database_path(run_db, fake_live_db) == run_db.resolve()


def test_guard_port_free_refuses_a_taken_port() -> None:
    port = allocate_free_port()
    with socket.socket() as occupant:
        occupant.bind(("127.0.0.1", port))
        occupant.listen(1)
        with pytest.raises(GuardRefused, match="already taken"):
            guard_port_free(port)


def test_guard_port_free_allows_a_free_port() -> None:
    port = allocate_free_port()
    assert guard_port_free(port) == port


@pytest.mark.parametrize(
    "argv",
    [
        ["systemctl", "stop", "hermes-dashboard.service"],
        ["hermes", "webapp"],
        ["/usr/bin/hermes", "webapp", "--port", "1"],
        ["hermes", "gateway", "install"],
        ["hermes", "gateway", "migrate", "--backends", "--apply"],
        ["hermes", "dashboard", "register"],
        ["hermes", "dashboard", "password"],
    ],
)
def test_forbidden_commands_are_refused(argv: list[str]) -> None:
    with pytest.raises(GuardRefused):
        assert_permitted_command(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["hermes", "dashboard", "--host", "127.0.0.1", "--port", "9119", "--isolated"],
        ["hermes", "--version"],
        ["python", "-m", "dashboard.standalone", "--host", "127.0.0.1", "--port", "1"],
        ["/bin/sleep", "900"],
    ],
)
def test_harness_commands_are_permitted(argv: list[str]) -> None:
    assert assert_permitted_command(argv) == argv
