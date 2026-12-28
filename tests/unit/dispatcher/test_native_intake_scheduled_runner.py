"""Exercise the one-shot scheduler with disposable SQLite, inboxes and Git bundles."""

import errno
import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from checkout_handoff import Generation
from dispatcher import native_intake_queue as queue
from dispatcher import native_intake_scheduled_runner as scheduled
from dispatcher import native_lane as lane
from native_pipeline import _Pipeline, PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.native_intake_fixture_support import (
    _INCARNATION,
    _TASK,
    _private_json,
)
from tests.unit.dispatcher.native_intake_test_support import require_fcntl
from tests.unit.dispatcher.test_native_intake_handoff import _record, handoff as handoff
from tests.unit.dispatcher.test_native_intake_manual_consumer import _Inbox
from tests.unit.dispatcher.test_native_intake_runner import pilot as pilot
from tests.unit.native_test_support import _git


class _ScheduledInbox(_Inbox):
    def __init__(self, path, handoff, capsys):
        super().__init__(path, handoff, capsys)
        self.receipts = path.with_name("receipts")
        self.receipts.mkdir(mode=0o700)

    def argv(self, receipts=None):
        return [
            "--inbox",
            str(self.path),
            "--receipts",
            str(self.receipts if receipts is None else receipts),
        ]

    def run(self, receipts=None):
        code = scheduled.main(self.argv(receipts))
        return code, self.capsys.readouterr()

    def run_child(self, script=None):
        command = ["-m", scheduled.__name__] if script is None else ["-c", script]
        return subprocess.run(
            [sys.executable, *command, *self.argv()],
            cwd=Path(__file__).resolve().parents[3],
            env=dict(os.environ, GIT_ALLOW_PROTOCOL="file"),
            capture_output=True,
            text=True,
            timeout=8,
        )

    def receipt_for(self, approval):
        return self.receipts / f"{hashlib.sha256(approval).hexdigest()}.json"

    def package(self, *, drained=True):
        # Supply persisted packaging state, not a fake report or mock Git verifier.
        workspace = self.handoff.attempt / "checkout"
        _git(workspace, "config", "user.name", "Packager")
        _git(workspace, "config", "user.email", "packager@example.invalid")
        (workspace / "README.md").write_text("packaged change\n", encoding="utf-8")
        _git(workspace, "commit", "-am", "Package build")
        head = _git(workspace, "rev-parse", "HEAD")
        bundle = workspace / ".git" / PACKAGE_BUNDLE_NAME
        _git(workspace, "bundle", "create", str(bundle), "HEAD^..HEAD")
        _private_json(
            self.handoff.attempt / "job" / "state" / "pipeline.json",
            {"incarnation": _INCARNATION, "number": 3, "phase": "package_ok"},
        )
        self.pilot.sql(
            "UPDATE native_jobs SET phase = 'packaged', drained = ?", drained
        )
        return head, bundle

    def retire_package(self, monkeypatch):
        # The enrollment fixture has no live cgroup. Supply its drained broker
        # boundary but run the actual receipt finalization and retirement.
        workspace = self.handoff.attempt / "checkout"
        state = self.handoff.attempt / "job" / "state"
        cgroup = self.handoff.attempt / "cgroup"
        generation = Generation(str(workspace), _INCARNATION, 3, "test")

        def expect(incarnation, number):
            assert (incarnation, number) == (generation.incarnation, generation.number)
            return generation

        def require_quiescent(current):
            assert current == generation

        def ticket(checkout, saved_state, group, action, args, argv, *, lock):
            assert (checkout, saved_state, group) == tuple(
                map(str, (workspace, state, cgroup))
            )
            assert lock is not None and not argv
            with lane._state_dir(state) as fd:
                pipeline = _Pipeline(
                    SimpleNamespace(
                        ledger=None,
                        generation=generation,
                        state=SimpleNamespace(fd=fd),
                        expect=expect,
                        require_quiescent=require_quiescent,
                    )
                )
                if action == "status":
                    assert not args
                    phase = pipeline.status()
                else:
                    assert action == "finalize"
                    _, phase = pipeline.finalize(*args)
                return generation.incarnation, generation.number, phase

        db = self.pilot.db
        registry = self.path.parent.joinpath(*lane._pins._REGISTRY_PARTS)
        owner = lane._owner(db, _TASK, _INCARNATION)
        with (
            monkeypatch.context() as broker,
            closing(lane._connect(db)) as conn,
        ):
            broker.setattr(lane._pins, "_registry_path", lambda: registry)
            key, record = lane._registry_record(owner, (workspace, state, cgroup))
            with lane._pins._registry(create=True) as fd:
                lane._pins._check_owner(fd, record, name=key, reserve=True)
            with lane._state_dir(state) as fd:
                lane._pins._check_owner(fd, owner, reserve=True)
            broker.setattr(lane, "_ticket", ticket)
            assert lane._retire(conn, db, _TASK) == {
                "task_id": _TASK,
                "phase": "retired",
            }
        assert not self.pilot.sql("SELECT task_id FROM native_jobs")
        assert self.pilot.sql(
            "SELECT task_id, incarnation, phase, drained, broker_number, broker_phase "
            "FROM native_retired_jobs"
        ) == [(_TASK, _INCARNATION, "packaged", 1, 3, "packaged")]
        receipt = state / "pipeline.json"
        assert json.loads(receipt.read_bytes()) == {
            "incarnation": _INCARNATION,
            "number": 3,
            "phase": "finalized:packaged",
        }
        return receipt


