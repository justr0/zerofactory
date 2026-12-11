"""Unit tests for the parity-harness safety guards: each refusal is proven
with fake "real" paths and no process started, including at the runner level.
"""

from __future__ import annotations

import os
import signal
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e.parity import guards, runner
from tests.e2e.parity.guards import (
    GuardRefused,
    RunRefused,
    allocate_free_port,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
)
from tests.e2e.parity.hosts import HostHandle


def test_guard_hermes_home_refuses_the_real_root_and_homes_below_it(
    tmp_path: Path,
) -> None:
    """Equality and below-root candidates both map onto the real root."""
    fake_real_home = tmp_path / "fake-real-hermes"
    fake_real_home.mkdir()
    with pytest.raises(GuardRefused, match="real"):
        guard_hermes_home(fake_real_home, fake_real_home)
    inside = fake_real_home / "profiles" / "zf-x" / "cache" / "scratch" / "run" / "home"
    with pytest.raises(GuardRefused, match="real"):
        guard_hermes_home(inside, fake_real_home)


def test_guard_hermes_home_allows_a_throwaway_home(tmp_path: Path) -> None:
    fake_real_home = tmp_path / "fake-real-hermes"
    throwaway = tmp_path / "run" / "home"
    resolved = guard_hermes_home(throwaway, fake_real_home)
    assert resolved == throwaway.resolve()


def test_resolve_default_home_collapses_homes_below_the_native_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_native = (tmp_path / "fake-native-hermes").resolve()
    monkeypatch.setattr(guards, "native_hermes_root", lambda: fake_native)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert guards.resolve_default_home() == fake_native
    # A scratch temp dir inside the root still resolves to the real root.
    monkeypatch.setenv(
        "HERMES_HOME", str(fake_native / "profiles" / "zf-x" / "cache" / "scratch")
    )
    assert guards.resolve_default_home() == fake_native
    # A custom home outside the native root resolves to itself.
    outside = tmp_path / "custom-home"
    monkeypatch.setenv("HERMES_HOME", str(outside))
    assert guards.resolve_default_home() == outside.resolve()
    # A custom <root>/profiles/<name> home maps onto <root>, like Hermes does.
    monkeypatch.setenv(
        "HERMES_HOME", str(tmp_path / "custom-root" / "profiles" / "zf-x")
    )
    assert guards.resolve_default_home() == (tmp_path / "custom-root").resolve()


def test_guard_database_path_refuses_live_and_allows_the_run_db(
    tmp_path: Path,
) -> None:
    fake_live_db = tmp_path / "fake-live" / "zerofactory.db"
    with pytest.raises(GuardRefused, match="live"):
        guard_database_path(fake_live_db, fake_live_db)
    run_db = tmp_path / "run" / "board.db"
    assert guard_database_path(run_db, fake_live_db) == run_db.resolve()


def test_guard_port_free_refuses_a_taken_port_and_allows_a_free_one() -> None:
    port = allocate_free_port()
    with socket.socket() as occupant:
        occupant.bind(("127.0.0.1", port))
        occupant.listen(1)
        with pytest.raises(GuardRefused, match="already taken"):
            guard_port_free(port)
    free_port = allocate_free_port()
    assert guard_port_free(free_port) == free_port


def test_make_run_dir_skips_bases_below_the_native_root_or_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A zf-* worker's TMPDIR sits below ~/.hermes; the run dir must not."""
    fake_native = (tmp_path / "fake-native-hermes").resolve()
    monkeypatch.setattr(runner, "native_hermes_root", lambda: fake_native)
    scratch = fake_native / "profiles" / "zf-x" / "cache" / "scratch"
    scratch.mkdir(parents=True)
    safe = tmp_path / "safe"
    safe.mkdir()
    run_dir = runner._make_run_dir(bases=[scratch, safe])
    assert not run_dir.is_relative_to(fake_native)
    assert run_dir.is_relative_to(safe.resolve())
    with pytest.raises(RunRefused, match="native Hermes root"):
        runner._make_run_dir(bases=[fake_native / "scratch"])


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
        # Positional shapes the old denylist let through.
        ["hermes", "-p", "zf-orchestrator", "webapp"],
        ["hermes", "--profile", "x", "dashboard", "register"],
        ["hermes", "dashboard", "--port", "1", "register"],
    ],
)
def test_forbidden_commands_are_refused(argv: list[str]) -> None:
    with pytest.raises(GuardRefused):
        assert_permitted_command(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["hermes", "dashboard", "--host", "127.0.0.1", "--port", "9119", "--isolated"],
        ["hermes", "dashboard", "--skip-build", "--no-open", "--isolated"],
        ["hermes", "--version"],
        ["python", "-m", "dashboard.standalone", "--host", "127.0.0.1", "--port", "1"],
        ["/bin/sleep", "900"],
    ],
)
def test_harness_commands_are_permitted(argv: list[str]) -> None:
    assert assert_permitted_command(argv) == argv


