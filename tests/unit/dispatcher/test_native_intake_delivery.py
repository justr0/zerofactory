"""Exercise the local notification relay with a disposable checkpoint."""

import json
import os
import subprocess

import pytest

from dispatcher import native_intake_delivery as delivery
from dispatcher import native_intake_heartbeat as heartbeat
from tests.unit.dispatcher.native_intake_test_support import require_fcntl

_UNIT = "disposable-intake-monitor.service"
_SECRET = "private diagnostic that must not reach the journal"


def _event(transition, *, reason="request held", subject="task-123"):
    return json.dumps(
        {"event": transition, "kind": "held", "subject": subject, "reason": reason}
    )


class RelayRun:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.state = tmp_path / "delivery"
        self.state.mkdir(mode=0o700)
        self.checkpoint = self.state / "delivery.json"
        self.capsys = capsys
        self.records = []
        self.journal_cursors = []
        self.notifications = []
        self.ack = b"42\n"
        self.failure = None
        self.status = heartbeat.MonitorStatus.HEALTHY
        self.probes = []
        monkeypatch.setattr(delivery.subprocess, "run", self.command)
        monkeypatch.setattr(delivery, "monitor_status", self.probe)

    def probe(self, unit, maximum):
        self.probes.append((unit, maximum))
        return self.status

    def add(self, cursor, message, **overrides):
        self.records.append(
            {
                "__CURSOR": cursor,
                "_SYSTEMD_USER_UNIT": _UNIT,
                "_TRANSPORT": "stdout",
                "_UID": str(os.geteuid()),
                "MESSAGE": message,
                **overrides,
            }
        )

    def command(self, args, *, check, stdout, stderr, env, timeout):
        assert check is True and stdout == subprocess.PIPE
        assert stderr == subprocess.DEVNULL and timeout > 0
        if args[0] == "/usr/bin/journalctl":
            assert args[-3:] == [
                f"_SYSTEMD_USER_UNIT={_UNIT}",
                "_TRANSPORT=stdout",
                f"_UID={os.geteuid()}",
            ]
            assert "--user" in args and "--no-pager" in args
            assert "--output=json" in args
            count = next(
                arg.removeprefix("--lines=")
                for arg in args
                if arg.startswith("--lines=")
            )
            assert count.startswith("+")
            cursor = next(
                (
                    arg.removeprefix("--after-cursor=")
                    for arg in args
                    if arg.startswith("--after-cursor=")
                ),
                None,
            )
            self.journal_cursors.append(cursor)
            start = 0
            if cursor is not None:
                start = next(
                    i + 1
                    for i, record in enumerate(self.records)
                    if record["__CURSOR"] == cursor
                )
            records = self.records[start : start + int(count)]
            data = "".join(json.dumps(record) + "\n" for record in records)
            return subprocess.CompletedProcess(args, 0, stdout=data.encode())
        assert args[0] == "/usr/bin/notify-send"
        assert args[-3] == "--" and "--print-id" in args
        assert (
            env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path=/run/user/{os.geteuid()}/bus"
        )
        self.notifications.append(tuple(args[-2:]))
        if self.failure:
            raise self.failure(args)
        return subprocess.CompletedProcess(args, 0, stdout=self.ack)

    def run(self, *, state=None, unit=_UNIT, expected=0):
        assert (
            delivery.main(
                [
                    "--state",
                    str(self.state if state is None else state),
                    "--source-unit",
                    unit,
                    "--max-silence-seconds",
                    "12",
                ]
            )
            == expected
        )
        return self.capsys.readouterr()

    def saved(self):
        return json.loads(self.checkpoint.read_text())


@pytest.fixture
def relay(tmp_path, monkeypatch, capsys):
    return RelayRun(tmp_path, monkeypatch, capsys)


def test_journal_transitions_resume_without_replay_and_escape_markup(relay):
    relay.add(
        "s=1;i=1",
        _event("alert", subject="task<&>", reason="bad <img src='x'> & café\n--help"),
    )
    relay.add("s=1;i=2", "plain status message")
    relay.add(
        "s=1;i=3",
        _event(
            "unwatched",
            subject="task<&>",
            reason="no longer watched; prior alarm not known fixed\n<x>",
        ),
    )
    relay.add("s=1;i=4", _event("resolved", reason="condition cleared"))
    delivered = relay.run()
    assert relay.notifications == [
        (
            "Native intake alert",
            "held / task&lt;&amp;&gt;: bad &lt;img src=&#x27;x&#x27;&gt; &amp; café --help",
        ),
        (
            "Native intake handoff",
            "held / task&lt;&amp;&gt;: no longer watched; prior alarm not known fixed &lt;x&gt;",
        ),
        ("Native intake resolved", "held / task-123: condition cleared"),
    ]
    assert delivered.out.splitlines() == [
        "native_intake_delivery: delivered alert journal id=42",
        "native_intake_delivery: delivered unwatched journal id=42",
        "native_intake_delivery: delivered resolved journal id=42",
    ]
    assert not delivered.err
    assert relay.saved() == {"source_unit": _UNIT, "cursor": "s=1;i=4", "outage": False}
    assert relay.checkpoint.stat().st_mode & 0o777 == 0o600
    assert relay.run().out == ""
    assert relay.journal_cursors == [None, "s=1;i=4"]
    assert len(relay.notifications) == 3