@pytest.fixture
def inbox(tmp_path, handoff, capsys):
    return _ScheduledInbox(tmp_path / "inbox", handoff, capsys)


def test_idle_does_not_enroll_an_unapproved_task(inbox):
    board = inbox.pilot.snapshot()

    assert inbox.success() == {"status": "idle"}

    assert not list(inbox.path.iterdir())
    assert not list(inbox.receipts.iterdir())
    inbox.assert_no_work(board)


def test_restart_after_process_exit_preserves_durable_pin(inbox):
    approval = inbox.stage()
    operator_record = _record(inbox.approval)
    stalled_board = inbox.pilot.snapshot()
    # Exit the interpreter at the real handoff boundary, after the inbox pin
    # has been synced, without executing any host enrollment in this child.
    child = inbox.run_child(
        "import os, sys\n"
        "from dispatcher import native_intake_manual_consumer as manual\n"
        "from dispatcher import native_intake_scheduled_runner as scheduled\n"
        "manual.handoff.advance = lambda *a, **kw: os._exit(75)\n"
        "sys.exit(scheduled.main())\n"
    )

    assert (child.returncode, child.stdout) == (75, ""), child.stderr
    active = _record(inbox.active)
    assert active[1] == approval
    assert _record(inbox.approval) == operator_record
    assert inbox.pilot.snapshot() == stalled_board
    assert not list(inbox.handoff.root.iterdir())
    assert not list(inbox.receipts.iterdir())
    inbox.pilot.assert_no_attempt()

    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    assert _record(inbox.active) == active
    assert _record(inbox.approval) == operator_record
    assert inbox.pilot.enrolls == [_TASK]
    assert inbox.pilot.sql("SELECT task_id, phase FROM native_jobs") == [
        (_TASK, "queued")
    ]


