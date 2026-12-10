"""Safety guards for the parity harness.

Every guard is a pure check that raises :class:`GuardRefused` before the
harness starts any process. The runner calls them in order before spawning
hosts; unit tests (``test_parity_guards.py``) prove each refusal with fake
"real" paths and no process started.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path


class GuardRefused(RuntimeError):
    """The harness refused to start before spawning any process."""


class RunRefused(RuntimeError):
    """The environment cannot run the harness (missing tooling)."""


def resolve_default_home() -> Path:
    """The real Hermes default home this process would resolve to.

    ``HERMES_HOME`` wins exactly as Hermes itself resolves it; without it the
    default ``~/.hermes`` applies.
    """
    raw = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(raw).expanduser().resolve()


def guard_hermes_home(candidate: Path, default_home: Path) -> Path:
    """Refuse a run whose throwaway home is the real default home."""
    resolved = candidate.expanduser().resolve()
    if resolved == default_home.expanduser().resolve():
        raise GuardRefused(
            f"Refusing to run: the harness home {resolved} is the real "
            "Hermes default home. The harness must only ever use a throwaway "
            "home under its own temporary directory."
        )
    return resolved


def guard_database_path(candidate: Path, live_db: Path) -> Path:
    """Refuse a run whose board database is the live factory database."""
    resolved = candidate.expanduser().resolve()
    if resolved == live_db.expanduser().resolve():
        raise GuardRefused(
            f"Refusing to run: the harness database {resolved} is the live "
            "Zero Factory board database. The harness must only write its "
            "own throwaway database."
        )
    return resolved


def guard_port_free(port: int, host: str = "127.0.0.1") -> int:
    """Refuse a run when a host port the harness needs is already taken."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise GuardRefused(
                f"Refusing to run: loopback port {port} is already taken "
                f"({exc}). The harness does not share ports."
            ) from exc
    return port


def allocate_free_port(host: str = "127.0.0.1") -> int:
    """Reserve a fresh loopback port the OS reports as free."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


#: ``argv`` shapes the harness must never spawn. Pairs are matched anywhere
#: after a ``hermes`` binary token; ``systemctl`` is refused outright.
FORBIDDEN_HERMES_SUBCOMMANDS: dict[str, set[str]] = {
    "dashboard": {"register", "password"},
    "gateway": {"install", "migrate"},
    "webapp": set(),
}


def assert_permitted_command(argv: list[str]) -> list[str]:
    """Refuse the forbidden host-management commands before they spawn.

    The harness drives the legacy dashboard and the standalone server only;
    it must never call ``hermes webapp``, ``hermes gateway install``,
    ``hermes gateway migrate``, ``hermes dashboard register``,
    ``hermes dashboard password`` or ``systemctl``.
    """
    program = Path(str(argv[0]) if argv else "").name
    if program == "systemctl":
        raise GuardRefused(
            "Refusing to run systemctl; it is never part of the harness."
        )
    for index, token in enumerate(argv):
        if str(token) != "hermes" and Path(str(token)).name != "hermes":
            continue
        subcommand = str(argv[index + 1]) if index + 1 < len(argv) else ""
        if subcommand == "webapp":
            raise GuardRefused(
                "Refusing to call `hermes webapp`; the Webapp host driver task has not landed."
            )
        nested = FORBIDDEN_HERMES_SUBCOMMANDS.get(subcommand)
        if nested is None:
            continue
        argument = str(argv[index + 2]) if index + 2 < len(argv) else ""
        if not nested or argument in nested:
            raise GuardRefused(
                f"Refusing to call `hermes {subcommand} {argument}`; the harness "
                "never registers dashboards, sets passwords or migrates gateways."
            )
    return argv
