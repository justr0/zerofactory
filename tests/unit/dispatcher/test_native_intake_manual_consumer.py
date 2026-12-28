"""Exercise the manual inbox against the disposable handoff and runner pilot."""

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dispatcher import native_intake_manual_consumer as manual
from dispatcher import native_intake_queue as queue
from native_pipeline import PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.native_intake_fixture_support import (
    _INCARNATION,
    _TASK,
    _private_json,
)
from tests.unit.dispatcher.native_intake_test_support import require_fcntl
from tests.unit.dispatcher.test_native_intake_handoff import _record, handoff as handoff
from tests.unit.dispatcher.test_native_intake_runner import pilot as pilot
from tests.unit.native_test_support import _git


class _Inbox:
    def __init__(self, path, handoff, capsys):
        self.path = path
        self.path.mkdir(mode=0o700)
        self.approval = self.path / "approval.json"
        self.active = self.path / "active.json"
        self.handoff = handoff
        self.pilot = handoff.pilot
        self.capsys = capsys
        self.envelope = {
            "db": str(self.pilot.db),
            "profiles": str(self.pilot.profiles),
            "seed": str(self.pilot.seed),
            "nomination": str(self.pilot.nomination),
            "state_root": str(handoff.root),
            "approval_sha256": handoff.digest,
        }

    def stage(self, content=None):
        if content is None:
            content = (json.dumps(self.envelope, indent=2) + "\n").encode()
        self.approval.touch(mode=0o600, exist_ok=True)
        self.approval.write_bytes(content)
        return content

    def stage_second(self):
        second = "second"
        self.pilot.sql(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, "
            "branch_name, created_at, updated_at) "
            "SELECT ?, title, board_slug, repo_alias, 'todo', 'zf-builder', ?, "
            "created_at, created_at FROM tasks WHERE id = ?",
            second,
            f"task/{second}",
            _TASK,
        )
        [(event,)] = self.pilot.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in todo', 1) RETURNING id",
            second,
        )
        nomination = self.path.parent / "second-nomination.json"
        record = json.loads(self.pilot.nomination.read_bytes())
        record.update(
            task_id=second, task_creation={"created_at": 1, "event_id": event}
        )
        _private_json(nomination, record)
        self.envelope.update(
            nomination=str(nomination),
            approval_sha256=hashlib.sha256(nomination.read_bytes()).hexdigest(),
        )
        self.stage()
        return second

    def run(self, path=None):
        code = manual.main(["--inbox", str(self.path if path is None else path)])
        return code, self.capsys.readouterr()

    def run_child(self):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "dispatcher.native_intake_manual_consumer",
                "--inbox",
                str(self.path),
            ],
            cwd=Path(__file__).resolve().parents[3],
            env=dict(os.environ, GIT_ALLOW_PROTOCOL="file"),
            capture_output=True,
            text=True,
            timeout=8,
        )

    def success(self):
        status, output = self.run()
        assert status == 0, output.err
        return json.loads(output.out)

    def refusal(self, path=None):
        status, output = self.run(path)
        assert (status, output.out) == (1, "")
        assert output.err.strip()

    def assert_no_work(self, board):
        assert self.pilot.snapshot() == board
        assert not list(self.handoff.root.iterdir())
        assert not self.active.exists()
        self.pilot.assert_no_attempt()


@pytest.fixture
def inbox(tmp_path, handoff, capsys):
    return _Inbox(tmp_path / "inbox", handoff, capsys)


def test_empty_inbox_leaves_eligible_task_untouched(inbox):
    board = inbox.pilot.snapshot()

    assert inbox.success() == {"status": "idle"}

    assert not list(inbox.path.iterdir())
    inbox.assert_no_work(board)


@pytest.mark.parametrize(
    "shape",
    [
        "malformed",
        "duplicate",
        "non-object",
        "extra",
        "missing",
        "not-string",
        "uppercase",
    ],
)
def test_rejects_unapproved_envelope(inbox, shape):
    board = inbox.pilot.snapshot()
    envelope = inbox.envelope.copy()
    if shape == "extra":
        envelope["task_id"] = _TASK
    elif shape == "missing":
        del envelope["approval_sha256"]
    elif shape == "not-string":
        envelope["approval_sha256"] = 123
    elif shape == "uppercase":
        envelope["approval_sha256"] = "A" * 64
    text = json.dumps(envelope)
    if shape == "duplicate":
        text = '{"db": ' + json.dumps(envelope["db"]) + ", " + text[1:]
    elif shape == "non-object":
        text = f"[{text}]"
    elif shape == "malformed":
        text = text[:-1]
    inbox.stage(text.encode())

    inbox.refusal()

    assert inbox.approval.read_bytes() == text.encode()
    inbox.assert_no_work(board)