def test_scheduled_recovers_queue_and_reports_one_verified_package(inbox, monkeypatch):
    approval = inbox.stage()
    operator_record = _record(inbox.approval)
    submit = queue._submit

    def lose_queue_response(*args, **kwargs):
        assert inbox.active.read_bytes() == approval
        assert inbox.active.stat().st_mode & 0o777 == 0o600
        submit(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted after queue registration")

    # The first call alone loses its reply after real queue registration.
    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", lose_queue_response)
        inbox.refusal()

    active = _record(inbox.active)
    authority = inbox.handoff.authority()
    activity_query = "SELECT id, action, details FROM task_activity ORDER BY id"
    activity = inbox.pilot.sql(activity_query)
    assert [event[1:] for event in activity] == [
        ("create", "Task created in todo"),
        ("status_change", "todo -> blocked"),
    ]
    assert inbox.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert inbox.pilot.enrolls == []
    assert not list(inbox.receipts.iterdir())

    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    attempt = inbox.handoff.attempt
    attempt_inode = attempt.stat().st_ino
    assert inbox.pilot.sql(activity_query) == activity
    assert inbox.pilot.sql("SELECT task_id, phase FROM native_jobs") == [
        (_TASK, "queued")
    ]
    assert _record(inbox.approval) == operator_record
    assert _record(inbox.active) == active
    assert inbox.handoff.authority() == authority
    assert not list(inbox.receipts.iterdir())

    # After fixture enrollment, a new interpreter inspects committed DB state;
    # none of the enrollment or public-target monkeypatches exist in the child.
    inbox.pilot.sql("UPDATE native_jobs SET phase = 'starting'")
    inbox.pilot.sql(
        "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1"
    )
    running_board = inbox.pilot.snapshot()
    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "running"}
    assert inbox.pilot.snapshot() == running_board
    assert _record(inbox.active) == active
    assert not list(inbox.receipts.iterdir())

    head, bundle = inbox.package(drained=False)
    inbox.refusal()
    assert _record(inbox.active) == active
    assert not list(inbox.receipts.iterdir())

    inbox.pilot.sql("UPDATE native_jobs SET drained = 1")
    intact_bundle = bundle.read_bytes()
    bundle.write_bytes(intact_bundle.partition(b"\n\n")[0] + b"\n\n")
    inbox.refusal()
    assert _record(inbox.active) == active
    assert not list(inbox.receipts.iterdir())

    bundle.write_bytes(intact_bundle)
    packaged_board = inbox.pilot.snapshot()
    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    assert (result["task_id"], result["status"]) == (_TASK, "packaged")
    assert result["drained"] is True
    assert (result["commit"], result["base_sha"], result["bundle"]) == (
        head,
        inbox.pilot.base,
        str(bundle),
    )
    assert not inbox.active.exists()
    receipt = inbox.receipt_for(approval)
    assert list(inbox.receipts.iterdir()) == [receipt]
    assert receipt.stat().st_mode & 0o777 == 0o600
    recorded = _record(receipt)
    assert json.loads(recorded[1]) == {
        "approval_sha256": receipt.stem,
        "nomination_sha256": inbox.handoff.digest,
        "task_id": _TASK,
        "base_sha": inbox.pilot.base,
        "commit": head,
    }

    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "already-recorded"}
    assert _record(receipt) == recorded
    assert not inbox.active.exists()
    assert _record(inbox.approval) == operator_record
    assert inbox.handoff.authority() == authority
    assert inbox.pilot.snapshot() == packaged_board
    assert inbox.pilot.enrolls == [_TASK]
    assert list(attempt.parent.iterdir()) == [attempt]
    assert attempt.stat().st_ino == attempt_inode


def test_shared_inbox_lock_yields_busy_without_advancing(inbox):
    fcntl = require_fcntl()
    inbox.stage()
    operator_record = _record(inbox.approval)
    board = inbox.pilot.snapshot()
    fd = os.open(inbox.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = inbox.run_child()
    finally:
        os.close(fd)

    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"status": "busy"}
    assert _record(inbox.approval) == operator_record
    assert not list(inbox.receipts.iterdir())
    inbox.assert_no_work(board)


@pytest.mark.parametrize("change", ["envelope-bytes", "second-task", "nomination"])
def test_changed_offer_cannot_advance_or_replace_active_pin(inbox, change):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    active = _record(inbox.active)
    authority = inbox.handoff.authority()
    second = None
    if change == "envelope-bytes":
        inbox.stage(approval + b"\n")
    elif change == "second-task":
        second = inbox.stage_second()
    else:
        inbox.pilot.nomination.write_bytes(inbox.handoff.content + b"\n")
    operator_record = _record(inbox.approval)
    board = inbox.pilot.snapshot()

    inbox.refusal()

    assert _record(inbox.active) == active
    assert _record(inbox.approval) == operator_record
    assert inbox.handoff.authority() == authority
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]
    assert not list(inbox.receipts.iterdir())
    if second is not None:
        assert not (inbox.handoff.root / second).exists()


