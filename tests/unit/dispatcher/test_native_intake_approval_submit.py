"""Exercise the operator submission command with a disposable lane and launcher."""

import hashlib
import json
import os
import select
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from dispatcher import native_intake_approval_launcher as launcher
from dispatcher import native_intake_approval_record as approval_record
from dispatcher import native_intake_approval_submit as submit
from dispatcher import native_intake_consumer as consumer
from dispatcher import native_intake_manual_consumer as manual
from dispatcher import native_intake_queue as queue
from dispatcher import native_intake_runner as runner
from native_pipeline import PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.native_intake_test_support import require_fcntl
from tests.unit.dispatcher.test_native_intake_approval_launcher import _write_private
from tests.unit.dispatcher.test_native_intake_handoff import _record, handoff as handoff
from tests.unit.dispatcher.test_native_intake_manual_consumer import _Inbox
from tests.unit.dispatcher.test_native_intake_runner import (
    _TASK,
    _URL,
    _Pilot,
    _private_json,
    pilot as pilot,
)
from tests.unit.test_native_pipeline import _git

_REPO = Path(__file__).resolve().parents[3]


class _Lane:
    def __init__(self, root):
        self.path = root / "operator lane"
        self.approvals = self.path / "approvals"
        self.inbox = self.path / "inbox"
        self.receipts = self.path / "receipts"
        self.armed = self.path / "armed"
        self.pending = self.path / "pending.json"
        for path in (self.path, self.approvals, self.inbox, self.receipts):
            path.mkdir(mode=0o700)
        _write_private(self.armed, b"")
        home = root / "disposable home"
        self.process_env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "PATH": os.defpath,
            "PYTHONPATH": str(_REPO),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def command(self, approval, digest, *, base=None, fault=None, wait_seconds=10):
        if base is None and fault is None:
            command = [sys.executable, "-m", "dispatcher.native_intake_approval_submit"]
        else:
            command = [
                sys.executable,
                "-c",
                "from tests.unit.dispatcher.test_native_intake_approval_submit "
                "import _child_submit; "
                f"raise SystemExit(_child_submit({str(self.path)!r}, {digest!r}, "
                f"base={base!r}, fault={fault!r}))",
            ]
        return command + self.arguments(approval, digest, wait_seconds=wait_seconds)

    def arguments(self, approval, digest, *, wait_seconds=10):
        args = [
            "--lane",
            str(self.path),
            "--approval",
            str(approval),
            "--approval-sha256",
            digest,
        ]
        if wait_seconds is not None:
            args.extend(("--wait-seconds", str(wait_seconds)))
        return args

    def event(self, digest):
        return self.approvals / digest / "event.json"

    def run(self, approval, digest, **options):
        return subprocess.run(
            self.command(approval, digest, **options),
            cwd=_REPO,
            env=self.process_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )


def _package_at_broker_boundary(args, *, queue_guard, expected_base, base, pause):
    if pause:
        print(os.getpid(), flush=True)
        assert sys.stdin.readline() == "continue\n"
    result = _Pilot.enroll_job(
        SimpleNamespace(attempt=args.job_dir.parent, base=base),
        args,
        queue_guard=queue_guard,
        expected_base=expected_base,
    )
    workspace = args.workspace
    _git(workspace, "config", "user.name", "Packager")
    _git(workspace, "config", "user.email", "packager@example.invalid")
    (workspace / "README.md").write_text(f"Package for {args.task}\n", encoding="utf-8")
    _git(workspace, "commit", "-am", f"Package {args.task}")
    bundle = workspace / ".git" / PACKAGE_BUNDLE_NAME
    _git(workspace, "bundle", "create", str(bundle), "HEAD^..HEAD")
    with closing(sqlite3.connect(args.db)) as conn, conn:
        [(incarnation,)] = conn.execute(
            "UPDATE native_jobs SET phase = 'packaged', drained = 1 "
            "WHERE task_id = ? RETURNING incarnation",
            (args.task,),
        ).fetchall()
        _private_json(
            args.job_dir / "state" / "pipeline.json",
            {"incarnation": incarnation, "number": 3, "phase": "package_ok"},
        )
    return result


def _displaced_lane(path):
    return path.with_name("displaced lane")


def _swap_lane(path, digest):
    path.rename(_displaced_lane(path))
    for directory in (path, path / "approvals", path / "inbox", path / "receipts"):
        directory.mkdir(mode=0o700)
    (path / "approvals" / digest).mkdir(mode=0o700)
    _write_private(path / "armed", b"")


