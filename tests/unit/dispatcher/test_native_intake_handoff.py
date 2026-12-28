"""Exercise the approval boundary using the real runner, queue and consumer."""

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dispatcher import native_intake_queue as queue
from dispatcher import native_intake_runner as runner
from dispatcher.native_intake_handoff import advance
from dispatcher.native_lane import LaneRefused
from tests.unit.dispatcher.native_intake_fixture_support import _TASK
from tests.unit.dispatcher.test_native_intake_runner import pilot as pilot


class _Handoff:
    def __init__(self, root, pilot):
        self.pilot = pilot
        self.root = root
        self.slot = root / _TASK
        self.state = self.slot / "state"
        self.approval = self.slot / "approval.json"
        self.intent = self.state / "intent.json"
        self.pending = self.state / "queue"
        self.saved = self.pending / f"{_TASK}.json"
        self.attempt = self.state / "attempts" / _TASK
        self.content = pilot.nomination.read_bytes()
        self.digest = hashlib.sha256(self.content).hexdigest()
        pilot.attempt = self.attempt

    def deliver(self, *, nomination=None, digest=None):
        return advance(
            self.pilot.db,
            self.pilot.profiles,
            self.pilot.seed,
            self.pilot.nomination if nomination is None else nomination,
            self.root,
            self.digest if digest is None else digest,
        )

    def alternate_nomination(self, content):
        alternate = self.root.parent / "replayed-nomination.json"
        alternate.touch(mode=0o600)
        alternate.write_bytes(content)
        return alternate

    def authority(self):
        return tuple(_record(path) for path in (self.approval, self.intent, self.saved))


@pytest.fixture
def handoff(tmp_path, pilot):
    root = tmp_path / "handoffs"
    root.mkdir(mode=0o700)
    return _Handoff(root, pilot)


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def _record(path):
    return _identity(path), path.read_bytes()


