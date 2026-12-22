"""Verify the local artifact of a drained native intake attempt without writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path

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
        yield file, info.st_size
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


def _bundle_head(file, size, base):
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

    # Git's bundle verify checks the header and prerequisites, not the payload.
    # Check the pack framing and trailer without importing any objects.
    pack_size = size - file.tell() - 20
    header = file.read(12)
    if (
        pack_size <= 12
        or len(header) != 12
        or header[:8] not in (b"PACK\x00\x00\x00\x02", b"PACK\x00\x00\x00\x03")
        or header[8:] == b"\0" * 4
    ):
        raise lane.LaneRefused("invalid native package bundle pack header")
    digest = hashlib.sha1(header, usedforsecurity=False)
    remaining = pack_size - len(header)
    while remaining:
        chunk = file.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise lane.LaneRefused("truncated native package bundle")
        digest.update(chunk)
        remaining -= len(chunk)
    if file.read(20) != digest.digest():
        raise lane.LaneRefused("native package bundle pack checksum does not match")
    return export[1]


def _git(workspace, git_dir, objects, *args, bundle_fd=None):
    pinned = (workspace, git_dir, objects)
    return subprocess.run(
        [*_GIT, "--bare", f"--git-dir=/proc/self/fd/{git_dir}", *args],
        cwd=f"/proc/self/fd/{workspace}",
        env={
            **_GIT_ENV,
            "GIT_GRAFT_FILE": "/dev/null",
            "GIT_OBJECT_DIRECTORY": f"/proc/self/fd/{objects}",
        },
        pass_fds=pinned if bundle_fd is None else (*pinned, bundle_fd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=True,
    ).stdout


def verify_package(attempt_path: Path, base_sha: str, *, incarnation: str) -> dict:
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
            receipt, _ = stack.enter_context(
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
                    "phase": "package_ok",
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
            _check_seed_config(git_fd)

            bundle, size = stack.enter_context(
                _checked_file(git_fd, PACKAGE_BUNDLE_NAME)
            )
            head = _bundle_head(bundle, size, base)
            bundle_fd = bundle.fileno()
            bundle_ref = f"/proc/self/fd/{bundle_fd}"

            def git(*args, bundle_fd=None):
                return _git(
                    workspace_fd, git_fd, objects_fd, *args, bundle_fd=bundle_fd
                )

            git("bundle", "verify", bundle_ref, bundle_fd=bundle_fd)
            if (
                git("bundle", "list-heads", bundle_ref, bundle_fd=bundle_fd)
                != head + b" HEAD\n"
                or git("rev-parse", "--verify", "HEAD") != head + b"\n"
            ):
                raise lane.LaneRefused(
                    "native package bundle must export the checkout HEAD alone"
                )
            if (
                git("cat-file", "-t", base_sha) != b"commit\n"
                or git("rev-list", "--parents", "-n", "1", head.decode("ascii"))
                != head + b" " + base + b"\n"
            ):
                raise lane.LaneRefused(
                    "native package commit must have the exact base as its sole parent"
                )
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
