"""Exercise explicit approval recording and restart with a disposable launcher."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.dispatcher.test_native_intake_approval_launcher import _write_private

_REPO = Path(__file__).resolve().parents[3]
_RECORDER = "dispatcher.native_intake_approval_record"
_EVENT = "dispatcher.native_intake_approval_event"


def _snapshot(path):
    info = path.lstat()
    content = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_mtime_ns,
        info.st_ctime_ns,
        content,
    )


class _Recorder:
    def __init__(self, root):
        home = root / "disposable home"
        launcher = home / ".local/bin/zerofactory-intake-approval-launcher"
        launcher.parent.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(home), PYTHONPATH=str(_REPO))
        self.event = root / "operator events" / "approval event.json"
        self.binding = self.event.with_name(f"{self.event.name}.binding.json")
        self.approval = root / "reviewed envelope; exact.json"
        self.inbox = root / "staged inbox"
        self.receipts = root / "approval receipts"
        for directory in (self.event.parent, self.inbox, self.receipts):
            directory.mkdir(mode=0o700)
        _write_private(self.approval, b'{"opaque-to-the-recorder": true}\n')
        self.digest = hashlib.sha256(self.approval.read_bytes()).hexdigest()
        self.invoked = root / "launcher invoked"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import json, os, stat, sys\n"
            "from pathlib import Path\n"
            f"Path({str(self.invoked)!r}).touch()\n"
            f"event = Path({str(self.event)!r})\n"
            "print(json.dumps([os.getpid(), sys.argv[1:], "
            "stat.S_IMODE(event.stat().st_mode), json.loads(event.read_bytes())]))\n"
            "raise SystemExit(23)\n",
            encoding="utf-8",
        )
        launcher.chmod(0o700)

    def event_args(self, event=None):
        return [
            "--event",
            str(self.event if event is None else event),
            "--inbox",
            str(self.inbox),
            "--receipts",
            str(self.receipts),
        ]

    def command(self, *, event=None, approval=None, digest=None, seconds=None):
        args = [
            "-m",
            _RECORDER,
            "--approval",
            str(self.approval if approval is None else approval),
            "--approval-sha256",
            self.digest if digest is None else digest,
            *self.event_args(event),
        ]
        if seconds is not None:
            args.extend(("--wait-seconds", str(seconds)))
        return args

    def run(self, *args):
        return subprocess.run(
            [sys.executable, *args],
            cwd=_REPO,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=8,
        )

    def interrupt(self, *, before_event=False):
        if before_event:
            injection = (
                "link = os.link\n"
                "def stop_at_event(source, destination, **kwargs):\n"
                f"    if destination == {self.event.name!r}:\n"
                "        os._exit(72)\n"
                "    return link(source, destination, **kwargs)\n"
                "os.link = stop_at_event\n"
            )
        else:
            injection = "os.execv = lambda *_: os._exit(72)\n"
        stopped = self.run(
            "-c",
            "import os, sys\n"
            f"from {_RECORDER} import main\n"
            f"{injection}"
            "raise SystemExit(main(sys.argv[1:]))\n",
            *self.command()[2:],
        )
        assert stopped.returncode == 72, stopped.stderr
        assert not self.invoked.exists()

    def assert_refused(self, result):
        assert result.returncode != 0
        assert not result.stdout
        assert result.stderr.strip()
        assert not self.invoked.exists()

    def expected_event(self):
        return {
            "type": "zerofactory.native-intake.approved.v1",
            "approval": str(self.approval),
            "approval_sha256": self.digest,
        }


@pytest.fixture
def recorder(tmp_path):
    return _Recorder(tmp_path)


@pytest.mark.parametrize("seconds", [None, 7], ids=["default-wait", "explicit-wait"])
def test_only_explicit_recording_creates_event_before_launcher_exec(recorder, seconds):
    approval_before = _snapshot(recorder.approval)
    recorder.assert_refused(recorder.run("-m", _EVENT, *recorder.event_args()))
    assert not list(recorder.event.parent.iterdir())
    assert not list(recorder.inbox.iterdir())
    assert not list(recorder.receipts.iterdir())

    with subprocess.Popen(
        [sys.executable, *recorder.command(seconds=seconds)],
        cwd=_REPO,
        env=recorder.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            stdout, stderr = child.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise

    assert (child.returncode, stderr) == (23, "")
    pid, args, mode, event = json.loads(stdout)
    expected_args = [
        "--approval",
        str(recorder.approval),
        "--approval-sha256",
        recorder.digest,
        *recorder.event_args()[2:],
    ]
    if seconds is not None:
        expected_args.extend(("--wait-seconds", str(seconds)))
    assert (pid, args, mode, event) == (
        child.pid,
        expected_args,
        0o600,
        recorder.expected_event(),
    )
    assert set(recorder.event.parent.iterdir()) == {recorder.event, recorder.binding}
    assert stat.S_IMODE(recorder.binding.stat().st_mode) == 0o600
    assert _snapshot(recorder.approval) == approval_before


@pytest.mark.parametrize(
    "before_event", [False, True], ids=["before-exec", "before-event"]
)
def test_exact_restart_preserves_interrupted_record(recorder, before_event):
    recorder.interrupt(before_event=before_event)
    paths = (recorder.binding, recorder.approval)
    if before_event:
        assert not recorder.event.exists()
    else:
        paths += (recorder.event,)
    before = tuple(map(_snapshot, paths))

    resumed = recorder.run(*recorder.command())

    assert resumed.returncode == 23, resumed.stderr
    assert json.loads(resumed.stdout)[2:] == [0o600, recorder.expected_event()]
    assert recorder.invoked.exists()
    assert set(recorder.event.parent.iterdir()) == {recorder.event, recorder.binding}
    assert tuple(map(_snapshot, paths)) == before


@pytest.mark.parametrize("change", ["inbox-path", "receipts-inode", "wait"])
@pytest.mark.parametrize(
    "before_event", [False, True], ids=["complete", "binding-only"]
)
def test_restart_cannot_change_bound_inputs(recorder, change, before_event):
    recorder.interrupt(before_event=before_event)
    binding_before = _snapshot(recorder.binding)
    event_before = None if before_event else _snapshot(recorder.event)
    seconds = None
    if change == "inbox-path":
        recorder.inbox = recorder.inbox.with_name("other inbox")
        recorder.inbox.mkdir(mode=0o700)
    elif change == "receipts-inode":
        recorder.receipts.rename(recorder.receipts.with_name("old receipts"))
        recorder.receipts.mkdir(mode=0o700)
    else:
        seconds = 7

    recorder.assert_refused(recorder.run(*recorder.command(seconds=seconds)))

    assert _snapshot(recorder.binding) == binding_before
    if before_event:
        assert not recorder.event.exists()
    else:
        assert _snapshot(recorder.event) == event_before
    assert not list(recorder.inbox.iterdir())
    assert not list(recorder.receipts.iterdir())


def test_event_replaced_at_handoff_cannot_authorize_launcher(recorder):
    other = recorder.approval.with_name("other envelope.json")
    content = b'{"different-envelope": true}\n'
    _write_private(other, content)
    replacement = recorder.event.with_name("replacement.json")
    fields = {
        **recorder.expected_event(),
        "approval": str(other),
        "approval_sha256": hashlib.sha256(content).hexdigest(),
    }
    _write_private(replacement, json.dumps(fields).encode())
    saved = recorder.event.with_name("first record.json")

    result = recorder.run(
        "-c",
        "import sys\n"
        "from pathlib import Path\n"
        f"from {_RECORDER} import main, approval_event\n"
        "deliver = approval_event.main\n"
        "def replace_and_deliver(argv, **kwargs):\n"
        f"    event = Path({str(recorder.event)!r})\n"
        f"    event.rename({str(saved)!r})\n"
        f"    Path({str(replacement)!r}).rename(event)\n"
        "    return deliver(argv, **kwargs)\n"
        "approval_event.main = replace_and_deliver\n"
        "raise SystemExit(main(sys.argv[1:]))\n",
        *recorder.command()[2:],
    )

    recorder.assert_refused(result)
    assert json.loads(recorder.event.read_bytes()) == fields
    assert json.loads(saved.read_bytes()) == recorder.expected_event()
    assert recorder.binding.is_file()
    assert not list(recorder.inbox.iterdir())
    assert not list(recorder.receipts.iterdir())


def test_existing_event_without_binding_cannot_be_adopted(recorder):
    document = json.dumps(recorder.expected_event(), separators=(",", ":")) + "\n"
    _write_private(recorder.event, document.encode())
    before = _snapshot(recorder.event)

    recorder.assert_refused(recorder.run(*recorder.command()))

    assert list(recorder.event.parent.iterdir()) == [recorder.event]
    assert _snapshot(recorder.event) == before


@pytest.mark.parametrize("existing_event", [False, True], ids=["fresh", "restart"])
def test_changed_envelope_refuses_previously_reviewed_sha256(recorder, existing_event):
    if existing_event:
        recorder.interrupt()
        before = _snapshot(recorder.event), _snapshot(recorder.binding)
    # Whitespace keeps the JSON meaning and changes only the reviewed outer bytes.
    recorder.approval.write_bytes(recorder.approval.read_bytes() + b"\n")
    approval_before = _snapshot(recorder.approval)

    recorder.assert_refused(recorder.run(*recorder.command()))
    assert _snapshot(recorder.approval) == approval_before
    if existing_event:
        assert (_snapshot(recorder.event), _snapshot(recorder.binding)) == before
    else:
        assert not list(recorder.event.parent.iterdir())


def test_matching_digest_cannot_authorize_nonprivate_envelope(recorder):
    recorder.approval.chmod(0o644)
    before = _snapshot(recorder.approval)

    recorder.assert_refused(recorder.run(*recorder.command()))

    assert not list(recorder.event.parent.iterdir())
    assert _snapshot(recorder.approval) == before


def test_conflicting_reviewed_envelope_cannot_replace_record(recorder):
    recorder.interrupt()
    before = _snapshot(recorder.event), _snapshot(recorder.binding)
    # Keep the original approval valid and supply a different private file with
    # the exact same reviewed bytes; the path is part of the event authority.
    other = recorder.approval.with_name("other envelope.json")
    _write_private(other, recorder.approval.read_bytes())

    recorder.assert_refused(recorder.run(*recorder.command(approval=other)))

    assert (_snapshot(recorder.event), _snapshot(recorder.binding)) == before


@pytest.mark.parametrize(
    "unsafe", ["parent-mode", "symlink", "hardlink", "file-mode", "binding-mode"]
)
def test_unsafe_record_cannot_be_repaired_or_launched(recorder, unsafe):
    recorder.interrupt()
    source = recorder.event
    if unsafe == "parent-mode":
        recorder.event.parent.chmod(0o755)
    elif unsafe == "file-mode":
        recorder.event.chmod(0o644)
    elif unsafe == "binding-mode":
        recorder.binding.chmod(0o644)
    else:
        source = recorder.event.with_name("original record.json")
        recorder.event.rename(source)
        if unsafe == "symlink":
            recorder.event.symlink_to(source)
        else:
            recorder.event.hardlink_to(source)
    paths = (recorder.event, recorder.binding, source)
    before = tuple(map(_snapshot, paths))
    parent_mode = recorder.event.parent.stat().st_mode

    recorder.assert_refused(recorder.run(*recorder.command()))

    assert tuple(map(_snapshot, paths)) == before
    assert recorder.event.parent.stat().st_mode == parent_mode


@pytest.mark.parametrize("invalid", ["overlap", "receiver-mode", "wait"])
def test_cannot_record_invalid_delivery_request(recorder, invalid):
    seconds = None
    if invalid == "overlap":
        recorder.receipts = recorder.inbox / "nested receipts"
        recorder.receipts.mkdir(mode=0o700)
    elif invalid == "receiver-mode":
        recorder.inbox.chmod(0o755)
    else:
        seconds = 301

    recorder.assert_refused(recorder.run(*recorder.command(seconds=seconds)))

    assert not list(recorder.event.parent.iterdir())


@pytest.mark.parametrize("location", ["inbox", "receipts", "missing-parent", "dotted"])
def test_refuses_unsafe_new_destination_before_recording(recorder, location):
    if location == "dotted":
        destination = f"{recorder.event.parent}/./{recorder.event.name}"
    elif location == "missing-parent":
        destination = recorder.event.parent / "missing" / recorder.event.name
    else:
        destination = getattr(recorder, location) / recorder.event.name

    recorder.assert_refused(recorder.run(*recorder.command(event=destination)))

    for directory in (recorder.event.parent, recorder.inbox, recorder.receipts):
        assert not list(directory.iterdir())
