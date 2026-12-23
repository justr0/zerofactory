"""Run an offline builder and local packager in successive native sandboxes."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path

from checkout_handoff import TERMINAL_ROLE, CheckoutHandoff, Generation, HandoffRefused
from native_worker import (
    _PACKAGER_ROLE,
    _WRITER,
    _Broker,
    _open_stream,
    _private_file,
    _relay,
    _valid_intake_id,
)


_RECEIPT = "pipeline.json"
_FINALIZED = "finalized:"
_TERMINAL = {
    (2, "build_failed"),
    (2, "cancelled"),
    (3, "cancelled"),
    (3, "incomplete"),
    (3, "packaged"),
}
PACKAGE_BUNDLE_NAME = "zf-native-export.bundle"

_PACKAGE = rf"""
/usr/bin/python3 -I -S -c 'import os, sys; os.execvp(sys.argv[1], sys.argv[1:])' "$@"
if [ ! -d .git ] || [ -L .git ] || [ -e .git/commondir ] || [ -L .git/commondir ]; then
    echo 'packaging requires an ordinary checkout with a .git directory' >&2
    exit 1
fi
export GIT_DIR=/workspace/.git GIT_WORK_TREE=/workspace
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME='ZeroFactory Native Packager' GIT_AUTHOR_EMAIL='native-packager@zerofactory.invalid'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
package_git() {{
    /usr/bin/git -c core.hooksPath=/dev/null -c core.fsmonitor=false \
        -c maintenance.auto=false -c gc.auto=0 "$@"
}}
package_git add -A
package_git commit --no-gpg-sign -m 'Package native build'
export GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null
if package_git rev-parse --verify --quiet 'HEAD^2' >/dev/null; then
    echo 'packaging requires a single-parent commit' >&2
    exit 1
