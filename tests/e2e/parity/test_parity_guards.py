"""Unit tests for the parity-harness guards: every refusal is proven with
fake "real" paths, no process started, including at the runner level."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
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
from tests.e2e.parity.hosts import _apply_scrub, _child_listens_on, _scrubbed_env


def test_guard_hermes_home_refuses_the_real_root_and_allows_a_throwaway(
    tmp_path: Path,
) -> None:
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


def test_scrubbed_env_redirects_inherited_state_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression: inherited ZEROFACTORY_SCANNER_STATE wrote outside the run dir."""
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
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(run_dir / "tmp")
    for key in (
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
    ):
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
    """The guards fire before any spawn: live db, taken port, real home."""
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

    # The "real" home is the run dir itself.
    run_dir = _run_parity_with_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "resolve_default_home", lambda: run_dir)
    monkeypatch.setattr(runner, "_live_factory_db", lambda: tmp_path / "fake-live.db")
    with pytest.raises(GuardRefused, match="real"):
        runner.run_parity(["standalone"], ["settings_view"], ["standalone"])
    assert not run_dir.exists()


def test_main_refuses_empty_selections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both empty forms refuse without calling the runner; omitted = all."""
    monkeypatch.setattr(
        runner,
        "run_parity",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("runner called")),
    )
    for flag in ("--hosts", "--scenarios", "--required"):
        assert runner.main([flag, ","]) == runner.RUN_REFUSAL_EXIT
        assert runner.main([flag, ""]) == runner.RUN_REFUSAL_EXIT


def test_child_listens_on_survives_fd_churn(tmp_path: Path) -> None:
    """Regression: a transient fd vanishing mid-scan must not fail a live child."""
    helper = tmp_path / "churning_listener.py"
    helper.write_text(
        "import socket, threading, time\n"
        "srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(1)\n"
        "print(srv.getsockname()[1], flush=True)\n"
        "threading.Thread(target=lambda: [socket.socket().close() for _ in iter(int, 1)], daemon=True).start()\n"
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


TERM_IGNORING = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(300)\n"


def _spawn_owned(tmp_path: Path, run_dir: Path, body: str) -> subprocess.Popen:
    """A harness-owned probe carrying the run-dir marker in its environ."""
    script = tmp_path / "owned_probe.py"
    script.write_text(body, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script)],
        env={"PATH": os.environ.get("PATH", ""), "ZF_PARITY_RUN_DIR": str(run_dir)},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_scan(scan, run_dir: Path, timeout_s: float = 5.0) -> list[int]:
    """Poll a run-dir scan until it hits, for process tests."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if found := scan(run_dir):
            return found
        time.sleep(0.1)
    return []


def test_reaper_confirms_owned_survivors_gone(tmp_path: Path) -> None:
    """A TERM-ignoring detached leader, an orphaned non-leader (leader exited)
    and an owned own-group member are all confirmed gone."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    leader = _spawn_owned(tmp_path, run_dir, TERM_IGNORING)
    try:
        assert leader.pid in _wait_scan(runner._run_dir_straggler_pids, run_dir)
        assert runner._reap_run_dir_processes(run_dir) == []
        assert leader.poll() is not None
    finally:
        if leader.poll() is None:
            os.killpg(leader.pid, signal.SIGKILL)
    # The forker spawns a same-group child (marker inherited) and exits:
    # killpg(child pid) never lands; the reaper must signal its real group.
    forker = _spawn_owned(
        tmp_path,
        run_dir,
        "import subprocess, sys\n"
        f"subprocess.Popen([{sys.executable!r}, '-c', {TERM_IGNORING!r}])\n",
    )
    try:
        forker.wait(timeout=10)
        orphans = _wait_scan(runner._run_dir_straggler_pids, run_dir)
        assert orphans, "the orphaned non-leader never appeared in the scan"
        assert all(os.getpgid(pid) != pid for pid in orphans)  # leader is gone
        assert runner._reap_run_dir_processes(run_dir) == []
        assert not runner._run_dir_straggler_pids(run_dir)
    finally:
        for pid in runner._run_dir_straggler_pids(run_dir):
            os.kill(pid, signal.SIGKILL)
    # An owned process in our own group: signalled directly (a group signal
    # would hit the harness), never silently skipped by the scan.
    in_group = subprocess.Popen(
        [sys.executable, "-c", TERM_IGNORING],
        env={"PATH": os.environ.get("PATH", ""), "ZF_PARITY_RUN_DIR": str(run_dir)},
    )
    try:
        assert in_group.pid in _wait_scan(runner._run_dir_straggler_pids, run_dir)
        assert runner._reap_run_dir_processes(run_dir) == []
        assert in_group.poll() is not None
    finally:
        if in_group.poll() is None:
            in_group.kill()


def test_gateway_sightings_are_sampled_during_cells_and_outlive_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sightings: sampled during a scenario cell, persisted after the exit,
    blamed on their host (an unowned sighting fails closed on every host)."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    double = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "gateway"],
        env={"PATH": os.environ.get("PATH", ""), "ZF_PARITY_RUN_DIR": str(run_dir)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sightings = set(_wait_scan(runner._run_dir_gateway_ppids, run_dir))
    assert sightings, "the gateway double was never seen while alive"
    monkeypatch.setattr(runner, "SCENARIOS", {"settings_view": lambda _ctx: None})
    cell = ("legacy", "settings_view", {"legacy": None}, {}, {}, {}, sightings, run_dir)
    try:
        # A cell's finally samples sightings: a mid-scenario gateway is caught.
        assert runner._run_cell(*cell) == runner.PASS
        assert sightings == {os.getpid()}
    finally:
        double.kill()
        double.wait(timeout=5)
    # A scan after the exit must not clear the earlier sighting.
    sightings.update(runner._run_dir_gateway_ppids(run_dir))
    assert sightings == {os.getpid()}  # the double's parent is this test

    def host(name: str, pid: int):
        return None, SimpleNamespace(name=name, process=SimpleNamespace(pid=pid))

    started = [host("legacy", os.getpid()), host("standalone", 999_999)]
    assert runner._gateway_blamed_hosts(started, sightings) == {"legacy"}
    # A sighting no started host owns fails closed on every started host.
    assert runner._gateway_blamed_hosts(started[1:], sightings) == {"standalone"}


def test_chromium_writes_nothing_outside_the_run_dir(tmp_path: Path) -> None:
    """Real Chromium with fake outer HOME/XDG dirs: the scrub keeps every
    write inside the run dir."""
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        pytest.skip("no chromium executable")
    # Under /tmp: deep worker-session TMPDIRs overflow Chromium's socket path.
    run_dir = Path(tempfile.mkdtemp(prefix="zf-parity-probe-", dir="/tmp"))
    outer = tmp_path / "outer-home"
    for sub in ("home", "config", "data", "cache", "runtime", "tmp"):
        (outer / sub).mkdir(parents=True)
    snapshot = dict(os.environ)
    try:
        os.environ["HOME"] = str(outer / "home")
        for sub in ("config", "data", "cache"):
            os.environ[f"XDG_{sub.upper()}_HOME"] = str(outer / sub)
        os.environ["XDG_RUNTIME_DIR"] = str(outer / "runtime")
        tmp = str(outer / "tmp")
        os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = tmp
        _apply_scrub(os.environ, run_dir)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chromium, headless=True)
            try:
                page = browser.new_page()
                page.goto("data:text/html,<title>parity</title><p>isolation probe")
            finally:
                browser.close()
        leaked = [str(path) for path in outer.rglob("*") if path.is_file()]
        assert leaked == [], leaked
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        os.environ.clear()
        os.environ.update(snapshot)
