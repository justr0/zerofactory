"""Exercise the operator submission command with a disposable lane and launcher."""

import fcntl
import hashlib
import json
import os
import select
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from native_pipeline import PACKAGE_BUNDLE_NAME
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
        for path in (self.path, self.approvals, self.inbox, self.receipts):
            path.mkdir(mode=0o700)
        _write_private(self.armed, b"")
        home = root / "disposable home"
        self.installed = home / ".local/bin/zerofactory-intake-approval-launcher"
        self.installed.parent.mkdir(parents=True)
        self.process_env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "PATH": os.defpath,
            "PYTHONPATH": str(_REPO),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def install(self, script):
        self.installed.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        self.installed.chmod(0o700)

    def command(self, approval, digest):
        return [
            sys.executable,
            "-m",
            "dispatcher.native_intake_approval_submit",
            "--lane",
            str(self.path),
            "--approval",
            str(approval),
            "--approval-sha256",
            digest,
            "--wait-seconds",
            "10",
        ]

    def event(self, digest):
        return self.approvals / digest / "event.json"

    def run(self, approval, digest):
        return subprocess.run(
            self.command(approval, digest),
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


def _install_launcher(lane, base, *, pause=False):
    # Replace only the remote-head lookup and keeper boundary. In particular, run
    # the real inbox, handoff, enrollment guard, Git verifier and receipt code.
    lane.install(
        "from functools import partial\n"
        "from dispatcher import native_intake_approval_launcher as launcher\n"
        "from dispatcher import native_intake_consumer as consumer\n"
        "from dispatcher import native_intake_runner as runner\n"
        "from tests.unit.dispatcher.test_native_intake_approval_submit "
        "import _package_at_broker_boundary\n"
        "def target_head(url, branch, *, timeout=None):\n"
        f"    assert (url, branch) == ({_URL!r}, 'main')\n"
        f"    return {base!r}\n"
        "runner.target_head = target_head\n"
        "consumer._intake = partial(_package_at_broker_boundary, "
        f"base={base!r}, pause={pause!r})\n"
        "raise SystemExit(launcher.main())\n"
    )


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


def test_packages_two_distinct_approvals_and_replays_without_new_receipt(
    lane, approved, pilot
):
    _install_launcher(lane, pilot.base)
    receipts = set()
    heads = set()
    for task, (source, digest) in approved.items():
        original = _record(source)
        result = _result(lane.run(source, digest))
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

    assert len(heads) == 2
    assert pilot.sql(
        "SELECT task_id, phase, drained FROM native_jobs ORDER BY task_id"
    ) == [(task, "packaged", 1) for task in sorted(approved)]
    board = pilot.snapshot()
    recorded = {path: _record(path) for path in receipts}
    events = {
        event: _record(event)
        for event in (lane.event(digest) for _, digest in approved.values())
    }
    for task, (source, digest) in approved.items():
        assert _result(lane.run(source, digest)) == {
            "task_id": task,
            "status": "already-recorded",
        }
    assert {path: _record(path) for path in lane.receipts.iterdir()} == recorded
    assert {path: _record(path) for path in events} == events
    assert not list(lane.inbox.iterdir())
    assert pilot.snapshot() == board


def test_lane_lock_survives_exec_and_pause_does_not_interrupt_active_approval(
    lane, approved, pilot
):
    _install_launcher(lane, pilot.base, pause=True)
    first, second = approved.values()
    with subprocess.Popen(
        lane.command(*first),
        cwd=_REPO,
        env=lane.process_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            ready, _, _ = select.select([child.stdout], [], [], 8)
            assert ready, "the installed launcher never reached the broker boundary"
            assert child.stdout.readline() == f"{child.pid}\n"
            pinned = {path: _record(path) for path in lane.inbox.iterdir()}
            assert {path.name for path in pinned} == {"active.json", "approval.json"}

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
    invoked = tmp_path / "launcher invoked"
    lane.install(f"from pathlib import Path\nPath({str(invoked)!r}).touch()\n")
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
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _refusal(lane.run(source, digest))
    finally:
        os.close(fd)

    assert not invoked.exists()
    assert _record(source) == original
    assert not list(lane.approvals.iterdir())
    assert not list(lane.inbox.iterdir())
    assert not list(lane.receipts.iterdir())
