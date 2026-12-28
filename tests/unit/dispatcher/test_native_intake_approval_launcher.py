"""Exercise the approval-event entry point with disposable SQLite and Git state."""

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dispatcher import native_intake_approval_launcher as launcher
from dispatcher import native_intake_consumer as consumer
from dispatcher import native_intake_queue as queue
from dispatcher import native_intake_runner as runner
from tests.unit.dispatcher.native_intake_test_support import require_fcntl
from tests.unit.dispatcher.test_native_intake_handoff import _record, handoff as handoff
from tests.unit.dispatcher.test_native_intake_runner import _TASK, pilot as pilot
from tests.unit.dispatcher.test_native_intake_scheduled_runner import _ScheduledInbox
from tests.unit.test_native_pipeline import _git


def _write_private(path, content):
    path.touch(mode=0o600, exist_ok=True)
    path.write_bytes(content)


class _ApprovalEvent(_ScheduledInbox):
    def __init__(self, path, handoff, capsys):
        super().__init__(path, handoff, capsys)
        self.source = path.with_name("operator-approval.json")
        self.content = (json.dumps(self.envelope, indent=2) + "\n").encode()
        _write_private(self.source, self.content)
        self.digest = hashlib.sha256(self.content).hexdigest()
        self.receipt = self.receipt_for(self.content)
        self.archive = self.receipt.with_suffix(".approval")

    def launcher_argv(self, *, digest=None, seconds=1):
        return [
            "--approval",
            str(self.source),
            "--approval-sha256",
            self.digest if digest is None else digest,
            *super().argv(),
            "--wait-seconds",
            str(seconds),
        ]

    def refuse(self, **kwargs):
        assert launcher.main(self.launcher_argv(**kwargs)) != 0
        output = self.capsys.readouterr()
        assert not output.out
        assert output.err.strip()
        return output.err

    def run_child(self, script=None, **kwargs):
        command = ["-m", launcher.__name__] if script is None else ["-c", script]
        return subprocess.run(
            [sys.executable, *command, *self.launcher_argv(**kwargs)],
            cwd=Path(__file__).resolve().parents[3],
            env=dict(os.environ, GIT_ALLOW_PROTOCOL="file"),
            capture_output=True,
            text=True,
            timeout=8,
        )

    def observe(self, script=None):
        child = self.run_child(script)
        assert child.returncode == 0, child.stderr
        return json.loads(child.stdout)


@pytest.fixture
def event(tmp_path, handoff, capsys, monkeypatch):
    def target_head(git_url, branch, *, timeout=None):
        return handoff.pilot.target_head(git_url, branch)

    monkeypatch.setattr(runner, "target_head", target_head)
    return _ApprovalEvent(tmp_path / "inbox", handoff, capsys)


@pytest.mark.parametrize("change", ["inner-digest", "envelope-bytes", "nomination"])
def test_event_requires_both_exact_digests_without_enrolling(event, change):
    digest = event.digest
    if change == "inner-digest":
        digest = event.handoff.digest
    elif change == "envelope-bytes":
        # The same parsed envelope is not the exact approved byte sequence.
        _write_private(event.source, event.content + b"\n")
    else:
        event.pilot.nomination.write_bytes(event.handoff.content + b"\n")
    source = _record(event.source)
    board = event.pilot.snapshot()

    diagnostic = event.refuse(digest=digest).lower()
    if change == "nomination":
        assert (
            "nomination bytes do not match the separately approved digest" in diagnostic
        )
    else:
        assert "approval input bytes do not match --approval-sha256" in diagnostic

    assert _record(event.source) == source
    assert not list(event.receipts.iterdir())
    assert event.pilot.snapshot() == board
    assert not list(event.handoff.root.iterdir())
    event.pilot.assert_no_attempt()
    if change != "nomination":
        assert not list(event.path.iterdir())


