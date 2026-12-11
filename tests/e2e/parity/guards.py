"""Safety guards for the parity harness: pure checks that raise
:class:`GuardRefused` before the harness starts any process.
"""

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
    """The real Hermes root this process would resolve to.

    Mirrors ``hermes_constants._hermes_root_of``: ``HERMES_HOME`` wins, but a
    home below the native ``~/.hermes`` resolves to that root, and a custom
    ``<root>/profiles/<name>`` home resolves to ``<root>``.
    """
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
    """Refuse a throwaway home that is or sits below the real Hermes root.

    Hermes maps any home below the root onto the root itself.
    """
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
    """Refuse any argv beyond the allowlisted commands, before it spawns.

    ``systemctl`` is refused outright; every ``hermes ...`` argv must be a
    plain ``hermes dashboard`` start using only the known flags above —
    ``hermes webapp``, gateway commands, ``register``/``password``, profile
    routing and unknown flags all refuse.
    """
    program = Path(str(argv[0]) if argv else "").name
    if program == "systemctl":
        raise GuardRefused(
            "Refusing to run systemctl; it is never part of the harness."
        )
    for index, token in enumerate(argv):
        if str(token) != "hermes" and Path(str(token)).name != "hermes":
            continue
        rest = [str(item) for item in argv[index + 1 :]]
        if rest and rest[0] in ("--version", "--help"):
            return argv
        if not rest or rest[0] != "dashboard":
            subcommand = rest[0] if rest else "(no subcommand)"
            raise GuardRefused(
                f"Refusing to spawn `hermes {subcommand}`; the harness only ever starts `hermes dashboard --host ... --isolated` — never `hermes webapp`, `hermes gateway install|migrate`, `hermes dashboard register|password` or anything else."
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