@pytest.mark.parametrize(
    "failure", ["empty", "zero", "oversized", "mixed", "exit", "timeout"]
)
@pytest.mark.parametrize(
    ("transition", "title"),
    [("resolved", "Native intake resolved"), ("unwatched", "Native intake handoff")],
)
def test_unacknowledged_notification_never_advances_cursor(
    relay, failure, transition, title
):
    relay.add("s=1;i=1", _event("alert"))
    relay.run()
    before = relay.checkpoint.read_bytes()
    relay.add("s=1;i=2", _event(transition, reason=_SECRET))
    relay.add("s=1;i=3", _event("alert", reason="new condition"))
    if failure == "exit":
        relay.failure = lambda args: subprocess.CalledProcessError(
            1, args, stderr=_SECRET
        )
    elif failure == "timeout":
        relay.failure = lambda args: subprocess.TimeoutExpired(args, 5, stderr=_SECRET)
    else:
        relay.ack = {
            "empty": b"",
            "zero": b"0\n",
            "oversized": b"4294967296\n",
            "mixed": b"42\n" + _SECRET.encode(),
        }[failure]
    failed = relay.run(expected=1)
    assert not failed.out and _SECRET not in failed.err
    assert relay.checkpoint.read_bytes() == before
    assert len(relay.notifications) == 2
    relay.ack = b"4294967295\n"
    relay.failure = None
    assert relay.run().out.splitlines() == [
        f"native_intake_delivery: delivered {transition} journal id=4294967295",
        "native_intake_delivery: delivered alert journal id=4294967295",
    ]
    assert relay.notifications[-3:] == [
        (title, f"held / task-123: {_SECRET}"),
        (title, f"held / task-123: {_SECRET}"),
        ("Native intake alert", "held / task-123: new condition"),
    ]
    assert relay.saved()["cursor"] == "s=1;i=3"
    assert relay.journal_cursors == [None, "s=1;i=1", "s=1;i=1"]


def test_acknowledged_alert_replays_if_checkpoint_never_committed(relay, monkeypatch):
    relay.add("s=1;i=1", _event("alert"))

    def interrupted_write(*args):
        raise OSError(_SECRET)

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "_write_state", interrupted_write)
        failed = relay.run(expected=1)
    assert not failed.out and _SECRET not in failed.err
    assert not relay.checkpoint.exists()
    assert len(relay.notifications) == 1
    assert "delivered alert journal id=42" in relay.run().out
    assert relay.notifications == [relay.notifications[0]] * 2
    assert relay.saved()["cursor"] == "s=1;i=1"


def test_batch_boundary_delivers_entire_retained_backlog_in_order(relay, monkeypatch):
    monkeypatch.setattr(delivery, "_BATCH_SIZE", 2)
    for index in range(3):
        relay.add(f"s=1;i={index}", _event("alert", subject=f"task-{index}"))
    relay.run()
    assert relay.saved()["cursor"] == "s=1;i=1"
    relay.run()
    assert relay.saved()["cursor"] == "s=1;i=2"
    assert [body for _, body in relay.notifications] == [
        f"held / task-{index}: request held" for index in range(3)
    ]


def test_watchdog_retries_failed_edges_and_does_not_spam(relay):
    relay.status = "last completion is too old <watchdog>"
    relay.ack = b""
    assert not relay.run(expected=1).out
    assert not relay.checkpoint.exists()
    relay.ack = b"42\n"
    assert "delivered alert watchdog id=42" in relay.run().out
    assert relay.saved() == {"source_unit": _UNIT, "cursor": None, "outage": True}
    relay.status = "monitor is now missing"
    assert not relay.run().out
    assert len(relay.notifications) == 2
    relay.status = heartbeat.MonitorStatus.HEALTHY
    relay.ack = b""
    assert not relay.run(expected=1).out
    assert relay.saved()["outage"] is True
    relay.ack = b"42\n"
    assert "delivered resolved watchdog id=42" in relay.run().out
    assert relay.saved()["outage"] is False
    assert not relay.run().out
    assert relay.probes == [(_UNIT, 12)] * 6
    assert relay.notifications == [
        (
            "Native intake alert",
            f"{_UNIT}: last completion is too old &lt;watchdog&gt;",
        ),
        (
            "Native intake alert",
            f"{_UNIT}: last completion is too old &lt;watchdog&gt;",
        ),
        ("Native intake resolved", f"{_UNIT}: monitor is completing again"),
        ("Native intake resolved", f"{_UNIT}: monitor is completing again"),
    ]


