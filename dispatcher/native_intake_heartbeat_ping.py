"""Send one HTTPS heartbeat using a URL read from a systemd credential file."""

import argparse
import os
import re
import ssl
import stat
import sys
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

_TIMEOUT = 5
_MAX_CREDENTIAL = 8192
_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?")
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_TARGET = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,;=:@/?-]|%[0-9A-Fa-f]{2})*")
_FAILURE = "Intake heartbeat failed."
_INVOCATION_ID = re.compile(r"[0-9a-f]{32}")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo argv, even when a URL was mistakenly passed on the command line.
        self.exit(2, f"{_FAILURE}\n")


def _read_credential(path: str) -> str:
    if not os.path.isabs(path):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError
        raw = stream.read(_MAX_CREDENTIAL + 1)
    if len(raw) > _MAX_CREDENTIAL:
        raise ValueError
    if raw.endswith(b"\n"):
        raw = raw[:-1].removesuffix(b"\r")
    return raw.decode("ascii")


def _endpoint(url: str) -> tuple[str, int, str]:
    # urlsplit silently strips some controls; reject them before parsing.
    if "#" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError
    parts = urlsplit(url)
    if parts.scheme != "https" or not _AUTHORITY.fullmatch(parts.netloc):
        raise ValueError
    host, port = parts.hostname, parts.port
    if not host or port == 0:
        raise ValueError
    if ":" not in host:
        dns_name = host.removesuffix(".")
        if len(dns_name) > 253 or any(
            not _DNS_LABEL.fullmatch(label) for label in dns_name.split(".")
        ):
            raise ValueError
    target = parts.path or "/"
    if "?" in url:
        target = f"{target}?{parts.query}"
    if not _TARGET.fullmatch(target):
        raise ValueError
    # Pass an explicit port so HTTPConnection does not parse the final segment
    # of an unbracketed IPv6 host as a port.
    return host, port or HTTPSConnection.default_port, target


def _ping(url: str) -> bool:
    host, port, target = _endpoint(url)
    # Direct HTTPS: no proxy environment or redirect handlers. Use system trust
    # without opting into SSLKEYLOGFILE writes via create_default_context().
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with closing(
        HTTPSConnection(host, port, timeout=_TIMEOUT, context=context)
    ) as conn:
        conn.request("GET", target)
        with conn.getresponse() as response:
            return 200 <= response.status < 300


def _monitor_succeeded() -> bool:
    # systemd supplies these values to the monitor's OnSuccess= handler.
    invocation_id = os.environ.get("MONITOR_INVOCATION_ID", "")
    return (
        os.environ.get("MONITOR_UNIT") == "zerofactory-intake-monitor.service"
        and os.environ.get("MONITOR_SERVICE_RESULT") == "success"
        and os.environ.get("MONITOR_EXIT_CODE") == "exited"
        and os.environ.get("MONITOR_EXIT_STATUS") == "0"
        and _INVOCATION_ID.fullmatch(invocation_id) is not None
        and invocation_id != "0" * 32
    )


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--credential-file", required=True, metavar="ABS")
    args = parser.parse_args(argv)
    if not _monitor_succeeded():
        print(_FAILURE, file=sys.stderr)
        return 1

    try:
        if _ping(_read_credential(args.credential_file)):
            print("Intake heartbeat sent.")
            return 0
    except (OSError, HTTPException, ValueError):
        # Error messages and HTTP metadata can contain parts of the secret URL.
        pass
    print(_FAILURE, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
