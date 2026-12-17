from __future__ import annotations

import json
import os
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, suppress
from http.client import HTTPResponse
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests.e2e.parity import guards, hosts, runner
from tests.e2e.parity.guards import (
    GuardRefused,
    RunRefused,
    allocate_free_ports,
    assert_permitted_command,
    guard_database_path,
    guard_hermes_home,
    guard_port_free,
)
from tests.e2e.parity.hosts import _child_listens_on, _host_env, wait_for_http


def test_hermes_home_resolution_and_guard_refuse_real_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_real_home = tmp_path / "fake-real-hermes"
    fake_real_home.mkdir()
    inside = fake_real_home / "profiles" / "zf-x" / "cache" / "scratch" / "run" / "home"
    for candidate in (fake_real_home, inside):
        with pytest.raises(GuardRefused, match="real"):
            guard_hermes_home(candidate, fake_real_home)
    throwaway = tmp_path / "run" / "home"
    assert guard_hermes_home(throwaway, fake_real_home) == throwaway.resolve()
    monkeypatch.setattr(guards, "native_hermes_root", lambda: fake_real_home)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert guards.resolve_default_home() == fake_real_home
    scratch = fake_real_home / "profiles" / "zf-x" / "cache" / "scratch"
    for home, root in (
        (scratch, fake_real_home),
        (tmp_path / "custom-home", None),
        (tmp_path / "custom-root" / "profiles" / "zf-x", tmp_path / "custom-root"),
    ):
        monkeypatch.setenv("HERMES_HOME", str(home))
        assert guards.resolve_default_home() == (root or home).resolve()
    fake_live_db = tmp_path / "fake-live" / "zerofactory.db"
    with pytest.raises(GuardRefused, match="live"):
        guard_database_path(fake_live_db, fake_live_db)
    run_db = tmp_path / "run" / "board.db"
    assert guard_database_path(run_db, fake_live_db) == run_db.resolve()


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
    configured = tmp_path / "configured-home"
    configured.mkdir()
    checkout = tmp_path / "checkout"
    repo_tmp = checkout / "tmp"
    repo_tmp.mkdir(parents=True)
    monkeypatch.setattr(runner, "REPO_ROOT", checkout)
    unsafe_bases = [configured, configured / "sub", scratch, repo_tmp]
    with pytest.raises(RunRefused):
        runner._make_run_dir(configured, bases=unsafe_bases)
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("TMP", raising=False)
    for unsafe in (configured, repo_tmp):
        monkeypatch.setenv("TMPDIR", str(unsafe))
        run_dir = runner._make_run_dir(configured)
        try:
            assert run_dir.is_relative_to(Path("/tmp"))
            assert not run_dir.is_relative_to(unsafe)
            assert list(unsafe.iterdir()) == []
        finally:
            shutil.rmtree(run_dir)


def test_command_and_cli_safety_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    for command in (
        "systemctl stop hermes-dashboard.service",
        "hermes webapp",
        "hermes gateway install",
        "hermes gateway migrate --backends --apply",
        "hermes gateway run --replace",
        "hermes -p zf-orchestrator gateway run",
        "env HERMES_HOME=/unapproved /usr/bin/hermes gateway run",
        "hermes dashboard register",
        "hermes dashboard password",
        "hermes -p zf-orchestrator webapp",
        "hermes --profile x dashboard register",
        "hermes dashboard --port 1 register",
    ):
        with pytest.raises(GuardRefused):
            assert_permitted_command(command.split())
    for allowed in (
        ["hermes", "gateway", "run"],
        ["/usr/bin/hermes", "gateway", "run"],
        "hermes dashboard --host 127.0.0.1 --port 9119 --skip-build --no-open --isolated".split(),
    ):
        assert assert_permitted_command(allowed) == allowed
    monkeypatch.setattr(
        runner, "run_parity", lambda *_a, **_kw: pytest.fail("runner called")
    )
    for flag in ("--hosts", "--scenarios", "--required"):
        assert runner.main([flag, ","]) == runner.RUN_REFUSAL_EXIT
        assert runner.main([flag, ""]) == runner.RUN_REFUSAL_EXIT


def test_runner_refusal_keeps_caller_child(monkeypatch, tmp_path, capfd, request):
    sentinel = _spawn_probe(TERM_IGNORING)
    request.addfinalizer(
        lambda: (sentinel.kill(), sentinel.wait()) if sentinel.poll() is None else None
    )
    real_spawn = runner._ProcessTracker.spawn
    no_spawn = lambda *_a, **_kw: pytest.fail("spawn before guards")
    monkeypatch.setattr(
        runner, "_require_tooling", lambda: (None, None, "/usr/bin/chromium")
    )
    monkeypatch.setattr(runner._ProcessTracker, "spawn", no_spawn)
    monkeypatch.setattr(runner.fixtures, "spawn_fake_worker", no_spawn)

    def refuse(home: Path, live_db: Path, hosts: list[str]) -> None:
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        monkeypatch.setattr(runner, "_make_run_dir", lambda _home: run_dir)
        monkeypatch.setattr(runner, "resolve_default_home", lambda: home)
        monkeypatch.setattr(runner, "_live_factory_db", lambda: live_db)
        assert runner.run_parity(hosts, ["settings_view"], hosts) == 2
        assert sentinel.poll() is None and not run_dir.exists()

    refuse(tmp_path / "fake-real", tmp_path / "run" / "board.db", ["legacy"])
    (port,) = allocate_free_ports(1)
    with socket.socket() as occupant, monkeypatch.context() as occupied_port:
        occupant.bind(("127.0.0.1", port))
        occupant.listen(1)
        occupied_port.setattr(
            runner, "allocate_free_ports", lambda count: [port] * count
        )
        refuse(tmp_path / "fake-home", tmp_path / "fake-live.db", ["standalone"])
    refuse(tmp_path / "run", tmp_path / "fake-live.db", ["standalone"])
    monkeypatch.setattr(runner._ProcessTracker, "spawn", real_spawn)
    code, _, output = _run_gateway_probe(monkeypatch, tmp_path, capfd, lambda _: None)
    assert code == 0, output
    assert sentinel.poll() is None


