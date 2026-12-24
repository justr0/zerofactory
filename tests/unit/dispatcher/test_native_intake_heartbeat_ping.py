"""Exercise the heartbeat CLI and wire contract without opening a socket."""

import io
import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from dispatcher import native_intake_heartbeat_ping as ping

_URL = "https://heartbeat.example.invalid:8443/ping/private-id?token=private%26value"
_MONITOR_ENV = {
    "MONITOR_UNIT": "zerofactory-intake-monitor.service",
    "MONITOR_SERVICE_RESULT": "success",
    "MONITOR_EXIT_CODE": "exited",
    "MONITOR_EXIT_STATUS": "0",
    "MONITOR_INVOCATION_ID": "6ab9af147b8c4a3ebe36e7a5f8611697",
}


@pytest.fixture(autouse=True)
def monitor_environment(monkeypatch):
    for name, value in _MONITOR_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def credential(tmp_path):
    path = tmp_path / "heartbeat-url"
    path.write_bytes(_URL.encode() + b"\n")
    path.chmod(0o400)
    return path


class _Wire:
    def __init__(self):
        self.response = b"HTTP/1.1 204 No Content\r\n\r\n"
        self.requests = []
        self.connections = []
        self.tls = []
        self.error = None

    def connect(self, address, timeout, source_address):
        self.connections.append((address, timeout))
        if self.error is not None:
            raise self.error
        return self

    def setsockopt(self, level, option, value):
        pass

    def sendall(self, data):
        self.requests.append(data)

    def makefile(self, mode):
        if isinstance(self.response, OSError):
            raise self.response
        return io.BytesIO(self.response)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def wire(monkeypatch):
    wire = _Wire()

    def wrap_socket(context, sock, *, server_hostname):
        assert sock is wire
        wire.tls.append((server_hostname, context.check_hostname, context.verify_mode))
        return wire

    monkeypatch.setattr(socket, "create_connection", wire.connect)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    return wire


@pytest.mark.parametrize(
    ("overrides", "missing"),
    [
        ({}, tuple(_MONITOR_ENV)),
        *(({}, (name,)) for name in _MONITOR_ENV),
        ({"MONITOR_UNIT": "other.service"}, ()),
        ({"MONITOR_SERVICE_RESULT": "exit-code"}, ()),
        ({"MONITOR_EXIT_CODE": "killed"}, ()),
        ({"MONITOR_EXIT_STATUS": "1"}, ()),
        ({"MONITOR_INVOCATION_ID": "0" * 32}, ()),
        ({"MONITOR_INVOCATION_ID": "A" * 32}, ()),
        ({"MONITOR_INVOCATION_ID": "a" * 31}, ()),
        ({"MONITOR_INVOCATION_ID": "g" * 32}, ()),
        ({"MONITOR_INVOCATION_ID": "a" * 32 + "\n"}, ()),
    ],
)
def test_untrusted_monitor_event_never_reads_credential_or_connects(
    overrides, missing, credential, monkeypatch, wire, capsys
):
    for name in missing:
        monkeypatch.delenv(name)
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)

    def unexpected_read(path):
        pytest.fail("Read credential without a successful monitor event")

    monkeypatch.setattr(ping, "_read_credential", unexpected_read)
    assert ping.main(["--credential-file", str(credential)]) == 1
    assert not wire.connections
    assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")


def test_success_sends_one_empty_get_using_tls_directly(
    credential, monkeypatch, wire, capsys
):
    monkeypatch.setenv("https_proxy", "http://proxy.example.invalid:8080")
    keylog = credential.parent / "tls-keys"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    assert ping.main(["--credential-file", str(credential)]) == 0
    assert wire.connections == [(("heartbeat.example.invalid", 8443), 5)]
    assert wire.tls == [("heartbeat.example.invalid", True, ssl.CERT_REQUIRED)]
    (request,) = wire.requests
    headers, body = request.split(b"\r\n\r\n", 1)
    assert headers.splitlines()[0] == (
        b"GET /ping/private-id?token=private%26value HTTP/1.1"
    )
    assert b"\r\nHost: heartbeat.example.invalid:8443" in headers
    assert body == b""
    assert not keylog.exists()
    assert capsys.readouterr() == ("Intake heartbeat sent.\n", "")