@pytest.mark.parametrize(
    "unsafe",
    [
        "inbox-mode",
        "approval-mode",
        "symlink",
        "hardlink",
        "directory",
        "unexpected-entry",
    ],
)
def test_unsafe_inbox_cannot_submit(inbox, unsafe):
    board = inbox.pilot.snapshot()
    approval = inbox.stage()
    if unsafe == "inbox-mode":
        inbox.path.chmod(0o750)
    elif unsafe == "approval-mode":
        inbox.approval.chmod(0o640)
    elif unsafe in {"symlink", "hardlink"}:
        external = inbox.path.parent / "external-approval.json"
        inbox.approval.rename(external)
        if unsafe == "symlink":
            inbox.approval.symlink_to(external)
        else:
            os.link(external, inbox.approval)
    elif unsafe == "directory":
        inbox.approval.unlink()
        inbox.approval.mkdir(mode=0o700)
    elif unsafe == "unexpected-entry":
        (inbox.path / "note").touch(mode=0o600)

    inbox.refusal()

    if unsafe != "directory":
        assert inbox.approval.read_bytes() == approval
    inbox.assert_no_work(board)


def test_approval_fifo_is_refused_without_waiting_for_a_writer(inbox):
    board = inbox.pilot.snapshot()
    os.mkfifo(inbox.approval, 0o600)

    child = inbox.run_child()

    assert (child.returncode, child.stdout) == (1, "")
    assert child.stderr.strip()
    inbox.assert_no_work(board)


def test_locked_inbox_cannot_submit(inbox):
    fcntl = require_fcntl()
    board = inbox.pilot.snapshot()
    inbox.stage()
    fd = os.open(inbox.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = inbox.run_child()
    finally:
        os.close(fd)

    assert (child.returncode, child.stdout) == (1, "")
    assert child.stderr.strip()
    inbox.assert_no_work(board)


@pytest.mark.parametrize(
    "invalid",
    [
        "relative",
        "noncanonical",
        "symlink",
        "inside-inbox",
        "state-under-inbox",
        "inbox-under-state",
    ],
)
def test_approval_paths_cannot_cross_inbox_boundary(inbox, invalid):
    board = inbox.pilot.snapshot()
    nomination = inbox.pilot.nomination
    if invalid == "relative":
        inbox.envelope["nomination"] = nomination.name
    elif invalid == "noncanonical":
        inbox.envelope["nomination"] = f"{nomination.parent}/./{nomination.name}"
    elif invalid == "symlink":
        alias = nomination.with_name("nomination-link.json")
        alias.symlink_to(nomination)
        inbox.envelope["nomination"] = str(alias)
    elif invalid == "inside-inbox":
        inbox.envelope["nomination"] = str(inbox.approval)
    elif invalid == "state-under-inbox":
        inbox.envelope["state_root"] = str(inbox.path / "state")
        Path(inbox.envelope["state_root"]).mkdir(mode=0o700)
    else:
        inbox.envelope["state_root"] = str(inbox.path.parent)
    inbox.stage()

    inbox.refusal()

    inbox.assert_no_work(board)


def test_symbolic_inbox_path_is_not_accepted(inbox):
    board = inbox.pilot.snapshot()
    inbox.stage()
    alias = inbox.path.with_name("alias")
    alias.symlink_to(inbox.path, target_is_directory=True)

    inbox.refusal(alias)

    inbox.assert_no_work(board)


@pytest.mark.parametrize(
    "changed",
    ["approval-missing", "approval-bytes", "nomination-missing", "nomination-bytes"],
)
def test_active_pin_requires_exact_approval_and_original_nomination(inbox, changed):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    active = _record(inbox.active)
    assert active[1] == approval
    board = inbox.pilot.snapshot()
    handoff_records = inbox.handoff.authority()
    if changed == "approval-missing":
        inbox.approval.unlink()
    elif changed == "approval-bytes":
        # Same envelope and digest, different operator bytes.
        inbox.stage(approval + b"\n")
    elif changed == "nomination-missing":
        inbox.pilot.nomination.unlink()
    else:
        inbox.pilot.nomination.write_bytes(inbox.handoff.content + b"\n")

    inbox.refusal()

    assert _record(inbox.active) == active
    if changed == "approval-missing":
        assert not inbox.approval.exists()
    elif changed == "approval-bytes":
        assert inbox.approval.read_bytes() == approval + b"\n"
    assert inbox.handoff.authority() == handoff_records
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]


def test_stale_base_leaves_task_untouched_and_keeps_pin(inbox):
    inbox.pilot.public_base = "b" * 40
    approval = inbox.stage()
    board = inbox.pilot.snapshot()

    inbox.refusal()

    assert inbox.active.read_bytes() == approval
    assert inbox.approval.read_bytes() == approval
    assert inbox.pilot.snapshot() == board
    assert not inbox.handoff.attempt.exists()
    inbox.pilot.assert_no_attempt()


