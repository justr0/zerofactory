"""Check private nomination readiness without dashboard dependencies."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dispatcher.native_intake_queue import _check_nomination_readiness, lane


class NominationReadinessTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.inbox = root / "inbox"
        self.inbox.mkdir(mode=0o700)
        self.profiles = root / "profiles.json"
        self.profiles.touch(mode=0o600)
        self.profile = {
            "board_slug": "local",
            "repo_alias": "example",
            "git_url": "https://example.invalid/project.git",
            "target_branch": "main",
            "base_sha": "a" * 40,
            "builder_argv": ["/bin/false"],
            "check_argv": ["/bin/false"],
        }
        self.profiles.write_text(
            json.dumps({"reviewed": self.profile}), encoding="utf-8"
        )
        self.digest = hashlib.sha256(
            json.dumps(self.profile, sort_keys=True, separators=(",", ":")).encode(
                "ascii"
            )
        ).hexdigest()

    def test_reads_private_binding_without_touching_inbox(self):
        existing = self.inbox / "existing.json"
        existing.write_bytes(b"not a nomination")
        _check_nomination_readiness(self.inbox, self.profiles, "reviewed", self.digest)
        self.assertEqual(list(self.inbox.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"not a nomination")

    def test_rejects_read_only_inbox_mount_without_touching_inbox(self):
        inbox_stat = self.inbox.stat()
        fstatvfs = os.fstatvfs

        def read_only_mount(fd):
            self.assertTrue(os.path.samestat(os.fstat(fd), inbox_stat))
            filesystem = fstatvfs(fd)
            return os.statvfs_result(
                (
                    *filesystem[:8],
                    filesystem.f_flag | os.ST_RDONLY,
                    filesystem.f_namemax,
                )
            )

        with patch.object(os, "fstatvfs", side_effect=read_only_mount):
            with self.assertRaisesRegex(lane.LaneRefused, "read-only mount"):
                _check_nomination_readiness(
                    self.inbox, self.profiles, "reviewed", self.digest
                )

        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_rejects_malformed_profiles(self):
        for data in (b"{", b"\xff", b'{"reviewed": {}}'):
            with self.subTest(data=data):
                self.profiles.write_bytes(data)
                with self.assertRaises(ValueError):
                    _check_nomination_readiness(
                        self.inbox, self.profiles, "reviewed", self.digest
                    )

    def test_rejects_mismatched_profile_binding(self):
        for name, digest in (("other", self.digest), ("reviewed", "0" * 64)):
            with self.subTest(name=name, digest=digest), self.assertRaises(ValueError):
                _check_nomination_readiness(self.inbox, self.profiles, name, digest)
        self.profiles.write_text(
            json.dumps({"reviewed": self.profile, "other": self.profile}),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            _check_nomination_readiness(
                self.inbox, self.profiles, "reviewed", self.digest
            )

    def test_rejects_nonprivate_profile_modes(self):
        for mode in (0o644, 0o000):
            with self.subTest(mode=mode):
                self.profiles.chmod(mode)
                with self.assertRaises((OSError, ValueError)):
                    _check_nomination_readiness(
                        self.inbox, self.profiles, "reviewed", self.digest
                    )

    def test_rejects_missing_and_linked_profile(self):
        missing = self.profiles.with_name("missing.json")
        with self.assertRaises(FileNotFoundError):
            _check_nomination_readiness(self.inbox, missing, "reviewed", self.digest)
        alias = self.profiles.with_name("alias.json")
        alias.symlink_to(self.profiles)
        with self.assertRaises(ValueError):
            _check_nomination_readiness(self.inbox, alias, "reviewed", self.digest)
        alias.unlink()
        os.link(self.profiles, alias)
        with self.assertRaises(ValueError):
            _check_nomination_readiness(
                self.inbox, self.profiles, "reviewed", self.digest
            )

    def test_rejects_invalid_inbox(self):
        alias = self.inbox.with_name("inbox-link")
        alias.symlink_to(self.inbox, target_is_directory=True)
        self.inbox.chmod(0o755)
        missing = self.inbox.with_name("missing-inbox")
        for inbox, error in (
            (alias, ValueError),
            (self.inbox, ValueError),
            (missing, FileNotFoundError),
            (self.profiles, NotADirectoryError),
        ):
            with self.subTest(inbox=inbox), self.assertRaises(error):
                _check_nomination_readiness(
                    inbox, self.profiles, "reviewed", self.digest
                )
        self.assertFalse(missing.exists())
        self.assertEqual(list(self.inbox.iterdir()), [])
