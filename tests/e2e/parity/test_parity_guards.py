"""Unit tests for the parity-harness safety guards: every refusal is proven
with fake "real" paths, no process started, including at the runner level."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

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
    guard_report_path,
)
from tests.e2e.parity.hosts import _child_listens_on, _scrubbed_env


def test_guard_hermes_home_refuses_the_real_root_and_allows_a_throwaway(
    tmp_path: Path,
) -> None:
    """Equality and below-root candidates map onto the real root; a
    throwaway home outside it is accepted."""
    fake_real_home = tmp_path / "fake-real-hermes"
    fake_real_home.mkdir()
    with pytest.raises(GuardRefused, match="real"):
        guard_hermes_home(fake_real_home, fake_real_home)
    inside = fake_real_home / "profiles" / "zf-x" / "cache" / "scratch" / "run" / "home"
    with pytest.raises(GuardRefused, match="real"):
        guard_hermes_home(inside, fake_real_home)
    throwaway = tmp_path / "run" / "home"
    assert guard_hermes_home(throwaway, fake_real_home) == throwaway.resolve()


def test_resolve_default_home_collapses_homes_below_the_native_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_native = (tmp_path / "fake-native-hermes").resolve()
    monkeypatch.setattr(guards, "native_hermes_root", lambda: fake_native)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert guards.resolve_default_home() == fake_native
    monkeypatch.setenv(
        "HERMES_HOME", str(fake_native / "profiles" / "zf-x" / "cache" / "scratch")
    )
    assert guards.resolve_default_home() == fake_native
    outside = tmp_path / "custom-home"
    monkeypatch.setenv("HERMES_HOME", str(outside))
    assert guards.resolve_default_home() == outside.resolve()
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


def test_guard_report_path_refuses_existing_symlink_and_live_db(
    tmp_path: Path,
) -> None:
    """An explicit report destination never overwrites or follows a symlink."""
    live_db = tmp_path / "fake-live" / "zerofactory.db"
    existing = tmp_path / "report.json"
    existing.write_text("{}", encoding="utf-8")
    with pytest.raises(GuardRefused, match="already exists"):
        guard_report_path(existing, live_db)
    linked = tmp_path / "linked.json"
    linked.symlink_to(existing)  # a symlink — even to a missing target
    with pytest.raises(GuardRefused, match="already exists"):
        guard_report_path(linked, live_db)
    through = tmp_path / "link-dir"
    through.symlink_to(tmp_path / "real-dir")  # symlinked parent: never followed
    with pytest.raises(GuardRefused, match="symlink"):
        guard_report_path(through / "report.json", live_db)
    with pytest.raises(GuardRefused, match="live"):
        guard_report_path(live_db, live_db)  # the review's --json probe
    fresh = tmp_path / "fresh" / "report.json"
    assert guard_report_path(fresh, live_db) == fresh


def test_scrubbed_env_redirects_inherited_state_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every state path and HOME/XDG/tmp stays inside the run dir (regression:
    an inherited ZEROFACTORY_SCANNER_STATE wrote outside the run directory)."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv("ZEROFACTORY_SCANNER_STATE", "/fake/live/scanner-state.json")
    monkeypatch.setenv("ZEROFACTORY_DB", "/fake/live/zerofactory.db")
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", "/fake/live/workspaces")
    env = _scrubbed_env(run_dir)
    assert env["ZEROFACTORY_SCANNER_STATE"].startswith(str(run_dir))
    assert env["ZEROFACTORY_LOCK_PATH"].startswith(str(run_dir))
    assert env["ZEROFACTORY_WORKSPACES_DIR"].startswith(str(run_dir))
    assert "ZEROFACTORY_DB" not in env  # the drivers re-point it at the run db
    assert env["HOME"] == str(run_dir / "home")
    assert env["TMPDIR"] == str(run_dir / "tmp")
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        assert env[key].startswith(str(run_dir))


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
        ["hermes", "gateway", "install"],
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
    """The guards fire before any spawn: live db, taken port, --json at live db."""
    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(
        runner, "resolve_default_home", lambda: tmp_path / "fake-real-hermes"
    )
    monkeypatch.setattr(runner, "_live_factory_db", lambda: run_dir / "board.db")
    with pytest.raises(GuardRefused, match="live"):
        runner.run_parity(["legacy"], ["settings_view"], ["legacy"])
    assert not run_dir.exists()

    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "resolve_default_home", lambda: tmp_path / "fake-home")
    monkeypatch.setattr(runner, "_live_factory_db", lambda: tmp_path / "fake-live.db")
    port = runner.allocate_free_port()
    with socket.socket() as occupant:
        occupant.bind(("127.0.0.1", port))
        occupant.listen(1)
        monkeypatch.setattr(runner, "allocate_free_port", lambda: port)
        with pytest.raises(GuardRefused, match="already taken"):
            runner.run_parity(["standalone"], ["settings_view"], ["standalone"])
    assert not run_dir.exists()

    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    live_report = tmp_path / "fake-live" / "zerofactory.db"
    live_report.parent.mkdir()
    live_report.write_bytes(b"sqlite")
    monkeypatch.setattr(runner, "resolve_default_home", lambda: tmp_path / "fake-home")
    monkeypatch.setattr(runner, "_live_factory_db", lambda: live_report)
    with pytest.raises(GuardRefused, match="already exists"):
        runner.run_parity(
            ["standalone"], ["settings_view"], ["standalone"], json_path=live_report
        )
    assert not run_dir.exists()


def test_main_refuses_empty_selections() -> None:
    """Empty --hosts/--scenarios/--required selections never run."""
    assert runner.main(["--hosts", ","]) == runner.RUN_REFUSAL_EXIT
    assert runner.main(["--scenarios", ","]) == runner.RUN_REFUSAL_EXIT
    assert runner.main(["--required", ","]) == runner.RUN_REFUSAL_EXIT


def test_child_listens_on_survives_fd_churn(tmp_path: Path) -> None:
    """Regression: a transient fd vanishing mid-scan must not fail a live
    child's readiness check (the harness's own probe connection closes)."""
    helper = tmp_path / "churning_listener.py"
    helper.write_text(
        "import socket, threading, time\n"
        "srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(1)\n"
        "print(srv.getsockname()[1], flush=True)\n"
        "threading.Thread(\n"
        "    target=lambda: [socket.socket().close() for _ in iter(int, 1)],\n"
        "    daemon=True,\n"
        ").start()\n"
        "time.sleep(15)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen([sys.executable, str(helper)], stdout=subprocess.PIPE)
    try:
        port = int(process.stdout.readline())
        assert _child_listens_on(port, process)
    finally:
        process.terminate()
        process.wait(timeout=5)
        process.stdout.close()


def test_reaper_confirms_a_detached_owner_gone(tmp_path: Path) -> None:
    """Real owned-process regression: a detached helper that ignores SIGTERM
    is escalated to SIGKILL and confirmed gone."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    helper = tmp_path / "term_ignoring_helper.py"
    helper.write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(300)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, str(helper)],
        env={"PATH": os.environ.get("PATH", ""), "ZF_PARITY_RUN_DIR": str(run_dir)},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            if process.pid in runner._run_dir_straggler_pids(run_dir):
                break
            time.sleep(0.1)
        assert process.pid in runner._run_dir_straggler_pids(run_dir)
        assert runner._reap_run_dir_processes(run_dir) == []
        assert process.poll() is not None
        assert process.pid not in runner._run_dir_straggler_pids(run_dir)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
