"""Safety guards: pure checks raising :class:`GuardRefused` before the
harness starts any process."""

from __future__ import annotations

import os
import socket
from pathlib import Path


class GuardRefused(RuntimeError):
    """The harness refused to start before spawning any process."""


class RunRefused(RuntimeError):
    """The environment cannot run the harness (missing tooling)."""


def native_hermes_root() -> Path:
    """The native Hermes root: Hermes collapses any home below it onto it."""
    return (Path.home() / ".hermes").resolve()


def resolve_default_home() -> Path:
    """The real Hermes root, mirroring ``hermes_constants._hermes_root_of``:
    a home below ``~/.hermes`` resolves to that root; ``HERMES_HOME`` wins."""
    native = native_hermes_root()
    raw = os.environ.get("HERMES_HOME")
    if not raw:
        return native
    resolved = Path(raw).expanduser().resolve()
    if resolved.is_relative_to(native):
        return native
    if resolved.parent.name == "profiles":
        return resolved.parent.parent
    return resolved


def guard_hermes_home(candidate: Path, default_home: Path) -> Path:
    """Refuse a throwaway home that is or sits below the real Hermes root."""
    resolved = candidate.expanduser().resolve()
    real = default_home.expanduser().resolve()
    if resolved.is_relative_to(real):
        raise GuardRefused(
            f"Refusing to run: the harness home {resolved} is or sits inside the real Hermes root. The harness must only ever use a throwaway home under its own temporary directory."
        )
    return resolved


def guard_database_path(candidate: Path, live_db: Path) -> Path:
    """Refuse a run whose board database is the live factory database."""
    resolved = candidate.expanduser().resolve()
    if resolved == live_db.expanduser().resolve():
        raise GuardRefused(
            f"Refusing to run: the harness database {resolved} is the live Zero Factory board database. The harness must only write its own throwaway database."
        )
    return resolved


def guard_report_path(candidate: Path, live_db: Path) -> Path:
    """Validate an explicit ``--json`` destination before any spawn: never
    an existing file or any symlink, never the live factory database."""
    absolute = Path(os.path.abspath(os.path.expanduser(candidate)))
    if os.path.lexists(absolute):
        raise GuardRefused(
            f"Refusing to run: the report path {absolute} already exists (file or symlink); the harness never overwrites."
        )
    if os.path.realpath(absolute) != str(absolute):
        raise GuardRefused(
            f"Refusing to run: the report path {absolute} contains a symlink; the harness never follows one to a report destination."
        )
    if absolute.resolve() == live_db.expanduser().resolve():
        raise GuardRefused(
            f"Refusing to run: the report path {absolute} is the live Zero Factory board database."
        )
    return absolute


def guard_port_free(port: int, host: str = "127.0.0.1") -> int:
    """Refuse a run when a host port the harness needs is already taken."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise GuardRefused(
                f"Refusing to run: loopback port {port} is already taken ({exc}). The harness does not share ports."
            ) from exc
    return port


def allocate_free_port(host: str = "127.0.0.1") -> int:
    """Reserve a fresh loopback port the OS reports as free."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


#: The only ``hermes dashboard`` flags allowed, with per-flag value counts.
HERMES_DASHBOARD_FLAGS: dict[str, int] = {
    "--host": 1,
    "--port": 1,
    "--skip-build": 0,
    "--no-open": 0,
    "--isolated": 0,
}


def assert_permitted_command(argv: list[str]) -> list[str]:
    """Refuse any argv beyond the allowlist, before it spawns: ``hermes
    dashboard`` with known flags only — never webapp, gateway, register/
    password, profiles or unknown flags; ``systemctl`` is refused."""
    program = Path(str(argv[0]) if argv else "").name
    if program == "systemctl":
        raise GuardRefused(
            "Refusing to run systemctl; it is never part of the harness."
        )
    for index, token in enumerate(argv):
        if str(token) != "hermes" and Path(str(token)).name != "hermes":
            continue
        rest = [str(item) for item in argv[index + 1 :]]
        if not rest or rest[0] != "dashboard":
            subcommand = rest[0] if rest else "(no subcommand)"
            raise GuardRefused(
                f"Refusing to spawn `hermes {subcommand}`; the harness only starts `hermes dashboard --isolated` — never webapp, gateway or register|password commands."
            )
        cursor = 1
        while cursor < len(rest):
            flag = rest[cursor]
            values = HERMES_DASHBOARD_FLAGS.get(flag)
            if values is None:
                raise GuardRefused(
                    f"Refusing to pass `{flag}` to `hermes dashboard`; the harness may only start a dashboard server with known flags."
                )
            cursor += 1 + values
        return argv
    return argv