def test_stale_base_refuses_without_enrollment_or_receipt(inbox):
    inbox.pilot.public_base = "b" * 40
    approval = inbox.stage()
    operator_record = _record(inbox.approval)
    board = inbox.pilot.snapshot()

    inbox.refusal()

    assert inbox.active.read_bytes() == approval
    assert _record(inbox.approval) == operator_record
    assert inbox.pilot.snapshot() == board
    assert not inbox.handoff.attempt.exists()
    assert not list(inbox.receipts.iterdir())
    inbox.pilot.assert_no_attempt()


def test_ambiguous_enrollment_outcome_is_not_retried(inbox):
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
    assert inbox.handoff.attempt.stat().st_ino == attempt
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert inbox.pilot.enrolls == [_TASK]
    assert not list(inbox.receipts.iterdir())


@pytest.mark.parametrize(
    "unsafe",
    [
        "missing",
        "non-private",
        "symlink",
        "inbox",
        "inside-state",
        "inside-seed",
        "contains-nomination",
    ],
)
def test_receipt_directory_must_be_preexisting_private_and_disjoint(inbox, unsafe):
    receipts = inbox.receipts
    if unsafe == "missing":
        receipts.rmdir()
    elif unsafe == "non-private":
        receipts.chmod(0o750)
    elif unsafe == "symlink":
        receipts = receipts.with_name("receipt-link")
        receipts.symlink_to(inbox.receipts, target_is_directory=True)
    elif unsafe == "inbox":
        receipts = inbox.path
    elif unsafe == "inside-state":
        receipts = inbox.handoff.root / "receipts"
        receipts.mkdir(mode=0o700)
    elif unsafe == "inside-seed":
        receipts = inbox.pilot.seed / "receipts"
        receipts.mkdir(mode=0o700)
    else:
        nomination = receipts / "nomination.json"
        inbox.pilot.nomination.rename(nomination)
        inbox.envelope["nomination"] = str(nomination)
    inbox.stage()
    board = inbox.pilot.snapshot()

    inbox.refusal(receipts)

    assert inbox.pilot.snapshot() == board
    assert not inbox.active.exists()
    assert not inbox.handoff.slot.exists()
    inbox.pilot.assert_no_attempt()
    if unsafe == "missing":
        assert not receipts.exists()


@pytest.mark.parametrize(
    "invalid",
    [
        "malformed",
        "mode",
        "envelope",
        "nomination",
        "task",
        "base",
        "active-bundle",
        "active-commit",
        "active-missing-attempt",
        "active-held",
        "original-nomination",
    ],
)
def test_receipt_must_match_exact_approval_and_cannot_override_active_pin(
    inbox, invalid
):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    _, bundle = inbox.package()
    assert inbox.success()["status"] == "packaged"
    receipt = inbox.receipt_for(approval)
    if invalid.startswith("active-"):
        inbox.active.touch(mode=0o600)
        inbox.active.write_bytes(approval)
    if invalid == "malformed":
        receipt.write_bytes(b"{")
    elif invalid == "mode":
        receipt.chmod(0o640)
    elif invalid == "active-bundle":
        bundle.write_bytes(bundle.read_bytes().partition(b"\n\n")[0] + b"\n\n")
    elif invalid == "active-missing-attempt":
        inbox.handoff.attempt.rename(inbox.path.parent / "moved-attempt")
    elif invalid == "active-held":
        inbox.pilot.sql("UPDATE native_jobs SET phase = 'held', drained = 0")
    elif invalid == "original-nomination":
        inbox.pilot.nomination.write_bytes(inbox.handoff.content + b"\n")
    else:
        field, value = {
            "envelope": ("approval_sha256", "f" * 64),
            "nomination": ("nomination_sha256", "f" * 64),
            "task": ("task_id", "another-task"),
            "base": ("base_sha", "f" * 40),
            "active-commit": ("commit", "f" * 40),
        }[invalid]
        record = json.loads(receipt.read_bytes())
        record[field] = value
        receipt.write_text(json.dumps(record), encoding="utf-8")
    preserved_receipt = _record(receipt)
    board = inbox.pilot.snapshot()
    before = _record(inbox.active) if inbox.active.exists() else None

    inbox.refusal()

    assert _record(receipt) == preserved_receipt
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]
    if before is None:
        assert not inbox.active.exists()
    else:
        assert _record(inbox.active) == before
    if invalid == "active-missing-attempt":
        assert not inbox.handoff.attempt.exists()


