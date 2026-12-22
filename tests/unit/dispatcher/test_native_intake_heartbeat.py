"""Exercise intake monitor liveness using synthetic user-systemd timestamps."""

import subprocess
import time

import pytest

from dispatcher import native_intake_heartbeat as heartbeat

_UNIT = "scratch-intake-monitor.service"
_SECOND = 1_000_000
_LIMIT = 360


class Systemd:
    def __init__(self, monkeypatch):
        self.now = 1_000 * _SECOND
        self.unit = {
            "LoadState": "loaded",
            "ActiveState": "inactive",
            "Id": _UNIT,
            "Result": "success",
            "InactiveExitTimestampMonotonic": 990 * _SECOND,
            "ExecMainStartTimestampMonotonic": 990 * _SECOND - 10,
            "ExecMainExitTimestampMonotonic": 991 * _SECOND,
        }
        self.manager = "UserspaceTimestampMonotonic=2000000\n"
        self.error = None
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(time, "clock_gettime_ns", self.clock_gettime_ns)

    def clock_gettime_ns(self, clock):
        assert clock == time.CLOCK_MONOTONIC
        return self.now * 1_000

    def run(self, argv, **kwargs):
        assert argv[:3] == ["/usr/bin/systemctl", "--user", "show"]
        assert "--no-pager" in argv
        if argv[-1] == "--":
            assert "--property=UserspaceTimestampMonotonic" in argv
            if isinstance(self.manager, Exception):
                raise self.manager
            return subprocess.CompletedProcess(argv, 0, self.manager)

        assert argv[-2:] == ["--", _UNIT]
        if isinstance(self.error, Exception):
            raise self.error
        output = "".join(f"{key}={value}\n" for key, value in self.unit.items())
        return subprocess.CompletedProcess(argv, self.error or 0, output)

    def never_ran(self):
        self.unit.update(
            InactiveExitTimestampMonotonic=0,
            ExecMainStartTimestampMonotonic=0,
            ExecMainExitTimestampMonotonic=0,
        )

    def status(self):
        return heartbeat.monitor_status(_UNIT, _LIMIT)


@pytest.fixture
def systemd(monkeypatch):
    return Systemd(monkeypatch)


def test_recent_idle_oneshot_is_healthy_without_manager_query(systemd):
    systemd.manager = AssertionError("completed monitor does not need startup grace")
    assert systemd.status() is heartbeat.MonitorStatus.HEALTHY


def test_completion_age_not_start_age_or_active_state_controls_staleness(systemd):
    systemd.unit.update(
        ActiveState="activating",
        InactiveExitTimestampMonotonic=999 * _SECOND,
        ExecMainStartTimestampMonotonic=620 * _SECOND,
        ExecMainExitTimestampMonotonic=640 * _SECOND,
    )
    assert systemd.status() is heartbeat.MonitorStatus.HEALTHY
    systemd.now += 1
    assert "last intake monitor completion exceeded" in systemd.status()


def test_never_run_unit_is_not_healthy_on_old_manager(systemd):
    systemd.never_ran()
    assert "has not completed" in systemd.status()


def test_never_run_unit_has_bounded_host_boot_grace(systemd):
    systemd.never_ran()
    systemd.manager = "UserspaceTimestampMonotonic=0\n"
    systemd.now = 359 * _SECOND
    assert systemd.status() is heartbeat.MonitorStatus.GRACE
    systemd.now += 2 * _SECOND
    assert "has not completed" in systemd.status()


def test_never_run_unit_has_bounded_late_manager_startup_grace(systemd):
    systemd.never_ran()
    systemd.manager = "UserspaceTimestampMonotonic=641000000\n"
    assert systemd.status() is heartbeat.MonitorStatus.GRACE
    systemd.now += 2 * _SECOND
    assert "has not completed" in systemd.status()


@pytest.mark.parametrize("main_started", [False, True])
def test_first_start_allows_bounded_completion_grace(systemd, main_started):
    systemd.never_ran()
    systemd.unit.update(
        ActiveState="activating",
        InactiveExitTimestampMonotonic=999 * _SECOND,
        ExecMainStartTimestampMonotonic=999 * _SECOND if main_started else 0,
    )
    assert systemd.status() is heartbeat.MonitorStatus.GRACE
    systemd.now += _LIMIT * _SECOND
    assert "has not completed" in systemd.status()


@pytest.mark.parametrize("result", ["timeout", "exit-code"])
def test_recent_failed_completion_is_reported(systemd, result):
    systemd.unit.update(ActiveState="failed", Result=result)
    assert result in systemd.status()


def test_unexpected_failure_result_is_not_echoed(systemd):
    systemd.unit.update(ActiveState="failed", Result="untrusted detail")
    problem = systemd.status()
    assert "unsuccessful" in problem
    assert "untrusted detail" not in problem


@pytest.mark.parametrize(
    "error", [1, OSError(), subprocess.TimeoutExpired("systemctl", 5)]
)
def test_unavailable_unit_query_is_reported(systemd, error):
    systemd.error = error
    assert "could not query" in systemd.status()


def test_unloaded_unit_is_rejected_despite_success_result(systemd):
    systemd.unit["LoadState"] = "not-found"
    assert "not loaded" in systemd.status()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("Id", "other-intake-monitor.service"),
        ("ActiveState", "unknown"),
        ("InactiveExitTimestampMonotonic", "1s"),
        ("InactiveExitTimestampMonotonic", 1_001 * _SECOND),
        ("ExecMainStartTimestampMonotonic", 0),
        ("ExecMainExitTimestampMonotonic", "garbled"),
        ("ExecMainExitTimestampMonotonic", 989 * _SECOND),
        ("ExecMainExitTimestampMonotonic", 1_001 * _SECOND),
    ],
)
def test_malformed_and_impossible_unit_data_fail_closed(systemd, key, value):
    systemd.unit[key] = value
    assert "invalid" in systemd.status()


@pytest.mark.parametrize("manager_started", ["garbled", "1001000000"])
def test_malformed_or_future_manager_anchor_cannot_extend_grace(
    systemd, manager_started
):
    systemd.never_ran()
    systemd.manager = f"UserspaceTimestampMonotonic={manager_started}\n"
    assert "invalid" in systemd.status()


def test_manager_unavailable_cannot_extend_grace(systemd):
    systemd.never_ran()
    systemd.manager = subprocess.TimeoutExpired("systemctl", 10)
    assert "could not query" in systemd.status()


def test_clock_regression_during_manager_query_fails_closed(systemd, monkeypatch):
    systemd.never_ran()
    samples = iter([systemd.now * 1_000, (systemd.now - 1) * 1_000])
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _: next(samples))
    assert "invalid" in systemd.status()
