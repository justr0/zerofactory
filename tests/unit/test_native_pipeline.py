import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import native_broker_registry
import native_pipeline
from dispatcher import native_lane
from tests.unit.test_native_worker import _assert_unprovisioned, _populated
from tests.unit.test_native_worker import disposable_cgroup as disposable_cgroup
from tests.unit.test_native_worker import native_broker_pins as native_broker_pins
from tests.unit.test_native_worker import other_cgroup as other_cgroup


_ROOT = Path(__file__).resolve().parents[2]
_TIMEOUT = 8
_INTAKE_ID = "1a" * 16
_PROBE = ("--", "/usr/bin/sh", "-ec", ": > .git/unexpected-check")
_DETACHED_BUILDER = """
/usr/bin/setsid /usr/bin/sh -ec '
    : > .git/detached-ready
    until test -f .git/release-predecessor; do /usr/bin/sleep 0.02; done
    : > late-predecessor-write
' </dev/null >/dev/null 2>&1 &
until test -f .git/detached-ready; do /usr/bin/sleep 0.02; done
"""


def _call(cli, *args, pass_fds=()):
    return subprocess.run(
        [*cli, *args],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
        pass_fds=pass_fds,
    )


def _success(result):
    assert result.returncode == 0, (result.stdout, result.stderr)


def _state(cli, operation="status"):
    result = _call(cli, operation)
    _success(result)
    return json.loads(result.stdout)


def _ticket(state):
    return state["incarnation"], str(state["number"])