@pytest.mark.parametrize("mode", ["owned", "replacement", "stale-legacy-record"])
def test_child_listens_on_survives_fd_churn(tmp_path, monkeypatch, mode) -> None:
    code = "import socket,sys,threading,time\ndef listen(port):\n s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',port)); s.listen(); return s\ns=listen(0); port=s.getsockname()[1]; print(port,flush=True); threading.Thread(target=lambda:[socket.socket().close() for _ in iter(int,1)],daemon=True).start(); sys.stdin.readline(); s.close(); print('closed',flush=True); sys.stdin.readline(); s=listen(port); print('restored',flush=True); time.sleep(15)"
    with _spawn_probe(code, pipes=True) as process, ExitStack() as connections:
        try:
            port = int(process.stdout.readline())
            assert _child_listens_on(port, process)
            if mode == "owned":
                return
            url = f"http://127.0.0.1:{port}/probe"
            if mode == "stale-legacy-record":
                record = tmp_path / "legacy.pid"
                tracer = SimpleNamespace(
                    pid=os.getpid(),
                    poll=process.poll,
                    _parity_listener_pid_file=record,
                )
                stat = Path(f"/proc/{process.pid}/stat").read_text()
                starttime = int(stat.rsplit(")", 1)[1].split()[19])
                record.write_text(f"{process.pid} {starttime}")
                assert _child_listens_on(port, tracer)
                record.write_text(f"{process.pid} {starttime + 1}")

                def unexpected_connect(_conn):
                    pytest.fail("readiness connected with a stale listener identity")

                monkeypatch.setattr(hosts.HTTPConnection, "connect", unexpected_connect)
                with pytest.raises(RuntimeError, match="did not become ready"):
                    wait_for_http(url, tracer, 0.1, tmp_path / "log", "legacy", port)
                return

            connect = hosts.HTTPConnection.connect

            remote = None

            def handshake(expected):
                process.stdin.write(b"\n")
                process.stdin.flush()
                assert select.select([process.stdout], [], [], 5)[0]
                assert process.stdout.readline() == expected

            def swap_at_connect(conn):
                nonlocal remote
                handshake(b"closed\n")
                with socket.socket() as replacement:
                    replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    replacement.bind(("127.0.0.1", port))
                    replacement.listen()
                    connect(conn)
                    remote = connections.enter_context(replacement.accept()[0])
                handshake(b"restored\n")
                assert _child_listens_on(port, process)

            monkeypatch.setattr(hosts.HTTPConnection, "connect", swap_at_connect)
            with pytest.raises(hosts.OwnershipLost, match="mismatch"):
                wait_for_http(url, process, 3, tmp_path / "log", "standalone", port)
            remote.settimeout(1)
            assert remote.recv(4096) == b""
        finally:
            process.terminate()
            process.wait(timeout=5)


def test_readiness_never_requests_unowned_listener(tmp_path):
    port, other_port = allocate_free_ports(2)
    assert guard_port_free(port) == port
    with socket.socket() as occupant, socket.socket() as other:
        occupant.bind(("127.0.0.1", port))
        other.bind(("127.0.0.1", other_port))
        with pytest.raises(GuardRefused, match="already taken"):
            guard_port_free(port)
        occupant.listen()
        child = _spawn_probe("import time; time.sleep(300)")
        try:
            url = f"http://127.0.0.1:{port}/dashboard-plugins/zerofactory/dist/index.js"
            with pytest.raises(RuntimeError, match="did not become ready"):
                wait_for_http(url, child, 0.1, tmp_path / "host.log", "legacy", port)
            assert not select.select([occupant], [], [], 0)[0]
        finally:
            child.kill()
            child.wait(timeout=5)


