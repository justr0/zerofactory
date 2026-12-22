"""Relay native intake monitor alerts to the local desktop."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from html import escape
from pathlib import Path

from .native_intake_heartbeat import MonitorStatus, monitor_status
from .native_intake_queue import _private_path
from .native_intake_systemd import _manager_env
from .native_lane import LaneRefused

_SOURCE = "zerofactory-intake-monitor.service"
_STATE = "delivery.json"
_LOCK = "delivery.lock"
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CURSOR = re.compile(r"[!-~]{1,1024}")
_TRANSITIONS = ("alert", "resolved", "unwatched")
_BATCH_SIZE = 16


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _valid_cursor(value: object) -> bool:
    return isinstance(value, str) and _CURSOR.fullmatch(value) is not None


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
        raise ValueError("invalid private delivery file")


def _load_state(directory: int, unit: str) -> dict | None:
    try:
        fd = os.open(_STATE, _READ, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        _check_private_file(directory, _STATE, fd)
        state = json.load(stream, object_pairs_hook=_unique_object)
    if not (
        isinstance(state, dict)
        and state.keys() == {"source_unit", "cursor", "outage"}
        and state["source_unit"] == unit
        and (state["cursor"] is None or _valid_cursor(state["cursor"]))
        and type(state["outage"]) is bool
    ):
        raise ValueError("invalid delivery state or different source unit")
    return state


def _write_state(directory: int, state: dict) -> None:
    name = f".delivery-{secrets.token_hex(16)}.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(fd, 0o600)
            json.dump(state, stream, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(fd)
        os.replace(name, _STATE, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise
    os.fsync(directory)


def _journal(unit: str, cursor: str | None):
    fields = {
        "_SYSTEMD_USER_UNIT": unit,
        "_TRANSPORT": "stdout",
        "_UID": str(os.geteuid()),
    }
    command = [
        "/usr/bin/journalctl",
        "--user",
        "--quiet",
        "--no-pager",
        "--output=json",
        "--output-fields=" + ",".join(("MESSAGE", *fields)),
        "--all",
        # The plus sign bounds the oldest unread entries, not the journal tail.
        f"--lines=+{_BATCH_SIZE}",
    ]
    if cursor is not None:
        command.append(f"--after-cursor={cursor}")
    result = subprocess.run(
        [*command, *(f"{key}={value}" for key, value in fields.items())],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_manager_env(),
        timeout=10,
    )
    for line in result.stdout.splitlines():
        record = json.loads(line, object_pairs_hook=_unique_object)
        if not (
            isinstance(record, dict)
            and all(record.get(key) == value for key, value in fields.items())
            and _valid_cursor(record.get("__CURSOR"))
        ):
            raise ValueError("invalid source journal record")
        yield record["__CURSOR"], _event(record.get("MESSAGE"))


def _event(message: object) -> tuple[str, str, str, str] | None:
    if not isinstance(message, str):
        return None
    try:
        event = json.loads(message, object_pairs_hook=_unique_object)
    except json.JSONDecodeError:
        return None  # Ordinary non-JSON stdout is not a notification.
    if not isinstance(event, dict) or event.get("event") not in _TRANSITIONS:
        return None
    text = tuple(event.get(key) for key in ("kind", "subject", "reason"))
    if not all(isinstance(part, str) and part.strip() for part in text):
        raise ValueError("invalid monitor event")
    return event["event"], *text


def _plain(text: str) -> str:
    # Keep fields on one line and do not let task data become notification markup.
    return escape("".join(char if char.isprintable() else " " for char in text))


def _notify(transition: str, body: str) -> int:
    result = subprocess.run(
        [
            "/usr/bin/notify-send",
            "--app-name=ZeroFactory",
            "--print-id",
            "--",
            f"Native intake {'handoff' if transition == 'unwatched' else transition}",
            body,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={**_manager_env(), "LANG": "C.UTF-8"},
        timeout=5,
    )
    value = result.stdout.strip()
    if not re.fullmatch(rb"[1-9][0-9]{0,9}", value) or int(value) > 0xFFFFFFFF:
        raise ValueError("desktop daemon did not acknowledge notification")
    return int(value)


def _deliver(args: argparse.Namespace, directory: int, lock: int) -> None:
    def check_directory() -> None:
        _check_private_file(directory, _LOCK, lock)
        if not os.path.samestat(os.fstat(directory), args.state.lstat()):
            raise ValueError("delivery state directory identity changed")

    def checkpoint(
        transition: str | None = None, channel: str = "", body: str = "", **updates
    ) -> None:
        check_directory()
        notification_id = None
        if transition is not None:
            notification_id = _notify(transition, body)
            # A crash after acknowledgement and before the checkpoint can replay
            # the notification on the next run.
            check_directory()
        state.update(updates)
        _write_state(directory, state)
        if notification_id is not None:
            print(
                f"native_intake_delivery: delivered {transition} {channel} "
                f"id={notification_id}",
                flush=True,
            )

    previous = _load_state(directory, args.source_unit)
    state = previous or {
        "source_unit": args.source_unit,
        "cursor": None,
        "outage": False,
    }
    status = monitor_status(args.source_unit, args.max_silence_seconds)
    if isinstance(status, str) and not state["outage"]:
        checkpoint(
            "alert",
            "watchdog",
            f"{_plain(args.source_unit)}: {_plain(status)}",
            outage=True,
        )
    elif status is MonitorStatus.HEALTHY and state["outage"]:
        checkpoint(
            "resolved",
            "watchdog",
            f"{_plain(args.source_unit)}: monitor is completing again",
            outage=False,
        )
    for cursor, event in _journal(args.source_unit, state["cursor"]):
        if event is None:
            checkpoint(cursor=cursor)
        else:
            transition, kind, subject, reason = event
            checkpoint(
                transition,
                "journal",
                f"{_plain(kind)} / {_plain(subject)}: {_plain(reason)}",
                cursor=cursor,
            )
    if previous is None and state["cursor"] is None and not state["outage"]:
        # A successful quiet first run still binds this directory to the unit.
        checkpoint()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--state",
        type=Path,
        metavar="ABS",
        required=True,
        help="existing dedicated operator-owned 0700 delivery directory",
    )
    parser.add_argument("--source-unit", default=_SOURCE)
    parser.add_argument("--max-silence-seconds", default=360, type=int)
    args = parser.parse_args(argv)
    if not args.state.is_absolute():
        parser.error("--state must be an absolute path")
    if not re.fullmatch(r"[A-Za-z0-9_:][A-Za-z0-9_.:@-]*\.service", args.source_unit):
        parser.error("--source-unit must be a literal .service unit name")
    if args.max_silence_seconds <= 0:
        parser.error("--max-silence-seconds must be positive")
    try:
        with _private_path(args.state, directory=True) as directory:
            lock = os.open(_LOCK, _READ | os.O_CREAT, 0o600, dir_fd=directory)
            try:
                _check_private_file(directory, _LOCK, lock)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _deliver(args, directory, lock)
            finally:
                os.close(lock)
    except (LaneRefused, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print("native_intake_delivery: could not complete delivery", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