@pytest.mark.parametrize(
    "conflict", ["second-task", "mismatched-pin", "orphaned-pin", "foreign-archive"]
)
def test_event_cannot_replace_other_staged_or_pinned_authority(event, conflict):
    if conflict == "second-task":
        event.stage_second()
    elif conflict == "mismatched-pin":
        event.stage(event.content)
        _write_private(event.active, event.content + b"\n")
    elif conflict == "orphaned-pin":
        _write_private(event.active, event.content)
    else:
        _write_private(event.archive, event.content + b"\n")
    source = _record(event.source)
    board = event.pilot.snapshot()
    preserved = {entry: _record(entry) for entry in event.path.iterdir()}
    receipts = {entry: _record(entry) for entry in event.receipts.iterdir()}

    event.refuse()

    assert {entry: _record(entry) for entry in event.path.iterdir()} == preserved
    assert {entry: _record(entry) for entry in event.receipts.iterdir()} == receipts
    assert _record(event.source) == source
    assert event.pilot.snapshot() == board
    assert not list(event.handoff.root.iterdir())
    event.pilot.assert_no_attempt()


@pytest.mark.parametrize(
    "unsafe",
    ["hardlink", "symlink", "source-in-inbox", "source-in-receipts", "receipts-mode"],
)
def test_unsafe_source_or_receipts_leave_all_files_untouched(event, unsafe):
    if unsafe == "hardlink":
        os.link(event.source, event.source.with_name("approval-link.json"))
    elif unsafe == "symlink":
        alias = event.source.with_name("approval-link.json")
        alias.symlink_to(event.source)
        event.source = alias
    elif unsafe in {"source-in-inbox", "source-in-receipts"}:
        directory = event.path if unsafe == "source-in-inbox" else event.receipts
        event.source = event.source.rename(directory / event.source.name)
    else:
        event.receipts.chmod(0o750)
    board = event.pilot.snapshot()
    directories = (event.path, event.receipts)
    entries = [set(directory.iterdir()) for directory in directories]
    source = _record(event.source)

    event.refuse()

    assert [set(directory.iterdir()) for directory in directories] == entries
    assert _record(event.source) == source
    event.assert_no_work(board)


@pytest.mark.parametrize("seconds", [0, 301])
def test_invalid_wait_never_stages_an_offer(event, seconds):
    board = event.pilot.snapshot()

    child = event.run_child(seconds=seconds)
    assert child.returncode != 0
    assert not child.stdout
    assert child.stderr.strip()

    assert not list(event.path.iterdir())
    assert not list(event.receipts.iterdir())
    event.assert_no_work(board)