fi
package_git bundle create ".git/{PACKAGE_BUNDLE_NAME}" 'HEAD^..HEAD'
"""


def _ordinary_checkout(workspace_fd: int) -> None:
    try:
        git_fd = os.open(
            ".git", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=workspace_fd
        )
    except OSError as error:
        raise HandoffRefused(
            "an ordinary checkout with an actual .git directory is required"
        ) from error
    try:
        try:
            os.stat("commondir", dir_fd=git_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise HandoffRefused("a checkout with a shared Git directory is not supported")
    finally:
        os.close(git_fd)


def _snapshot(generation: Generation, phase: str) -> dict[str, str | int]:
    return {
        "incarnation": generation.incarnation,
        "number": generation.number,
        "phase": phase,
    }


class _Pipeline:
    """Access phase receipts only while the pipeline broker holds its flock."""

    def __init__(self, broker: _Broker) -> None:
        self.broker = broker
        self.ledger: CheckoutHandoff = broker.ledger
        self.generation = broker.generation
        self.state_fd = broker.state.fd
        self.receipt = self._read_receipt()
        if self.receipt is not None:
            # Recover a visible receipt whose writer did not finish syncing its rename.
            os.fsync(self.state_fd)

    def _read_receipt(self) -> tuple[str, int] | None:
        generation = self.generation
        try:
            fd = os.open(
                _RECEIPT,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self.state_fd,
            )
        except FileNotFoundError:
            if generation.number in (1, 3):
                return None
            raise HandoffRefused(
                "pipeline receipt is missing for the current generation"
            ) from None
        with os.fdopen(fd, "rb") as file:
            _private_file(os.fstat(file.fileno()), _RECEIPT)
            receipt = json.load(file)
        if not isinstance(receipt, dict) or type(receipt.get("number")) is not int:
            raise HandoffRefused("invalid pipeline receipt")
        phase = receipt.get("phase")
        if (
            isinstance(phase, str)
            and phase.startswith(_FINALIZED)
            and (generation.number, phase.removeprefix(_FINALIZED)) in _TERMINAL
            and receipt == _snapshot(generation, phase)
        ):
            return phase, generation.number
        for phase, number, current in (
            ("build_ok", 1, (1, 2, 3)),
            ("package_ok", 3, (3,)),
            ("build_failed", 1, (1, 2)),
            ("cancelled", 1, (1, 2)),
            ("cancelled", 2, (2, 3)),
        ):
            if generation.number in current and receipt == _snapshot(
                replace(generation, number=number), phase
            ):
                return phase, number
        raise HandoffRefused("pipeline receipt does not match the current generation")

    def _record(self, generation: Generation, phase: str) -> None:
        temp = "pipeline.tmp"
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=self.state_fd)
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.state_fd
        )
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(_snapshot(generation, phase), file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(
                temp, _RECEIPT, src_dir_fd=self.state_fd, dst_dir_fd=self.state_fd
            )
            try:
                os.fsync(self.state_fd)
            except OSError:
                # Do not discard a visible fence on an uncertain directory sync.
                if phase != "cancelled" and not phase.startswith(_FINALIZED):
                    os.unlink(_RECEIPT, dir_fd=self.state_fd)
                raise
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=self.state_fd)

    def _advance(self, generation: Generation, *, role: str) -> Generation:
        successor = self.broker.advance(generation, role=role)
        if successor != replace(generation, number=generation.number + 1):
            raise HandoffRefused(
                "broker did not grant the exact next pipeline generation"
            )
        return successor

    def status(self) -> str:
        generation = self.generation
        if self.receipt is not None:
            phase, number = self.receipt
            if phase.startswith(_FINALIZED):
                self.broker.require_quiescent(generation)
                return phase.removeprefix(_FINALIZED)
            if phase == "cancelled":
                return "cancelling" if generation.number == number else "cancelled"
            if phase == "build_failed":
                return (
                    "drain_required" if generation.number == number else "build_failed"
                )
            if phase == "package_ok":
                return "packaged"
        if generation.number == 3:
            return "incomplete"
        if generation.number == 1 and self.receipt == ("build_ok", 1):
            return "built"
        admitted = self.ledger.writer_registered(generation, _WRITER)
        if generation.number == 1:
            return "building" if admitted else "ready"
        return "packaging" if admitted else "built"

    def finalize(self, incarnation: str, number: int) -> tuple[Generation, str]:
        generation = self.broker.expect(incarnation, number)
        phase = self.status()
        if (number, phase) not in _TERMINAL:
            raise HandoffRefused("finalization requires a drained terminal pipeline")
        sealed = _FINALIZED + phase
        if self.receipt != (sealed, number):
            self.broker.require_quiescent(generation)
            self._record(generation, sealed)
        return generation, phase

    def _require_mutable(self) -> None:
        if self.receipt is not None and self.receipt[0].startswith(_FINALIZED):
            raise HandoffRefused("pipeline is finalized")

    def prepare(self, action: str, incarnation: str, number: int) -> Generation:
        self._require_mutable()
        if number != 1 or incarnation != self.generation.incarnation:
            raise HandoffRefused("use the exact original generation-1 builder ticket")
        if action == "dispatch":
            generation = self.broker.expect(incarnation, number)
            if self.receipt is not None:
                raise HandoffRefused("builder generation already has a phase receipt")
            return generation
        generation = self.generation
        if self.receipt != ("build_ok", 1) or generation.number not in (1, 2):
            raise HandoffRefused(
                "packaging requires an exact successful builder receipt and an unused packager"
            )
        if generation.number == 1:
            generation = self._advance(generation, role=_PACKAGER_ROLE)
        _ordinary_checkout(self.broker.workspace.fd)
        return generation

    def complete(self, finished: Generation, code: int) -> tuple[Generation, str]:
        self._require_mutable()
        generation = self.broker.expect(finished.incarnation, finished.number)
        expected = None if generation.number == 1 else ("build_ok", 1)
        if self.receipt != expected or not self.ledger.writer_registered(
            generation, _WRITER
        ):
            raise HandoffRefused(
                "completed command no longer has exact pipeline authority"
            )
        if generation.number == 1:
            if code:
                self._record(generation, "build_failed")
                self._advance(generation, role=TERMINAL_ROLE)
                raise HandoffRefused(
                    f"builder exited with status {code}; no build receipt"
                )
            self._record(generation, "build_ok")
            return generation, "built"
        successor = self._advance(generation, role=TERMINAL_ROLE)
        if code:
            raise HandoffRefused(
                f"packager exited with status {code}; no package receipt"
            )
        self._record(successor, "package_ok")
        return successor, "packaged"

    def cancel(self, incarnation: str, number: int) -> Generation:
        self._require_mutable()
        generation = self.broker.expect(incarnation, number)
        if number not in (1, 2):
            raise HandoffRefused(
                "pipeline has already drained; nothing can be cancelled"
            )
        if self.receipt in (("cancelled", 1), ("cancelled", 2)):
            if self.receipt != ("cancelled", number):
                raise HandoffRefused("pipeline is already cancelled and drained")
        else:
            self._record(generation, "cancelled")
        return self._advance(generation, role=TERMINAL_ROLE)


def _parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--cgroup", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--registry-lock-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--intake-id", help=argparse.SUPPRESS)
    operations = parser.add_subparsers(dest="action", required=True)
    operations.add_parser("init", help="bind an ordinary isolated checkout and cgroup")
    operations.add_parser("status", help="print the current pipeline ticket and phase")
    for name, help_text in (
        ("dispatch", "run the builder command after literal --"),
        ("package", "run the required check after literal --, then commit locally"),
        ("cancel", "seal and drain the exact current generation"),
        ("finalize", "freeze the exact drained terminal generation"),
    ):
        operation = operations.add_parser(name, help=help_text)
        operation.add_argument("incarnation")
        operation.add_argument("number", type=int)
    separator = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:separator])
    command = argv[separator + 1 :]
    if args.registry_lock_fd is not None or args.intake_id is not None:
        if args.action != "init":
            parser.error(
                "--registry-lock-fd and --intake-id are only accepted for init"
            )
        if args.registry_lock_fd is None or args.intake_id is None:
            parser.error("--registry-lock-fd and --intake-id must be paired")
        if args.registry_lock_fd < 3:
            parser.error("--registry-lock-fd must be an open descriptor above stderr")
        if not _valid_intake_id(args.intake_id):
            parser.error(
                "--intake-id must contain exactly 32 lowercase hexadecimal characters"
            )
    if args.action in ("dispatch", "package"):
        if not command or not command[0]:
            parser.error(f"{args.action} requires -- COMMAND [ARG ...]")
    elif separator != len(argv) or args.input is not None or args.output is not None:
        parser.error("only dispatch and package accept commands, --input or --output")
    return args, command


def _run(args: argparse.Namespace, command: list[str]) -> tuple[Generation, str]:
    args.operation = "run"
    with ExitStack() as streams:
        with ExitStack() as authority:
            broker = _Broker(args, authority, mode="pipeline")
            pipeline = _Pipeline(broker)
            generation = pipeline.prepare(args.action, args.incarnation, args.number)
            source = _open_stream(
                streams, args.input, broker.forbidden_stream_roots, output=False
            )
            sink = _open_stream(
                streams, args.output, broker.forbidden_stream_roots, output=True
            )
            if args.action == "package":
                command = [
                    "/usr/bin/sh",
                    "-eu",
                    "-c",
                    _PACKAGE,
                    "native-package",
                    *command,
                ]
            process = broker.launch(
                generation,
                command,
                with_input=source is not None,
                with_output=sink is not None,
            )
        # The enrolling child inherits the lock until enrollment completes. Once
        # it execs the sandbox, another CLI can acquire authority and cancel.
        try:
            _relay(process, source, sink)
            code = process.wait()
        except OSError as error:
            raise HandoffRefused(
                f"could not collect the result for generation {generation.number}; "
                f"inspect status and cancel if still current: {error}"
            ) from error
    args.operation = "advance" if args.action == "package" else "status"
    with ExitStack() as authority:
        broker = _Broker(args, authority, mode="pipeline")
        return _Pipeline(broker).complete(generation, code)


def _operate(args: argparse.Namespace, command: list[str]) -> tuple[Generation, str]:
    if args.action in ("dispatch", "package"):
        return _run(args, command)
    args.operation = {"cancel": "advance", "finalize": "status"}.get(
        args.action, args.action
    )
    with ExitStack() as authority:
        broker = _Broker(
            args,
            authority,
            mode="pipeline",
            validate_init=_ordinary_checkout,
            registry_lock_fd=args.registry_lock_fd,
            intake_id=args.intake_id,
        )
        pipeline = _Pipeline(broker)
        if args.action == "cancel":
            return pipeline.cancel(args.incarnation, args.number), "cancelled"
        if args.action == "finalize":
            return pipeline.finalize(args.incarnation, args.number)
        return broker.generation, pipeline.status()


def main(argv: list[str] | None = None) -> int:
    args, command = _parse(sys.argv[1:] if argv is None else argv)
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise HandoffRefused("native pipeline requires an unprivileged Linux user")
        generation, phase = _operate(args, command)
        print(json.dumps(_snapshot(generation, phase)))
        return 0
    except (HandoffRefused, OSError, sqlite3.Error, ValueError) as error:
        print(f"native_pipeline: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
