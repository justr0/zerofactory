"""Check the local intake monitor's systemd completion heartbeat."""

from __future__ import annotations

import re
import time
from enum import Enum, auto

from .native_intake_monitor import _SERVICE_FAILURES, _show
from .native_intake_systemd import _query
from .native_lane import LaneRefused

_UNIT_TIMESTAMPS = (
    "InactiveExitTimestampMonotonic",
    "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic",
)
_UNIT_PROPERTIES = ("Id", "Result", *_UNIT_TIMESTAMPS)
_MANAGER_TIMESTAMP = "UserspaceTimestampMonotonic"
_UNAVAILABLE = "could not query intake monitor with user systemd"
_INVALID = "invalid intake monitor heartbeat from user systemd"
_MISSING = "intake monitor has not completed within the maximum silence interval"
_STALE = "last intake monitor completion exceeded the maximum silence interval"


class MonitorStatus(Enum):
    HEALTHY = auto()
    GRACE = auto()


def _timestamp(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError("invalid monotonic timestamp")
    return int(value)


def _now_usec() -> int:
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1_000


def _manager_started_usec() -> int:
    output = _query(
        [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--no-pager",
            "--all",
            f"--property={_MANAGER_TIMESTAMP}",
            "--",
        ],
        "query the user systemd manager for",
    )
    key, _, value = output.removesuffix("\n").partition("=")
    if key != _MANAGER_TIMESTAMP:
        raise ValueError("missing manager startup timestamp")
    return _timestamp(value)


def monitor_status(unit: str, max_silence_seconds: int) -> MonitorStatus | str:
    """Return confirmed health, bounded grace, or a notification-safe problem."""
    limit = max_silence_seconds * 1_000_000
    try:
        fields = _show(unit, _UNIT_PROPERTIES)
        if fields is None:
            return _UNAVAILABLE
        if fields["LoadState"] != "loaded":
            return "intake monitor unit is not loaded"
        if fields["Id"] != unit:
            return _INVALID

        result = fields["Result"]
        state = fields["ActiveState"]
        if result != "success" or state == "failed":
            if result in _SERVICE_FAILURES:
                return f"last intake monitor result: {result}"
            return "last intake monitor result was unsuccessful"

        if state not in {
            "active",
            "activating",
            "deactivating",
            "inactive",
            "maintenance",
            "refreshing",
            "reloading",
        }:
            return _INVALID

        entered, started, completed = (
            _timestamp(fields[key]) for key in _UNIT_TIMESTAMPS
        )
        now = _now_usec()
        if max(entered, started, completed) > now or (
            completed and (not started or completed < started)
        ):
            return _INVALID
        if completed:
            return _STALE if now - completed > limit else MonitorStatus.HEALTHY

        # Until the first completion, allow a running invocation time to finish.
        # While activating, the unit may be in ExecStartPre with no main PID yet.
        anchor = started or (entered if state == "activating" else 0)
        if anchor:
            if state == "inactive" or now - anchor > limit:
                return _MISSING
            return MonitorStatus.GRACE
        if now <= limit:
            return MonitorStatus.GRACE  # Host boot, using systemd's clock domain.

        # The user manager can start long after the host. Use its startup time,
        # never the time we first encountered an otherwise never-run unit.
        manager_started = _manager_started_usec()
        later = _now_usec()
        if later < now or manager_started > later:
            return _INVALID
        return _MISSING if later - manager_started > limit else MonitorStatus.GRACE
    except LaneRefused:
        return _UNAVAILABLE
    except ValueError:
        return _INVALID