def test_busy_event_cannot_stage_in_someone_elses_locked_inbox(event):
    fcntl = require_fcntl()
    board = event.pilot.snapshot()
    source = _record(event.source)
    fd = os.open(event.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert event.observe() == {"status": "busy"}
    finally:
        os.close(fd)

    assert not list(event.path.iterdir())
    assert not list(event.receipts.iterdir())
    assert _record(event.source) == source
    event.assert_no_work(board)


def test_registered_offer_refuses_pending_queue_contention_without_enrolling(
    event, monkeypatch
):
    fcntl = require_fcntl()
    submit = queue._submit

    def interrupt_after_registration(*args, **kwargs):
        submit(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted after queue registration")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt_after_registration)
        assert "interrupted after queue registration" in event.refuse()

    board = event.pilot.snapshot()
    staged, active = _record(event.approval), _record(event.active)
    authority = event.handoff.authority()
    fd = os.open(event.handoff.pending, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = event.run_child()
    finally:
        os.close(fd)

    assert child.returncode != 0
    assert not child.stdout
    assert "queue" in child.stderr.lower()
    assert (_record(event.approval), _record(event.active)) == (staged, active)
    assert event.handoff.authority() == authority
    assert event.pilot.snapshot() == board
    assert event.pilot.enrolls == []
    assert not event.handoff.attempt.exists()
    assert not list(event.receipts.iterdir())


@pytest.mark.parametrize("stop", ["deadline", "source-changed"])
def test_observation_holds_lock_and_preserves_offer_when_stopped(
    event, monkeypatch, stop
):
    clock = 0.0
    snapshots = None
    packaged_board = None
    source = _record(event.source)

    def sleep(seconds):
        nonlocal clock, snapshots, packaged_board
        assert 0 < seconds <= 2
        if snapshots is None:
            snapshots = _record(event.approval), _record(event.active)
            assert snapshots[0][1] == snapshots[1][1] == event.content
            if stop == "deadline":
                board = event.pilot.snapshot()
                assert event.observe() == {"status": "busy"}
                assert event.pilot.snapshot() == board
                assert (_record(event.approval), _record(event.active)) == snapshots
                assert not event.receipt.exists()
        clock += seconds
        if stop == "source-changed" or clock >= 3:
            # A valid package is now available but the launcher must not
            # consume the offer after the deadline or with changed authority.
            assert packaged_board is None
            event.package()
            packaged_board = event.pilot.snapshot()
            if stop == "source-changed":
                event.source.write_bytes(event.content + b"\n")
            else:
                clock += 0.125

    monkeypatch.setattr(launcher, "monotonic", lambda: clock)
    monkeypatch.setattr(launcher, "sleep", sleep)

    diagnostic = event.refuse(seconds=3).lower()
    if stop == "deadline":
        assert "deadline" in diagnostic or "timed out" in diagnostic
    else:
        assert "changed" in diagnostic or "digest" in diagnostic
        source = source[0], event.content + b"\n"

    assert snapshots is not None and packaged_board is not None
    assert event.pilot.snapshot() == packaged_board
    assert (_record(event.approval), _record(event.active)) == snapshots
    assert _record(event.source) == source
    assert not list(event.receipts.iterdir())
    assert event.pilot.enrolls == [_TASK]


@pytest.mark.parametrize("expire_at", ["target", "seed"])
def test_expired_read_only_probe_budget_cannot_enroll(event, monkeypatch, expire_at):
    clock = 0.0
    probes = []
    board = event.pilot.snapshot()

    def target_head(git_url, branch, *, timeout):
        nonlocal clock
        probes.append(("target", timeout))
        clock = 1.125 if expire_at == "target" else 0.25
        return event.pilot.target_head(git_url, branch)

    def seed_probe(seed, profile, *, remaining):
        nonlocal clock
        probes.append(("seed", remaining()))
        clock = 1.125

    monkeypatch.setattr(launcher, "monotonic", lambda: clock)
    monkeypatch.setattr(runner, "target_head", target_head)
    monkeypatch.setattr(runner.seed_check, "_probe", seed_probe)

    assert "timed out" in event.refuse().lower()

    expected = [("target", 1.0)]
    if expire_at == "seed":
        expected.append(("seed", 0.75))
    assert probes == expected
    assert event.approval.read_bytes() == event.active.read_bytes() == event.content
    assert not list(event.receipts.iterdir())
    assert event.pilot.snapshot() == board
    assert not event.handoff.attempt.exists()
    assert not event.handoff.intent.exists()
    assert event.pilot.enrolls == []


@pytest.mark.parametrize("timeout_at", ["observer-checkpoint", "git-subprocess"])
def test_clone_timeout_retains_reservation(event, monkeypatch, timeout_at):
    clock = 0.0
    clone, open_process = consumer._clone, subprocess.Popen
    collect = consumer._git_output
    attempt = event.handoff.attempt
    checkout = attempt / "checkout"
    clone_calls = 0
    reserved = offer = None
    budgets = []

    def open_with_timeout(command, **kwargs):
        if command[-3:-1] != ["cat-file", "-t"]:
            return open_process(command, **kwargs)
        assert (checkout / ".git" / "HEAD").is_file()
        # Use a real subprocess timeout without depending on the duration of
        # a particular Git operation.
        return open_process(["/usr/bin/sleep", "30"], **kwargs)

    def collect_with_timeout(process, deadline):
        if process.args == ["/usr/bin/sleep", "30"]:
            budgets.append(deadline - clock)
            deadline = min(deadline, clock + 0.01)
        return collect(process, deadline)

    def clone_with_fault(seed, attempt_fd, profile, *, remaining):
        nonlocal clock, clone_calls, reserved, offer
        clone_calls += 1
        info = os.fstat(attempt_fd)
        if not attempt.exists() or not os.path.samestat(info, attempt.stat()):
            # The read-only seed probe calls this same helper on scratch space.
            return clone(seed, attempt_fd, profile, remaining=remaining)

        reserved = info
        offer = _record(event.approval), _record(event.active)
        if timeout_at == "observer-checkpoint":
            clone(seed, attempt_fd, profile, remaining=remaining)
            clock = 1.125
        else:
            with monkeypatch.context() as fault:
                fault.setattr(consumer.subprocess, "Popen", open_with_timeout)
                fault.setattr(consumer, "_git_output", collect_with_timeout)
                fault.setattr(consumer, "monotonic", lambda: clock)
                clone(seed, attempt_fd, profile, remaining=remaining)
            pytest.fail("the reserved Git subprocess did not time out")

    monkeypatch.setattr(launcher, "monotonic", lambda: clock)
    monkeypatch.setattr(consumer, "_clone", clone_with_fault)

    diagnostic = event.refuse().lower()
    if timeout_at == "observer-checkpoint":
        assert "timed out observing the approved offer" in diagnostic
        assert (checkout / "README.md").is_file()
    else:
        assert budgets == [1.0]
        assert "offline git timed out trying to inspect pinned base" in diagnostic
        assert not (checkout / "README.md").exists()
    assert "reservation retained" in diagnostic

    assert reserved is not None and os.path.samestat(attempt.stat(), reserved)
    assert set(attempt.iterdir()) == {checkout}
    checkout_info = checkout.stat()
    head = _record(checkout / ".git" / "HEAD")
    assert offer is not None
    assert offer[0][1] == offer[1][1] == event.content
    assert (_record(event.approval), _record(event.active)) == offer
    assert event.pilot.sql("SELECT task_id FROM native_jobs") == []
    assert not list(event.receipts.iterdir())
    board = event.pilot.snapshot()
    clones_before_retry = clone_calls

    clock = 0.0
    assert "ambiguous" in event.refuse().lower()

    assert clone_calls == clones_before_retry
    assert os.path.samestat(attempt.stat(), reserved)
    assert set(attempt.iterdir()) == {checkout}
    assert os.path.samestat(checkout.stat(), checkout_info)
    assert _record(checkout / ".git" / "HEAD") == head
    assert (_record(event.approval), _record(event.active)) == offer
    assert not list(event.receipts.iterdir())
    assert event.pilot.snapshot() == board
    assert event.pilot.enrolls == [_TASK]


@pytest.mark.parametrize("expire_at", ["verified-package", "receipt-sync"])
def test_deadline_is_decided_before_terminal_receipt_and_retirement(
    event, monkeypatch, expire_at
):
    event.stage(event.content)
    assert event.success() == {"task_id": _TASK, "status": "enrolled"}
    head, _ = event.package()
    board = event.pilot.snapshot()
    source = _record(event.source)
    staged, active = _record(event.approval), _record(event.active)
    inbox_stat, receipts_stat = event.path.stat(), event.receipts.stat()
    clock = 0.0
    synced_after_rename = set()
    verify, sync = runner.verify_package, os.fsync

    def verify_package(*args, **kwargs):
        nonlocal clock
        result = verify(*args, **kwargs)
        if expire_at == "verified-package":
            clock = 1.125
        return result

    def fsync(fd):
        nonlocal clock
        sync(fd)
        info = os.fstat(fd)
        if os.path.samestat(info, receipts_stat) and event.receipt.exists():
            if clock == 0.0 and expire_at == "receipt-sync":
                assert _record(event.active) == active
                clock = 1.125
            if event.archive.exists():
                synced_after_rename.add(event.receipts)
        if os.path.samestat(info, inbox_stat) and event.archive.exists():
            synced_after_rename.add(event.path)

    monkeypatch.setattr(launcher, "monotonic", lambda: clock)
    monkeypatch.setattr(runner, "verify_package", verify_package)
    monkeypatch.setattr(os, "fsync", fsync)

    if expire_at == "verified-package":
        assert "timed out" in event.refuse().lower()
        assert not list(event.receipts.iterdir())
        assert (_record(event.approval), _record(event.active)) == (staged, active)
    else:
        result = launcher.launch(
            event.source, event.digest, event.path, event.receipts, wait_seconds=1
        )
        assert (result["task_id"], result["status"], result["commit"]) == (
            _TASK,
            "packaged",
            head,
        )
        assert synced_after_rename == {event.path, event.receipts}
        assert not list(event.path.iterdir())
        assert set(event.receipts.iterdir()) == {event.archive, event.receipt}
        assert _record(event.archive) == staged

    assert clock > 1
    assert _record(event.source) == source
    assert event.pilot.snapshot() == board
    assert event.pilot.enrolls == [_TASK]


def _exit_after_receipt_sync(event):
    return (
        "import os, sys\n"
        "from dispatcher import native_intake_approval_launcher as launcher\n"
        f"receipts_stat = os.stat({str(event.receipts)!r})\n"
        f"receipt = {str(event.receipt)!r}\n"
        "sync = os.fsync\n"
        "def fsync(fd):\n"
        "    sync(fd)\n"
        "    if os.path.samestat(os.fstat(fd), receipts_stat) and os.path.exists(receipt):\n"
        "        os._exit(76)\n"
        "os.fsync = fsync\n"
        "sys.exit(launcher.main())\n"
    )


@pytest.mark.parametrize(
    "interrupt_cleanup", [False, True], ids=["normal", "lost-exit"]
)
def test_process_exit_resumes_exact_pin_and_records_one_receipt(
    event, monkeypatch, interrupt_cleanup
):
    source = _record(event.source)
    board = event.pilot.snapshot()
    child = event.run_child(
        "import os, sys\n"
        "from dispatcher import native_intake_approval_launcher as launcher\n"
        "from dispatcher import native_intake_manual_consumer as manual\n"
        "manual.handoff._advance = lambda *a, **kw: os._exit(75)\n"
        "sys.exit(launcher.main())\n"
    )

    assert (child.returncode, child.stdout) == (75, ""), child.stderr
    staged, active = _record(event.approval), _record(event.active)
    assert staged[1] == active[1] == event.content
    assert event.pilot.snapshot() == board
    assert not list(event.handoff.root.iterdir())
    assert not list(event.receipts.iterdir())
    event.pilot.assert_no_attempt()

    # The launcher resumes using the actual handoff/queue with fixture-only
    # enrollment. No keeper runs; the fixture supplies a genuine Git bundle.
    clock = 0.0

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(launcher, "monotonic", lambda: clock)
    monkeypatch.setattr(launcher, "sleep", sleep)
    event.refuse()
    assert (_record(event.approval), _record(event.active)) == (staged, active)
    assert event.pilot.enrolls == [_TASK]
    assert not list(event.receipts.iterdir())

    head, bundle = event.package()
    workspace = event.handoff.attempt / "checkout"
    assert _git(workspace, "bundle", "list-heads", str(bundle)).split()[0] == head
    board = event.pilot.snapshot()
    authority = event.handoff.authority()
    attempt_inode = event.handoff.attempt.stat().st_ino
    already = {"task_id": _TASK, "status": "already-recorded"}
    if interrupt_cleanup:
        child = event.run_child(_exit_after_receipt_sync(event))
        assert (child.returncode, child.stdout) == (76, ""), child.stderr
        assert (_record(event.approval), _record(event.active)) == (staged, active)
        assert not event.archive.exists()
        recorded = _record(event.receipt)
        assert event.observe() == already
        assert _record(event.receipt) == recorded
    else:
        # Leave the advertised head intact but remove the pack. The launcher
        # must not issue a receipt based only on the recorded phase or header.
        intact = bundle.read_bytes()
        header, separator, _ = intact.partition(b"\n\n")
        assert separator
        bundle.write_bytes(header + separator)
        child = event.run_child()
        assert child.returncode != 0
        assert not child.stdout
        assert child.stderr.strip()
        assert (_record(event.approval), _record(event.active)) == (staged, active)
        assert not list(event.receipts.iterdir())
        assert event.pilot.snapshot() == board

        bundle.write_bytes(intact)
        result = event.observe()
        assert (result["task_id"], result["status"]) == (_TASK, "packaged")
        assert result["drained"] is True
        assert (result["commit"], result["base_sha"], result["bundle"]) == (
            head,
            event.pilot.base,
            str(bundle),
        )
        recorded = _record(event.receipt)

    assert not list(event.path.iterdir())
    assert json.loads(recorded[1]) == {
        "approval_sha256": event.digest,
        "nomination_sha256": event.handoff.digest,
        "task_id": _TASK,
        "base_sha": event.pilot.base,
        "commit": head,
    }
    assert event.receipt.stat().st_mode & 0o777 == 0o600
    retired = _record(event.archive)
    assert retired == staged
    assert event.archive.stat().st_mode & 0o777 == 0o600

    assert (
        event.observe(
            "import sys\n"
            "from dispatcher import native_intake_approval_launcher as launcher\n"
            "from dispatcher import native_intake_handoff as handoff\n"
            "def unexpected_write(*args, **kwargs):\n"
            "    raise AssertionError('replay must not stage or pin a file')\n"
            "handoff._pin_approval = unexpected_write\n"
            "sys.exit(launcher.main())\n"
        )
        == already
    )

    assert set(event.receipts.iterdir()) == {event.receipt, event.archive}
    assert _record(event.receipt) == recorded
    assert _record(event.archive) == retired
    assert not list(event.path.iterdir())
    assert _record(event.source) == source
    assert event.pilot.snapshot() == board
    assert event.handoff.authority() == authority
    assert event.handoff.attempt.stat().st_ino == attempt_inode
    assert event.pilot.enrolls == [_TASK]

    if not interrupt_cleanup:
        event.archive.write_bytes(event.content + b"\n")
        altered = _record(event.archive)
        event.refuse()
        assert not list(event.path.iterdir())
        assert set(event.receipts.iterdir()) == {event.receipt, event.archive}
        assert _record(event.receipt) == recorded
        assert _record(event.archive) == altered
        assert event.pilot.snapshot() == board


def test_receipt_replacement_at_retirement_does_not_report_success(event):
    event.stage(event.content)
    assert event.success() == {"task_id": _TASK, "status": "enrolled"}
    event.package()
    board = event.pilot.snapshot()
    source = _record(event.source)
    staged = _record(event.approval)
    original_receipt = event.receipts.with_name("original-receipt.json")

    child = event.run_child(
        "import os, sys\n"
        "from pathlib import Path\n"
        "from dispatcher import native_intake_approval_launcher as launcher\n"
        f"receipt = Path({str(event.receipt)!r})\n"
        f"original = Path({str(original_receipt)!r})\n"
        "rename = launcher.provision._rename_noreplace\n"
        "def replace_before_rename(src_fd, src, dst_fd, dst):\n"
        "    if src.name == 'approval.json':\n"
        "        receipt.rename(original)\n"
        "        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
        "        with os.fdopen(fd, 'wb') as replacement:\n"
        "            replacement.write(original.read_bytes())\n"
        "    return rename(src_fd, src, dst_fd, dst)\n"
        "launcher.provision._rename_noreplace = replace_before_rename\n"
        "sys.exit(launcher.main())\n"
    )

    assert child.returncode != 0
    assert not child.stdout
    assert "receipt" in child.stderr.lower()
    original, swapped = _record(original_receipt), _record(event.receipt)
    assert original[0] != swapped[0]
    assert original[1] == swapped[1]
    retained = [path for path in (event.approval, event.archive) if path.exists()]
    assert len(retained) == 1
    assert _record(retained[0]) == staged
    assert _record(event.source) == source
    assert event.pilot.snapshot() == board
    assert event.pilot.enrolls == [_TASK]
