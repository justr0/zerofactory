"""Observe native intake, including public base freshness, and emit JSON alerts."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from . import native_intake_status
from .native_intake_alerts import evaluate, validate_state
from .native_intake_queue import _private_path, _unique_object
from .native_intake_systemd import _manager_env, boot_id
from .native_lane import LaneRefused

_INPUTS = ("db", "queue", "profiles", "attempts")
_STATE = "monitor.json"
_LOCK = "monitor.lock"
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_TIMER_PROPERTIES = ("ActiveEnterTimestampMonotonic", "LastTriggerUSecMonotonic")
_CONSUMER_PROPERTIES = (
    "Result",
    "ExecMainExitTimestampMonotonic",
    "ExecMainCode",
    "ExecMainStatus",
)
_NO_CONSUMER_COMPLETION = "no consumer completion has been recorded"
_NO_CONSUMER_COMPLETION_SUFFIX = f"; {_NO_CONSUMER_COMPLETION}"
_UNITS = {
    "timer": "zerofactory-native-intake-one.timer",
    "consumer": "zerofactory-native-intake-one.service",
    "dispatcher": "zerofactory-dispatcher.service",
}
_SERVICE_FAILURES = {
    "resources",
    "protocol",
    "timeout",
    "exit-code",
    "signal",
    "core-dump",
    "watchdog",
    "start-limit-hit",
    "oom-kill",
    "exec-condition",
    "skip-condition",
}
# systemctl prints ...USecMonotonic properties as C-locale timespans, but
# ...TimestampMonotonic as integer microseconds.
_USEC = {
    "y": 31_557_600_000_000,
    "month": 2_629_800_000_000,
    "w": 604_800_000_000,
    "d": 86_400_000_000,
    "h": 3_600_000_000,
    "min": 60_000_000,
    "s": 1_000_000,
    "ms": 1_000,
    "us": 1,
}
_DURATION = re.compile(r"([0-9]{1,20})(?:\.([0-9]{1,6}))?([a-z]+)")


class _MonitorBusy(RuntimeError):
    """Another observation already owns the monitor lock."""


def _monotonic_usec(value: str) -> int:
    if re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    fields = value.split()
    if not fields:
        raise ValueError("missing monotonic timestamp")
    total = 0
    for field in fields:
        match = _DURATION.fullmatch(field)
        if match is None or match[3] not in _USEC:
            raise ValueError("invalid monotonic timestamp")
        whole, fraction, unit = match.groups()
        scale = _USEC[unit]
        total += int(whole) * scale
        if fraction:
            total += int(fraction) * scale // 10 ** len(fraction)
    return total


def _show(unit: str, extra: tuple[str, ...]) -> dict[str, str] | None:
    properties = ("LoadState", "ActiveState", *extra)
    try:
        result = subprocess.run(
            [
                "/usr/bin/systemctl",
                "--user",
                "show",
                "--no-pager",
                "--all",
                f"--property={','.join(properties)}",
                "--",
                unit,
            ],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=5,
            env=_manager_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    fields = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in properties or key in fields:
            raise ValueError("invalid systemctl response")
        fields[key] = value
    if not fields.get("LoadState") or not fields.get("ActiveState"):
        raise ValueError("incomplete systemctl response")
    if fields["LoadState"] == "loaded" and any(not fields.get(key) for key in extra):
        raise ValueError("incomplete systemctl response")
    return fields


def _health(
    args: argparse.Namespace,
    *,
    consumer_alarm_active: bool,
    consumer_completed: bool,
    consumer_failure_reason: str | None = None,
    consumer_exit_usec: int = 0,
) -> tuple[dict[str, str], bool, str | None, int]:
    problems = {}
    startup_grace = False
    max_age = args.max_timer_age_seconds * 1_000_000
    for kind, properties in (
        ("timer", _TIMER_PROPERTIES),
        ("consumer", _CONSUMER_PROPERTIES),
        ("dispatcher", ()),
    ):
        fields = _show(getattr(args, kind), properties)
        if fields is None:
            problems[kind] = "could not query unit with user systemd"
        elif fields["LoadState"] != "loaded":
            problems[kind] = "unit is not loaded"
        elif kind == "consumer":
            stamp = fields["ExecMainExitTimestampMonotonic"]
            if not re.fullmatch(r"[0-9]{1,20}", stamp):
                raise ValueError("invalid consumer exit timestamp")
            exited = int(stamp)
            if exited > time.monotonic_ns() // 1_000:
                raise ValueError("systemd monotonic timestamp is in the future")

            result = fields["Result"]
            active = fields["ActiveState"]
            failure = None
            if result != "success":
                failure = (
                    f"last consumer result: {result}"
                    if result in _SERVICE_FAILURES
                    else "last consumer result was unsuccessful"
                )
            elif active == "failed":
                failure = "consumer unit is failed"
            elif exited and (
                fields["ExecMainCode"] != "1" or fields["ExecMainStatus"] != "0"
            ):
                failure = "last consumer result was unsuccessful"

            if failure is not None:
                consumer_failure_reason = failure
                consumer_exit_usec = max(consumer_exit_usec, exited)
            elif (
                exited
                and active in {"active", "inactive"}
                and (consumer_failure_reason is None or exited > consumer_exit_usec)
            ):
                # A main exit is provisional until the service settles. A failure
                # can retain an earlier zero exit even after Result is reset.
                consumer_completed = True
                consumer_failure_reason = None
                consumer_exit_usec = max(consumer_exit_usec, exited)
                continue

            if consumer_failure_reason is not None:
                problems[kind] = consumer_failure_reason
            elif consumer_alarm_active or (
                not consumer_completed and not startup_grace
            ):
                problems[kind] = _NO_CONSUMER_COMPLETION
        elif fields["ActiveState"] != "active":
            problems[kind] = "unit is not active"
        elif kind == "timer":
            entered, last = (_monotonic_usec(fields[key]) for key in properties)
            now = time.monotonic_ns() // 1_000
            # Allow a newly started timer its first interval even if the host
            # has been up much longer. If neither timestamp is set, use uptime.
            anchor = max(entered, last)
            if anchor > now:
                raise ValueError("systemd monotonic timestamp is in the future")
            # A trigger can refresh timer health, but only the timer's start
            # grants grace for a consumer that has never completed.
            startup_grace = entered > 0 and now - entered <= max_age
            if now - anchor > max_age:
                problems[kind] = "timer has not triggered within the maximum age"
    if consumer_alarm_active and (problem := problems.get("consumer")):
        if problem != _NO_CONSUMER_COMPLETION:
            # Keep the current failure first without dropping the completion latch.
            problems["consumer"] = problem + _NO_CONSUMER_COMPLETION_SUFFIX
    return problems, consumer_completed, consumer_failure_reason, consumer_exit_usec


def _read_status(args: argparse.Namespace) -> tuple[dict | None, str | None]:
    try:
        report = native_intake_status._report(args)
    except (LaneRefused, OSError, RuntimeError, sqlite3.Error, ValueError):
        return None, "could not read native intake status"
    if not isinstance(report, dict):
        raise ValueError("invalid native intake status report")
    return report, None


def _check_state_scope(state: Path, inputs: tuple[Path, ...]) -> None:
    for path in inputs:
        for location in (path, path.resolve()):
            if location.is_relative_to(state) or state.is_relative_to(location):
                raise ValueError("monitor state overlaps an input")


def _check_private_file(directory: int, name: str, fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or not os.path.samestat(
            info, os.stat(name, dir_fd=directory, follow_symlinks=False)
        )
    ):
        raise ValueError("invalid private monitor file")


def _load_state(directory: int) -> dict:
    try:
        fd = os.open(_STATE, _READ, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        _check_private_file(directory, _STATE, fd)
        state = json.load(stream, object_pairs_hook=_unique_object)
        validate_state(state)
        return state


def _write_state(directory: int, state: dict) -> None:
    name = f".monitor-{secrets.token_hex(16)}.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(fd, 0o600)
            json.dump(state, stream, allow_nan=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(fd)
        os.replace(name, _STATE, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise
    os.fsync(directory)


def _observe(args: argparse.Namespace) -> None:
    with ExitStack() as stack:
        directory = stack.enter_context(_private_path(args.state, directory=True))
        inputs = tuple(getattr(args, name) for name in _INPUTS)
        _check_state_scope(args.state, inputs)
        lock = os.open(_LOCK, _READ | os.O_CREAT, 0o600, dir_fd=directory)
        stack.callback(os.close, lock)
        _check_private_file(directory, _LOCK, lock)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _MonitorBusy from None
        previous = _load_state(directory)
        boot = boot_id()
        prior_consumer = previous.get("consumer_observation")
        if prior_consumer is not None and (
            prior_consumer["boot"] != boot or prior_consumer["unit"] != args.consumer
        ):
            prior_consumer = None
        consumer_reason = previous.get("health", {}).get("consumer", "")
        health, completed, failure, exit_usec = _health(
            args,
            consumer_alarm_active=(
                consumer_reason == _NO_CONSUMER_COMPLETION
                or consumer_reason.endswith(_NO_CONSUMER_COMPLETION_SUFFIX)
            ),
            consumer_completed=(
                prior_consumer["completed"] if prior_consumer is not None else False
            ),
            consumer_failure_reason=(
                prior_consumer["failure"] if prior_consumer is not None else None
            ),
            consumer_exit_usec=(
                prior_consumer["exit_usec"] if prior_consumer is not None else 0
            ),
        )
        consumer_observation = (
            {
                "boot": boot,
                "unit": args.consumer,
                "completed": completed,
                "failure": failure,
                "exit_usec": exit_usec,
            }
            if completed or failure is not None
            else None
        )
        report, status_error = _read_status(args)
        if status_error:
            health["status"] = status_error
        state, events = evaluate(
            previous,
            report,
            health,
            time.time(),
            args.grace_seconds,
            scope=tuple(map(str, inputs)),
            consumer_observation=consumer_observation,
        )
        _check_private_file(directory, _LOCK, lock)
        if not os.path.samestat(os.fstat(directory), args.state.lstat()):
            raise ValueError("monitor state directory identity changed")
        _check_state_scope(args.state, inputs)
        # A crash before checkpointing can replay an event but must not
        # silently suppress one the monitor did not emit.
        for event in events:
            print(json.dumps(event, allow_nan=False, separators=(",", ":")), flush=True)
        if previous != state:
            _write_state(directory, state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in _INPUTS:
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument(
        "--state",
        required=True,
        type=Path,
        metavar="ABS",
        help="existing dedicated operator-owned 0700 directory for monitor.json and monitor.lock",
    )
    parser.add_argument(
        "--grace-seconds",
        type=int,
        default=600,
        help="seconds a request can remain in an intermediate phase (default: 600)",
    )
    parser.add_argument(
        "--max-timer-age-seconds",
        type=int,
        default=300,
        help=(
            "maximum seconds without an intake timer trigger and startup grace "
            "for a first consumer completion (default: 300)"
        ),
    )
    for kind, unit in _UNITS.items():
        parser.add_argument(f"--{kind}", default=unit)
    args = parser.parse_args(argv)
    for name in (*_INPUTS, "state"):
        if not getattr(args, name).is_absolute():
            parser.error(f"--{name} must be an absolute path")
    for kind in _UNITS:
        suffix = "timer" if kind == "timer" else "service"
        if not re.fullmatch(
            rf"[A-Za-z0-9_:][A-Za-z0-9_.:@-]*\.{suffix}", getattr(args, kind)
        ):
            parser.error(f"--{kind} must be a literal .{suffix} unit name")
    if args.grace_seconds < 0 or args.max_timer_age_seconds <= 0:
        parser.error("grace must be nonnegative and maximum timer age must be positive")
    args.check_base = True
    try:
        _observe(args)
    except _MonitorBusy:
        print("native_intake_monitor: monitor state is busy", file=sys.stderr)
        return 1
    except (LaneRefused, OSError, RuntimeError, ValueError):
        print("native_intake_monitor: could not complete observation", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