def test_interrupted_queue_registration_resumes_once(inbox, monkeypatch):
    approved = inbox.stage()
    operator_record = _record(inbox.approval)
    submit = queue._submit

    def interrupt_after_register(*args, **kwargs):
        assert inbox.active.read_bytes() == approved
        assert inbox.active.stat().st_mode & 0o777 == 0o600
        submit(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted after queue registration")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt_after_register)
        inbox.refusal()

    assert inbox.pilot.enrolls == []
    assert inbox.pilot.sql("SELECT task_id FROM native_jobs") == []
    activity_query = "SELECT id, action, details FROM task_activity ORDER BY id"
    activity = inbox.pilot.sql(activity_query)
    assert [event[1:] for event in activity] == [
        ("create", "Task created in todo"),
        ("status_change", "todo -> blocked"),
    ]
    active = _record(inbox.active)
    handoff_records = inbox.handoff.authority()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    assert inbox.pilot.sql(activity_query) == activity
    assert inbox.pilot.sql("SELECT task_id, phase FROM native_jobs") == [
        (_TASK, "queued")
    ]
    board = inbox.pilot.snapshot()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    assert inbox.pilot.snapshot() == board

    inbox.pilot.sql("UPDATE native_jobs SET phase = 'starting'")
    assert inbox.success() == {"task_id": _TASK, "status": "starting"}
    inbox.pilot.sql(
        "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1"
    )
    board = inbox.pilot.snapshot()
    child = inbox.run_child()

    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "running"}
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]
    assert inbox.handoff.authority() == handoff_records
    assert _record(inbox.active) == active
    assert _record(inbox.approval) == operator_record


def test_second_approval_cannot_replace_in_flight_approval(inbox):
    inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    active = _record(inbox.active)
    second = inbox.stage_second()
    operator_record = _record(inbox.approval)
    board = inbox.pilot.snapshot()

    inbox.refusal()

    assert _record(inbox.active) == active
    assert _record(inbox.approval) == operator_record
    assert inbox.pilot.snapshot() == board
    assert not (inbox.handoff.root / second).exists()
    assert inbox.pilot.enrolls == [_TASK]


def test_ambiguous_enrollment_is_not_retried_or_unpinned(inbox):
    approval = inbox.stage()
    inbox.pilot.enrollment_failure = OSError(errno.EIO, "lost enrollment outcome")
    inbox.refusal()
    active = _record(inbox.active)
    assert active[1] == approval
    attempt = inbox.handoff.attempt.stat().st_ino
    board = inbox.pilot.snapshot()
    inbox.pilot.enrollment_failure = None

    inbox.refusal()

    assert _record(inbox.active) == active
    assert inbox.approval.read_bytes() == approval
    assert inbox.handoff.attempt.stat().st_ino == attempt
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert inbox.pilot.enrolls == [_TASK]


def test_only_verified_drained_package_releases_active_pin(inbox):
    inbox.stage()
    operator_record = _record(inbox.approval)
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    active = _record(inbox.active)
    workspace = inbox.handoff.attempt / "checkout"
    _git(workspace, "config", "user.name", "Packager")
    _git(workspace, "config", "user.email", "packager@example.invalid")
    (workspace / "README.md").write_text("packaged change\n", encoding="utf-8")
    _git(workspace, "commit", "-am", "Package build")
    head = _git(workspace, "rev-parse", "HEAD")
    bundle = workspace / ".git" / PACKAGE_BUNDLE_NAME
    _git(workspace, "bundle", "create", str(bundle), "HEAD^..HEAD")
    _private_json(
        inbox.handoff.attempt / "job" / "state" / "pipeline.json",
        {"incarnation": _INCARNATION, "number": 3, "phase": "package_ok"},
    )
    inbox.pilot.sql("UPDATE native_jobs SET phase = 'packaged', drained = 0")

    inbox.refusal()
    assert _record(inbox.active) == active

    inbox.pilot.sql("UPDATE native_jobs SET drained = 1")
    intact_bundle = bundle.read_bytes()
    bundle.write_bytes(intact_bundle.partition(b"\n\n")[0] + b"\n\n")
    inbox.refusal()
    assert _record(inbox.active) == active

    bundle.write_bytes(intact_bundle)
    board = inbox.pilot.snapshot()
    for _ in range(2):
        result = inbox.success()
        assert (result["task_id"], result["status"]) == (_TASK, "packaged")
        assert result["drained"] is True
        assert (result["commit"], result["base_sha"], result["bundle"]) == (
            head,
            inbox.pilot.base,
            str(bundle),
        )
        assert not inbox.active.exists()
        assert _record(inbox.approval) == operator_record
        assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]

    second = inbox.stage_second()
    inbox.pilot.attempt = inbox.handoff.root / second / "state" / "attempts" / second
    assert inbox.success() == {"task_id": second, "status": "enrolled"}
    assert inbox.active.read_bytes() == inbox.approval.read_bytes()
    assert inbox.pilot.enrolls == [_TASK, second]