def _interrupt_queue(case, monkeypatch, *, registered):
    submit = queue._submit

    def interrupt(*args, **kwargs):
        if registered:
            submit(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted at queue registration")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt)
        with pytest.raises(OSError, match="interrupted at queue registration"):
            case.deliver()

    assert case.saved.exists() is registered
    assert not list(case.attempt.parent.iterdir())
    assert case.pilot.enrolls == []
    assert case.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert case.pilot.sql("SELECT status, assignee FROM tasks WHERE id = ?", _TASK) == [
        ("blocked", "human"),
    ]


@pytest.mark.parametrize("existing_slot", [False, True], ids=["fresh", "operator-slot"])
def test_duplicate_handoffs_inspect_one_enrollment(handoff, monkeypatch, existing_slot):
    case = handoff
    if existing_slot:
        for directory in (case.slot, case.state, case.pending, case.attempt.parent):
            directory.mkdir(mode=0o700)
        case.approval.touch(mode=0o600)
        case.approval.write_bytes(case.content)
        approved = _record(case.approval)
        evidence = case.slot / "evidence"
        evidence.mkdir(mode=0o700)
        note = evidence / "operator-note"
        note.write_text("retained operator evidence\n", encoding="utf-8")
        recorded_note = _record(note)

    assert case.deliver() == {"task_id": _TASK, "status": "enrolled"}
    assert case.approval.read_bytes() == case.content
    if existing_slot:
        assert _record(case.approval) == approved
        assert _record(note) == recorded_note

    authority, attempt = case.authority(), _identity(case.attempt)

    def unexpected_target(*args):
        pytest.fail("inspecting an existing enrollment must not consult the target")

    monkeypatch.setattr(runner, "target_head", unexpected_target)
    board = case.pilot.snapshot()
    assert case.deliver() == {"task_id": _TASK, "status": "enrolled"}
    assert case.pilot.snapshot() == board

    case.pilot.sql("UPDATE native_jobs SET phase = 'starting'")
    case.pilot.sql(
        "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1"
    )
    board = case.pilot.snapshot()
    restart = subprocess.run(
        [
            sys.executable,
            "-m",
            "dispatcher.native_intake_handoff",
            "--db",
            str(case.pilot.db),
            "--profiles",
            str(case.pilot.profiles),
            "--seed",
            str(case.pilot.seed),
            "--nomination",
            str(case.pilot.nomination),
            "--state-root",
            str(case.root),
            "--approval-sha256",
            case.digest,
        ],
        cwd=Path(__file__).resolve().parents[3],
        env=dict(os.environ, GIT_ALLOW_PROTOCOL="file"),
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert restart.returncode == 0, restart.stderr
    assert json.loads(restart.stdout) == {"task_id": _TASK, "status": "running"}
    assert case.pilot.snapshot() == board
    assert case.authority() == authority
    assert _identity(case.attempt) == attempt
    assert case.pilot.enrolls == [_TASK]
    assert list(case.root.iterdir()) == [case.slot]
    assert list(case.attempt.parent.iterdir()) == [case.attempt]


@pytest.mark.parametrize(
    "registered", [False, True], ids=["before-queue", "after-queue"]
)
def test_restart_uses_exact_approval_and_recovers_queue_registration(
    handoff, monkeypatch, registered
):
    case = handoff
    _interrupt_queue(case, monkeypatch, registered=registered)
    approved, intent = _record(case.approval), _record(case.intent)
    saved = _record(case.saved) if registered else None
    activity_query = "SELECT id, action, details FROM task_activity ORDER BY id"
    activity = case.pilot.sql(activity_query)
    assert [event[1:] for event in activity] == [
        ("create", "Task created in todo"),
        ("status_change", "todo -> blocked"),
    ]
    assert approved[1] == case.content
    request = {
        "version": 1,
        **json.loads(case.content),
        "db": [str(case.pilot.db), *_identity(case.pilot.db)],
    }
    assert json.loads(intent[1])["request"] == request

    # A new invocation need not see the same inbox pathname/inode.
    alternate = case.alternate_nomination(case.content)
    case.pilot.nomination.unlink()
    assert case.deliver(nomination=alternate) == {
        "task_id": _TASK,
        "status": "enrolled",
    }

    assert (_record(case.approval), _record(case.intent)) == (approved, intent)
    current = _record(case.saved)
    assert json.loads(current[1]) == request
    if saved is not None:
        assert current == saved
    assert case.pilot.sql(activity_query) == activity
    assert case.pilot.enrolls == [_TASK]
    assert case.pilot.sql("SELECT task_id, phase FROM native_jobs") == [
        (_TASK, "queued")
    ]


def test_different_valid_approval_for_same_task_cannot_retry(handoff, monkeypatch):
    case = handoff
    _interrupt_queue(case, monkeypatch, registered=True)
    board, authority = case.pilot.snapshot(), case.authority()
    reencoded = case.content + b"\n"  # Same nomination, different approved bytes.
    alternate = case.alternate_nomination(reencoded)

    with pytest.raises(LaneRefused, match="different approved nomination"):
        case.deliver(nomination=alternate, digest=hashlib.sha256(reencoded).hexdigest())

    assert case.pilot.snapshot() == board
    assert case.authority() == authority
    assert list(case.root.iterdir()) == [case.slot]
    assert not list(case.attempt.parent.iterdir())
    assert case.pilot.enrolls == []


@pytest.mark.parametrize("nested", [False, True], ids=["alias", "under-alias"])
def test_seed_directory_alias_is_refused_before_creating_state(
    handoff, monkeypatch, nested
):
    alias = handoff.root.parent if nested else handoff.root
    seed_info = handoff.pilot.seed.stat()
    stat_path = Path.stat

    def stat_with_alias(path, *args, **kwargs):
        if path == alias:
            return seed_info
        return stat_path(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat_with_alias)
        with pytest.raises(LaneRefused, match="state root must be outside the seed"):
            handoff.deliver()

    assert not list(handoff.root.iterdir())


def test_wrong_approval_creates_no_slot_or_board_write(handoff):
    case = handoff
    board = case.pilot.snapshot()
    digest = hashlib.sha256(case.content + b"\n").hexdigest()

    with pytest.raises(LaneRefused, match="separately approved digest"):
        case.deliver(digest=digest)

    assert not list(case.root.iterdir())
    assert case.pilot.snapshot() == board
    assert case.pilot.enrolls == []


def test_board_automerge_refuses_hold_and_enrollment(handoff):
    case = handoff
    case.pilot.sql("UPDATE boards SET automerge = 1 WHERE slug = 'test'")
    board = case.pilot.snapshot()

    with pytest.raises(LaneRefused, match="board auto-merge must be off"):
        case.deliver()

    assert case.pilot.snapshot() == board
    assert not list(case.pending.iterdir())
    assert not list(case.attempt.parent.iterdir())
    assert case.pilot.enrolls == []


def test_dead_attempt_refuses_another_enrollment(handoff):
    case = handoff
    case.pilot.enrollment_failure = OSError(errno.EIO, "lost enrollment outcome")
    with pytest.raises(LaneRefused, match="reservation retained"):
        case.deliver()

    board, authority = case.pilot.snapshot(), case.authority()
    attempt = _identity(case.attempt)
    assert not list(case.attempt.iterdir())
    assert case.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert case.pilot.enrolls == [_TASK]
    case.pilot.enrollment_failure = None

    with pytest.raises(LaneRefused, match="ambiguous attempt has no enrollment"):
        case.deliver()

    assert case.pilot.snapshot() == board
    assert case.authority() == authority
    assert _identity(case.attempt) == attempt
    assert not list(case.attempt.iterdir())
    assert list(case.attempt.parent.iterdir()) == [case.attempt]
    assert case.pilot.enrolls == [_TASK]


@pytest.mark.parametrize("directory", ["state", "queue", "attempts"])
def test_missing_approved_state_is_not_recreated(handoff, monkeypatch, directory):
    case = handoff
    _interrupt_queue(case, monkeypatch, registered=True)
    missing = case.state if directory == "state" else case.state / directory
    moved = case.root.parent / "moved-state"
    missing.rename(moved)
    identity = _identity(moved)
    board, approval = case.pilot.snapshot(), _record(case.approval)

    with pytest.raises((LaneRefused, FileNotFoundError)):
        case.deliver()

    assert not missing.exists()
    assert _identity(moved) == identity
    assert case.pilot.snapshot() == board
    assert _record(case.approval) == approval
    assert case.pilot.enrolls == []


@pytest.mark.parametrize(
    "failure", ["invalid-json", "duplicate-key", "invalid-creation"]
)
def test_malformed_approved_nomination_refuses_before_slot(handoff, failure):
    case = handoff
    board = case.pilot.snapshot()
    if failure == "invalid-json":
        content = case.content[:-1]
    elif failure == "duplicate-key":
        content = b'{"task_id":"' + _TASK.encode() + b'", ' + case.content[1:]
    else:
        data = json.loads(case.content)
        data["task_creation"]["event_id"] = True
        content = json.dumps(data).encode()
    alternate = case.alternate_nomination(content)

    with pytest.raises((LaneRefused, ValueError)):
        case.deliver(nomination=alternate, digest=hashlib.sha256(content).hexdigest())

    assert not list(case.root.iterdir())
    assert case.pilot.snapshot() == board
    assert case.pilot.enrolls == []