def _git(workspace, *args):
    return subprocess.check_output(
        ["/usr/bin/git", *args],
        cwd=workspace,
        env={
            "PATH": os.defpath,
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        text=True,
        timeout=_TIMEOUT,
    ).strip()


@pytest.fixture
def checkout(tmp_path, disposable_cgroup):
    state = tmp_path / "state"
    workspace = tmp_path / "checkout"
    state.mkdir(mode=0o700)
    workspace.mkdir(mode=0o700)
    (workspace / "result").write_text("baseline\n")
    _git(workspace, "init", "-q", "--template=")
    _git(workspace, "add", "result")
    _git(
        workspace,
        "-c",
        "user.name=Native pipeline test",
        "-c",
        "user.email=native-test@example.invalid",
        "commit",
        "-qm",
        "Baseline",
    )
    hooks = workspace / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text("#!/usr/bin/sh\n: > .git/commit-hook-ran\n")
    hook.chmod(0o700)
    return workspace, state, disposable_cgroup


def _cli(workspace, state, cgroup, *, mode):
    runner = "native_pipeline.py" if mode == "pipeline" else "native_worker.py"
    return [
        sys.executable,
        str(_ROOT / runner),
        "--state",
        str(state),
        "--cgroup",
        str(cgroup),
        "--workspace",
        str(workspace),
    ]


@pytest.fixture
def pipeline(checkout, native_broker_pins):
    workspace, state, cgroup = checkout
    native_broker_pins(workspace, state, cgroup, mode="pipeline")
    cli = _cli(workspace, state, cgroup, mode="pipeline")
    initial = _state(cli, "init")
    assert initial["incarnation"]
    assert initial["number"] == 1
    assert initial["phase"] == "ready"
    return workspace, cli, _ticket(initial)


@contextmanager
def _running(cgroup, cli, *args):
    with subprocess.Popen(
        [*cli, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                (cgroup / "cgroup.kill").write_text("1")
                try:
                    process.wait(timeout=_TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=_TIMEOUT)


def _await_marker(process, marker):
    deadline = time.monotonic() + _TIMEOUT
    while not marker.exists():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            pytest.fail(
                f"native pipeline exited before {marker.name}: {stdout}{stderr}"
            )
        if time.monotonic() >= deadline:
            pytest.fail(f"native pipeline did not reach {marker.name}")
        time.sleep(0.02)


def test_dispatch_then_package_commits_only_after_the_predecessor_is_fenced(
    pipeline, disposable_cgroup, tmp_path
):
    workspace, cli, builder = pipeline
    raw = [sys.executable, str(_ROOT / "native_worker.py"), *cli[2:]]
    assert _call(raw, "run", *builder, *_PROBE).returncode != 0
    baseline = _git(workspace, "rev-parse", "HEAD")
    prompt = tmp_path / "prompt"
    prompt.write_text("offline edit\n")
    dispatch_log = tmp_path / "dispatch.log"
    _success(
        _call(
            cli,
            "--input",
            str(prompt),
            "--output",
            str(dispatch_log),
            "dispatch",
            *builder,
            "--",
            "/usr/bin/sh",
            "-ec",
            _DETACHED_BUILDER + 'IFS= read -r edit; printf "%s\\n" "$edit" > result; '
            'printf "%s\\n" "builder finished"',
        )
    )
    assert dispatch_log.read_text() == "builder finished\n"
    assert (workspace / ".git/detached-ready").is_file()
    assert _git(workspace, "rev-parse", "HEAD") == baseline
    assert _call(raw, "advance", *_ticket(_state(cli))).returncode != 0
    assert _call(cli, "package", "wrong-incarnation", "1", *_PROBE).returncode != 0
    assert (
        _call(
            cli, "--output", str(dispatch_log), "package", *builder, *_PROBE
        ).returncode
        != 0
    )
    assert dispatch_log.read_text() == "builder finished\n"
    check_log = tmp_path / "check.log"
    _success(
        _call(
            cli,
            "--output",
            str(check_log),
            "package",
            *builder,
            "--",
            "/usr/bin/sh",
            "-ec",
            'test "$PWD" = /workspace; test ! -e /sys/fs/cgroup; '
            'test "$(cat result)" = "offline edit"; git diff --cached --quiet; '
            ": > .git/release-predecessor; /usr/bin/sleep 0.2; "
            "test ! -e late-predecessor-write; printf '%s\\n' 'check passed'",
        )
    )
    assert "check passed" in check_log.read_text().splitlines()
    assert _state(cli) == {
        "incarnation": builder[0],
        "number": 3,
        "phase": "packaged",
    }
    assert not _populated(disposable_cgroup)
    assert not (workspace / "late-predecessor-write").exists()
    assert not (workspace / ".git/commit-hook-ran").exists()
    assert _git(workspace, "rev-parse", "HEAD^") == baseline
    assert _git(workspace, "show", "HEAD:result") == "offline edit"
    assert _git(workspace, "status", "--porcelain") == ""

    for ticket in (builder, (builder[0], "2")):
        assert _call(cli, "package", *ticket, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()
    assert _git(workspace, "rev-parse", "HEAD^") == baseline


def test_intake_init_retains_registry_lock_and_authenticates_pipeline_lifecycle(
    checkout, native_broker_pins
):
    workspace, state, cgroup = checkout
    native_broker_pins(workspace, state, cgroup, mode="pipeline", intake_id=_INTAKE_ID)
    cli = _cli(workspace, state, cgroup, mode="pipeline")
    key = native_broker_registry._workspace_key(workspace, broker=True)

    with (
        native_broker_registry._registry(create=True) as registry,
        native_broker_registry._runner_lock(registry) as lock,
    ):
        assert lock is not None
        refused = _call(cli, "init")
        _assert_refused(refused)
        assert "another native reservation is in progress" in refused.stderr
        _assert_unprovisioned(state, cgroup)

        paired = ("--registry-lock-fd", str(lock), "--intake-id", _INTAKE_ID)
        refused = _call(cli, *paired, "status", pass_fds=(lock,))
        assert refused.returncode == 2
        assert "only accepted for init" in refused.stderr
        raw = _cli(workspace, state, cgroup, mode="standalone")
        refused = _call(raw, "init", *paired, pass_fds=(lock,))
        assert refused.returncode == 2
        assert "unrecognized arguments: --registry-lock-fd" in refused.stderr

        incarnation, number, phase = native_lane._ticket(
            *checkout, "init", registry_lock=lock, intake_id=_INTAKE_ID
        )
        assert (number, phase) == (1, "ready")
        with native_broker_registry._runner_lock(registry) as contender:
            assert contender is None, "the broker released the caller's lock"
        native_lane._verify_broker_pin(registry, key, checkout, intake_id=_INTAKE_ID)
        for wrong_id in (None, "", "2b" * 16):
            with pytest.raises(native_lane.LaneRefused, match="intake reservation"):
                native_lane._verify_broker_pin(
                    registry, key, checkout, intake_id=wrong_id
                )

    initial = _state(cli)
    assert initial == {"incarnation": incarnation, "number": 1, "phase": "ready"}
    binding = state / "binding.json"
    original_binding = binding.read_text()
    saved = json.loads(original_binding)
    assert saved["intake_id"] == _INTAKE_ID

    # Missing, malformed and nonmatching markers cannot authorize a dispatch.
    try:
        for wrong_id, diagnostic in (
            (None, "reserved by another"),
            ("", "invalid saved native intake identity"),
            ("2b" * 16, "reserved by another"),
        ):
            if wrong_id is None:
                saved.pop("intake_id")
            else:
                saved["intake_id"] = wrong_id
            binding.write_text(json.dumps(saved))
            refused = _call(cli, "dispatch", *_ticket(initial), *_PROBE)
            _assert_refused(refused)
            assert diagnostic in refused.stderr
            assert not (workspace / ".git/unexpected-check").exists()
    finally:
        binding.write_text(original_binding)

    edit = ("--", "/usr/bin/sh", "-ec", "echo intake > result")
    _success(_call(cli, "dispatch", *_ticket(initial), *edit))
    check = ("--", "/usr/bin/sh", "-ec", 'test "$(cat result)" = intake')
    _success(_call(cli, "package", *_ticket(initial), *check))
    terminal = _state(cli)
    assert terminal == {"incarnation": incarnation, "number": 3, "phase": "packaged"}
    finalized = _call(cli, "finalize", *_ticket(terminal))
    _success(finalized)
    assert json.loads(finalized.stdout) == _state(cli) == terminal
    assert _git(workspace, "show", "HEAD:result") == "intake"
    assert not _populated(cgroup)


def test_intake_init_refuses_unpaired_or_malformed_arguments(checkout):
    workspace, state, cgroup = checkout
    cli = _cli(workspace, state, cgroup, mode="pipeline")
    key = native_broker_registry._workspace_key(workspace, broker=True)

    with (
        native_broker_registry._registry(create=True) as registry,
        native_broker_registry._runner_lock(registry) as lock,
    ):
        assert lock is not None
        fd = ("--registry-lock-fd", str(lock))
        malformed = (
            "",
            _INTAKE_ID[:-1],
            _INTAKE_ID.upper(),
            "g" * 32,
            _INTAKE_ID + "\n",
        )
        cases = [
            (fd, "must be paired"),
            (("--intake-id", _INTAKE_ID), "must be paired"),
        ]
        cases.extend(
            ((*fd, "--intake-id", value), "lowercase hexadecimal")
            for value in malformed
        )
        for flags, diagnostic in cases:
            refused = _call(cli, *flags, "init", pass_fds=(lock,))
            assert refused.returncode == 2, refused.stderr
            assert diagnostic in refused.stderr
            assert key not in os.listdir(registry)
            assert not list(state.iterdir())
            _assert_unprovisioned(state, cgroup)


@pytest.mark.parametrize(
    ("independent", "diagnostic"),
    [
        (False, "inherited native registry lock does not match the registry"),
        (True, "another native reservation is in progress"),
    ],
    ids=["wrong-file", "independent-open"],
)
def test_init_refuses_invalid_inherited_registry_lock(
    checkout, native_broker_pins, tmp_path, independent, diagnostic
):
    workspace, state, cgroup = checkout
    native_broker_pins(workspace, state, cgroup, mode="pipeline", intake_id=_INTAKE_ID)
    cli = _cli(workspace, state, cgroup, mode="pipeline")
    if independent:
        target = native_broker_registry._LOCK
    else:
        target = tmp_path / "not-the-registry-lock"
        target.touch(mode=0o600)
    key = native_broker_registry._workspace_key(workspace, broker=True)

    with (
        native_broker_registry._registry(create=True) as registry,
        native_broker_registry._runner_lock(registry) as lock,
    ):
        assert lock is not None
        fd = os.open(target, os.O_RDWR, dir_fd=registry)
        try:
            refused = _call(
                cli,
                "--registry-lock-fd",
                str(fd),
                "--intake-id",
                _INTAKE_ID,
                "init",
                pass_fds=(fd,),
            )
        finally:
            os.close(fd)
        _assert_refused(refused)
        assert diagnostic in refused.stderr
        assert key not in os.listdir(registry)
        _assert_unprovisioned(state, cgroup)


def test_init_with_inherited_registry_lock_does_not_wait_for_broker_state(
    checkout, native_broker_pins
):
    import fcntl

    workspace, state, cgroup = checkout
    native_broker_pins(workspace, state, cgroup, mode="pipeline", intake_id=_INTAKE_ID)
    cli = _cli(workspace, state, cgroup, mode="pipeline")
    key = native_broker_registry._workspace_key(workspace, broker=True)

    with (
        native_broker_registry._registry(create=True) as registry,
        native_broker_registry._runner_lock(registry) as lock,
        (state / "broker.lock").open("xb") as broker_lock,
    ):
        assert lock is not None
        os.fchmod(broker_lock.fileno(), 0o600)
        fcntl.flock(broker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = _call(
            cli,
            "--registry-lock-fd",
            str(lock),
            "--intake-id",
            _INTAKE_ID,
            "init",
            pass_fds=(lock,),
        )
        _assert_refused(refused)
        assert "another native broker holds the state lock" in refused.stderr
        assert key not in os.listdir(registry)
        _assert_unprovisioned(state, cgroup)


@pytest.mark.parametrize("owner_mode", ["standalone", "pipeline"])
def test_standalone_and_pipeline_cannot_share_a_checkout(
    checkout, other_cgroup, native_broker_pins, tmp_path, owner_mode
):
    workspace, state, cgroup = checkout
    other_state = tmp_path / "other-state"
    other_state.mkdir(mode=0o700)
    other_mode = "pipeline" if owner_mode == "standalone" else "standalone"
    owner = _cli(workspace, state, cgroup, mode=owner_mode)
    other = _cli(workspace, state, cgroup, mode=other_mode)
    native_broker_pins(workspace, state, cgroup, mode=owner_mode)
    native_broker_pins(workspace, other_state, other_cgroup, mode=other_mode)
    initial = _state(owner, "init")

    _assert_refused(_call(other, "status"))
    action = "run" if other_mode == "standalone" else "dispatch"
    _assert_refused(_call(other, action, *_ticket(initial), *_PROBE))
    competing = _cli(workspace, other_state, other_cgroup, mode=other_mode)
    _assert_refused(_call(competing, "init"))

    _assert_unprovisioned(other_state, other_cgroup)
    assert not (workspace / ".git/unexpected-check").exists()
    assert _state(owner) == initial


def test_failed_packaging_check_does_not_stage_or_commit(pipeline):
    workspace, cli, builder = pipeline
    baseline = _git(workspace, "rev-parse", "HEAD")
    _success(
        _call(
            cli, "dispatch", *builder, "--", "/usr/bin/sh", "-ec", "echo edit > result"
        )
    )
    result = _call(
        cli,
        "package",
        *builder,
        "--",
        "/usr/bin/sh",
        "-ec",
        'test "$(cat result)" = edit; : > .git/check-ran; exit 23',
    )
    assert result.returncode != 0
    assert (workspace / ".git/check-ran").is_file()
    assert _git(workspace, "rev-parse", "HEAD") == baseline
    assert _git(workspace, "diff", "--name-only") == "result"
    assert _git(workspace, "diff", "--cached", "--name-only") == ""
    assert _state(cli)["phase"] == "incomplete"
    assert _call(cli, "package", *builder, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()


def test_failed_builder_cannot_authorize_packaging(pipeline, disposable_cgroup):
    workspace, cli, builder = pipeline
    baseline = _git(workspace, "rev-parse", "HEAD")
    result = _call(
        cli,
        "dispatch",
        *builder,
        "--",
        "/usr/bin/sh",
        "-ec",
        "echo edit > result; exit 29",
    )
    assert result.returncode != 0
    assert (workspace / "result").read_text() == "edit\n"
    assert _state(cli)["phase"] == "build_failed"
    assert not _populated(disposable_cgroup)
    assert _call(cli, "package", *builder, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()
    assert _git(workspace, "rev-parse", "HEAD") == baseline


def test_packaging_refuses_live_builder_then_cancel_drains_it(
    pipeline, disposable_cgroup, monkeypatch
):
    workspace, cli, builder = pipeline
    with _running(
        disposable_cgroup,
        cli,
        "dispatch",
        *builder,
        "--",
        "/usr/bin/sh",
        "-ec",
        _DETACHED_BUILDER + ": > .git/builder-active; exec /usr/bin/sleep 30",
    ) as worker:
        _await_marker(worker, workspace / ".git/builder-active")
        assert _populated(disposable_cgroup)
        assert _call(cli, "package", *builder, *_PROBE).returncode != 0
        assert worker.poll() is None

        def drain_interrupted(*_, **__):
            raise OSError("interrupted before draining")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(native_pipeline._Broker, "advance", drain_interrupted)
            assert native_pipeline.main([*cli[2:], "cancel", *builder]) != 0
        assert _state(cli)["phase"] == "cancelling"
        assert _populated(disposable_cgroup)
        assert _call(cli, "package", *builder, *_PROBE).returncode != 0
        _success(_call(cli, "cancel", *builder))
        assert worker.wait(timeout=_TIMEOUT) != 0

    assert not _populated(disposable_cgroup)
    assert _state(cli)["phase"] == "cancelled"
    assert _call(cli, "package", *builder, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()
    assert not (workspace / "late-predecessor-write").exists()


@pytest.mark.parametrize("interrupt_packaging", [False, True])
def test_cancel_successful_builder_before_packaging_revokes_its_receipt(
    pipeline, monkeypatch, interrupt_packaging
):
    workspace, cli, builder = pipeline
    baseline = _git(workspace, "rev-parse", "HEAD")
    _success(
        _call(
            cli, "dispatch", *builder, "--", "/usr/bin/sh", "-ec", "echo edit > result"
        )
    )
    if interrupt_packaging:

        def drain_interrupted(*_):
            raise OSError("interrupted before draining")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(
                native_pipeline._Broker, "_kill_and_remove", drain_interrupted
            )
            assert native_pipeline.main([*cli[2:], "package", *builder, *_PROBE]) == 1
        assert _state(cli)["phase"] == "built"
    _success(_call(cli, "cancel", *_ticket(_state(cli))))
    assert _state(cli)["phase"] == "cancelled"
    assert _call(cli, "package", *builder, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()
    assert _git(workspace, "rev-parse", "HEAD") == baseline


def test_cancel_active_packager_cannot_record_success(pipeline, disposable_cgroup):
    workspace, cli, builder = pipeline
    baseline = _git(workspace, "rev-parse", "HEAD")
    _success(
        _call(
            cli, "dispatch", *builder, "--", "/usr/bin/sh", "-ec", "echo edit > result"
        )
    )
    with _running(
        disposable_cgroup,
        cli,
        "package",
        *builder,
        "--",
        "/usr/bin/sh",
        "-ec",
        ": > .git/check-active; exec /usr/bin/sleep 30",
    ) as worker:
        _await_marker(worker, workspace / ".git/check-active")
        assert _populated(disposable_cgroup)
        assert _call(cli, "cancel", *builder).returncode != 0
        packager = _ticket(_state(cli))
        assert packager == (builder[0], "2")
        _success(_call(cli, "cancel", *packager))
        assert worker.wait(timeout=_TIMEOUT) != 0

    assert not _populated(disposable_cgroup)
    assert _state(cli)["phase"] == "cancelled"
    assert _call(cli, "package", *builder, *_PROBE).returncode != 0
    assert not (workspace / ".git/unexpected-check").exists()
    assert _git(workspace, "rev-parse", "HEAD") == baseline


def _assert_refused(result):
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert not result.stdout


def test_finalize_packaged_requires_exact_terminal_ticket(pipeline):
    _, cli, builder = pipeline
    _assert_refused(_call(cli, "finalize", *builder))
    _success(
        _call(
            cli, "dispatch", *builder, "--", "/usr/bin/sh", "-ec", "echo edit > result"
        )
    )
    _assert_refused(_call(cli, "finalize", *builder))
    _success(
        _call(
            cli,
            "package",
            *builder,
            "--",
            "/usr/bin/sh",
            "-ec",
            'test "$(cat result)" = edit',
        )
    )
    terminal = _state(cli)
    assert terminal == {"incarnation": builder[0], "number": 3, "phase": "packaged"}
    ticket = _ticket(terminal)
    _assert_refused(_call(cli, "finalize", builder[0], "2"))
    other_incarnation = ("1" if builder[0][0] == "0" else "0") + builder[0][1:]
    _assert_refused(_call(cli, "finalize", other_incarnation, ticket[1]))

    for _ in range(2):
        proof = _call(cli, "finalize", *ticket)
        _success(proof)
        assert json.loads(proof.stdout) == _state(cli) == terminal


def test_finalize_build_failure_prevents_late_cancel_from_replacing_it(pipeline):
    workspace, cli, builder = pipeline
    _assert_refused(
        _call(
            cli,
            "dispatch",
            *builder,
            "--",
            "/usr/bin/sh",
            "-ec",
            ": > .git/failing-builder-ran; exit 29",
        )
    )
    assert (workspace / ".git/failing-builder-ran").is_file()
    terminal = _state(cli)
    assert terminal == {"incarnation": builder[0], "number": 2, "phase": "build_failed"}
    ticket = _ticket(terminal)
    proof = _call(cli, "finalize", *ticket)
    _success(proof)
    assert json.loads(proof.stdout) == terminal

    _assert_refused(_call(cli, "cancel", *ticket))
    assert _state(cli) == terminal


def test_finalize_refuses_populated_and_empty_generation_children(
    pipeline, disposable_cgroup
):
    _, cli, builder = pipeline
    _success(_call(cli, "cancel", *builder))
    terminal = _state(cli)
    assert terminal == {"incarnation": builder[0], "number": 2, "phase": "cancelled"}
    ticket = _ticket(terminal)
    group = disposable_cgroup / f"native-{ticket[0]}-{ticket[1]}"
    group.mkdir()

    with subprocess.Popen(["/usr/bin/sleep", "30"]) as writer:
        try:
            (group / "cgroup.procs").write_text(str(writer.pid))
            assert _populated(group)
            _assert_refused(_call(cli, "finalize", *ticket))
            assert _populated(group)
        finally:
            writer.kill()
            writer.wait(timeout=_TIMEOUT)

    assert not _populated(group)
    _assert_refused(_call(cli, "finalize", *ticket))
    group.rmdir()

    proof = _call(cli, "finalize", *ticket)
    _success(proof)
    assert json.loads(proof.stdout) == terminal

    # Even a persisted proof must not be reused after the group is recreated.
    group.mkdir()
    _assert_refused(_call(cli, "status"))
    _assert_refused(_call(cli, "finalize", *ticket))
    group.rmdir()
    assert _state(cli) == terminal
