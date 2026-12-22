"""Verify the artifact of a drained native intake attempt without writing to it."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic

from native_pipeline import PACKAGE_BUNDLE_NAME

from . import native_lane as lane
from .native_intake_consumer import (
    _GIT,
    _GIT_ENV,
    _check_directory,
    _check_seed_config,
    _directory,
)
from .native_intake_queue import _unique_object

_SHA = re.compile(r"[0-9a-f]{40}")
_INCARNATION = re.compile(r"[0-9a-f]{32}")
_EXPORT = re.compile(rb"([0-9a-f]{40}) HEAD\n")

# Do not let TMPDIR redirect scratch writes into operational state.
_SCRATCH_ROOT = Path("/tmp")


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _checked_directory(path, *, private=False, at=None):
    with _directory(path, private=private, at=at) as fd:
        before = _stamp(os.fstat(fd))
        yield fd
        _check_directory(path, fd, private=private)
        if _stamp(os.fstat(fd)) != before:
            raise lane.LaneRefused(
                "native package directory changed during verification"
            )


@contextmanager
def _checked_file(directory, name, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise lane.LaneRefused(f"unsafe native package file: {name}")
        if private:
            lane._pins._private_file(fd)
        yield file
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _stamp(info) != _stamp(current):
            raise lane.LaneRefused(
                f"native package file changed during verification: {name}"
            )


def _require_absent(directory, *names):
    for name in names:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise lane.LaneRefused(
            "native package requires an independent full Git checkout"
        )


def _bundle_head(file, base):
    version = file.readline(32)
    if version == b"# v3 git bundle\n":
        if file.readline(64) != b"@object-format=sha1\n":
            raise lane.LaneRefused("unsupported native package bundle format")
    elif version != b"# v2 git bundle\n":
        raise lane.LaneRefused("invalid native package bundle header")
    prerequisite = file.readline(8192)
    export = _EXPORT.fullmatch(file.readline(64))
    if (
        not prerequisite.startswith(b"-" + base + b" ")
        or not prerequisite.endswith(b"\n")
        or export is None
        or file.readline(2) != b"\n"
    ):
        raise lane.LaneRefused(
            "native package bundle must declare only the exact base and HEAD"
        )

    return export[1]


def _git(
    *args,
    cwd,
    remaining,
    inherited=(),
    objects=None,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    input=None,
):
    env = {**_GIT_ENV, "GIT_GRAFT_FILE": "/dev/null"}
    if objects is not None:
        env["GIT_OBJECT_DIRECTORY"] = f"/proc/self/fd/{objects}"
        inherited = (*inherited, objects)
    return subprocess.run(
        [*_GIT, *args],
        cwd=cwd,
        env=env,
        pass_fds=inherited,
        stdin=stdin if input is None else None,
        input=input,
        stdout=stdout,
        stderr=subprocess.DEVNULL,
        timeout=remaining(),
        check=True,
    ).stdout


def _verify_pack(bundle, head, base, objects_fd, scratch_root, remaining):
    with tempfile.TemporaryDirectory(
        prefix="zerofactory-native-intake-package-", dir=scratch_root
    ) as scratch:
        _git(
            "init",
            "--bare",
            "--object-format=sha1",
            "--template=",
            cwd=scratch,
            remaining=remaining,
        )

        def git(*args, **kwargs):
            return _git(
                "--bare",
                f"--git-dir={scratch}",
                *args,
                cwd=scratch,
                remaining=remaining,
                **kwargs,
            )

        # Stream the exact base graph to scratch. Without --stdout, Git
        # creates its temporary pack inside the source object directory.
        with tempfile.TemporaryFile(dir=scratch) as base_pack:
            git(
                "-c",
                "core.commitGraph=false",
                "pack-objects",
                "--stdout",
                "--revs",
                "--no-use-bitmap-index",
                objects=objects_fd,
                input=base + b"\n",
                stdout=base_pack,
            )
            base_pack.seek(0)
            git("index-pack", "--stdin", stdin=base_pack)
        # Align the descriptor itself after buffered header reads. Reading the
        # original regular file lets index-pack check both checksum and exact EOF.
        os.lseek(bundle.fileno(), bundle.tell(), os.SEEK_SET)
        git("index-pack", "--stdin", "--fix-thin", "--strict", stdin=bundle)

        head_sha = head.decode("ascii")
        if (
            git("rev-list", "--parents", "-n", "1", head_sha)
            != head + b" " + base + b"\n"
        ):
            raise lane.LaneRefused(
                "native package commit must have the exact base as its sole parent"
            )
        git("rev-list", "--objects", "--quiet", head_sha)


def verify_package(
    attempt_path: Path,
    base_sha: str,
    *,
    incarnation: str,
    retired: bool,
    remaining=None,
) -> dict:
    """Return the exact commit and bundle for this recorded packaged incarnation."""
    if not isinstance(base_sha, str) or not _SHA.fullmatch(base_sha):
        raise lane.LaneRefused("invalid native package base SHA")
    if not isinstance(incarnation, str) or not _INCARNATION.fullmatch(incarnation):
        raise lane.LaneRefused("invalid native package incarnation")
    checkout = attempt_path / "checkout"
    git_path = checkout / ".git"
    job = attempt_path / "job"
    base = base_sha.encode("ascii")
    try:
        with ExitStack() as stack:

            def directory(path, **kwargs):
                return stack.enter_context(_checked_directory(path, **kwargs))

            attempt_fd = directory(attempt_path, private=True)
            job_fd = directory(job, private=True, at=attempt_fd)
            state_fd = directory(job / "state", private=True, at=job_fd)
            receipt = stack.enter_context(
                _checked_file(state_fd, "pipeline.json", private=True)
            )
            raw = receipt.read(4097)
            if len(raw) > 4096:
                raise lane.LaneRefused("native package receipt is too large")
            record = json.loads(raw, object_pairs_hook=_unique_object)
            if (
                record
                != {
                    "incarnation": incarnation,
                    "number": 3,
                    "phase": "finalized:packaged" if retired else "package_ok",
                }
                or type(record["number"]) is not int
            ):
                raise lane.LaneRefused(
                    "native package receipt does not match the recorded job"
                )

            workspace_fd = directory(checkout, at=attempt_fd)
            git_fd = directory(git_path, at=workspace_fd)
            objects_fd = directory(git_path / "objects", at=git_fd)
            info_fd = directory(git_path / "objects" / "info", at=objects_fd)
            directory(git_path / "objects" / "pack", at=objects_fd)
            _require_absent(git_fd, "commondir", "shallow")
            _require_absent(info_fd, "alternates", "http-alternates")
            stack.enter_context(_checked_file(git_fd, "HEAD"))
            stack.enter_context(_checked_file(git_fd, "config"))
            deadline = monotonic() + 30

            def git_remaining():
                seconds = deadline - monotonic()
                if remaining is not None:
                    seconds = min(seconds, remaining())
                if seconds <= 0:
                    raise lane.LaneRefused("native package Git verification timed out")
                return seconds

            _check_seed_config(git_fd, remaining=git_remaining)
            bundle = stack.enter_context(_checked_file(git_fd, PACKAGE_BUNDLE_NAME))
            head = _bundle_head(bundle, base)
            if (
                _git(
                    "--bare",
                    f"--git-dir=/proc/self/fd/{git_fd}",
                    "rev-parse",
                    "--verify",
                    "HEAD^{commit}",
                    cwd=f"/proc/self/fd/{workspace_fd}",
                    remaining=git_remaining,
                    inherited=(workspace_fd, git_fd),
                    objects=objects_fd,
                )
                != head + b"\n"
            ):
                raise lane.LaneRefused(
                    "native package bundle must export the checkout HEAD alone"
                )
            scratch_root = _SCRATCH_ROOT.resolve(strict=True)
            if scratch_root.is_relative_to(attempt_path):
                raise lane.LaneRefused("scratch directory must be outside the attempt")
            _verify_pack(bundle, head, base, objects_fd, scratch_root, git_remaining)
    except lane.LaneRefused:
        raise
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
        raise lane.LaneRefused(
            "could not verify the native package receipt or Git artifact"
        ) from error

    return {
        "commit": head.decode("ascii"),
        "base_sha": base_sha,
        "bundle": str(git_path / PACKAGE_BUNDLE_NAME),
    }
