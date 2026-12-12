from __future__ import annotations

import json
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
from tests.e2e.parity.hosts import _child_listens_on, _scrubbed_env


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
    scratch = fake_native / "profiles" / "zf-x" / "cache" / "scratch"
    monkeypatch.setenv("HERMES_HOME", str(scratch))
    assert guards.resolve_default_home() == fake_native
    outside = tmp_path / "custom-home"
    monkeypatch.setenv("HERMES_HOME", str(outside))
    assert guards.resolve_default_home() == outside.resolve()
    profile_home = tmp_path / "custom-root" / "profiles" / "zf-x"
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    assert guards.resolve_default_home() == (tmp_path / "custom-root").resolve()


def test_guard_database_and_port_refuse_the_live_paths(tmp_path: Path) -> None:
    """The live-database guard and the taken-port guard both refuse."""
    fake_live_db = tmp_path / "fake-live" / "zerofactory.db"
    with pytest.raises(GuardRefused, match="live"):
        guard_database_path(fake_live_db, fake_live_db)
    run_db = tmp_path / "run" / "board.db"
    assert guard_database_path(run_db, fake_live_db) == run_db.resolve()
    port = allocate_free_port()
    with socket.socket() as occupant:
        occupant.bind(("127.0.0.1", port))
        occupant.listen(1)
        with pytest.raises(GuardRefused, match="already taken"):
            guard_port_free(port)
    free_port = allocate_free_port()
    assert guard_port_free(free_port) == free_port


def test_scrubbed_env_is_a_minimal_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    caller = {
        "PATH": "/usr/bin",
        "ZEROFACTORY_SCANNER_STATE": "/fake/live/scanner-state.json",
        "ZEROFACTORY_DB": "/fake/live/zerofactory.db",
        "ZEROFACTORY_WORKSPACES_DIR": "/fake/live/workspaces",
        "CHROME_CONFIG_HOME": "/fake/outer/chrome-config",
        "PLAYWRIGHT_BROWSERS_PATH": "/fake/outer/pw-browsers",
        "NODE_V8_COVERAGE": "/fake/outer/coverage",
        "HERMES_PROFILE": "zf-reviewer",
        "SOME_CALLER_VAR": "leak",
    }
    for key, value in caller.items():
        monkeypatch.setenv(key, value)
    env = _scrubbed_env(run_dir)
    assert env["PATH"] == "/usr/bin"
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
    assert env["ZEROFACTORY_SCANNER_STATE"].startswith(str(run_dir))
    assert env["ZEROFACTORY_LOCK_PATH"].startswith(str(run_dir))
    assert env["ZEROFACTORY_WORKSPACES_DIR"].startswith(str(run_dir))
    for key in (
        "ZEROFACTORY_DB",
        "CHROME_CONFIG_HOME",
        "PLAYWRIGHT_BROWSERS_PATH",
        "NODE_V8_COVERAGE",
        "HERMES_PROFILE",
        "SOME_CALLER_VAR",
    ):
        assert key not in env


def test_make_run_dir_skips_unsafe_bases_or_refuses_without_touching_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_native = (tmp_path / "fake-native-hermes").resolve()
    monkeypatch.setattr(runner, "native_hermes_root", lambda: fake_native)
    scratch = fake_native / "profiles" / "zf-x" / "cache" / "scratch"
    scratch.mkdir(parents=True)
    safe = tmp_path / "safe"
    safe.mkdir()
    run_dir = runner._make_run_dir(tmp_path / "configured", bases=[scratch, safe])
    assert not run_dir.is_relative_to(fake_native)
    assert run_dir.is_relative_to(safe.resolve())
    shutil.rmtree(run_dir, ignore_errors=True)
    configured = tmp_path / "configured-home"
    configured.mkdir()
    before = sorted(str(p) for p in configured.rglob("*"))
    with pytest.raises(RunRefused):
        runner._make_run_dir(
            configured, bases=[configured, configured / "sub", scratch]
        )
    assert sorted(str(p) for p in configured.rglob("*")) == before
    # HERMES_HOME == TMPDIR (the review probe): /tmp is the fallback.
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("TMPDIR", str(fake_home))
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("TMP", raising=False)
    run_dir = runner._make_run_dir(fake_home)
    assert run_dir.is_relative_to(Path("/tmp"))
    assert list(fake_home.iterdir()) == []
    shutil.rmtree(run_dir, ignore_errors=True)