def _child_submit(lane, digest, *, base, fault):
    if base is not None:
        # Replace only the remote lookup and keeper boundary, not the verifier.
        def target_head(url, branch, *, timeout=None):
            assert (url, branch) == (_URL, "main")
            return base

        runner.target_head = target_head
        consumer._intake = partial(
            _package_at_broker_boundary, base=base, pause=fault == "pause"
        )

    if fault == "swap-before-record":
        real_record = approval_record._record_and_deliver

        def swap_then_record(*args, **kwargs):
            _swap_lane(Path(lane), digest)
            return real_record(*args, **kwargs)

        approval_record._record_and_deliver = swap_then_record
    elif fault in {"swap-before-launch", "interrupt", "lose-completion", "no-launch"}:
        real_launch = launcher._launch

        def inject_at_launch(*args, **kwargs):
            if fault == "no-launch":
                print("unexpected launcher invocation", flush=True)
                raise AssertionError("refused submission must not launch")
            if fault == "interrupt":
                raise KeyboardInterrupt("before staging")
            if fault == "swap-before-launch":
                _swap_lane(Path(lane), digest)
            result = real_launch(*args, **kwargs)
            if fault == "lose-completion":
                assert result["status"] == "packaged"
                raise KeyboardInterrupt("after retirement")
            return result

        launcher._launch = inject_at_launch

    return submit.main()


@pytest.fixture
def lane(tmp_path):
    return _Lane(tmp_path)


@pytest.fixture
def approved(tmp_path, handoff, capsys):
    scratch = _Inbox(tmp_path / "approval inputs", handoff, capsys)
    scratch.stage()
    first = scratch.approval.rename(scratch.path / "first envelope.json")
    second_task = scratch.stage_second()
    second = scratch.approval.rename(scratch.path / "second envelope.json")
    return {
        task: (path, hashlib.sha256(path.read_bytes()).hexdigest())
        for task, path in ((_TASK, first), (second_task, second))
    }


def _refusal(child):
    assert child.returncode != 0
    assert not child.stdout
    assert child.stderr.strip()


def _result(child):
    assert child.returncode == 0, child.stderr
    return json.loads(child.stdout)


def test_conflicting_completed_replays_do_not_reserve_the_lane(lane, approved, pilot):
    def check_unchanged(record_dir, delivery, recorded, board):
        assert not lane.pending.exists()
        assert not list(lane.inbox.iterdir())
        assert {path: _record(path) for path in lane.receipts.iterdir()} == recorded
        assert {path: _record(path) for path in record_dir.iterdir()} == delivery
        assert pilot.snapshot() == board

    receipts = set()
    heads = set()
    for task, (source, digest) in approved.items():
        original = _record(source)
        result = _result(lane.run(source, digest, base=pilot.base))
        assert not lane.pending.exists()
        assert (result["task_id"], result["status"], result["base_sha"]) == (
            task,
            "packaged",
            pilot.base,
        )
        bundle = Path(result["bundle"])
        assert _git(pilot.seed, "bundle", "list-heads", str(bundle)) == (
            f"{result['commit']} HEAD"
        )
        heads.add(result["commit"])
        assert not list(lane.inbox.iterdir())
        assert _record(source) == original
        assert json.loads(lane.event(digest).read_bytes()) == {
            "type": "zerofactory.native-intake.approved.v1",
            "approval": str(source),
            "approval_sha256": digest,
        }
        receipt = lane.receipts / f"{digest}.json"
        archive = receipt.with_suffix(".approval")
        assert archive.read_bytes() == original[1]
        record = json.loads(receipt.read_bytes())
        assert (record["task_id"], record["approval_sha256"], record["commit"]) == (
            task,
            digest,
            result["commit"],
        )
        receipts.update((receipt, archive))
        assert set(lane.receipts.iterdir()) == receipts
        board = pilot.snapshot()
        recorded = {path: _record(path) for path in receipts}
        record_dir = lane.event(digest).parent
        delivery = {path: _record(path) for path in record_dir.iterdir()}

        if task == _TASK:
            copied_source = source.with_name("copied envelope.json")
            _write_private(copied_source, original[1])
            for replay_source, wait_seconds in ((source, 11), (copied_source, 10)):
                child = lane.run(
                    replay_source, digest, wait_seconds=wait_seconds, fault="no-launch"
                )
                _refusal(child)
                check_unchanged(record_dir, delivery, recorded, board)

        assert _result(lane.run(source, digest, base=pilot.base)) == {
            "task_id": task,
            "status": "already-recorded",
        }
        check_unchanged(record_dir, delivery, recorded, board)

    assert len(heads) == 2
    assert pilot.sql(
        "SELECT task_id, phase, drained FROM native_jobs ORDER BY task_id"
    ) == [(task, "packaged", 1) for task in sorted(approved)]


