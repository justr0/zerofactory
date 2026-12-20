import errno
import json
import os
import subprocess
import sys
import textwrap
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import pytest

import native_broker_registry


_RUNNER = Path(__file__).resolve().parents[2] / "native_worker.py"
_TIMEOUT = 8


def _cli(state, cgroup, workspace):
    return [
        sys.executable,
        str(_RUNNER),
        "--state",
        str(state),
        "--cgroup",
        str(cgroup),
        "--workspace",
        str(workspace),
    ]


def _call(cli, *args):
    return subprocess.run(
        [*cli, *args], capture_output=True, text=True, timeout=_TIMEOUT
    )


def _generation(cli, *args):
    result = _call(cli, *args)
    assert result.returncode == 0, result.stderr
    generation = json.loads(result.stdout)
    return generation["incarnation"], str(generation["number"])


def _populated(cgroup):
    events = dict(
        line.split() for line in (cgroup / "cgroup.events").read_text().splitlines()
    )
    return events["populated"] == "1"


@pytest.fixture
def native_broker_pins():
    pins = {}

    def track(workspace, state, cgroup, *, mode, intake_id=None):
        def identity(path):
            path = Path(path).resolve(strict=True)
            info = path.stat()
            return [str(path), info.st_dev, info.st_ino]

        workspace_id, state_id, cgroup_id = map(identity, (workspace, state, cgroup))
        key = f"broker-workspace-{workspace_id[1]}-{workspace_id[2]}.json"
        owner = {
            "version": 1,
            "mode": mode,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "locations": [workspace_id[0], state_id[0], cgroup_id[0]],
            "workspace": workspace_id,
            "state": state_id,
            "cgroup": cgroup_id,
        }
        if intake_id is not None:
            owner["intake_id"] = intake_id
        pins.setdefault(key, []).append(owner)

    yield track
    if not pins:
        return
    # Fixtures that own the cgroups finalize first. Match all identities
    # captured before init; never infer ownership from directory names alone.
    with ExitStack() as stack:
        try:
            registry = stack.enter_context(
                native_broker_registry._registry(create=False)
            )
        except FileNotFoundError:
            return
        with native_broker_registry._runner_lock(registry) as lock:
            assert lock is not None, (
                "could not lock the broker registry for test cleanup"
            )
            removed = False
            for key, owners in pins.items():
                with suppress(FileNotFoundError):
                    actual = native_broker_registry._read_owner(registry, key)
                    assert actual in owners, f"unexpected broker reservation: {key}"
                    assert not Path(actual["locations"][2]).exists()
                    os.unlink(key, dir_fd=registry)
                    removed = True
            if removed:
                os.fsync(registry)


@contextmanager
def _test_cgroup(private):
    private.mkdir()
    try:
        yield private
    finally:
        # Only kill within the new child owned by this test, never in its parent.
        (private / "cgroup.kill").write_text("1")
        deadline = time.monotonic() + _TIMEOUT
        while True:
            try:
                for directory in private.iterdir():
                    if directory.is_dir():
                        directory.rmdir()
                private.rmdir()
                break
            except OSError as exc:
                if (
                    exc.errno not in (errno.EBUSY, errno.ENOTEMPTY)
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.02)


@pytest.fixture
def disposable_cgroup(native_broker_pins):
    supplied = os.environ.get("ZF_NATIVE_TEST_CGROUP")
    if sys.platform != "linux" or not supplied:
        pytest.skip(
            "set ZF_NATIVE_TEST_CGROUP to an empty disposable Linux cgroup-v2 delegation"
        )
    parent = Path(supplied).resolve(strict=True)
    assert parent != Path("/sys/fs/cgroup")
    assert not _populated(parent)
    assert not any(entry.is_dir() for entry in parent.iterdir())
    with _test_cgroup(parent / f"native-test-{os.getpid()}") as cgroup:
        yield cgroup


@pytest.fixture
def other_cgroup(disposable_cgroup):
    sibling = disposable_cgroup.with_name(f"{disposable_cgroup.name}-other")
    with _test_cgroup(sibling) as cgroup:
        yield cgroup