@pytest.mark.parametrize(
    "argv",
    [
        ["systemctl", "stop", "hermes-dashboard.service"],
        ["hermes", "webapp"],
        ["hermes", "gateway", "install"],
        ["hermes", "dashboard", "register"],
        ["hermes", "dashboard", "password"],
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
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    no_spawn = lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("the harness spawned a process before its guards ran")
    )
    monkeypatch.setattr(runner, "_make_run_dir", lambda _home: run_dir)
    monkeypatch.setattr(
        runner, "_require_tooling", lambda: (None, None, "/usr/bin/chromium")
    )
    monkeypatch.setattr(runner._ProcessTracker, "spawn", no_spawn)
    monkeypatch.setattr(runner.fixtures, "spawn_fake_worker", no_spawn)
    return run_dir


def test_run_parity_refuses_before_any_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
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
    monkeypatch.setattr(runner, "resolve_default_home", lambda: run_dir)
    monkeypatch.setattr(runner, "_live_factory_db", lambda: tmp_path / "fake-live.db")
    with pytest.raises(GuardRefused, match="real"):
        runner.run_parity(["standalone"], ["settings_view"], ["standalone"])
    assert not run_dir.exists()


def test_main_refuses_empty_selections(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        runner,
        "run_parity",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("runner called")),
    )
    for flag in ("--hosts", "--scenarios", "--required"):
        assert runner.main([flag, ","]) == runner.RUN_REFUSAL_EXIT
        assert runner.main([flag, ""]) == runner.RUN_REFUSAL_EXIT


def test_child_listens_on_survives_fd_churn(tmp_path: Path) -> None:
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