def test_owned_browser_traffic_refuses_replacement_after_readiness(tmp_path):
    (tmp_path / "probe").write_bytes(b"owned response")
    code = (
        "import http.server, sys, threading\n"
        "with http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.SimpleHTTPRequestHandler) as server:\n"
        " threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()\n"
        " print(server.server_port, flush=True)\n"
        " sys.stdin.readline()\n"
        " server.shutdown()\n"
        "print('closed', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    with _spawn_probe(code, cwd=tmp_path, pipes=True) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            port = int(process.stdout.readline())
            url = f"http://127.0.0.1:{port}/probe"
            wait_for_http(url, process, 3, tmp_path / "host.log", "standalone", port)
            handle = hosts.HostHandle("standalone", url, process)
            endpoint = None

            def new_context(*, proxy, **_):
                nonlocal endpoint
                endpoint = urlsplit(proxy["server"])
                return SimpleNamespace(new_page=object, close=lambda: None)

            target = b"\x05\x01\x00\x01\x7f\x00\x00\x01" + port.to_bytes(2, "big")
            request = b"GET /probe HTTP/1.0\r\n\r\n"

            with ExitStack() as stack:
                handle.open_page(SimpleNamespace(new_context=new_context), stack)
                assert endpoint is not None and endpoint.scheme == "socks5"
                assert endpoint.hostname == "127.0.0.1" and endpoint.port is not None
                proxy = (endpoint.hostname, endpoint.port)

                def negotiate(client, stream):
                    client.sendall(b"\x05\x01\x00")
                    assert stream.read(2) == b"\x05\x00"

                with socket.create_connection(proxy, timeout=5) as client:
                    with client.makefile("rb") as stream:
                        negotiate(client, stream)
                        client.sendall(target)
                        assert stream.read(10)[:4] == b"\x05\x00\x00\x01"
                    client.sendall(request)
                    with HTTPResponse(client) as response:
                        response.begin()
                        assert response.status == 200
                        assert response.read() == b"owned response"
                assert not handle.traffic_failed

                process.stdin.write(b"\n")
                process.stdin.flush()
                assert select.select([process.stdout], [], [], 5)[0]
                assert process.stdout.readline() == b"closed\n"
                with socket.socket() as replacement:
                    replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    replacement.bind(("127.0.0.1", port))
                    replacement.listen()
                    with socket.create_connection(proxy, timeout=5) as client:
                        with client.makefile("rb") as stream:
                            negotiate(client, stream)
                            client.sendall(target + request)
                            with suppress(ConnectionResetError):
                                assert stream.read(2) != b"\x05\x00"
                    if select.select([replacement], [], [], 0)[0]:
                        with replacement.accept()[0] as remote:
                            remote.settimeout(5)
                            assert remote.recv(4096) == b""
            assert handle.traffic_failed
        finally:
            process.terminate()
            process.wait(timeout=5)


TERM_IGNORING = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(300)\n"


def _spawn_probe(
    body: str,
    *,
    process_group: int | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    pipes: bool = False,
) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", body],
        env=env if env is not None else {"PATH": os.environ.get("PATH", "")},
        cwd=cwd,
        start_new_session=process_group is None,
        process_group=process_group,
        stdin=subprocess.PIPE if pipes else None,
        stdout=subprocess.PIPE if pipes else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_owned(timeout_s: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if found := runner._live_owned_pids(os.getpid()):
            return found
        time.sleep(0.1)
    return []


def _zombie_leader_has_live_thread(pid: int) -> bool:
    try:
        task = Path(f"/proc/{pid}/task")
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state == "Z" and any(
            Path(f"{task}/{tid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
            for tid in os.listdir(task)
            if int(tid) != pid
        )
    except OSError:
        return False


def _pidfd_exited(pid: int, kill: bool = False) -> bool:
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        if kill:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        return bool(select.select([fd], [], [], 5 if kill else 0)[0])
    finally:
        os.close(fd)


def _kill_leftovers() -> None:
    for pid in runner._owned_pids(os.getpid()):
        os.kill(pid, signal.SIGKILL)


def _run_dedicated_supervisor(body: Callable, process_group: int) -> None:
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setpgid(0, process_group)
            runner._set_child_subreaper(True)
            body()
            code = 0
        except BaseException:
            sys.excepthook(*sys.exc_info())
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


def test_reaper_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sibling = _spawn_probe(TERM_IGNORING, process_group=0)

    def exercise() -> None:
        try:
            late_pid, ready = tmp_path / "late-child.pid", tmp_path / "parent-ready"
            parent_code = f"import os,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); signal.signal(signal.SIGUSR1,lambda *_: (lambda p: (open({str(late_pid)!r},'w').write(str(p)) if p else None, time.sleep(300) if p==0 else None))(os.fork())); open({str(ready)!r},'w').close(); time.sleep(300)"
            late_parent = _spawn_probe(parent_code)
            _wait_for_file(ready, late_parent)
            send_signal = signal.pidfd_send_signal
            forked = False

            def fork_after_snapshot(fd: int, signum: int, *args) -> None:
                nonlocal forked
                if signum == signal.SIGKILL and not forked:
                    forked = True
                    os.kill(late_parent.pid, signal.SIGUSR1)
                    _wait_for_file(late_pid, late_parent)
                send_signal(fd, signum, *args)

            monkeypatch.setattr(signal, "pidfd_send_signal", fork_after_snapshot)
            assert runner._reap_owned_processes(deadline_s=0) == []
            assert late_parent.poll() is not None
            threaded = _spawn_probe(
                "import ctypes,threading,time; threading.Thread(target=lambda:time.sleep(300)).start(); ctypes.CDLL(None).pthread_exit(None)"
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not _zombie_leader_has_live_thread(
                threaded.pid
            ):
                time.sleep(0.01)
            assert _zombie_leader_has_live_thread(threaded.pid), (
                "test process did not reach a zombie-leader/live-thread state"
            )
            assert threaded.pid in runner._owned_pids(os.getpid())
            assert runner._reap_owned_processes(deadline_s=1) == []
            threaded.wait(timeout=5)
            forker = _spawn_probe(
                f"import subprocess,sys; subprocess.Popen([{sys.executable!r},'-c',{TERM_IGNORING!r}])"
            )
            forker.wait(timeout=10)
            pids = _wait_owned()
            assert pids and all(os.getpgid(pid) != pid for pid in pids)
            assert runner._reap_owned_processes(deadline_s=1) == []
            spawner = _spawn_probe(
                f"import os,subprocess,sys; os.chdir('/'); subprocess.Popen([{sys.executable!r},'-c',{TERM_IGNORING!r}], env=dict(PATH=os.environ.get('PATH','')), start_new_session=True)"
            )
            spawner.wait(timeout=10)
            tmp_marker = str(tmp_path).encode()
            assert (helpers := _wait_owned()) and all(
                tmp_marker not in Path(f"/proc/{pid}/environ").read_bytes()
                and os.readlink(f"/proc/{pid}/cwd") == "/"
                for pid in helpers
            )
            assert runner._reap_owned_processes(deadline_s=1) == []
            assert not runner._live_owned_pids(os.getpid())
            owner = _spawn_probe(TERM_IGNORING, process_group=os.getpgrp())
            assert owner.pid in _wait_owned()
            assert runner._reap_owned_processes(deadline_s=1) == []
        finally:
            runner._reap_owned_processes(deadline_s=0)
            _kill_leftovers()

    try:
        _run_dedicated_supervisor(exercise, process_group=sibling.pid)
        assert sibling.poll() is None
    finally:
        if sibling.poll() is None:
            sibling.kill()
            sibling.wait(timeout=5)


def _signal_probe(
    tmp_path: Path,
    mode: str,
    signum: signal.Signals,
    keep: bool,
    *,
    port: int | None = None,
) -> subprocess.Popen:
    script = tmp_path / "signal-probe.py"
    script.write_text(
        "import inspect,os,signal,sys,time; from pathlib import Path; from types import SimpleNamespace; sys.path.insert(0,sys.argv[1]); from tests.e2e.parity import runner\nbase,mode,signum=Path(sys.argv[2]),sys.argv[3],int(sys.argv[4]); ready,started,pidfile=(base/n for n in ('ready','started','helper.pid')); run=base/'run'; outer=os.getpid(); runner.resolve_default_home=lambda:base/'real-home'; runner._live_factory_db=lambda:base/'live.db'\nos.environ['TMPDIR']=str(base); real=runner.tempfile.mkdtemp\ndef hold(path='ready'):\n mask=signal.pthread_sigmask(signal.SIG_BLOCK,{signum}); ready.write_text(path)\n while signum not in signal.sigpending(): time.sleep(.005)\n signal.pthread_sigmask(signal.SIG_SETMASK,mask)\nif mode=='transition':\n supervise=runner._run_parity_supervised; lines,first=inspect.getsourcelines(supervise); phase=max(n for n,line in enumerate(lines,first) if line.strip()=='stopping = True')\n def trace(frame,event,arg):\n  if frame.f_code is supervise.__code__:\n   if event=='line' and frame.f_lineno==phase: hold()\n   return trace\n sys.settrace(trace)\ndef paused(*a,**k):\n path=real(*a,**k); hold(path); return path\nif mode=='early': runner.tempfile.mkdtemp=paused\nelse: runner._make_run_dir=lambda _: (run.mkdir(),run)[1]\n"
        "reap,dumps,write,remove,exit_,entries=runner._reap_owned_processes,runner.json.dumps,Path.write_text,runner.shutil.rmtree,os._exit,Path.iterdir\nif mode=='reaping': runner._reap_owned_processes=lambda:(hold(),reap())[1]\nif mode=='publishing': runner.json.dumps=lambda *a,**k:(hold(),dumps(*a,**k))[1]\nif mode=='write': Path.write_text=lambda p,*a,**k:(hold() if os.getpid()==outer and p==run/'parity-matrix.json' else None,write(p,*a,**k))[1]\nif mode=='remove': runner.shutil.rmtree=lambda p,*a,**k:(hold() if p==run else None,remove(p,*a,**k))[1]\nif mode in ('handoff','handoff-keep'): os._exit=lambda code:(hold() if os.getpid()!=outer and code==0 else None,exit_(code))[1]\nif mode=='stdout':\n stream=sys.stdout; sys.stdout=SimpleNamespace(flush=stream.flush,write=lambda text:(hold() if os.getpid()==outer and 'parity matrix JSON' in text else None,stream.write(text))[1])\nif mode=='scan-error':\n def scan(path):\n  if path==Path('/proc'):\n   (base/'injected').touch(); Path.iterdir=entries; raise OSError('synthetic proc scan error')\n  return entries(path)\n Path.iterdir=scan\nif mode=='remove-error':\n def denied(path,*a,**k):\n  if path==run: raise PermissionError('synthetic removal error')\n  return remove(path,*a,**k)\n runner.shutil.rmtree=denied\nrunner.fixtures.seed_database=lambda *_:None; runner.fixtures.spawn_fake_worker=lambda *_a,**_k:object(); runner.fixtures.track_running_task=lambda *_:None\n"
        "if mode=='preflight':\n"
        " runner.fixtures.spawn_fake_worker=lambda *_a,**_k:(base/'worker-started').touch()\n"
        "if mode=='playwright':\n"
        " url=f'http://127.0.0.1:{sys.argv.pop(5)}/'\n"
        " runner.SCENARIOS={'probe':lambda ctx:ctx.page.goto(ctx.base_url,timeout=0)}\n"
        "else:\n"
        " browser=SimpleNamespace(new_page=lambda:object(),close=lambda:None)\n"
        " pw=SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_:browser),stop=lambda:None)\n"
        " runner._require_tooling=lambda:(lambda:SimpleNamespace(start=lambda:pw),SimpleNamespace(set_options=lambda **_:None),'/bin/true')\n"
        " runner.ScenarioContext=lambda *_a,**_k:object()\n"
        " runner.SCENARIOS={'probe':lambda _: (started.write_text('started'),time.sleep(300)) if mode=='running' else None}\n"
        "def fake_host(base_url):\n"
        " def open_page(browser,stack):\n"
        "  if mode=='opening': hold()\n"
        "  return browser.new_page()\n"
        " return SimpleNamespace(name='standalone',base_url=base_url,open_page=open_page,traffic_failed=False,profile=None)\n"
        "def start(runtime):\n"
        " if mode=='playwright': return fake_host(url)\n"
        " p=runtime.spawn(['/bin/sleep','900'],env=os.environ.copy(),cwd=str(runtime.run_dir),log_path=runtime.run_dir/'logs'/'host.log'); pending=pidfile.with_suffix('.tmp'); pending.write_text(str(p.pid)); pending.rename(pidfile)\n while not (base/'release').exists(): time.sleep(.005)\n return fake_host('http://127.0.0.1')\n"
        "def driver_for(_):\n"
        " if mode=='preflight': hold()\n"
        " return SimpleNamespace(available=lambda:None,start=start)\n"
        "runner.driver_for=driver_for\ntry: result=runner.main(['--hosts','standalone','--scenarios','probe','--required','standalone',*sys.argv[5:]])\nfinally:\n if os.getpid()!=outer: (base/'child-continued').write_text('yes')\nsys.exit(result)\n",
        encoding="utf-8",
    )
    args = [str(runner.REPO_ROOT), str(tmp_path), mode, str(signum.value)]
    if port is not None:
        args.append(str(port))
    if keep:
        args.append("--keep")
    return subprocess.Popen(
        [sys.executable, "-B", str(script), *args],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _wait_for_file(path: Path, process: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            pytest.fail(f"{path.name}: child exited {process.returncode}")
        time.sleep(0.01)
    assert path.exists(), f"child did not create {path.name}"


SIGNAL_MODES = (
    "running early preflight opening transition reaping publishing write remove "
    "handoff handoff-keep stdout scan-error remove-error"
)


@pytest.mark.parametrize("mode", SIGNAL_MODES.split())
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cli_signal_waits_for_supervisor_cleanup(
    tmp_path: Path, mode: str, signum: signal.Signals
) -> None:
    keep = mode in ("handoff-keep", "write")
    process = _signal_probe(tmp_path, mode, signum, keep)
    pidfd = None
    try:
        if mode not in ("early", "preflight"):
            helper = tmp_path / "helper.pid"
            _wait_for_file(helper, process)
            pidfd = os.pidfd_open(int(helper.read_text()))
            (tmp_path / "release").touch()
        ready = tmp_path / ("started" if mode == "running" else "ready")
        if not mode.endswith("-error"):
            _wait_for_file(ready, process)
            process.send_signal(signum)
        stdout, stderr = process.communicate(timeout=20)
        passed = mode in ("scan-error", "stdout", "write")
        failure = 1 if mode == "remove-error" else 128 + signum
        assert process.returncode == (0 if passed else failure), stderr.decode()
        assert (b"--- parity matrix JSON ---" in stdout) == (passed and not keep)
        assert ([b"probe", b"pass"] in map(bytes.split, stdout.splitlines())) == passed
        assert (tmp_path / "injected").exists() == (mode == "scan-error")
        assert (b"synthetic removal error" in stderr) == (mode == "remove-error")
        assert pidfd is None or select.select([pidfd], [], [], 0)[0]
        if mode == "preflight":
            assert not (tmp_path / "worker-started").exists()
            assert not (tmp_path / "helper.pid").exists()
        run_dir = Path(ready.read_text()) if mode == "early" else tmp_path / "run"
        assert run_dir.exists() == (keep or mode == "remove-error")
        if keep:
            with pytest.raises(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, 0)
            report = run_dir / "parity-matrix.json"
            if passed:
                assert f"JSON report: {report}\n".encode() in stdout
                assert json.loads(report.read_text()) == {
                    "cells": {"standalone": {"probe": "pass"}},
                    "errors": {},
                    "host_notes": {},
                }
            else:
                assert not stdout and not report.exists()
        assert not (tmp_path / "child-continued").exists()
    finally:
        if pidfd is not None:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            os.close(pidfd)
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cli_signal_interrupts_real_playwright_navigation(signum: signal.Signals):
    pytest.importorskip("playwright.sync_api")
    if not any(
        shutil.which(name) for name in ("chromium", "chromium-browser", "google-chrome")
    ):
        pytest.skip("no Chromium executable")

    # Keep Chromium's Unix socket path short, independently of pytest's base.
    with (
        TemporaryDirectory(prefix="zfp-", dir="/tmp") as temp,
        socket.socket() as listener,
    ):
        base = Path(temp)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(10)
        process = _signal_probe(
            base, "playwright", signum, keep=False, port=listener.getsockname()[1]
        )
        try:
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                assert connection.recv(1) == b"G"
                # Chromium sent the request; withhold the response so goto
                # stays in the real sync dispatcher until the CLI cancels it.
                with runner._owned_handles(process.pid) as owned:
                    try:
                        assert len(owned) >= 3  # supervisor, driver, browser
                        process.send_signal(signum)
                        stdout, stderr = process.communicate(timeout=20)
                        assert process.returncode == 128 + signum, stderr.decode()
                        assert not stdout
                        assert not (base / "run").exists()
                        for fd in owned.values():
                            with pytest.raises(ProcessLookupError):
                                signal.pidfd_send_signal(fd, 0)
                    finally:
                        for fd in owned.values():
                            with suppress(ProcessLookupError):
                                signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            if process.poll() is None:
                runner._signal_owned(process.pid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)


def test_legacy_exit_event_esrch_preserves_exec_evidence(tmp_path):
    injected, log = tmp_path / "injected", tmp_path / "execs.jsonl"
    probe = _spawn_probe(
        f"import errno,os,sys,time; from pathlib import Path; from tests.e2e.parity import runner\nwait,ptrace=os.waitpid,runner._ptrace\ndef capture(*args):\n global event\n pid,status=wait(*args); event=status>>16; return pid,status\ndef resume(request,pid,data=0):\n ptrace(request,pid,data)\n if request==7 and event==6:\n  status=Path(f'/proc/{{pid}}/status'); deadline=time.monotonic()+3\n  while time.monotonic()<deadline:\n   rows=status.read_text().splitlines()\n   if 'State:\\tZ (zombie)' in rows:\n    assert f'TracerPid:\\t{{os.getpid()}}' in rows\n    Path({str(injected)!r}).touch(); raise ProcessLookupError(errno.ESRCH,'tracee already exited')\n   time.sleep(.005)\n  raise AssertionError('tracee did not reach zombie state')\nos.waitpid,runner._ptrace=capture,resume\nsys.argv[1:]=[{str(log)!r},{str(tmp_path / 'trace.pid')!r},'/bin/true']; assert runner._trace_exec()==0"
    )
    assert probe.wait(timeout=5) == 0
    assert injected.exists() and not runner._gateway_evidence_failed(log)


def _trigger_gateway(context):
    os.kill(context.process_pid, signal.SIGUSR1)
    _wait_for_file(context.gateway_marker)
    assert not Path(f"/proc/{context.gateway_marker.read_text()}").exists()


def _run_gateway_probe(
    mp,
    tmp_path,
    capfd,
    scenario,
    launch_during_teardown=False,
    host="legacy",
    start_host=True,
    worker_factory=None,
    *,
    optional_legacy_start=None,
):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mp.setattr(runner, "_make_run_dir", lambda _home: run_dir)
    mp.setattr(runner, "resolve_default_home", lambda: tmp_path / "real")
    mp.setattr(runner, "_live_factory_db", lambda: tmp_path / "live.db")
    fx = runner.fixtures
    mp.setattr(fx, "seed_database", lambda *_: None)
    factory = worker_factory or (lambda *_a, **_k: object())
    mp.setattr(fx, "spawn_fake_worker", factory)
    mp.setattr(fx, "track_running_task", lambda *_: None)
    mp.setattr(runner, "SCENARIOS", {"probe": scenario})
    marker = run_dir / "gateway-finished"
    context = SimpleNamespace(process_pid=0, gateway_marker=marker)

    def start(name, runtime):
        handle = SimpleNamespace(
            name=name,
            base_url="http://127.0.0.1/",
            open_page=lambda browser, stack: browser.new_page(),
            traffic_failed=False,
            profile=None,
        )
        if not start_host or name == "standalone":
            return handle
        script = run_dir / "legacy-double.py"
        script.write_text(
            "import os,signal,sys,threading,time\n"
            "from pathlib import Path\n"
            "m,t,r=sys.argv[1:]\n"
            "def gateway():\n"
            " p=os.fork()\n"
            " if p==0:\n"
            "  threading.Thread(target=lambda:os.execv(sys.executable,[sys.executable,'-c','pass','gateway'])).start()\n"
            " else:\n"
            "  os.waitpid(p,0)\n"
            "  written=Path(m+'.tmp'); written.write_text(str(p)); written.replace(m)\n"
            "signal.signal(signal.SIGUSR1,lambda *_:gateway())\n"
            "signal.signal(signal.SIGTERM,lambda *_:(gateway() if t=='yes' else None,sys.exit(0)))\n"
            "time.sleep(.4); open(r,'w').close(); time.sleep(300)\n",
            encoding="utf-8",
        )
        ready = run_dir / "ready"
        launch = "yes" if launch_during_teardown else "no"
        process = runtime.spawn(
            [sys.executable, str(script), str(marker), launch, str(ready)],
            env=os.environ.copy(),
            cwd=str(run_dir),
            log_path=run_dir / "logs" / "legacy-double.log",
        )
        _wait_for_file(ready, process)
        pid, starttime = process._parity_listener_pid_file.read_text().split()
        context.process_pid = int(pid)
        assert hosts._listener_identity(context.process_pid) == (
            process.pid,
            int(starttime),
        )
        if optional_legacy_start is not None:
            optional_legacy_start(context)
        return handle

    def driver_for(name):
        return SimpleNamespace(available=lambda: None, start=lambda rt: start(name, rt))

    mp.setattr(runner, "driver_for", driver_for)
    mp.setattr(runner, "ScenarioContext", lambda *_a, **_k: context)
    browser = SimpleNamespace(new_page=lambda: object(), close=lambda: None)
    pw = SimpleNamespace(
        chromium=SimpleNamespace(launch=lambda **_: browser), stop=lambda: None
    )
    expect = SimpleNamespace(set_options=lambda **_: None)
    tooling = (lambda: SimpleNamespace(start=lambda: pw), expect, "/chromium")
    mp.setattr(runner, "_require_tooling", lambda: tooling)
    host_names = [host] if optional_legacy_start is None else ["legacy", "standalone"]
    required = [host] if optional_legacy_start is None else ["standalone"]
    code = runner.run_parity(host_names, ["probe"], required, keep_temp=True)
    captured = capfd.readouterr()
    return code, run_dir, captured.out + captured.err


def _assert_exec_record(run_dir: Path, pid: int) -> None:
    assert any(
        (row := json.loads(line))["pid"] == pid
        and isinstance(row["argv"], list)
        and "gateway" in row["argv"]
        for line in (run_dir / "legacy-execs.jsonl").read_text().splitlines()
    )


@pytest.mark.parametrize(
    ("launch_during_teardown", "cleanup_survivor"),
    [(False, False), (True, False), (False, True)],
)
def test_gateway_exec_and_cleanup_fail_closed(
    monkeypatch, tmp_path, capfd, launch_during_teardown, cleanup_survivor
):
    bad_log = tmp_path / "missing-execs.jsonl"
    assert runner._gateway_evidence_failed(bad_log)
    invalid_rows = '{"event":"exec","argv":null}\n{"event":"complete","lost":false}'
    bad_log.write_text(invalid_rows)
    assert runner._gateway_evidence_failed(bad_log)

    def scenario(ctx):
        if launch_during_teardown or cleanup_survivor:
            return
        ledger = tmp_path / "run" / "home" / "spawn-ledger.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(
            '[{"pid":999999,"purpose":"gateway","create_time":1,"registered_at":1}]'
        )
        _trigger_gateway(ctx)
        ledger.write_text('[{"pid":999999,"purpose":"worker"}]')

    if cleanup_survivor:
        real_reap = runner._reap_owned_processes
        monkeypatch.setattr(
            runner, "_reap_owned_processes", lambda: real_reap() or [999]
        )
    code, run_dir, output = _run_gateway_probe(
        monkeypatch, tmp_path, capfd, scenario, launch_during_teardown
    )
    if cleanup_survivor:
        assert code == 1 and "scenario" not in output
        assert not (run_dir / "parity-matrix.json").exists()
        return
    report = json.loads((run_dir / "parity-matrix.json").read_text())
    gateway_pid = int((run_dir / "gateway-finished").read_text())
    _assert_exec_record(run_dir, gateway_pid)
    assert (
        code == 1
        and any(line.split() == ["probe", "fail"] for line in output.splitlines())
        and report["cells"]["legacy"]["probe"] == runner.FAIL
    )


@pytest.mark.parametrize("failure", ["gateway", "ownership"])
def test_unready_optional_legacy_safety_failure_fails_run(
    monkeypatch, tmp_path, capfd, failure
):
    ownership_message = "legacy readiness ownership mismatch"

    def fail_start(context):
        if failure == "gateway":
            _trigger_gateway(context)
            raise RuntimeError("legacy double did not become ready")
        raise hosts.OwnershipLost(ownership_message)

    code, run_dir, output = _run_gateway_probe(
        monkeypatch, tmp_path, capfd, lambda _: None, optional_legacy_start=fail_start
    )
    report = json.loads((run_dir / "parity-matrix.json").read_text())
    assert report["cells"] == {
        "legacy": {"probe": runner.FAIL},
        "standalone": {"probe": runner.PASS},
    }
    note = ownership_message
    if failure == "gateway":
        _assert_exec_record(run_dir, int((run_dir / "gateway-finished").read_text()))
        note = "gateway started"
    assert code == 1 and note in report["host_notes"]["legacy"], output


def _arrange_webapp_profile_db_collision(monkeypatch, tmp_path, native_root):
    mirror = tmp_path / "mirror"
    (mirror / "desktop").mkdir(parents=True)
    (mirror / "desktop" / "plugin.js").touch()
    monkeypatch.setattr(hosts, "native_hermes_root", lambda: native_root)
    monkeypatch.setattr(hosts, "_HERMES_SYSTEM_SCOPE", tmp_path / "etc" / "hermes")
    monkeypatch.setattr(
        hosts, "_webapp_launch", lambda _: (tmp_path / "hermes", tmp_path / "dist")
    )
    monkeypatch.setattr(hosts, "_plugin_mirror", lambda _: mirror)

    def seed_source(db_path):
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA user_version = 1")

    seed_profile = hosts.seed_webapp_profile_board

    def seed_with_collision(db_path, profile_db):
        profile_db.mkdir()
        seed_profile(db_path, profile_db)

    def refuse_spawn(*_args, **_kwargs):
        pytest.fail("the gateway must not spawn when the profile DB cannot be opened")

    monkeypatch.setattr(runner.fixtures, "seed_database", seed_source)
    monkeypatch.setattr(hosts, "seed_webapp_profile_board", seed_with_collision)
    monkeypatch.setattr(runner._ProcessTracker, "spawn", refuse_spawn)


@pytest.mark.parametrize(
    ("failure", "webapp_required", "expected_code", "diagnostic"),
    [
        ("ticket", False, 0, "window ticket refused"),
        ("ticket", True, 1, "window ticket refused"),
        ("playwright", False, 0, "browser context creation failed"),
        ("ownership", False, 1, "window ticket peer ownership lost"),
        ("traffic", False, 1, "browser connection ownership lost"),
        ("profile-db", False, 0, "could not seed the scratch Webapp profile board"),
        ("profile-db", True, 1, "could not seed the scratch Webapp profile board"),
    ],
)
def test_webapp_setup_failure_preserves_other_hosts(
    monkeypatch, tmp_path, capfd, failure, webapp_required, expected_code, diagnostic
):
    if failure == "playwright":
        sync_api = pytest.importorskip("playwright.sync_api")
        handoff_error = sync_api.Error(diagnostic)
    elif failure == "ownership":
        handoff_error = hosts.OwnershipLost(diagnostic)
    else:
        handoff_error = RuntimeError("window ticket refused")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    caller_home = tmp_path / "caller-home"
    caller_dist = caller_home / "dist"
    monkeypatch.setenv("HOME", str(caller_home))
    monkeypatch.setenv("HERMES_WEBAPP_DIST", str(caller_dist))
    monkeypatch.setattr(runner, "_make_run_dir", lambda _: run_dir)
    monkeypatch.setattr(runner, "resolve_default_home", lambda: caller_home / ".hermes")
    monkeypatch.setattr(runner, "_live_factory_db", lambda: caller_home / "live.db")
    monkeypatch.setattr(runner.fixtures, "seed_database", lambda *_: None)
    monkeypatch.setattr(runner.fixtures, "spawn_fake_worker", lambda *_a, **_k: None)
    monkeypatch.setattr(runner.fixtures, "track_running_task", lambda *_: None)

    profile_failure = failure == "profile-db"
    if profile_failure:
        _arrange_webapp_profile_db_collision(
            monkeypatch, tmp_path, caller_home / ".hermes"
        )

    page = object()
    ran = tmp_path / "scenario-hosts"
    ran.mkdir()
    stopped = tmp_path / "traffic-stopped"
    pidfile = tmp_path / "webapp.pid"

    def scenario(ctx):
        assert ctx.page is page
        (ran / ctx.host).touch()

    def driver_for(name):
        if name == "webapp":
            assert Path.home() == caller_home
            assert os.environ["HERMES_WEBAPP_DIST"] == str(caller_dist)
            if profile_failure:
                return hosts.WebappDriver()

        def start(runtime):
            assert Path.home() == runtime.hermes_home == run_dir / "home"
            assert "HERMES_WEBAPP_DIST" not in os.environ
            handle = SimpleNamespace(
                name=name,
                base_url="http://127.0.0.1/",
                profile=None,
                traffic_failed=False,
            )

            if name == "webapp":
                process = runtime.spawn(
                    ["/bin/sleep", "300"],
                    env=os.environ.copy(),
                    cwd=str(run_dir),
                    log_path=run_dir / "logs" / "webapp-double.log",
                )
                pidfile.write_text(str(process.pid))

            def open_page(_browser, stack):
                if name == "webapp":
                    stack.callback(stopped.touch)
                    handle.traffic_failed = failure == "traffic"
                    raise handoff_error
                return page

            handle.open_page = open_page
            return handle

        return SimpleNamespace(available=lambda: None, start=start)

    browser = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: object()))
    expect = SimpleNamespace(set_options=lambda **_: None)
    tooling = (lambda: SimpleNamespace(start=lambda: browser), expect, "/chromium")
    monkeypatch.setattr(runner, "_require_tooling", lambda: tooling)
    monkeypatch.setattr(runner, "driver_for", driver_for)
    monkeypatch.setattr(runner, "SCENARIOS", {"probe": scenario})

    names = ["webapp", "legacy", "standalone"]
    required = names if webapp_required else names[1:]
    code = runner.run_parity(names, ["probe"], required)
    captured = capfd.readouterr()
    pid = int(pidfile.read_text()) if pidfile.exists() else None
    try:
        assert code == expected_code, captured
        report = json.loads(captured.out.split("--- parity matrix JSON ---\n", 1)[1])
        assert report["cells"] == {
            "webapp": {"probe": runner.FAIL},
            "legacy": {"probe": runner.PASS},
            "standalone": {"probe": runner.PASS},
        }
        note = report["host_notes"]["webapp"]
        assert diagnostic in note
        assert {host.name for host in ran.iterdir()} == {"legacy", "standalone"}
        assert not run_dir.exists()
        if profile_failure:
            profile_db = run_dir / "webapp-home" / "profiles" / hosts.SECOND_PROFILE
            assert "host failed to start:" in note
            assert (
                f"{profile_db / 'zerofactory.db'}: unable to open database file" in note
            )
        else:
            assert stopped.exists()
            assert pid is not None and _pidfd_exited(pid)
    finally:
        if pid is not None and not _pidfd_exited(pid):
            _pidfd_exited(pid, kill=True)


def test_reaper_echild_barrier_catches_fork_race(monkeypatch, tmp_path, capfd):
    run_dir = tmp_path / "run"
    child_path, ready = run_dir / "late-child.pid", run_dir / "worker-ready"
    owner = {}
    code = (
        f"import os,signal,time; child={str(child_path)!r}; ready={str(ready)!r}; "
        "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
        "signal.signal(signal.SIGUSR1,lambda *_: (lambda p: (open(child,'w').write(str(p)),os._exit(0)) if p else (os.chdir('/'),time.sleep(300)))(os.fork())); "
        "open(ready,'w').close(); time.sleep(300)"
    )
    armed = triggered = False

    class ForkAtPidfdPoll:
        def __init__(self, poll=select.poll):
            self.poller = poll()

        def register(self, fd, event):
            self.poller.register(fd, event)

        def poll(self, timeout=-1):
            nonlocal triggered
            if armed and not triggered:
                triggered = True
                os.kill(owner["pid"], signal.SIGUSR1)
                deadline = time.monotonic() + 5
                while not child_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                if child_path.exists() and self.poller.poll(5000):
                    (run_dir / "handshake").touch()
            return self.poller.poll(timeout)

    monkeypatch.setattr(runner.select, "poll", ForkAtPidfdPoll)
    real_reap = runner._reap_owned_processes
    monkeypatch.setattr(runner, "_reap_owned_processes", lambda: real_reap(0.3))

    def worker_factory(*_args, **_kwargs):
        process = _spawn_probe(code, cwd=run_dir, env=os.environ.copy())
        _wait_for_file(ready, process)
        owner["pid"] = process.pid
        return SimpleNamespace(process=process)

    def scenario(_ctx):
        nonlocal armed
        armed = True

    child = None
    try:
        result, run_dir, output = _run_gateway_probe(
            monkeypatch,
            tmp_path,
            capfd,
            scenario,
            host="standalone",
            start_host=False,
            worker_factory=worker_factory,
        )
        child = int(child_path.read_text()) if child_path.exists() else None
        report = json.loads((run_dir / "parity-matrix.json").read_text())
        assert (run_dir / "handshake").exists()
        assert result == 0 and report["cells"]["standalone"]["probe"] == runner.PASS
        assert any(line.split() == ["probe", "pass"] for line in output.splitlines())
        assert child is not None and _pidfd_exited(child), "late child survived cleanup"
    finally:
        if child is None and child_path.exists():
            child = int(child_path.read_text())
        if child is not None and not _pidfd_exited(child):
            assert _pidfd_exited(child, kill=True), (
                "test cleanup could not kill late child"
            )


@pytest.mark.parametrize("host", ["legacy", "standalone"])
def test_host_profile_fallback_stays_in_run_dir(monkeypatch, tmp_path, host):
    repo = tmp_path / "checkout"
    repo.mkdir()
    shutil.copy2(runner.REPO_ROOT / "paths.py", repo / "paths.py")
    run_dir = tmp_path / "run"
    home = run_dir / "home"
    state_db = run_dir / "zf-builder" / "state.db"
    state_db.parent.mkdir(parents=True)
    state_db.touch()

    def probe_profile_fallback(_argv, *, env, cwd, log_path):
        import_root = home / "plugins" / "zerofactory" if host == "legacy" else cwd
        resolved = subprocess.check_output(
            [
                sys.executable,
                "-S",
                "-P",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from paths import resolve_profile_state_db; "
                "print(resolve_profile_state_db('zf-builder'))",
                str(import_root),
            ],
            env=env,
            cwd=cwd,
            text=True,
            timeout=5,
        )
        assert resolved.strip() == str(state_db)

    monkeypatch.setattr(hosts.shutil, "which", lambda _: "/unused/hermes")
    monkeypatch.setattr(hosts, "wait_for_http", lambda *args: None)
    runtime = hosts.HostRuntime(
        9119, run_dir / "board.db", home, repo, probe_profile_fallback, run_dir
    )
    hosts.driver_for(host).start(runtime)


def test_runner_chromium_isolation(monkeypatch, tmp_path):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright

    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        pytest.skip("no chromium executable")
    # Chromium's Unix socket path must stay below sun_path's length limit: keep
    # the run dir short independently of pytest's basetemp, whose path under a
    # profile scratch can push the SingletonSocket past it.
    with TemporaryDirectory(prefix="zfp-iso-", dir="/tmp") as temp:
        run_dir = Path(temp) / "run"
        run_dir.mkdir()
        monkeypatch.setattr(runner, "_make_run_dir", lambda _home: run_dir)
        monkeypatch.setattr(
            runner, "_require_tooling", lambda: (sync_playwright, expect, chromium)
        )
        outer = tmp_path / "outer"
        outer.mkdir()
        for key in "HOME CHROME_CONFIG_HOME PLAYWRIGHT_BROWSERS_PATH NODE_V8_COVERAGE XDG_RUNTIME_DIR TMPDIR TEMP TMP XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME".split():
            base = outer / ("long-" * 24) if key in ("TMPDIR", "TEMP", "TMP") else outer
            path = base / key.lower()
            path.mkdir(parents=True)
            monkeypatch.setenv(key, str(path))
        for key in "ZEROFACTORY_SCANNER_STATE ZEROFACTORY_LOCK_PATH ZEROFACTORY_WORKSPACES_DIR ZEROFACTORY_DB".split():
            monkeypatch.setenv(key, str(outer / key.lower()))
        monkeypatch.setenv("HERMES_PROFILE", "zf-builder")
        monkeypatch.setenv("PARITY_CALLER_ONLY", "secret")
        env = _host_env(
            SimpleNamespace(
                run_dir=run_dir,
                db_path=run_dir / "board.db",
                hermes_home=run_dir / "hermes",
            )
        )  # type: ignore[arg-type]
        assert env["PATH"] == os.environ["PATH"]
        absent = "HERMES_PROFILE PARITY_CALLER_ONLY NODE_V8_COVERAGE"
        assert all(key not in env for key in absent.split())
        assert {"CHROME_CONFIG_HOME", "PLAYWRIGHT_BROWSERS_PATH"}.isdisjoint(env)
        for key, relative in zip(
            "HOME HERMES_HOME XDG_RUNTIME_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME ZEROFACTORY_DB ZEROFACTORY_LOCK_PATH ZEROFACTORY_SCANNER_STATE ZEROFACTORY_WORKSPACES_DIR".split(),
            "home hermes xdg/runtime xdg/config xdg/data xdg/cache xdg/state board.db state/lock state/scanner-state.json state/workspaces".split(),
        ):
            assert Path(env[key]) == run_dir / relative
        assert {env[key] for key in ("TMPDIR", "TEMP", "TMP")} == {str(run_dir / "tmp")}
        before = set(outer.rglob("*"))
        assert runner.run_parity(["standalone"], ["settings_view"], ["standalone"]) == 0
        assert not run_dir.exists()
        assert set(outer.rglob("*")) == before