def _assert_unprovisioned(state, cgroup):
    assert not any(
        (state / name).exists() for name in ("binding.json", "handoff.sqlite3")
    )
    assert not any(entry.is_dir() for entry in cgroup.iterdir())


def test_init_refuses_a_regular_directory_in_place_of_cgroup(tmp_path):
    state = tmp_path / "state"
    fake = tmp_path / "fake-cgroup"
    workspace = tmp_path / "checkout"
    for directory in (state, fake, workspace):
        directory.mkdir(mode=0o700)
    (fake / "cgroup.procs").touch()
    (fake / "cgroup.kill").touch()
    (fake / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    (fake / "cgroup.controllers").write_text("cpu memory\n")

    result = _call(_cli(state, fake, workspace), "init")
    assert result.returncode != 0, result.stdout
    assert not result.stdout.strip(), "a failed init must not issue a generation"


def test_native_advance_drains_live_generation_and_fences_stale_clients(
    tmp_path, disposable_cgroup, other_cgroup, native_broker_pins, monkeypatch
):
    state = tmp_path / "state"
    other_state = tmp_path / "other-state"
    workspace = tmp_path / "checkout"
    for directory in (state, other_state, workspace):
        directory.mkdir(mode=0o700)
    native_broker_pins(workspace, state, disposable_cgroup, mode="standalone")
    native_broker_pins(workspace, other_state, other_cgroup, mode="standalone")
    competing = _cli(other_state, other_cgroup, workspace)
    secret = "ZF_NATIVE_ACCEPTANCE_HOST_ONLY"
    monkeypatch.setenv(secret, "not visible in the sandbox")
    prompt = tmp_path / "input"
    prompt.write_text("offline prompt\n")
    output = tmp_path / "output"
    cli = _cli(state, disposable_cgroup, workspace)
    predecessor = _generation(cli, "init")
    other_workspace = tmp_path / "unrelated-checkout"
    other_workspace.mkdir()
    wrong_checkout = _call(
        _cli(state, disposable_cgroup, other_workspace), "advance", *predecessor
    )
    assert wrong_checkout.returncode != 0
    assert _generation(cli, "status") == predecessor

    detached_source = textwrap.dedent(
        """\
        from pathlib import Path
        import time

        Path('detached').touch()
        while not Path('release-predecessor').exists():
            time.sleep(0.02)
        Path('late-predecessor-write').touch()
        """
    )
    foreground_source = textwrap.dedent(
        """\
        import os
        import subprocess
        import sys
        import time
        from pathlib import Path

        state, cgroup, host_env_key, detached = sys.argv[1:]
        assert os.getcwd() == '/workspace'
        assert not Path(state).exists()
        assert not Path(cgroup).exists()
        assert not Path('/sys/fs/cgroup').exists()
        assert ' - cgroup2 ' not in Path('/proc/self/mountinfo').read_text()
        assert host_env_key not in os.environ
        assert sys.stdin.read() == 'offline prompt\\n'
        print('isolated worker ready', flush=True)
        subprocess.Popen([sys.executable, '-I', '-c', detached], start_new_session=True)
        Path('foreground').touch()
        while True:
            time.sleep(0.02)
        """
    )
    replay = ("/usr/bin/sh", "-c", ": > /workspace/replayed")
    with subprocess.Popen(
        [
            *cli,
            "--input",
            str(prompt),
            "--output",
            str(output),
            "run",
            *predecessor,
            "--",
            "/usr/bin/python3",
            "-I",
            "-c",
            foreground_source,
            str(state),
            str(disposable_cgroup),
            secret,
            detached_source,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as worker:
        try:
            deadline = time.monotonic() + _TIMEOUT
            while not all(
                (workspace / marker).exists() for marker in ("foreground", "detached")
            ):
                if worker.poll() is not None:
                    stdout, stderr = worker.communicate()
                    pytest.fail(f"sandbox exited before readiness: {stdout}{stderr}")
                if time.monotonic() >= deadline:
                    pytest.fail(
                        "sandbox did not start both processes before the deadline"
                    )
                time.sleep(0.02)
            assert "isolated worker ready\n" in output.read_text()
            assert worker.poll() is None
            assert _populated(disposable_cgroup)
            blocked = _call(competing, "init")
            assert blocked.returncode != 0, blocked.stdout
            assert not blocked.stdout
            _assert_unprovisioned(other_state, other_cgroup)
            assert worker.poll() is None
            assert _populated(disposable_cgroup)
            assert _call(cli, "run", *predecessor, "--", *replay).returncode != 0

            # The worker still holds the same mounted checkout after a trusted
            # process moves it away from the pathname in the registry.
            outer = tmp_path / "relocated"
            outer.mkdir(mode=0o700)
            moved = workspace.rename(outer / workspace.name)
            try:
                descendant = moved / "descendant"
                descendant.mkdir(mode=0o700)
                for candidate in (descendant, outer):
                    native_broker_pins(
                        candidate, other_state, other_cgroup, mode="standalone"
                    )
                    blocked = _call(_cli(other_state, other_cgroup, candidate), "init")
                    assert blocked.returncode != 0, (candidate, blocked.stdout)
                    assert not blocked.stdout
                    _assert_unprovisioned(other_state, other_cgroup)
                    assert worker.poll() is None
                    assert _populated(disposable_cgroup)
            finally:
                moved.rename(workspace)
            assert _generation(cli, "status") == predecessor

            successor = _generation(cli, "advance", *predecessor)
            assert successor == (predecessor[0], str(int(predecessor[1]) + 1))
            assert not _populated(disposable_cgroup), (
                "detached predecessor survived advance"
            )
            assert worker.wait(timeout=_TIMEOUT) != 0
        finally:
            if worker.poll() is None:
                try:
                    (disposable_cgroup / "cgroup.kill").write_text("1")
                    worker.wait(timeout=_TIMEOUT)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    if worker.poll() is None:
                        worker.kill()  # This is the test's own CLI, not a worker PID.
                        worker.wait(timeout=_TIMEOUT)

    assert _call(cli, "run", *predecessor, "--", *replay).returncode != 0
    assert _call(cli, "advance", *predecessor).returncode != 0
    assert not (workspace / "replayed").exists()
    assert _generation(cli, "status") == successor
    old_log = output.read_bytes()
    reuse = _call(cli, "--output", str(output), "run", *successor, "--", *replay)
    assert reuse.returncode != 0
    assert output.read_bytes() == old_log
    assert not (workspace / "replayed").exists()
    result = _call(
        cli,
        "run",
        *successor,
        "--",
        "/usr/bin/sh",
        "-c",
        ": > /workspace/release-predecessor; printf '%s\\n' successor > /workspace/successor",
    )
    assert result.returncode == 0, result.stderr
    assert (workspace / "successor").read_text() == "successor\n"
    assert not (workspace / "late-predecessor-write").exists()
    assert _call(competing, "init").returncode != 0
    _assert_unprovisioned(other_state, other_cgroup)

    native_broker_pins(other_workspace, other_state, other_cgroup, mode="standalone")
    unrelated = _cli(other_state, other_cgroup, other_workspace)
    assert _generation(unrelated, "init") == _generation(unrelated, "status")


def test_replaced_checkout_does_not_match_or_escape_its_broker_pin(
    tmp_path, disposable_cgroup, other_cgroup, native_broker_pins
):
    state = tmp_path / "state"
    other_state = tmp_path / "other-state"
    workspace = tmp_path / "checkout"
    for directory in (state, other_state, workspace):
        directory.mkdir(mode=0o700)

    native_broker_pins(workspace, state, disposable_cgroup, mode="standalone")
    cli = _cli(state, disposable_cgroup, workspace)
    ticket = _generation(cli, "init")
    original = workspace.rename(tmp_path / "original-checkout")
    workspace.mkdir(mode=0o700)
    native_broker_pins(workspace, other_state, other_cgroup, mode="standalone")

    stale = _call(cli, "status")
    assert stale.returncode != 0, stale.stdout
    assert not stale.stdout
    fresh = _call(_cli(other_state, other_cgroup, workspace), "init")
    assert fresh.returncode != 0, fresh.stdout
    assert not fresh.stdout
    _assert_unprovisioned(other_state, other_cgroup)

    workspace.rmdir()
    original.rename(workspace)
    assert _generation(cli, "status") == ticket