def test_lane_lock_covers_delivery_and_pause_does_not_interrupt_active_approval(
    lane, approved, pilot
):
    fcntl = require_fcntl()
    first, second = approved.values()
    with subprocess.Popen(
        lane.command(*first, base=pilot.base, fault="pause"),
        cwd=_REPO,
        env=lane.process_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            ready, _, _ = select.select([child.stdout], [], [], 8)
            assert ready, "the in-process launcher never reached the broker boundary"
            assert child.stdout.readline() == f"{child.pid}\n"
            pinned = {path: _record(path) for path in lane.inbox.iterdir()}
            assert {path.name for path in pinned} == {"active.json", "approval.json"}
            fd = os.open(lane.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

            _refusal(lane.run(*second))
            assert not lane.event(second[1]).parent.exists()
            lane.armed.unlink()
            _refusal(lane.run(*second))
            assert not lane.event(second[1]).parent.exists()
            assert not list(lane.receipts.iterdir())
            assert {path: _record(path) for path in lane.inbox.iterdir()} == pinned

            stdout, stderr = child.communicate(input="continue\n", timeout=12)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    assert child.returncode == 0, stderr
    result = json.loads(stdout)
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert not lane.pending.exists()
    assert not list(lane.inbox.iterdir())
    assert set(lane.receipts.iterdir()) == {
        lane.receipts / f"{first[1]}.json",
        lane.receipts / f"{first[1]}.approval",
    }
    _refusal(lane.run(*second))
    assert not lane.event(second[1]).parent.exists()
    assert pilot.sql("SELECT task_id FROM native_jobs") == [(_TASK,)]


@pytest.mark.parametrize(
    "condition",
    [
        "paused",
        "marker-symlink",
        "marker-hardlink",
        "marker-mode",
        "busy",
        "changed-bytes",
    ],
)
def test_refused_submission_does_not_record_or_deliver(lane, tmp_path, condition):
    source = tmp_path / "approval envelope.json"
    content = b'{"opaque-to-the-recorder": true}\n'
    _write_private(source, content)
    digest = hashlib.sha256(content).hexdigest()
    if condition == "paused":
        lane.armed.unlink()
    elif condition == "marker-symlink":
        lane.armed.unlink()
        lane.armed.symlink_to(source)
    elif condition == "marker-hardlink":
        os.link(lane.armed, tmp_path / "marker alias")
    elif condition == "marker-mode":
        lane.armed.chmod(0o640)
    elif condition == "changed-bytes":
        _write_private(source, content + b"\n")
    original = _record(source)

    fd = os.open(lane.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if condition == "busy":
            fcntl = require_fcntl()
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _refusal(lane.run(source, digest, fault="no-launch"))
    finally:
        os.close(fd)

    assert _record(source) == original
    assert not lane.pending.exists()
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())


@pytest.mark.parametrize("inside", [False, True], ids=["receipts", "inside-receipts"])
def test_receipt_overlap_is_refused_without_reserving_lane(
    lane, handoff, tmp_path, capsys, inside
):
    scratch = _Inbox(tmp_path / "approval inputs", handoff, capsys)
    state_root = lane.receipts
    existing_receipt_entries = []
    if inside:
        state_root /= "state root"
        state_root.mkdir(mode=0o700)
        existing_receipt_entries.append(state_root)
    valid = scratch.stage()
    scratch.envelope["state_root"] = str(state_root)
    rejected_digest = hashlib.sha256(scratch.stage()).hexdigest()

    child = lane.run(scratch.approval, rejected_digest, fault="no-launch")
    _refusal(child)
    assert "receipt directory must not overlap" in child.stderr
    assert not lane.pending.exists()
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert list(lane.receipts.rglob("*")) == existing_receipt_entries
    assert handoff.pilot.sql("SELECT task_id FROM native_jobs") == []

    digest = hashlib.sha256(scratch.stage(valid)).hexdigest()
    result = _result(lane.run(scratch.approval, digest, base=handoff.pilot.base))
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert not lane.pending.exists()
    assert not lane.event(rejected_digest).parent.exists()
    assert not list(lane.inbox.iterdir())
    assert (lane.receipts / f"{digest}.approval").read_bytes() == valid


@pytest.mark.parametrize("nested", [False, True], ids=["seed", "inside-seed"])
def test_state_root_in_seed_is_refused_without_reserving_lane(
    lane, handoff, tmp_path, capsys, nested
):
    scratch = _Inbox(tmp_path / "approval inputs", handoff, capsys)
    pilot = handoff.pilot
    state_root = pilot.seed
    if nested:
        state_root /= "state root"
        state_root.mkdir(mode=0o700)
    else:
        state_root.chmod(0o700)
    valid = scratch.stage()
    scratch.envelope["state_root"] = str(state_root)
    rejected_digest = hashlib.sha256(scratch.stage()).hexdigest()
    board = pilot.snapshot()

    child = lane.run(scratch.approval, rejected_digest, fault="no-launch")
    _refusal(child)
    assert "state root must be outside the seed" in child.stderr
    assert not lane.pending.exists()
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert not list(handoff.root.iterdir())
    assert not (state_root / _TASK).exists()
    assert pilot.snapshot() == board

    digest = hashlib.sha256(scratch.stage(valid)).hexdigest()
    result = _result(lane.run(scratch.approval, digest, base=pilot.base))
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert not lane.pending.exists()
    assert not lane.event(rejected_digest).parent.exists()
    assert not list(lane.inbox.iterdir())
    assert (lane.receipts / f"{digest}.approval").read_bytes() == valid


@pytest.mark.parametrize("use_alias", [False, True], ids=["path", "hardlink"])
def test_armed_marker_is_never_read_as_approval(
    lane, approved, tmp_path, monkeypatch, capsys, use_alias
):
    source, digest = approved[_TASK]
    _write_private(lane.armed, source.read_bytes())
    marker = lane.armed
    if use_alias:
        marker = tmp_path / "marker alias"
        os.link(lane.armed, marker)

    def unexpected_read(*args, **kwargs):
        pytest.fail("the armed marker must be rejected before reading approval bytes")

    monkeypatch.setattr(manual, "_read_entry", unexpected_read)
    assert submit.main(lane.arguments(marker, digest)) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "armed" in captured.err
    assert not lane.pending.exists()
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())


def test_armed_marker_is_never_used_as_nomination(lane, handoff, tmp_path, capsys):
    scratch = _Inbox(tmp_path / "approval inputs", handoff, capsys)
    _write_private(lane.armed, handoff.content)
    armed = _record(lane.armed)
    mode = lane.armed.stat().st_mode
    scratch.envelope["nomination"] = str(lane.armed)
    digest = hashlib.sha256(scratch.stage()).hexdigest()

    child = lane.run(scratch.approval, digest, fault="no-launch")
    _refusal(child)
    assert "armed" in child.stderr
    assert not lane.pending.exists()
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert _record(lane.armed) == armed
    assert lane.armed.stat().st_mode == mode


def test_nested_nomination_swap_does_not_read_armed_marker(
    lane, handoff, tmp_path, monkeypatch, capsys
):
    scratch = _Inbox(tmp_path / "approval inputs", handoff, capsys)
    nested = scratch.path / "nominations"
    nested.mkdir(mode=0o700)
    nomination = nested / "nomination.json"
    _write_private(nomination, handoff.content)
    scratch.envelope["nomination"] = str(nomination)
    digest = hashlib.sha256(scratch.stage()).hexdigest()
    _write_private(lane.armed, handoff.content)
    marker = lane.armed.stat()

    launch = launcher._launch
    read_nomination = runner._read_nomination
    fdopen = os.fdopen

    def unexpected_read(*args, **kwargs):
        pytest.fail("nomination reader tried to read the armed marker's bytes")

    def watch_marker_reads(fd, *args, **kwargs):
        if os.path.samestat(os.fstat(fd), marker):
            return nullcontext(SimpleNamespace(read=unexpected_read))
        return fdopen(fd, *args, **kwargs)

    def unexpected_stage(*args, **kwargs):
        pytest.fail("the substituted nomination must be refused before inbox staging")

    def swap_then_read(path, *args, **kwargs):
        assert path == nomination
        assert lane.pending.is_file()
        event = lane.event(digest)
        assert event.is_file()
        assert event.with_name("event.json.binding.json").is_file()
        nested.rename(nested.with_name("displaced nominations"))
        nested.mkdir(mode=0o700)
        # Move rather than hard-link so the marker still meets the reader's
        # private single-link requirement as the substituted nomination.
        lane.armed.rename(nomination)
        return read_nomination(path, *args, **kwargs)

    def launch_with_swap(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(runner, "_read_nomination", swap_then_read)
            patch.setattr(os, "fdopen", watch_marker_reads)
            patch.setattr(launcher.handoff, "_pin_approval", unexpected_stage)
            return launch(*args, **kwargs)

    monkeypatch.setattr(launcher, "_launch", launch_with_swap)
    assert submit.main(lane.arguments(scratch.approval, digest)) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "armed" in captured.err
    assert os.path.samestat(nomination.stat(), marker)
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert handoff.pilot.sql("SELECT task_id FROM native_jobs") == []


@pytest.mark.parametrize(
    "profile_read", [1, 2, 3], ids=["runner-inspect", "runner-preflight", "consumer"]
)
def test_profile_open_rejects_substituted_armed_marker_before_read(
    lane, approved, pilot, monkeypatch, capsys, profile_read
):
    source, digest = approved[_TASK]
    profiles = pilot.profiles
    marker = lane.armed.stat()
    read_profiles = queue._profiles
    open_file = os.open
    fdopen = os.fdopen
    reads = 0

    def unexpected_read(*args, **kwargs):
        pytest.fail("profile reader tried to read the armed marker's bytes")

    def watch_marker_reads(fd, *args, **kwargs):
        if os.path.samestat(os.fstat(fd), marker):
            return nullcontext(SimpleNamespace(read=unexpected_read))
        return fdopen(fd, *args, **kwargs)

    def swap_at_open(path, *args, **kwargs):
        if os.fspath(path) != os.fspath(profiles):
            return open_file(path, *args, **kwargs)
        assert lane.pending.is_file()
        assert lane.event(digest).is_file()
        assert (lane.inbox / "approval.json").is_file()
        profiles.rename(profiles.with_name("displaced profiles.json"))
        # Rename keeps the substituted file private and single-link.
        lane.armed.rename(profiles)
        return open_file(path, *args, **kwargs)

    def read_with_swap(path, *args, **kwargs):
        nonlocal reads
        assert path == profiles
        reads += 1
        if reads != profile_read:
            return read_profiles(path, *args, **kwargs)
        # Scope the swap to the data open, not the earlier profile path checks.
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", swap_at_open)
            patch.setattr(os, "fdopen", watch_marker_reads)
            return read_profiles(path, *args, **kwargs)

    monkeypatch.setattr(queue, "_profiles", read_with_swap)
    assert submit.main(lane.arguments(source, digest)) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "armed" in captured.err
    assert os.path.samestat(profiles.stat(), marker)
    assert not list(lane.receipts.iterdir())
    assert not pilot.attempt.exists()
    assert pilot.enrolls == []
    assert pilot.sql("SELECT task_id FROM native_jobs") == []


def test_interrupted_delivery_reserves_lane_for_exact_original_request(
    lane, approved, pilot
):
    first, second = approved.values()
    child = lane.run(*first, base=pilot.base, fault="interrupt")
    _refusal(child)
    assert "KeyboardInterrupt: before staging" in child.stderr
    event = lane.event(first[1])
    binding = event.with_name("event.json.binding.json")
    recorded = {path: _record(path) for path in (lane.pending, event, binding)}
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert pilot.sql("SELECT task_id FROM native_jobs") == []

    copied_source = first[0].with_name("copied envelope.json")
    _write_private(copied_source, first[0].read_bytes())
    for args, options in (
        (second, {}),
        (first, {"wait_seconds": None}),
        (first, {"wait_seconds": 11}),
        ((copied_source, first[1]), {}),
    ):
        refused = lane.run(*args, **options)
        _refusal(refused)
        assert "reserved for a different pending submission" in refused.stderr

    original_inbox = lane.inbox.rename(lane.path / "original inbox")
    lane.inbox.mkdir(mode=0o700)
    _refusal(lane.run(*first, fault="no-launch"))
    lane.inbox.rmdir()
    original_inbox.rename(lane.inbox)

    assert not lane.event(second[1]).parent.exists()
    assert {path: _record(path) for path in recorded} == recorded
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert pilot.sql("SELECT task_id FROM native_jobs") == []

    lane.armed.unlink()
    _refusal(lane.run(*first, base=pilot.base, fault="no-launch"))
    assert _record(lane.pending) == recorded[lane.pending]
    _write_private(lane.armed, b"")
    result = _result(lane.run(*first, base=pilot.base))
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert not lane.pending.exists()
    assert {path: _record(path) for path in (event, binding)} == {
        path: recorded[path] for path in (event, binding)
    }
    assert not lane.event(second[1]).parent.exists()
    assert pilot.sql("SELECT task_id, phase, drained FROM native_jobs") == [
        (_TASK, "packaged", 1)
    ]


@pytest.mark.parametrize("boundary", ["swap-before-record", "swap-before-launch"])
def test_lane_swap_does_not_authorize_substituted_directories(
    lane, approved, pilot, boundary
):
    source, digest = approved[_TASK]
    original = _record(source)
    _refusal(lane.run(source, digest, base=pilot.base, fault=boundary))

    displaced = _displaced_lane(lane.path)
    assert (displaced / lane.pending.name).is_file()
    records = displaced / lane.event(digest).parent.relative_to(lane.path)
    assert {path.name for path in records.iterdir()} == (
        {"event.json", "event.json.binding.json"}
        if boundary == "swap-before-launch"
        else set()
    )
    assert not list((displaced / "inbox").iterdir())
    assert not list((displaced / "receipts").iterdir())
    assert not lane.pending.exists()
    assert not list(lane.event(digest).parent.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
    assert _record(source) == original
    assert pilot.sql("SELECT task_id FROM native_jobs") == []


def test_lost_completion_result_replays_from_verified_retirement(lane, approved, pilot):
    first, second = approved.values()
    source, digest = first
    child = lane.run(*first, base=pilot.base, fault="lose-completion")
    _refusal(child)
    assert "KeyboardInterrupt: after retirement" in child.stderr
    pending = _record(lane.pending)
    receipt = lane.receipts / f"{digest}.json"
    archive = receipt.with_suffix(".approval")
    archived = _record(archive)
    assert archived[1] == source.read_bytes()
    assert not list(lane.inbox.iterdir())
    board = pilot.snapshot()

    _refusal(lane.run(*second))
    assert not lane.event(second[1]).parent.exists()
    assert _record(lane.pending) == pending
    recorded = _record(receipt)
    _write_private(archive, b"not the approved envelope")
    _refusal(lane.run(*first, base=pilot.base))
    assert _record(lane.pending) == pending
    _write_private(archive, archived[1])

    assert _result(lane.run(*first, base=pilot.base)) == {
        "task_id": _TASK,
        "status": "already-recorded",
    }
    assert not lane.pending.exists()
    assert {path: _record(path) for path in lane.receipts.iterdir()} == {
        receipt: recorded,
        archive: archived,
    }
    assert not list(lane.inbox.iterdir())
    assert pilot.snapshot() == board


def test_busy_staged_inbox_keeps_reservation_until_retirement(lane, approved, pilot):
    fcntl = require_fcntl()
    first, second = approved.values()
    staged = lane.inbox / "approval.json"
    _write_private(staged, first[0].read_bytes())
    pinned = _record(staged)

    fd = os.open(lane.inbox, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _result(lane.run(*first, base=pilot.base)) == {"status": "busy"}
        pending = _record(lane.pending)
        assert _record(staged) == pinned
        assert not list(lane.receipts.iterdir())
    finally:
        os.close(fd)

    _refusal(lane.run(*second))
    assert not lane.event(second[1]).parent.exists()
    assert _record(lane.pending) == pending
    assert _record(staged) == pinned
    assert pilot.sql("SELECT task_id FROM native_jobs") == []
    _write_private(staged, second[0].read_bytes())
    foreign = _record(staged)
    _refusal(lane.run(*first, base=pilot.base))
    assert _record(staged) == foreign
    assert _record(lane.pending) == pending
    assert not lane.event(second[1]).parent.exists()
    assert not list(lane.receipts.iterdir())

    _write_private(staged, pinned[1])
    result = _result(lane.run(*first, base=pilot.base))
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert not lane.pending.exists()
    assert not list(lane.inbox.iterdir())
    assert _record(lane.receipts / f"{first[1]}.approval") == pinned