@pytest.mark.parametrize("recorded", [False, True], ids=["new-receipt", "recovery"])
def test_scheduled_requires_payload_to_supply_advertised_head(inbox, recorded):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    head, bundle = inbox.package()
    intact = bundle.read_bytes()
    receipt = inbox.receipt_for(approval)
    previous = None
    if recorded:
        assert inbox.success()["commit"] == head
        # Reproduce a receipt synced before active.json was removed.
        inbox.active.touch(mode=0o600)
        inbox.active.write_bytes(approval)
        previous = _record(receipt)
    active = _record(inbox.active)
    board = inbox.pilot.snapshot()

    # Both bundles have the same prerequisite. Keep the original advertised
    # HEAD and substitute a complete, Git-generated pack for a sibling commit.
    sibling = inbox.path.parent / "sibling"
    _git(sibling.parent, "clone", "--no-local", str(inbox.pilot.seed), str(sibling))
    (sibling / "README.md").write_text("another change\n", encoding="utf-8")
    _git(
        sibling,
        "-c",
        "user.name=Packager",
        "-c",
        "user.email=packager@example.invalid",
        "commit",
        "-am",
        "Sibling build",
    )
    other = sibling / ".git" / PACKAGE_BUNDLE_NAME
    _git(sibling, "bundle", "create", str(other), "HEAD^..HEAD")
    header, separator, _ = intact.partition(b"\n\n")
    wrong_payload = other.read_bytes().partition(b"\n\n")[2]
    bundle.write_bytes(header + separator + wrong_payload)
    # Header verification alone still passes, and checkout HEAD still exists.
    _git(sibling, "bundle", "verify", str(bundle))

    inbox.refusal()

    assert _record(inbox.active) == active
    assert inbox.pilot.snapshot() == board
    if recorded:
        assert _record(receipt) == previous
    else:
        assert not list(inbox.receipts.iterdir())

    bundle.write_bytes(intact)
    result = inbox.success()
    if recorded:
        assert result == {"task_id": _TASK, "status": "already-recorded"}
        assert _record(receipt) == previous
    else:
        assert (result["status"], result["commit"]) == ("packaged", head)
        assert json.loads(receipt.read_bytes())["commit"] == head
    assert not inbox.active.exists()


def test_exit_before_receipt_write_leaves_pin_and_only_same_offer_can_complete(inbox):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    inbox.package()
    board = inbox.pilot.snapshot()
    receipt = inbox.receipt_for(approval)
    active = _record(inbox.active)

    child = inbox.run_child(
        "import os, sys\n"
        "from dispatcher import native_intake_scheduled_runner as scheduled\n"
        "pin = scheduled.handoff._pin_approval\n"
        "def exit_before_receipt(*args, **kwargs):\n"
        f"    if kwargs.get('filename') == {receipt.name!r}:\n"
        "        os._exit(77)\n"
        "    return pin(*args, **kwargs)\n"
        "scheduled.handoff._pin_approval = exit_before_receipt\n"
        "sys.exit(scheduled.main())\n"
    )

    assert (child.returncode, child.stdout) == (77, ""), child.stderr
    assert _record(inbox.active) == active
    assert not list(inbox.receipts.iterdir())
    assert inbox.pilot.snapshot() == board

    inbox.stage(approval + b"\n")
    inbox.refusal()
    assert _record(inbox.active) == active
    assert not list(inbox.receipts.iterdir())
    inbox.stage(approval)

    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout)["status"] == "packaged"
    assert not inbox.active.exists()
    assert list(inbox.receipts.iterdir()) == [receipt]
    assert inbox.success() == {"task_id": _TASK, "status": "already-recorded"}
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]


