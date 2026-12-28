"""Exercise the monitor CLI against disposable paths and mocked observations."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from dispatcher import native_intake_monitor as monitor
from tests.unit.dispatcher.native_intake_test_support import require_fcntl

_BOOT = "11111111-1111-1111-1111-111111111111"


class MonitorRun:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.capsys = capsys
        self.state = tmp_path / "monitor"
        self.db = tmp_path / "board.db"
        self.queue = tmp_path / "queue"
        self.profiles = tmp_path / "profiles.json"
        self.attempts = tmp_path / "attempts"
        for path in (self.state, self.queue, self.attempts):
            path.mkdir(mode=0o700)
        self.db.write_bytes(b"board bytes")
        self.profiles.write_bytes(b"profile bytes")
        self.request = self.queue / "request.json"
        self.request.write_bytes(b"queue bytes")
        self.marker = self.attempts / "attempt"
        self.marker.mkdir()
        self.now = 2_000
        self.uptime = 1_500
        self.entered = 800_000_000
        self.trigger = "24min 50s"
        self.consumer_result = "success"
        self.consumer_exit_timestamp = 200_000_000
        self.consumer_load = "loaded"
        self.dispatcher_active = "active"
        self.probe_calls = []
        self.report_reads = 0
        self.report = {"profiles": [], "requests": []}
        self.status_failure = False
        self.invalid_unit_output = False
        monkeypatch.setattr(monitor.native_intake_status, "_report", self.read_report)
        monkeypatch.setattr(monitor.subprocess, "run", self.systemctl)
        monkeypatch.setattr(monitor, "boot_id", lambda: _BOOT)
        monkeypatch.setattr(
            monitor,
            "time",
            SimpleNamespace(
                time=lambda: self.now, monotonic_ns=lambda: self.uptime * 10**9
            ),
        )

    def read_report(self, args):
        self.report_reads += 1
        assert args.check_base is True
        assert (args.db, args.queue, args.profiles, args.attempts) == (
            self.db,
            self.queue,
            self.profiles,
            self.attempts,
        )
        if self.status_failure:
            raise monitor.LaneRefused("private underlying status failure")
        return self.report

    def systemctl(self, cmd, **kwargs):
        assert cmd[:3] == ["/usr/bin/systemctl", "--user", "show"]
        assert cmd[-2] == "--"
        assert kwargs["timeout"] > 0
        assert kwargs["stdin"] == kwargs["stderr"] == subprocess.DEVNULL
        self.probe_calls.append(cmd[-1])
        if cmd[-1] == "fixture.timer":
            output = (
                "LoadState=loaded\nActiveState=active\n"
                f"ActiveEnterTimestampMonotonic={self.entered}\n"
                f"LastTriggerUSecMonotonic={self.trigger}\n"
            )
            if self.invalid_unit_output:
                output += "ActiveState=inactive\n"
        elif cmd[-1] == "fixture-consumer.service":
            output = f"LoadState={self.consumer_load}\nActiveState=inactive\n"
            if self.consumer_load == "loaded":
                output += (
                    f"Result={self.consumer_result}\n"
                    f"ExecMainExitTimestampMonotonic={self.consumer_exit_timestamp}\n"
                    "ExecMainCode=1\n"
                    f"ExecMainStatus={0 if self.consumer_result == 'success' else 1}\n"
                )
        else:
            assert cmd[-1] == "fixture-dispatcher.service"
            output = f"LoadState=loaded\nActiveState={self.dispatcher_active}\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    @property
    def saved(self):
        return self.state / "monitor.json"

    def snapshot(self):
        files = []
        for path in (self.db, self.profiles, self.request):
            info = path.stat()
            files.append((info.st_ino, info.st_mtime_ns, path.read_bytes()))
        return files, sorted(self.queue.iterdir()), sorted(self.attempts.iterdir())

    def run(self, *, state=None, code=0):
        snapshot = self.snapshot()
        result = monitor.main(
            [
                "--db",
                str(self.db),
                "--queue",
                str(self.queue),
                "--profiles",
                str(self.profiles),
                "--attempts",
                str(self.attempts),
                "--state",
                str(self.state if state is None else state),
                "--timer",
                "fixture.timer",
                "--consumer",
                "fixture-consumer.service",
                "--dispatcher",
                "fixture-dispatcher.service",
            ]
        )
        output = self.capsys.readouterr()
        assert result == code, output
        assert self.snapshot() == snapshot
        if not code:
            assert output.err == ""
        assert "private underlying status failure" not in output.out + output.err
        return [json.loads(line) for line in output.out.splitlines()]


@pytest.fixture
def observe(tmp_path, monkeypatch, capsys):
    return MonitorRun(tmp_path, monkeypatch, capsys)


def _events(events):
    for event in events:
        assert event["subject"]
        assert set(event) == {"event", "kind", "subject", "reason"}
    transitions = {(event["event"], event["kind"]): event["reason"] for event in events}
    assert len(transitions) == len(events)
    return transitions


def test_consumer_failure_and_missed_timer_alert_once_then_resolve(observe):
    observe.trigger = "15min 1.250000s"
    observe.consumer_result = "exit-code"
    observe.dispatcher_active = "inactive"
    raised = _events(observe.run())
    assert raised == {
        ("alert", "timer"): "timer has not triggered within the maximum age",
        ("alert", "consumer"): "last consumer result: exit-code",
        ("alert", "dispatcher"): "unit is not active",
    }
    assert observe.saved.stat().st_mode & 0o777 == 0o600
    assert (observe.state / "monitor.lock").stat().st_mode & 0o777 == 0o600
    assert json.loads(observe.saved.read_text())["health"]
    observe.now += 60
    observe.uptime += 60
    assert observe.run() == []

    observe.trigger = "25min 59s"
    observe.consumer_result = "success"
    observe.consumer_exit_timestamp = observe.uptime * 1_000_000
    observe.dispatcher_active = "active"
    assert set(_events(observe.run())) == {
        ("resolved", "timer"),
        ("resolved", "consumer"),
        ("resolved", "dispatcher"),
    }
    assert json.loads(observe.saved.read_text())["health"] == {}
    assert observe.run() == []


def test_initial_trigger_has_grace_but_missing_consumer_is_unhealthy(observe):
    observe.entered = 1_490_000_000
    observe.trigger = "0"
    observe.consumer_load = "not-found"
    assert _events(observe.run()) == {("alert", "consumer"): "unit is not loaded"}

    observe.consumer_load = "loaded"
    observe.uptime += 301
    assert set(_events(observe.run())) == {
        ("alert", "timer"),
        ("resolved", "consumer"),
    }


def test_timer_without_timestamps_ages_from_host_uptime(observe):
    observe.uptime = 299
    observe.entered = 0
    observe.trigger = "0"
    assert observe.run() == []
    observe.uptime = 301
    assert set(_events(observe.run())) == {("alert", "timer")}


def test_unavailable_status_preserves_existing_base_alert_without_leaking(observe):
    observe.report["profiles"] = [
        {
            "profile": "test",
            "target_branch": "main",
            "base_sha": "a" * 40,
            "target_sha": "b" * 40,
            "base_status": "stale",
        }
    ]
    assert set(_events(observe.run())) == {("alert", "stale")}
    observe.status_failure = True
    assert set(_events(observe.run())) == {("alert", "status")}
    assert observe.run() == []
    observe.status_failure = False
    observe.report["profiles"] = []
    assert set(_events(observe.run())) == {
        ("resolved", "status"),
        ("unwatched", "stale"),
    }


def test_legacy_checkpoint_learns_scope_only_after_successful_report(observe):
    observe.report["requests"] = [
        {"task_id": "legacy", "profile": "test", "base_sha": "a" * 40, "status": "held"}
    ]
    assert set(_events(observe.run())) == {("alert", "held")}
    legacy = json.loads(observe.saved.read_text())
    del legacy["scope"]
    del legacy["consumer_observation"]
    observe.saved.write_text(json.dumps(legacy))

    observe.status_failure = True
    assert set(_events(observe.run())) == {("alert", "status")}
    assert "scope" not in json.loads(observe.saved.read_text())

    observe.status_failure = False
    assert set(_events(observe.run())) == {("resolved", "status")}
    assert json.loads(observe.saved.read_text())["scope"] == [
        str(observe.db),
        str(observe.queue),
        str(observe.profiles),
        str(observe.attempts),
    ]
    assert observe.run() == []


def test_scope_cutover_hands_off_item_alarms_but_can_resolve_timer(
    observe, tmp_path, monkeypatch, capsys
):
    lane_a = observe
    request = {
        "task_id": "shared-task",
        "profile": "shared-profile",
        "base_sha": "a" * 40,
        "status": "attempted",
    }
    stale = {
        "profile": "shared-profile",
        "target_branch": "main",
        "base_sha": "a" * 40,
        "target_sha": "b" * 40,
        "base_status": "stale",
    }
    unknown = {**stale, "target_sha": None, "base_status": "unknown"}
    lane_a.report = {"requests": [request], "profiles": [stale]}
    lane_a.trigger = "15min"
    assert set(_events(lane_a.run())) == {("alert", "stale"), ("alert", "timer")}
    lane_a.report["profiles"] = [unknown]
    lane_a.now += 1
    assert lane_a.run() == []
    lane_a.now += 600
    raised = _events(lane_a.run())
    assert set(raised) == {("alert", "attempted"), ("alert", "unknown")}
    assert lane_a.run() == []
    checkpoint_a = json.loads(lane_a.saved.read_text())

    root_b = tmp_path / "lane-b"
    root_b.mkdir()
    lane_b = MonitorRun(root_b, monkeypatch, capsys)
    lane_b.state = lane_a.state
    lane_b.now = lane_a.now + 1
    lane_b.trigger = lane_a.trigger
    lane_b.status_failure = True
    assert set(_events(lane_b.run())) == {("alert", "status")}
    failed = json.loads(lane_b.saved.read_text())
    assert failed["scope"] == checkpoint_a["scope"]
    assert failed["requests"] == checkpoint_a["requests"]
    assert failed["profiles"] == checkpoint_a["profiles"]

    lane_b.status_failure = False
    lane_b.trigger = "24min 59s"
    lane_b.report = {
        "requests": [request, {**request, "task_id": "new-task", "status": "held"}],
        "profiles": [unknown],
    }
    handoff = _events(lane_b.run())
    assert set(handoff) == {
        ("unwatched", "attempted"),
        ("unwatched", "stale"),
        ("unwatched", "unknown"),
        ("resolved", "timer"),
        ("resolved", "status"),
        ("alert", "held"),
    }
    for kind in ("attempted", "stale", "unknown"):
        reason = handoff["unwatched", kind]
        assert reason.startswith("no longer watched")
        assert "not confirmed clear" in reason
    assert json.loads(lane_b.saved.read_text())["scope"] == [
        str(lane_b.db),
        str(lane_b.queue),
        str(lane_b.profiles),
        str(lane_b.attempts),
    ]

    lane_b.now += 1
    assert set(_events(lane_b.run())) == {("alert", "unknown")}
    assert lane_b.run() == []
    lane_b.now += 598
    assert lane_b.run() == []
    lane_b.now += 1
    assert set(_events(lane_b.run())) == {("alert", "attempted")}

    lane_b.report = {
        "requests": [
            {**request, "status": "enrolled"},
            {**request, "task_id": "new-task", "status": "running"},
        ],
        "profiles": [{**stale, "target_sha": "a" * 40, "base_status": "current"}],
    }
    assert set(_events(lane_b.run())) == {
        ("resolved", "attempted"),
        ("resolved", "held"),
        ("resolved", "unknown"),
    }
    assert lane_b.run() == []


@pytest.mark.parametrize("malformed", ["report", "systemctl"])
def test_malformed_probe_cannot_checkpoint_over_prior_state(observe, malformed):
    observe.consumer_result = "timeout"
    assert set(_events(observe.run())) == {("alert", "consumer")}
    before = observe.saved.stat().st_ino, observe.saved.read_bytes()
    observe.consumer_result = "success"
    observe.consumer_exit_timestamp = observe.uptime * 1_000_000
    if malformed == "report":
        observe.report["profiles"] = "not an array"
    else:
        observe.invalid_unit_output = True
    assert observe.run(code=1) == []
    assert (observe.saved.stat().st_ino, observe.saved.read_bytes()) == before


@pytest.mark.parametrize(
    "unsafe", ["directory-mode", "file-mode", "json", "schema", "hardlink"]
)
def test_invalid_state_never_truncates_old_file_or_observes_inputs(observe, unsafe):
    state = observe.saved
    if unsafe == "hardlink":
        state = observe.state / "monitor.lock"
        observe.db.chmod(0o600)
        os.link(observe.db, state)
    else:
        data = {
            "json": b"{malformed",
            "schema": b"{}",
        }.get(unsafe, b'{"health":{},"requests":{},"profiles":{}}')
        state.write_bytes(data)
        state.chmod(0o644 if unsafe == "file-mode" else 0o600)
    if unsafe == "directory-mode":
        observe.state.chmod(0o755)
    before = state.stat().st_ino, state.read_bytes()
    assert observe.run(code=1) == []
    assert (state.stat().st_ino, state.read_bytes()) == before
    assert observe.probe_calls == [] and observe.report_reads == 0


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"boot": "invalid"},
        {"unit": None},
        {"completed": 1},
        {"failure": []},
        {"completed": False},
        {"exit_usec": -1},
        {"exit_usec": True},
        {"exit_usec": 1.5},
        {"exit_usec": "200000000"},
        {"extra": True},
    ],
)
def test_invalid_consumer_evidence_is_rejected_before_observing(
    observe, invalid_fields
):
    initial = {
        "health": {},
        "requests": {},
        "profiles": {},
        "consumer_observation": {
            "boot": _BOOT,
            "unit": "fixture-consumer.service",
            "completed": True,
            "failure": None,
            "exit_usec": 200_000_000,
            **invalid_fields,
        },
    }
    observe.saved.write_text(json.dumps(initial))
    observe.saved.chmod(0o600)
    before = observe.saved.stat().st_ino, observe.saved.read_bytes()
    assert observe.run(code=1) == []
    assert (observe.saved.stat().st_ino, observe.saved.read_bytes()) == before
    assert observe.probe_calls == [] and observe.report_reads == 0


@pytest.mark.parametrize("target", ["queue", "attempts", "db", "profiles", "ancestor"])
def test_monitor_never_uses_an_input_as_state_directory(observe, target):
    path = observe.db.parent if target == "ancestor" else getattr(observe, target)
    if path.is_dir():
        path.chmod(0o700)
    assert observe.run(state=path, code=1) == []
    assert not (path / "monitor.lock").exists()
    assert observe.probe_calls == [] and observe.report_reads == 0


def test_lock_conflict_never_runs_a_duplicate_observation(observe):
    fcntl = require_fcntl()
    lock = observe.state / "monitor.lock"
    lock.touch(mode=0o600)
    with lock.open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        assert observe.run(code=1) == []
    assert not observe.saved.exists()
    assert observe.probe_calls == [] and observe.report_reads == 0