@pytest.mark.parametrize(
    "status, extra_headers",
    [
        (301, b"Location: https://redirect.example.invalid/private-id\r\n"),
        (307, b"Location: /another/private-id\r\n"),
        (503, b""),
    ],
)
def test_http_failure_does_not_follow_location_or_echo_metadata(
    status, extra_headers, credential, wire, capsys
):
    wire.response = (
        f"HTTP/1.1 {status} {_URL}\r\n".encode()
        + extra_headers
        + b"\r\nprivate error details"
    )
    assert ping.main(["--credential-file", str(credential)]) == 1
    assert len(wire.connections) == len(wire.requests) == 1
    assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")


@pytest.mark.parametrize(
    "error", [TimeoutError(_URL), ssl.SSLCertVerificationError(_URL), OSError(_URL)]
)
def test_transport_failure_does_not_retry_or_echo_error(
    error, credential, wire, capsys
):
    wire.error = error
    assert ping.main(["--credential-file", str(credential)]) == 1
    assert wire.connections == [(("heartbeat.example.invalid", 8443), 5)]
    assert not wire.requests
    assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")


@pytest.mark.parametrize("response", [TimeoutError(_URL), _URL.encode() + b"\r\n"])
def test_unusable_response_does_not_retry_or_echo_error(
    response, credential, wire, capsys
):
    wire.response = response
    assert ping.main(["--credential-file", str(credential)]) == 1
    assert len(wire.connections) == len(wire.requests) == 1
    assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"https://heartbeat.example.invalid/\xff",
        b"http://heartbeat.example.invalid/private-id",
        b"//heartbeat.example.invalid/private-id",
        b"https:///private-id",
        b"https://user:password@heartbeat.example.invalid/private-id",
        b"https://heartbeat.example.invalid/private-id#",
        b"https://heartbeat.example.invalid/priv\tate-id",
        b" https://heartbeat.example.invalid/private-id",
        b"https://heartbeat.example.invalid/private-id\r",
        b"https://heartbeat.example.invalid/private-id\n\r\n",
        b"https://heartbeat.example.invalid/one\nhttps://heartbeat.example.invalid/two",
        b"https://heartbeat.example.invalid:0/private-id",
        b"https://heartbeat.example.invalid:65536/private-id",
        b"https://[::1]unexpected/private-id",
        b"https://heartbeat..example.invalid/private-id",
        b"https://heartbeat.example.invalid/private%xyid",
        b"https://heartbeat.example.invalid/private\\id",
        b"https://heartbeat.example.invalid/" + b"a" * 8192,
    ],
)
def test_malformed_credential_never_opens_connection(data, credential, wire, capsys):
    credential.chmod(0o600)
    credential.write_bytes(data)
    assert ping.main(["--credential-file", str(credential)]) == 1
    assert not wire.connections
    assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")


@pytest.mark.parametrize("ending", [b"", b"\r\n"])
def test_valid_credential_supports_ipv6_and_query_without_path(
    ending, credential, wire, capsys
):
    credential.chmod(0o600)
    credential.write_bytes(b"https://[::1]?token=private" + ending)
    assert ping.main(["--credential-file", str(credential)]) == 0
    assert wire.connections == [(("::1", 443), 5)]
    assert wire.requests[0].startswith(b"GET /?token=private HTTP/1.1\r\n")
    assert b"\r\nHost: [::1]\r\n" in wire.requests[0]
    assert capsys.readouterr() == ("Intake heartbeat sent.\n", "")


def test_credential_files_must_be_absolute_private_and_regular(
    credential, tmp_path, monkeypatch, wire, capsys
):
    monkeypatch.chdir(tmp_path)
    credential.chmod(0o644)
    symlink = tmp_path / "symlink"
    private = tmp_path / "private"
    private.write_text(_URL)
    private.chmod(0o400)
    symlink.symlink_to(private)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo, 0o600)
    for path in (
        credential,
        symlink,
        fifo,
        tmp_path,
        private.name,
        tmp_path / "missing",
    ):
        assert ping.main(["--credential-file", str(path)]) == 1
        assert capsys.readouterr() == ("", "Intake heartbeat failed.\n")
    assert not wire.connections


def test_standalone_cli_does_not_echo_unknown_arguments(tmp_path, credential):
    script = Path(ping.__file__).resolve()
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--credential-file",
            str(credential),
            f"--url={_URL}",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "Intake heartbeat failed.\n"