def _run_parity_with_recorder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Patch run_parity's tooling seams; any spawn fails the test."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def _no_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the harness spawned a process before its guards ran")

    monkeypatch.setattr(runner, "_make_run_dir", lambda: run_dir)
    monkeypatch.setattr(
        runner, "_require_tooling", lambda: (None, None, "/usr/bin/chromium")
    )
    monkeypatch.setattr(runner._ProcessTracker, "spawn", _no_spawn)
    monkeypatch.setattr(runner.fixtures, "spawn_fake_worker", _no_spawn)
    return run_dir


def test_run_parity_refuses_before_any_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The live-database and real-home guards both fire before any spawn."""
    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(
        runner, "resolve_default_home", lambda: tmp_path / "fake-real-hermes"
    )
    monkeypatch.setattr(runner, "_live_factory_db", lambda: run_dir / "board.db")
    with pytest.raises(GuardRefused, match="live"):
        runner.run_parity(["legacy"], ["settings_view"], ["legacy"])
    assert not run_dir.exists()

    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "resolve_default_home", lambda: run_dir / "home")
    monkeypatch.setattr(runner, "_live_factory_db", lambda: tmp_path / "fake-live.db")
    with pytest.raises(GuardRefused, match="real"):
        runner.run_parity(["legacy"], ["settings_view"], ["legacy"])
    assert not run_dir.exists()


def test_teardown_survives_a_sigint_during_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A SIGINT delivered while teardown runs must not abort the teardown.

    The runner masks the teardown signals for its finally block: an
    interrupt there is lost anyway, while the KeyboardInterrupt it would
    raise leaks the hosts, their helpers and the run directory (observed
    live). The point: the run RETURNS, teardown ran, the dir was removed.
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stopped: list[bool] = []
    terminated: list[bool] = []

    class FakeBrowser:
        def new_page(self):
            return object()  # noqa: E701 - test fake

        def close(self) -> None:
            return None

    class FakeDriver:
        name = "fake"

        def available(self) -> str | None:
            return None

        def start(self, _runtime: object) -> HostHandle:
            return HostHandle(
                name="fake",
                base_url="http://127.0.0.1:1/",
                api_base="http://127.0.0.1:1",
            )

        def stop(self, _handle: HostHandle) -> None:
            stopped.append(True)
            # Deliver a real SIGINT to this process mid-teardown.
            os.kill(os.getpid(), signal.SIGINT)

    class FakeWorker:
        process = None

    class FakeTracker(runner._ProcessTracker):
        def terminate_all(self) -> None:
            terminated.append(True)
            super().terminate_all()

    monkeypatch.setattr(runner, "_make_run_dir", lambda: run_dir)

    def fake_tooling():
        return (
            lambda: SimpleNamespace(
                start=lambda: SimpleNamespace(
                    chromium=SimpleNamespace(launch=lambda **_kw: FakeBrowser())
                )
            ),
            SimpleNamespace(set_options=lambda **_kw: None),
            "/usr/bin/chromium",
        )

    monkeypatch.setattr(runner, "_require_tooling", fake_tooling)
    monkeypatch.setattr(runner, "driver_for", lambda _name: FakeDriver())
    monkeypatch.setattr(runner, "_ProcessTracker", FakeTracker, raising=False)
    monkeypatch.setattr(
        runner.fixtures, "spawn_fake_worker", lambda *_a, **_kw: FakeWorker()
    )
    monkeypatch.setattr(runner.fixtures, "track_running_task", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        runner, "resolve_default_home", lambda: tmp_path / "fake-real-hermes"
    )
    monkeypatch.setattr(runner, "_live_factory_db", lambda: tmp_path / "fake-live.db")

    # The host cell is unsupported (fake driver name): the gate must be red.
    result = runner.run_parity(["legacy"], ["settings_view"], ["legacy"])
    assert stopped == [True]
    assert terminated == [True]
    assert result == 1
    assert not run_dir.exists()