def test_watchdog_outage_survives_restart_grace_and_journal_delivery(
    relay, monkeypatch
):
    second = 1_000_000
    now = 100 * second
    manager_started = second
    fields = {
        "LoadState": "loaded",
        "ActiveState": "failed",
        "Id": _UNIT,
        "Result": "timeout",
        "InactiveExitTimestampMonotonic": "0",
        "ExecMainStartTimestampMonotonic": "0",
        "ExecMainExitTimestampMonotonic": "0",
    }
    monkeypatch.setattr(delivery, "monitor_status", heartbeat.monitor_status)
    monkeypatch.setattr(heartbeat, "_show", lambda unit, properties: fields)
    monkeypatch.setattr(heartbeat, "_now_usec", lambda: now)
    monkeypatch.setattr(heartbeat, "_manager_started_usec", lambda: manager_started)

    assert relay.run().out.splitlines() == [
        "native_intake_delivery: delivered alert watchdog id=42",
    ]
    assert relay.saved()["outage"] is True
    before = relay.checkpoint.read_bytes()

    # After a manager restart, the unit reports the default successful result
    # despite never having completed in this manager.
    manager_started = now
    fields.update(ActiveState="inactive", Result="success")
    assert not relay.run().out
    assert relay.checkpoint.read_bytes() == before

    fields.update(
        ActiveState="activating",
        InactiveExitTimestampMonotonic=str(now),
        ExecMainStartTimestampMonotonic=str(now),
    )
    relay.add("s=1;i=1", _event("alert"))
    assert relay.run().out.splitlines() == [
        "native_intake_delivery: delivered alert journal id=42",
    ]
    assert relay.saved() == {"source_unit": _UNIT, "cursor": "s=1;i=1", "outage": True}

    now += second
    fields.update(ActiveState="inactive", ExecMainExitTimestampMonotonic=str(now))
    assert relay.run().out.splitlines() == [
        "native_intake_delivery: delivered resolved watchdog id=42",
    ]
    assert relay.saved() == {"source_unit": _UNIT, "cursor": "s=1;i=1", "outage": False}
    assert not relay.run().out


@pytest.mark.parametrize(
    "untrusted",
    [
        {"_SYSTEMD_USER_UNIT": "other.service"},
        {"_TRANSPORT": "journal"},
        {"_UID": "not-owner"},
        {"__CURSOR": None},
    ],
)
def test_untrusted_records_cannot_notify_or_checkpoint(relay, untrusted):
    relay.add("s=1;i=1", _event("alert"), **untrusted)
    assert not relay.run(expected=1).out
    assert relay.notifications == []
    assert not relay.checkpoint.exists()


def test_existing_state_rejects_rebinding_before_external_calls(relay):
    assert not relay.run().out
    before = relay.checkpoint.read_bytes()
    assert not relay.run(unit="different.service", expected=1).out
    assert relay.probes == [(_UNIT, 12)] and relay.journal_cursors == [None]
    assert relay.checkpoint.read_bytes() == before


def test_lock_conflict_cannot_probe_read_or_notify(relay):
    fcntl = require_fcntl()
    relay.add("s=1;i=1", _event("alert"))
    fd = os.open(relay.state / "delivery.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert not relay.run(expected=1).out
    finally:
        os.close(fd)
    assert not (relay.probes or relay.journal_cursors or relay.notifications)
    assert not relay.checkpoint.exists()


@pytest.mark.parametrize("unsafe", ["symlink", "directory-mode", "hardlink"])
def test_nonprivate_state_cannot_probe_read_or_notify(relay, unsafe):
    relay.add("s=1;i=1", _event("alert"))
    state = relay.state
    if unsafe == "symlink":
        state = relay.state.with_name("linked-delivery")
        state.symlink_to(relay.state, target_is_directory=True)
    elif unsafe == "directory-mode":
        relay.state.chmod(0o755)
    else:
        old = relay.state.with_name("other-checkpoint")
        old.touch(mode=0o600)
        os.link(old, relay.checkpoint)
    relay.run(state=state, expected=1)
    assert not (relay.probes or relay.journal_cursors or relay.notifications)