@pytest.mark.parametrize("retire", [False, True], ids=["active-job", "retired-job"])
def test_exit_after_receipt_sync_recovers_with_pin_and_exact_package(
    inbox, monkeypatch, retire
):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    inbox.package()
    board = inbox.pilot.snapshot()
    receipt = inbox.receipt_for(approval)
    active = _record(inbox.active)

    child = inbox.run_child(
        "import os, sys\n"
        "from dispatcher import native_intake_scheduled_runner as scheduled\n"
        f"receipt_dir = os.stat({str(inbox.receipts)!r})\n"
        f"receipt = {str(receipt)!r}\n"
        "sync, remove = os.fsync, os.unlink\n"
        "synced = False\n"
        "def fsync(fd):\n"
        "    global synced\n"
        "    sync(fd)\n"
        "    if os.path.samestat(os.fstat(fd), receipt_dir):\n"
        "        synced = os.path.exists(receipt)\n"
        "def unlink(path, *args, **kwargs):\n"
        "    if path == 'active.json':\n"
        "        assert synced, 'receipt directory not synced before unlink'\n"
        "        os._exit(78)\n"
        "    return remove(path, *args, **kwargs)\n"
        "os.fsync, os.unlink = fsync, unlink\n"
        "sys.exit(scheduled.main())\n"
    )

    assert (child.returncode, child.stdout) == (78, ""), child.stderr
    assert _record(inbox.active) == active
    recorded = _record(receipt)
    assert inbox.pilot.snapshot() == board
    if retire:
        inbox.retire_package(monkeypatch)
        board = inbox.pilot.snapshot()

    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "already-recorded"}
    assert not inbox.active.exists()
    assert _record(receipt) == recorded
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]


def test_finalized_package_receipt_cannot_complete_an_active_job(inbox):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    inbox.package()
    receipt = inbox.handoff.attempt / "job" / "state" / "pipeline.json"
    record = json.loads(receipt.read_bytes())
    record["phase"] = "finalized:packaged"
    _private_json(receipt, record)
    active, board = _record(inbox.active), inbox.pilot.snapshot()

    inbox.refusal()

    assert _record(inbox.active) == active
    assert not inbox.receipt_for(approval).exists()
    assert inbox.pilot.snapshot() == board


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(None, id="intact"),
        pytest.param(("phase", "package_ok"), id="unfinalized"),
        pytest.param(("phase", "finalized:incomplete"), id="wrong-phase"),
        pytest.param(("incarnation", "a" * 32), id="wrong-incarnation"),
        pytest.param(("number", 2), id="wrong-generation"),
        pytest.param("payload", id="missing-payload"),
    ],
)
def test_retired_job_needs_exact_finalized_receipt_and_artifact(
    inbox, monkeypatch, change
):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    head, bundle = inbox.package()
    receipt = inbox.retire_package(monkeypatch)
    active, board = _record(inbox.active), inbox.pilot.snapshot()
    completion = inbox.receipt_for(approval)

    if change is None:
        result = inbox.success()
        assert (result["status"], result["commit"]) == ("packaged", head)
        assert not inbox.active.exists()
        assert json.loads(completion.read_bytes())["commit"] == head
    else:
        if change == "payload":
            bundle.write_bytes(bundle.read_bytes().partition(b"\n\n")[0] + b"\n\n")
        else:
            field, value = change
            record = json.loads(receipt.read_bytes())
            record[field] = value
            _private_json(receipt, record)
        inbox.refusal()
        assert _record(inbox.active) == active
        assert not completion.exists()

    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]


def test_lost_package_output_does_not_repeat_completion(inbox):
    approval = inbox.stage()
    assert inbox.success() == {"task_id": _TASK, "status": "enrolled"}
    inbox.package()
    board = inbox.pilot.snapshot()
    receipt = inbox.receipt_for(approval)

    # Replace only the stdout write: real verification and receipt persistence
    # have already returned when the child exits without reporting the package.
    child = inbox.run_child(
        "import json, os, sys\n"
        "from dispatcher import native_intake_scheduled_runner as scheduled\n"
        "def lose_stdout(message, **kwargs):\n"
        "    if kwargs.get('file') is None:\n"
        "        assert json.loads(message)['status'] == 'packaged'\n"
        "        os._exit(76)\n"
        "    print(message, **kwargs)\n"
        "scheduled.print = lose_stdout\n"
        "sys.exit(scheduled.main())\n"
    )
    assert (child.returncode, child.stdout) == (76, ""), child.stderr
    assert not inbox.active.exists()
    recorded = _record(receipt)
    child = inbox.run_child()
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "already-recorded"}
    assert _record(receipt) == recorded
    assert inbox.pilot.snapshot() == board
    assert inbox.pilot.enrolls == [_TASK]
