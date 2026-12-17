from __future__ import annotations

import os
import socket
from contextlib import ExitStack
from pathlib import Path


class GuardRefused(RuntimeError):
    pass


class RunRefused(RuntimeError):
    pass


def native_hermes_root() -> Path:
    return (Path.home() / ".hermes").resolve()


def resolve_default_home() -> Path:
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
    resolved = candidate.expanduser().resolve()
    real = default_home.expanduser().resolve()
    if resolved.is_relative_to(real):
        raise GuardRefused(f"harness home is inside the real Hermes root: {resolved}")
    return resolved


def guard_database_path(candidate: Path, live_db: Path) -> Path:
    resolved = candidate.expanduser().resolve()
    if resolved == live_db.expanduser().resolve():
        raise GuardRefused(f"harness database is the live factory DB: {resolved}")
    return resolved


def guard_port_free(port: int, host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise GuardRefused(f"loopback port {port} already taken: {exc}") from exc
    return port


def allocate_free_ports(count: int, host: str = "127.0.0.1") -> list[int]:
    ports: list[int] = []
    with ExitStack() as stack:
        for _ in range(count):
            sock = stack.enter_context(
                socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            )
            sock.bind((host, 0))
            ports.append(int(sock.getsockname()[1]))
    return ports


HERMES_DASHBOARD_FLAGS: dict[str, int] = {
    "--host": 1,
    "--port": 1,
    "--skip-build": 0,
    "--no-open": 0,
    "--isolated": 0,
}


#: ``hermes gateway run`` spawns the scratch gateway in the foreground; no flags are needed.
HERMES_GATEWAY_RUN_ARGV = ("gateway", "run")


def assert_permitted_command(argv: list[str]) -> list[str]:
    program = Path(str(argv[0]) if argv else "").name
    if program == "systemctl":
        raise GuardRefused("systemctl is never permitted")
    for index, token in enumerate(argv):
        if str(token) != "hermes" and Path(str(token)).name != "hermes":
            continue
        rest = [str(item) for item in argv[index + 1 :]]
        if index == 0 and tuple(rest) == HERMES_GATEWAY_RUN_ARGV:
            return argv
        if not rest or rest[0] != "dashboard":
            subcommand = rest[0] if rest else "(no subcommand)"
            raise GuardRefused(f"hermes {subcommand} is not permitted")
        cursor = 1
        while cursor < len(rest):
            flag = rest[cursor]
            values = HERMES_DASHBOARD_FLAGS.get(flag)
            if values is None:
                raise GuardRefused(f"dashboard flag {flag} is not permitted")
            cursor += 1 + values
        return argv
    return argv
