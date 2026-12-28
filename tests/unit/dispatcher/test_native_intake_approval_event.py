"""Exercise the opt-in event hook without using the operator's installed command."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.dispatcher.native_intake_fixture_support import _TASK, _write_private
from tests.unit.dispatcher.test_native_intake_approval_launcher import event as event
from tests.unit.dispatcher.test_native_intake_handoff import _record, handoff as handoff
from tests.unit.dispatcher.test_native_intake_runner import pilot as pilot

_REPO = Path(__file__).resolve().parents[3]
_TYPE = "zerofactory.native-intake.approved.v1"


class _Trigger:
    def __init__(self, root):
        home = root / "disposable home"
        self.installed = home / ".local/bin/zerofactory-intake-approval-launcher"
        self.installed.parent.mkdir(parents=True)
        self.env = dict(
            os.environ,
            HOME=str(home),
            XDG_CONFIG_HOME=str(home / ".config"),
            PATH=os.defpath,
            PYTHONPATH=str(_REPO),
            GIT_ALLOW_PROTOCOL="file",
        )
        self.event = root / "approval event.json"
        self.approval = root / "approval envelope; exact.json"
        self.inbox = root / "staged inbox"
        self.inbox.mkdir(mode=0o700)
        self.receipts = root / "approval receipts"
        self.receipts.mkdir(mode=0o700)
        envelope = b'{"opaque-to-the-event-hook": true}\n'
        _write_private(self.approval, envelope)
        self.digest = hashlib.sha256(envelope).hexdigest()
        self.write_event()

    def record(self, **fields):
        return {
            "type": _TYPE,
            "approval": str(self.approval),
            "approval_sha256": self.digest,
            **fields,
        }

    def write_event(self, *, path=None, **fields):
        path = self.event if path is None else path
        _write_private(path, (json.dumps(self.record(**fields)) + "\n").encode())

    def install(self, script):
        self.installed.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        self.installed.chmod(0o700)

    def command(self, *, event=None, inbox=None, receipts=None, seconds=None):
        argv = [
            sys.executable,
            "-m",
            "dispatcher.native_intake_approval_event",
            "--event",
            str(self.event if event is None else event),
            "--inbox",
            str(self.inbox if inbox is None else inbox),
            "--receipts",
            str(self.receipts if receipts is None else receipts),
        ]
        if seconds is not None:
            argv.extend(("--wait-seconds", str(seconds)))
        return argv

    def run(self, **kwargs):
        return subprocess.run(
            self.command(**kwargs),
            cwd=_REPO,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=8,
        )


@pytest.fixture
def trigger(tmp_path):
    return _Trigger(tmp_path)


@pytest.fixture
def assert_refused(trigger, tmp_path):
    invoked = tmp_path / "launcher invoked"
    trigger.install(f"from pathlib import Path\nPath({str(invoked)!r}).touch()\n")

    def refuse(**kwargs):
        child = trigger.run(**kwargs)
        assert not invoked.exists()
        assert child.returncode != 0
        assert not child.stdout
        assert child.stderr.strip()
        assert not list(trigger.inbox.iterdir())
        assert not list(trigger.receipts.iterdir())

    return refuse


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"type": "zerofactory.native-intake.approved.v2"}, id="unknown"),
        pytest.param({"type": None}, id="null-type"),
        pytest.param({"receipts": "/not-from-the-event"}, id="extra-field"),
        pytest.param({"approval": 123}, id="numeric-approval"),
        pytest.param({"approval": "relative.json"}, id="relative-approval"),
        pytest.param({"approval_sha256": 42}, id="numeric-digest"),
        pytest.param({"approval_sha256": "a" * 63}, id="short-digest"),
        pytest.param({"approval_sha256": "A" * 64}, id="uppercase-digest"),
        pytest.param({"approval_sha256": "g" * 64}, id="non-hex-digest"),
        pytest.param({"approval_sha256": "a" * 64 + "\n"}, id="digest-newline"),
    ],
)
def test_refuses_invalid_contract(trigger, assert_refused, fields):
    trigger.write_event(**fields)
    source = _record(trigger.event)

    assert_refused()

    assert _record(trigger.event) == source


@pytest.mark.parametrize(
    "invalid",
    [
        "malformed",
        "bad-utf8",
        "array",
        "missing",
        "duplicate",
        "two-objects",
        "oversize",
    ],
)
def test_refuses_invalid_document(trigger, assert_refused, invalid):
    document = trigger.record()
    valid = json.dumps(document).encode()
    if invalid == "malformed":
        content = valid[:-1]
    elif invalid == "bad-utf8":
        content = valid + b"\xff"
    elif invalid == "array":
        content = b"[" + valid + b"]"
    elif invalid == "missing":
        del document["approval_sha256"]
        content = json.dumps(document).encode()
    elif invalid == "duplicate":
        # Escape the spelling to ensure duplicate detection is on decoded keys.
        content = b'{"\\u0074ype": ' + json.dumps(_TYPE).encode() + b", " + valid[1:]
    elif invalid == "two-objects":
        content = valid + b"\n" + valid
    else:
        content = valid + b" " * (1024 * 1024)
    _write_private(trigger.event, content)

    assert_refused()


@pytest.mark.parametrize(
    "unsafe",
    ["group-readable", "owner-executable", "hardlink", "symlink", "fifo", "directory"],
)
def test_refuses_unsafe_event_file(trigger, assert_refused, unsafe):
    source = trigger.event
    if unsafe == "group-readable":
        source.chmod(0o640)
    elif unsafe == "owner-executable":
        source.chmod(0o700)
    elif unsafe == "hardlink":
        os.link(source, source.with_name("second link"))
    elif unsafe == "symlink":
        source = source.with_name("symlink alias")
        source.symlink_to(trigger.event)
    elif unsafe == "fifo":
        source = source.with_name("fifo")
        os.mkfifo(source, 0o600)
    else:
        source = source.parent

    assert_refused(event=source)


@pytest.mark.parametrize("flag", ["event", "inbox", "receipts", "approval"])
@pytest.mark.parametrize("form", ["dotted", "relative", "ancestor-symlink"])
def test_refuses_noncanonical_path(trigger, assert_refused, flag, form):
    original = getattr(trigger, flag)
    if form == "dotted":
        noncanonical = f"{original.parent}/./{original.name}"
    elif form == "relative":
        noncanonical = os.path.relpath(original, _REPO)
    else:
        alias = original.parent / "alias"
        alias.symlink_to(original.parent, target_is_directory=True)
        noncanonical = str(alias / original.name)
    if flag == "approval":
        trigger.write_event(approval=noncanonical)
        assert_refused()
    else:
        assert_refused(**{flag: noncanonical})


@pytest.mark.parametrize("seconds", [0, 301, "invalid"])
def test_refuses_invalid_wait(trigger, assert_refused, seconds):
    assert_refused(seconds=seconds)


@pytest.mark.parametrize(
    "seconds", [None, 7], ids=["launcher-default", "explicit-wait"]
)
def test_execs_fixed_installed_launcher_with_exact_arguments(trigger, seconds):
    trigger.install(
        "import json, os, sys\n"
        "print(json.dumps([os.getpid(), sys.argv[1:]]))\n"
        "print('launcher stderr', file=sys.stderr)\n"
        "raise SystemExit(23)\n"
    )
    source = _record(trigger.event)
    with subprocess.Popen(
        trigger.command(seconds=seconds),
        cwd=_REPO,
        env=trigger.env,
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

    assert (child.returncode, stderr) == (23, "launcher stderr\n")
    pid, argv = json.loads(stdout)
    assert pid == child.pid  # A child process wrapper is not an exec.
    expected = {
        "--approval": str(trigger.approval),
        "--approval-sha256": trigger.digest,
        "--inbox": str(trigger.inbox),
        "--receipts": str(trigger.receipts),
    }
    if seconds is not None:
        expected["--wait-seconds"] = str(seconds)
    assert len(argv) == 2 * len(expected)
    assert dict(zip(argv[::2], argv[1::2], strict=True)) == expected
    assert _record(trigger.event) == source


def test_interrupted_acceptance_only_replays_exact_authority(trigger, event):
    trigger.inbox, trigger.receipts = event.path, event.receipts
    trigger.approval, trigger.digest = event.source, event.digest
    trigger.write_event()
    source = _record(trigger.event)
    approval = _record(event.source)
    board = event.pilot.snapshot()

    real_launcher = (
        "import sys\n"
        "from dispatcher import native_intake_approval_launcher as launcher\n"
    )
    interrupted = (
        "import os\n"
        "from dispatcher import native_intake_manual_consumer as manual\n"
        "manual.handoff._advance = lambda *a, **kw: os._exit(75)\n"
        "sys.exit(launcher.main())\n"
    )
    trigger.install(real_launcher + interrupted)
    child = trigger.run(seconds=5)
    assert (child.returncode, child.stdout) == (75, ""), child.stderr
    staged, active = _record(event.approval), _record(event.active)
    assert staged[1] == active[1] == event.content
    assert event.pilot.snapshot() == board
    assert not list(event.receipts.iterdir())
    event.pilot.assert_no_attempt()

    trigger.install(real_launcher + "sys.exit(launcher.main())\n")
    alternate_event = trigger.event.with_name("alternate event.json")
    alternate_approval = trigger.approval.with_name("alternate envelope.json")
    alternate_content = event.content + b"\n"
    _write_private(alternate_approval, alternate_content)
    trigger.write_event(
        path=alternate_event,
        approval=str(alternate_approval),
        approval_sha256=hashlib.sha256(alternate_content).hexdigest(),
    )
    child = trigger.run(event=alternate_event, seconds=5)
    assert child.returncode != 0 and not child.stdout
    assert child.stderr.startswith("native_intake_approval_launcher:"), child.stderr
    assert (_record(event.approval), _record(event.active)) == (staged, active)
    assert event.pilot.snapshot() == board
    assert not list(event.receipts.iterdir())
    event.pilot.assert_no_attempt()

    # The disposable fixture enrolls and creates a real bundle; no keeper runs.
    assert event.success() == {"task_id": _TASK, "status": "enrolled"}
    head, _ = event.package()
    board = event.pilot.snapshot()
    child = trigger.run(seconds=5)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    assert (result["status"], result["commit"]) == ("packaged", head)
    receipt = _record(event.receipt)
    assert json.loads(receipt[1])["approval_sha256"] == event.digest

    child = trigger.run(seconds=5)
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"task_id": _TASK, "status": "already-recorded"}
    assert set(event.receipts.iterdir()) == {event.receipt, event.archive}
    assert _record(event.receipt) == receipt
    assert _record(event.archive) == staged
    assert not list(event.path.iterdir())
    assert _record(trigger.event) == source
    assert _record(event.source) == approval
    assert event.pilot.snapshot() == board
    assert event.pilot.enrolls == [_TASK]