def _spawn_probe(tmp_path: Path, name: str, body: str) -> subprocess.Popen:
    script = tmp_path / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script)],
        env={"PATH": os.environ.get("PATH", "")},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_owned(timeout_s: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if found := runner._owned_pids(os.getpid()):
            return found
        time.sleep(0.1)
    return []


def _kill_leftovers() -> None:
    for pid in runner._owned_pids(os.getpid()):
        os.kill(pid, signal.SIGKILL)


def test_reaper_confirms_owned_survivors_gone(tmp_path: Path) -> None:
    """TERM-ignoring detached leader, orphaned non-leader, own-group member and
    a fully detached helper (scrubbed env, cwd /) are all gone by descent."""
    runner._set_child_subreaper(True)
    try:
        leader = _spawn_probe(tmp_path, "leader", TERM_IGNORING)
        try:
            assert leader.pid in _wait_owned()
            assert runner._reap_owned_processes() == []
            assert leader.poll() is not None
        finally:
            if leader.poll() is None:
                os.killpg(leader.pid, signal.SIGKILL)
        # The forker exits leaving a same-group child: killpg(child pid) never lands.
        forker = _spawn_probe(
            tmp_path,
            "forker",
            "import subprocess, sys\n"
            f"subprocess.Popen([{sys.executable!r}, '-c', {TERM_IGNORING!r}])\n",
        )
        try:
            forker.wait(timeout=10)
            orphans = _wait_owned()
            assert orphans, "the orphaned non-leader never appeared"
            assert all(os.getpgid(pid) != pid for pid in orphans)  # leader gone
            assert runner._reap_owned_processes() == []
            assert not runner._owned_pids(os.getpid())
        finally:
            _kill_leftovers()
        # A helper in a new session with scrubbed env and cwd / carries no path hint.
        spawner = _spawn_probe(
            tmp_path,
            "spawner",
            "import os, subprocess, sys\n"
            "os.chdir('/')\n"
            f"subprocess.Popen([{sys.executable!r}, '-c', {TERM_IGNORING!r}], "
            "env={'PATH': os.environ.get('PATH', '')}, start_new_session=True)\n",
        )
        try:
            spawner.wait(timeout=10)
            helpers = _wait_owned()
            assert helpers, "the detached helper never appeared as an owned descendant"
            for pid in helpers:
                environ = Path(f"/proc/{pid}/environ").read_bytes()
                assert str(tmp_path).encode() not in environ
                assert os.readlink(f"/proc/{pid}/cwd") == "/"
            assert runner._reap_owned_processes() == []
            assert not runner._owned_pids(os.getpid())
        finally:
            _kill_leftovers()
    finally:
        runner._set_child_subreaper(False)
        _kill_leftovers()


def _run_gateway_probe(mp, tmp_path, capsys, scenario, teardown=None):
    from contextlib import nullcontext

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    before = dict(os.environ)
    patches = (
        (runner, "_make_run_dir", lambda _home: run_dir),
        (runner, "resolve_default_home", lambda: tmp_path / "real"),
        (runner, "_live_factory_db", lambda: tmp_path / "live.db"),
        (runner.fixtures, "seed_database", lambda *_: None),
        (runner.fixtures, "spawn_fake_worker", lambda *_a, **_k: object()),
        (runner.fixtures, "track_running_task", lambda *_: None),
        (runner.fixtures, "kill_fake_worker", lambda *_: None),
        (runner, "SCENARIOS", {"probe": scenario}),
    )
    for target, name, value in patches:
        mp.setattr(target, name, value)
    handle = SimpleNamespace(
        name="legacy",
        base_url="http://127.0.0.1/",
        api_base="http://127.0.0.1",
        api_token=None,
    )
    mp.setattr(
        runner,
        "driver_for",
        lambda _: SimpleNamespace(
            available=lambda: None, start=lambda _runtime: handle
        ),
    )
    browser = SimpleNamespace(new_page=lambda: object(), close=lambda: None)
    pw = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: browser))
    expect = SimpleNamespace(set_options=lambda **_: None)
    mp.setattr(
        runner,
        "_require_tooling",
        lambda: (lambda: nullcontext(pw), expect, "/chromium"),
    )
    if teardown:
        mp.setattr(runner, "_reap_owned_processes", teardown)
    try:
        code = runner.run_parity(["legacy"], ["probe"], ["legacy"], keep_temp=True)
        return code, run_dir, capsys.readouterr().out
    finally:
        os.environ.clear()
        os.environ.update(before)


def _gateway_double() -> None:
    subprocess.run(
        [sys.executable, "-c", "import time; time.sleep(.15)", "gateway"],
        env=os.environ.copy(),
        check=True,
    )


def test_runner_gateway_exec_survives_a_replaced_ledger_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:

    def scenario(_ctx):
        ledger = tmp_path / "run" / "home" / "spawn-ledger.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(
            '[{"pid":999999,"purpose":"gateway","create_time":1,"registered_at":1}]'
        )
        _gateway_double()
        ledger.write_text('[{"pid":999999,"purpose":"worker"}]')

    code, run_dir, output = _run_gateway_probe(monkeypatch, tmp_path, capsys, scenario)
    report = json.loads((run_dir / "parity-matrix.json").read_text())
    assert code == 1
    assert any(line.split() == ["probe", "fail"] for line in output.splitlines())
    assert report["cells"]["legacy"]["probe"] == runner.FAIL


def test_runner_gateway_during_teardown_is_in_report_and_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A teardown-time exec is included before table and JSON output."""

    def reap():
        _gateway_double()
        return []

    code, run_dir, output = _run_gateway_probe(
        monkeypatch, tmp_path, capsys, lambda _ctx: None, reap
    )
    report = json.loads((run_dir / "parity-matrix.json").read_text())
    assert code == 1
    assert any(line.split() == ["probe", "fail"] for line in output.splitlines())
    assert report["cells"]["legacy"]["probe"] == runner.FAIL


def test_cleanup_survivor_suppresses_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    code, run_dir, output = _run_gateway_probe(
        monkeypatch, tmp_path, capsys, lambda _ctx: None, lambda: [999]
    )
    assert code == 1 and "scenario" not in output
    assert not (run_dir / "parity-matrix.json").exists()


def test_reaper_does_not_signal_unowned_sibling_in_shared_group(tmp_path: Path) -> None:
    """Pidfd teardown kills the owned child, not its unrelated group sibling."""
    runner._set_child_subreaper(True)
    script = tmp_path / "sibling.py"
    script.write_text(TERM_IGNORING, encoding="utf-8")
    sibling = subprocess.Popen(
        [sys.executable, str(script)],
        env={"PATH": os.environ.get("PATH", "")},
        process_group=0,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    owner_code = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([{sys.executable!r},'-c',{TERM_IGNORING!r}]); "
        "time.sleep(300)"
    )
    owner = subprocess.Popen(
        [sys.executable, "-c", owner_code],
        env={"PATH": os.environ.get("PATH", "")},
        process_group=sibling.pid,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not runner._owned_pids(owner.pid):
            time.sleep(0.05)
        owned = runner._owned_pids(owner.pid)
        assert len(owned) == 1
        assert runner._reap_owned_processes(root_pid=owner.pid) == []
        assert sibling.poll() is None
    finally:
        owner.kill()
        owner.wait(timeout=5)
        sibling.kill()
        sibling.wait(timeout=5)
        runner._set_child_subreaper(False)


def test_runner_launches_chromium_writing_nothing_outside_the_run_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Through the actual runner: CHROME_CONFIG_HOME and Playwright overrides never
    reach the browser; real Chromium (real settings_view cell) writes nothing outside."""
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright

    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        pytest.skip("no chromium executable")
    monkeypatch.setattr(
        runner,
        "_make_run_dir",
        lambda _home: Path(tempfile.mkdtemp(prefix="zf-parity-probe-", dir="/tmp")),
    )
    monkeypatch.setattr(
        runner, "_require_tooling", lambda: (sync_playwright, expect, chromium)
    )
    outer = tmp_path / "outer"
    for sub in (
        "home",
        "chrome",
        "pwb",
        "coverage",
        "config",
        "data",
        "cache",
        "runtime",
        "tmp",
    ):
        (outer / sub).mkdir(parents=True)
    snapshot = dict(os.environ)
    try:
        os.environ["HOME"] = str(outer / "home")
        os.environ["CHROME_CONFIG_HOME"] = str(outer / "chrome")
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(outer / "pwb")
        os.environ["NODE_V8_COVERAGE"] = str(outer / "coverage")
        for sub in ("config", "data", "cache"):
            os.environ[f"XDG_{sub.upper()}_HOME"] = str(outer / sub)
        os.environ["XDG_RUNTIME_DIR"] = str(outer / "runtime")
        outer_tmp = str(outer / "tmp")
        os.environ["TMPDIR"] = os.environ["TEMP"] = os.environ["TMP"] = outer_tmp
        assert runner.run_parity(["standalone"], ["settings_view"], ["standalone"]) == 0
        assert "CHROME_CONFIG_HOME" not in os.environ
        assert "PLAYWRIGHT_BROWSERS_PATH" not in os.environ
        assert "NODE_V8_COVERAGE" not in os.environ
        assert os.environ["HOME"].startswith("/tmp/zf-parity-probe-")
        assert os.environ["XDG_CONFIG_HOME"].startswith("/tmp/zf-parity-probe-")
        assert [str(p) for p in outer.rglob("*") if p.is_file()] == []
    finally:
        os.environ.clear()
        os.environ.update(snapshot)
