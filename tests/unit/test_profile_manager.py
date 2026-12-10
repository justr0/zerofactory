"""Unit tests for profile_manager.py."""

from __future__ import annotations

import ast
import os
import shutil
import site
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import profile_manager as PM
from tests.conftest import fake_home_env


def _dir_symlinks_supported() -> bool:
    """Directory symlinks need Developer Mode or elevation on Windows."""
    with tempfile.TemporaryDirectory() as td:
        try:
            Path(td, "l").symlink_to(Path(td, "t"), target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
        return True


class TestProfileManagerUnit(unittest.TestCase):
    """Test profile setup, script deployment, symlinks, and env/config updates."""

    def test_ensure_zf_profiles(self):
        """Bootstraps the 3 Zero Factory profiles under fake home."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            with patch("profile_manager.get_hermes_home", return_value=fake_home):
                res = PM.ensure_zf_profiles()
                self.assertIsInstance(res, dict)
                profiles_found = set(res["created"] + res["existing"] + res["updated"])
                for p in PM.ZF_PROFILES:
                    self.assertIn(p, profiles_found)
                    p_dir = fake_home / "profiles" / p
                    self.assertTrue(p_dir.exists())
                    self.assertTrue((p_dir / "SOUL.md").exists())
                    self.assertTrue((p_dir / "config.yaml").exists())

    def test_fallback_skill_copies_resync_and_report_stale_status(self):
        """Fallback skill copies refresh on setup and stale copies fail sync status."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "hermes"
            plugin_root = root / "plugin"
            skill_source = plugin_root / "skills" / "zf-builder-example"
            skill_source.mkdir(parents=True)
            (skill_source / "SKILL.md").write_text("original skill\n", encoding="utf-8")
            (skill_source / "companion.md").write_text(
                "upstream companion\n", encoding="utf-8"
            )
            (skill_source / "unchanged.txt").write_text(
                "stable content\n", encoding="utf-8"
            )
            for role in PM.ZF_PROFILES:
                template_dir = plugin_root / "templates" / role
                template_dir.mkdir(parents=True)
                (template_dir / "SOUL.md").write_text(f"{role}\n", encoding="utf-8")
                (template_dir / "config.yaml").write_text("{}\n", encoding="utf-8")

            original_symlink_to = Path.symlink_to

            def reject_skill_symlinks(
                path: Path, target: str | Path, target_is_directory: bool = False
            ) -> None:
                if path.parent.name == "skills":
                    raise OSError("symlinks unavailable for profile skills")
                original_symlink_to(
                    path, target, target_is_directory=target_is_directory
                )

            profile_skill = (
                fake_home
                / "profiles"
                / "zf-builder"
                / "skills"
                / "zf-builder-example"
                / "SKILL.md"
            )
            profile_skills = profile_skill.parent.parent
            unchanged_copy = profile_skill.parent / "unchanged.txt"
            user_file = profile_skill.parent / "user-notes.txt"
            unrelated_skill_file = profile_skills / "user-owned" / "SKILL.md"
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
                patch("profile_manager.check_gh_auth_status", return_value=True),
                patch("profile_manager.check_plugin_update", return_value={}),
                patch.object(
                    Path, "symlink_to", autospec=True, side_effect=reject_skill_symlinks
                ),
            ):
                PM.ensure_zf_profiles()
                self.assertEqual(
                    profile_skill.read_text(encoding="utf-8"), "original skill\n"
                )
                self.assertFalse(profile_skill.parent.is_symlink())
                user_file.write_text("keep my notes\n", encoding="utf-8")
                unrelated_skill_file.parent.mkdir()
                unrelated_skill_file.write_text("user skill\n", encoding="utf-8")
                old_mtime_ns = 1_600_000_000_000_000_000
                os.utime(unchanged_copy, ns=(old_mtime_ns, old_mtime_ns))

                (skill_source / "SKILL.md").write_text(
                    "updated skill\n", encoding="utf-8"
                )
                (skill_source / "companion.md").rename(
                    skill_source / "renamed-companion.md"
                )
                status_stale = PM.check_setup_status(use_cache=False)
                self.assertFalse(status_stale["profiles_in_sync"])
                self.assertEqual(status_stale["outdated_profiles"], ["zf-builder"])

                PM.ensure_zf_profiles()
                self.assertEqual(
                    profile_skill.read_text(encoding="utf-8"), "updated skill\n"
                )
                self.assertFalse((profile_skill.parent / "companion.md").exists())
                self.assertEqual(
                    (profile_skill.parent / "renamed-companion.md").read_text(
                        encoding="utf-8"
                    ),
                    "upstream companion\n",
                )
                self.assertEqual(unchanged_copy.stat().st_mtime_ns, old_mtime_ns)
                self.assertEqual(
                    user_file.read_text(encoding="utf-8"), "keep my notes\n"
                )
                self.assertEqual(
                    unrelated_skill_file.read_text(encoding="utf-8"), "user skill\n"
                )
                status_synced = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_synced["profiles_in_sync"])
                self.assertEqual(status_synced["outdated_profiles"], [])

                PM.ensure_zf_profiles()
                self.assertEqual(unchanged_copy.stat().st_mtime_ns, old_mtime_ns)
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

    @unittest.skipUnless(
        _dir_symlinks_supported(), "directory symlinks need privilege on Windows"
    )
    def test_live_skill_symlinks_are_not_relinked_or_reported_outdated(self):
        """Setup preserves healthy and noncanonical live skill symlinks."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "hermes"
            plugin_root = root / "plugin"
            skill_source = plugin_root / "skills" / "zf-builder-example"
            skill_source.mkdir(parents=True)
            (skill_source / "SKILL.md").write_text("plugin skill\n", encoding="utf-8")
            for role in PM.ZF_PROFILES:
                template_dir = plugin_root / "templates" / role
                template_dir.mkdir(parents=True)
                (template_dir / "SOUL.md").write_text(f"{role}\n", encoding="utf-8")
                (template_dir / "config.yaml").write_text("{}\n", encoding="utf-8")

            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
                patch("profile_manager.check_gh_auth_status", return_value=True),
                patch("profile_manager.check_plugin_update", return_value={}),
            ):
                PM.ensure_zf_profiles()
                installed_link = (
                    fake_home
                    / "profiles"
                    / "zf-builder"
                    / "skills"
                    / "zf-builder-example"
                )
                self.assertTrue(installed_link.is_symlink())
                self.assertEqual(installed_link.resolve(), skill_source.resolve())
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

                alternate_target = root / "alternate-skill"
                alternate_target.mkdir()
                (alternate_target / "SKILL.md").write_text(
                    "custom skill\n", encoding="utf-8"
                )
                installed_link.unlink()
                installed_link.symlink_to(alternate_target, target_is_directory=True)

                status_before_sync = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_before_sync["profiles_in_sync"])
                self.assertEqual(status_before_sync["outdated_profiles"], [])

                PM.ensure_zf_profiles()
                self.assertTrue(installed_link.is_symlink())
                self.assertEqual(installed_link.resolve(), alternate_target.resolve())
                status_after_sync = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_after_sync["profiles_in_sync"])
                self.assertEqual(status_after_sync["outdated_profiles"], [])

                installed_link.unlink()
                installed_link.symlink_to(
                    root / "missing-skill", target_is_directory=True
                )
                status_broken = PM.check_setup_status(use_cache=False)
                self.assertFalse(status_broken["profiles_in_sync"])
                self.assertEqual(status_broken["outdated_profiles"], ["zf-builder"])

                PM.ensure_zf_profiles()
                self.assertEqual(installed_link.resolve(), skill_source.resolve())
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

    def test_fallback_skill_copies_reconcile_file_directory_transitions(self):
        """Managed file/directory transitions preserve unrelated copied files."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "hermes"
            plugin_root = root / "plugin"
            skill_source = plugin_root / "skills" / "zf-builder-transitions"
            skill_source.mkdir(parents=True)
            (skill_source / "SKILL.md").write_text("skill\n", encoding="utf-8")
            (skill_source / "file-to-dir").write_text("old file\n", encoding="utf-8")
            source_dir_to_file = skill_source / "dir-to-file"
            source_dir_to_file.mkdir()
            (source_dir_to_file / "child.txt").write_text(
                "old child\n", encoding="utf-8"
            )
            for role in PM.ZF_PROFILES:
                template_dir = plugin_root / "templates" / role
                template_dir.mkdir(parents=True)
                (template_dir / "SOUL.md").write_text(f"{role}\n", encoding="utf-8")
                (template_dir / "config.yaml").write_text("{}\n", encoding="utf-8")

            original_symlink_to = Path.symlink_to

            def reject_skill_symlinks(
                path: Path, target: str | Path, target_is_directory: bool = False
            ) -> None:
                if path.parent.name == "skills":
                    raise OSError("symlinks unavailable for profile skills")
                original_symlink_to(
                    path, target, target_is_directory=target_is_directory
                )

            copied_skill = (
                fake_home
                / "profiles"
                / "zf-builder"
                / "skills"
                / "zf-builder-transitions"
            )
            user_file = copied_skill / "user-notes.txt"
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
                patch("profile_manager.check_gh_auth_status", return_value=True),
                patch("profile_manager.check_plugin_update", return_value={}),
                patch.object(
                    Path, "symlink_to", autospec=True, side_effect=reject_skill_symlinks
                ),
            ):
                PM.ensure_zf_profiles()
                user_file.write_text("keep this\n", encoding="utf-8")

                (skill_source / "file-to-dir").unlink()
                (skill_source / "file-to-dir").mkdir()
                (skill_source / "file-to-dir" / "child.txt").write_text(
                    "new child\n", encoding="utf-8"
                )
                (source_dir_to_file / "child.txt").unlink()
                source_dir_to_file.rmdir()
                source_dir_to_file.write_text("new file\n", encoding="utf-8")

                self.assertFalse(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )
                PM.ensure_zf_profiles()

                self.assertFalse((copied_skill / "file-to-dir").is_file())
                self.assertEqual(
                    (copied_skill / "file-to-dir" / "child.txt").read_text(
                        encoding="utf-8"
                    ),
                    "new child\n",
                )
                self.assertTrue((copied_skill / "dir-to-file").is_file())
                self.assertEqual(
                    (copied_skill / "dir-to-file").read_text(encoding="utf-8"),
                    "new file\n",
                )
                self.assertEqual(user_file.read_text(encoding="utf-8"), "keep this\n")
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

    @unittest.skipUnless(
        _dir_symlinks_supported(), "directory symlinks need privilege on Windows"
    )
    def test_fallback_skill_sync_does_not_follow_nested_symlinks(self):
        """Nested symlinks cannot redirect writes or deletions outside the copy."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "hermes"
            plugin_root = root / "plugin"
            skill_source = plugin_root / "skills" / "zf-builder-nested-link"
            nested_source = skill_source / "nested"
            nested_source.mkdir(parents=True)
            (skill_source / "SKILL.md").write_text("skill\n", encoding="utf-8")
            source_keep = nested_source / "keep.txt"
            source_remove = nested_source / "remove.txt"
            source_keep.write_text("initial\n", encoding="utf-8")
            source_remove.write_text("remove me\n", encoding="utf-8")
            for role in PM.ZF_PROFILES:
                template_dir = plugin_root / "templates" / role
                template_dir.mkdir(parents=True)
                (template_dir / "SOUL.md").write_text(f"{role}\n", encoding="utf-8")
                (template_dir / "config.yaml").write_text("{}\n", encoding="utf-8")

            original_symlink_to = Path.symlink_to

            def reject_skill_symlinks(
                path: Path, target: str | Path, target_is_directory: bool = False
            ) -> None:
                if path.parent.name == "skills":
                    raise OSError("symlinks unavailable for profile skills")
                original_symlink_to(
                    path, target, target_is_directory=target_is_directory
                )

            copied_skill = (
                fake_home
                / "profiles"
                / "zf-builder"
                / "skills"
                / "zf-builder-nested-link"
            )
            outside = root / "outside"
            outside.mkdir()
            outside_keep = outside / "keep.txt"
            outside_remove = outside / "remove.txt"
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
                patch("profile_manager.check_gh_auth_status", return_value=True),
                patch("profile_manager.check_plugin_update", return_value={}),
                patch.object(
                    Path, "symlink_to", autospec=True, side_effect=reject_skill_symlinks
                ),
            ):
                PM.ensure_zf_profiles()
                copied_nested = copied_skill / "nested"
                outside_keep.write_text("initial\n", encoding="utf-8")
                outside_remove.write_text("remove me\n", encoding="utf-8")
                for copied_file in copied_nested.iterdir():
                    copied_file.unlink()
                copied_nested.rmdir()
                copied_nested.symlink_to(outside, target_is_directory=True)
                source_keep.write_text("updated\n", encoding="utf-8")
                source_remove.unlink()

                self.assertFalse(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )
                PM.ensure_zf_profiles()

                self.assertFalse(copied_nested.is_symlink())
                self.assertEqual(
                    (copied_nested / "keep.txt").read_text(encoding="utf-8"),
                    "updated\n",
                )
                self.assertFalse((copied_nested / "remove.txt").exists())
                self.assertEqual(outside_keep.read_text(encoding="utf-8"), "initial\n")
                self.assertEqual(
                    outside_remove.read_text(encoding="utf-8"), "remove me\n"
                )
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

                (copied_skill / ".zerofactory-managed-files").write_bytes(b"\xff")
                self.assertFalse(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )
                PM.ensure_zf_profiles()
                self.assertTrue(
                    PM.check_setup_status(use_cache=False)["profiles_in_sync"]
                )

    def test_ensure_plugin_symlinks(self):
        """Creates symlink to zerofactory only in zf-* profiles (never root)."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            # A plain directory as the plugin source: the real one sits in a git
            # worktree when these tests run from one, which the guardrail refuses.
            plugin_root = fake_home / "plugin-src"
            plugin_root.mkdir()
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
            ):
                PM.ensure_zf_profiles()
                res = PM.ensure_plugin_symlinks()
                self.assertIsInstance(res, dict)
                self.assertFalse((fake_home / "plugins").exists())
                for role in PM.ZF_PROFILES:
                    link = fake_home / "profiles" / role / "plugins" / "zerofactory"
                    # A junction on Windows, a symlink elsewhere: either way it
                    # must lead back to the plugin's own root.
                    self.assertTrue(link.exists())
                    self.assertEqual(link.resolve(), plugin_root.resolve())

    def test_ensure_plugin_symlinks_relinks_existing_link(self):
        """A repeated setup keeps a correct link and replaces a foreign or broken one.

        On Windows the link is a junction, which ``Path.is_symlink()`` reports as
        False; it must be swapped with ``os.rmdir`` and never recursed into.
        """
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            plugin_root = fake_home / "plugin-src"
            plugin_root.mkdir()
            foreign = fake_home / "old-plugin"
            foreign.mkdir()
            (foreign / "keep.txt").write_text("old install\n", encoding="utf-8")
            gone = fake_home / "vanished-plugin"
            gone.mkdir()
            links = [
                fake_home / "profiles" / role / "plugins" / "zerofactory"
                for role in PM.ZF_PROFILES
            ]

            def link_all(source: Path) -> dict:
                with (
                    patch("profile_manager.get_hermes_home", return_value=fake_home),
                    patch("profile_manager.get_plugin_root", return_value=source),
                ):
                    PM.ensure_zf_profiles()
                    return PM.ensure_plugin_symlinks()

            link_all(foreign)
            self.assertTrue(all(link.resolve() == foreign.resolve() for link in links))
            # Relink away from the previous install: its files must survive.
            res = link_all(plugin_root)
            self.assertTrue(
                all(link.resolve() == plugin_root.resolve() for link in links)
            )
            self.assertTrue((foreign / "keep.txt").exists())
            self.assertEqual(sorted(res["linked"]), sorted(str(link) for link in links))
            created = [os.lstat(link).st_ctime_ns for link in links]
            # A correct link is left alone: nothing re-created, no warning.
            with self.assertNoLogs("zerofactory.profiles", level="WARNING"):
                link_all(plugin_root)
            self.assertEqual([os.lstat(link).st_ctime_ns for link in links], created)
            # A link whose target vanished is replaced as well.
            link_all(gone)
            shutil.rmtree(gone)
            link_all(plugin_root)
            self.assertTrue(
                all(link.resolve() == plugin_root.resolve() for link in links)
            )

    def test_ensure_plugin_symlinks_removes_directory_symlink_without_rmtree(self):
        """Windows directory symlinks must be unlinked without recursive deletion."""
        if os.name != "nt":
            self.skipTest("Windows directory-symlink attributes")

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            plugin_root = fake_home / "plugin-src"
            plugin_root.mkdir()
            link = (
                fake_home / "profiles" / PM.ZF_PROFILES[0] / "plugins" / "zerofactory"
            )
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.get_plugin_root", return_value=plugin_root),
            ):
                PM.ensure_zf_profiles()
                os.rmdir(link)  # Remove the junction created by setup.
                link.mkdir()  # Simulate an existing directory symlink without privileges.

                original_is_symlink = Path.is_symlink
                original_is_junction = PM._is_junction

                def is_directory_symlink(path: Path) -> bool:
                    return path == link or original_is_symlink(path)

                def is_junction(path: Path) -> bool:
                    return False if path == link else original_is_junction(path)

                with (
                    patch.object(Path, "is_symlink", is_directory_symlink),
                    patch("profile_manager._is_junction", is_junction),
                    patch(
                        "profile_manager.shutil.rmtree", wraps=shutil.rmtree
                    ) as rmtree,
                ):
                    PM.ensure_plugin_symlinks()

                rmtree.assert_not_called()
                self.assertEqual(link.resolve(), plugin_root.resolve())

    def test_ensure_script_files(self):
        """Copies background scripts as real files only into zf-* profile scripts/."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            with patch("profile_manager.get_hermes_home", return_value=fake_home):
                # Ensure profile directories exist first
                PM.ensure_zf_profiles()
                res = PM.ensure_script_files()
                self.assertIsInstance(res, dict)
                copied = res.get("copied", [])
                self.assertGreater(len(copied), 0)
                self.assertFalse((fake_home / "scripts").exists())

                expected_scripts = [
                    "zf_daily_stats.py",
                    "zf_openwiki_gate.py",
                ]
                for s in expected_scripts:
                    for role in PM.ZF_PROFILES:
                        prof_s = fake_home / "profiles" / role / "scripts" / s
                        self.assertTrue(prof_s.exists(), f"Missing {prof_s}")
                        self.assertFalse(prof_s.is_symlink())

    def test_update_env_file(self):
        """update_env_file preserves unrelated keys and comments."""
        with tempfile.TemporaryDirectory() as td:
            env_p = Path(td) / ".env"
            env_p.write_text(
                "# Custom comment\nOPENROUTER_API_KEY=existing-key\nOTHER_VAR=123\n",
                encoding="utf-8",
            )
            updates = {
                "HERMES_LANGFUSE_PUBLIC_KEY": "pk-lf-sample",
                "HERMES_LANGFUSE_SECRET_KEY": "sk-lf-sample",
            }
            PM.update_env_file(env_p, updates)
            lines = env_p.read_text(encoding="utf-8").splitlines()
            self.assertIn("# Custom comment", lines)
            self.assertIn("OPENROUTER_API_KEY=existing-key", lines)
            self.assertIn("OTHER_VAR=123", lines)
            self.assertIn("HERMES_LANGFUSE_PUBLIC_KEY=pk-lf-sample", lines)
            self.assertIn("HERMES_LANGFUSE_SECRET_KEY=sk-lf-sample", lines)

            # Update in-place
            PM.update_env_file(env_p, {"HERMES_LANGFUSE_PUBLIC_KEY": "pk-lf-modified"})
            lines2 = env_p.read_text(encoding="utf-8").splitlines()
            self.assertIn("HERMES_LANGFUSE_PUBLIC_KEY=pk-lf-modified", lines2)
            self.assertNotIn("HERMES_LANGFUSE_PUBLIC_KEY=pk-lf-sample", lines2)
            self.assertIn("OPENROUTER_API_KEY=existing-key", lines2)

    def test_update_env_file_is_noop_when_unchanged(self):
        """Re-applying the same desired state must not rewrite the file.

        The gateway rescans a served profile whenever its .env changes, which tears
        down that profile's running workers; a sync that rewrites identical content on
        every provisioning must therefore be a no-op (returns False, mtime untouched)."""
        with tempfile.TemporaryDirectory() as td:
            env_p = Path(td) / ".env"
            updates = {"HERMES_LANGFUSE_ENV": "zerofactory"}

            self.assertTrue(PM.update_env_file(env_p, updates), "first apply writes")
            changed = {"HERMES_LANGFUSE_ENV": "e2e-test"}
            self.assertTrue(PM.update_env_file(env_p, changed), "changed value writes")
            self.assertIn("HERMES_LANGFUSE_ENV=e2e-test", env_p.read_text("utf-8"))

            stable_mtime = env_p.stat().st_mtime_ns
            self.assertFalse(
                PM.update_env_file(env_p, changed), "identical state is not rewritten"
            )
            self.assertEqual(env_p.stat().st_mtime_ns, stable_mtime)

            # Removing keys that are absent is likewise a no-op.
            self.assertFalse(
                PM.update_env_file(
                    env_p, {}, remove_keys={"HERMES_LANGFUSE_SECRET_KEY"}
                )
            )
            self.assertEqual(env_p.stat().st_mtime_ns, stable_mtime)

            # A real change (removing a present key) writes again.
            self.assertTrue(
                PM.update_env_file(env_p, {}, remove_keys={"HERMES_LANGFUSE_ENV"})
            )
            self.assertNotIn("HERMES_LANGFUSE_ENV", env_p.read_text(encoding="utf-8"))

    def test_check_setup_status_detects_outdated_profiles(self):
        """check_setup_status flags zf-* profiles whose SOUL.md differs from templates."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            with (
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch("profile_manager.check_gh_auth_status", return_value=True),
            ):
                PM.ensure_zf_profiles()
                status_fresh = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_fresh["profiles_ready"])
                self.assertTrue(status_fresh["profiles_in_sync"])
                self.assertEqual(status_fresh["outdated_profiles"], [])

                # Simulate an outdated SOUL.md on zf-orchestrator
                (fake_home / "profiles" / "zf-orchestrator" / "SOUL.md").write_text(
                    "# Outdated prompt\n", encoding="utf-8"
                )
                status_stale = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_stale["profiles_ready"])
                self.assertFalse(status_stale["profiles_in_sync"])
                self.assertEqual(status_stale["outdated_profiles"], ["zf-orchestrator"])

                # Syncing prompts resolves the drift
                PM.ensure_zf_profiles(update_prompts=True)
                status_synced = PM.check_setup_status(use_cache=False)
                self.assertTrue(status_synced["profiles_in_sync"])
                self.assertEqual(status_synced["outdated_profiles"], [])

    def test_check_plugin_update(self):
        """check_plugin_update reads Hermes Marketplace catalog (cache + live), compares semver, and fails silently."""
        import json
        import os

        class _FakeResp:
            def __init__(self, payload: dict):
                self._body = json.dumps(payload).encode("utf-8")

            def read(self, _n: int = -1) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td) / "plugin"
            fake_root.mkdir()
            fake_home = Path(td) / "hermes"
            fake_home.mkdir()
            (fake_root / "plugin.yaml").write_text(
                'name: zerofactory\nversion: "1.4.1"\n', encoding="utf-8"
            )
            with (
                patch("profile_manager.get_plugin_root", return_value=fake_root),
                patch("profile_manager.get_hermes_home", return_value=fake_home),
                patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("ZEROFACTORY_SKIP_UPDATE_CHECK", None)

                # Live Marketplace catalog newer version
                with patch(
                    "urllib.request.urlopen",
                    return_value=_FakeResp(
                        {"entries": [{"name": "zerofactory", "version": "1.5.0"}]}
                    ),
                ):
                    res = PM.check_plugin_update(use_cache=False)
                    self.assertEqual(res["plugin_version"], "1.4.1")
                    self.assertEqual(res["latest_plugin_version"], "1.5.0")
                    self.assertTrue(res["plugin_update_available"])

                # Live Marketplace catalog same or older version -> no warning
                with patch(
                    "urllib.request.urlopen",
                    return_value=_FakeResp(
                        {"entries": [{"name": "zerofactory", "version": "1.2.0"}]}
                    ),
                ):
                    res = PM.check_plugin_update(use_cache=False)
                    self.assertFalse(res["plugin_update_available"])

                # Local Hermes cache hit skips network call
                cache_file = fake_home / "cache" / "plugin-catalog.json"
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps(
                        {"entries": [{"name": "zerofactory", "version": "1.6.0"}]}
                    ),
                    encoding="utf-8",
                )
                with patch("urllib.request.urlopen") as mock_open:
                    res = PM.check_plugin_update(use_cache=False)
                    self.assertTrue(res["plugin_update_available"])
                    self.assertEqual(res["latest_plugin_version"], "1.6.0")
                    mock_open.assert_not_called()
                cache_file.unlink()

                # Offline / network failure -> fail silent
                with patch(
                    "urllib.request.urlopen", side_effect=OSError("network down")
                ):
                    res = PM.check_plugin_update(use_cache=False)
                    self.assertFalse(res["plugin_update_available"])
                    self.assertIsNone(res["latest_plugin_version"])

                # Opt-out env var skips network call
                os.environ["ZEROFACTORY_SKIP_UPDATE_CHECK"] = "1"
                with patch("urllib.request.urlopen") as mock_open:
                    res = PM.check_plugin_update(use_cache=False)
                    self.assertFalse(res["plugin_update_available"])
                    mock_open.assert_not_called()

    def test_update_config_yaml_plugins(self):
        """update_config_yaml_plugins adds and removes plugins cleanly."""
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.yaml"
            cfg_p.write_text(
                yaml.dump(
                    {
                        "plugins": {"enabled": ["zerofactory"]},
                        "model": {"default": "test"},
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )

            # Enable langfuse
            PM.update_config_yaml_plugins(cfg_p, enable_plugin="langfuse")
            loaded = yaml.safe_load(cfg_p.read_text(encoding="utf-8"))
            self.assertIn("langfuse", loaded["plugins"]["enabled"])
            self.assertIn("zerofactory", loaded["plugins"]["enabled"])

            # Disable langfuse
            PM.update_config_yaml_plugins(cfg_p, disable_plugin="langfuse")
            loaded_after = yaml.safe_load(cfg_p.read_text(encoding="utf-8"))
            self.assertNotIn("langfuse", loaded_after["plugins"]["enabled"])
            self.assertIn("zerofactory", loaded_after["plugins"]["enabled"])


def _hermes_console_script(launcher: str | None, env: dict[str, str]) -> str | None:
    if sys.prefix != sys.base_prefix:
        script = shutil.which("hermes", path=sysconfig.get_path("scripts"))
        if script:
            return script
    for directory in os.get_exec_path(env):
        if (Path(directory).parent / "pyvenv.cfg").is_file():
            script = shutil.which("hermes", path=directory)
            if script:
                return script
    if not launcher:
        return None

    # Bare Python precommit may only have the managed launcher on PATH. Discover
    # its committed dependency environment before replacing the Hermes home.
    probe_env = env.copy()
    probe_env.pop("HERMES_HOME", None)
    probe = subprocess.run(
        [launcher, "--run-module", "site"],
        env=probe_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if probe.returncode == 0 and probe.stdout.startswith("sys.path = ["):
        paths = probe.stdout.removeprefix("sys.path = ").partition("\nUSER_BASE:")[0]
        for entry in ast.literal_eval(paths):
            path = Path(entry)
            if path.name != "site-packages":
                continue
            for parent in path.parents[:3]:
                if (parent / "pyvenv.cfg").is_file():
                    scripts = parent / ("Scripts" if os.name == "nt" else "bin")
                    script = shutil.which("hermes", path=str(scripts))
                    if script:
                        return script
    return None


def test_hermes_cli_plugin_resolves_from_fresh_worktree_for_each_profile(
    git_repo, tmp_path, monkeypatch
):
    """Repair dangling links, then load the plugin without a worktree .hermes."""
    cli_env = dict(os.environ, HERMES_DISABLE_LAZY_INSTALLS="1")
    cli_env.pop("HERMES_INSTALL_STATE_DIR", None)
    launcher = shutil.which("hermes")
    hermes_bin = _hermes_console_script(launcher, cli_env)
    # The provisioned console script has dependencies and needs no host state.
    if hermes_bin:
        cli_env["HERMES_INSTALL_STATE_DIR"] = str(tmp_path / "install-state")
    hermes_bin = hermes_bin or launcher
    if not hermes_bin or not _dir_symlinks_supported():
        pytest.skip("Hermes CLI and directory symlinks are required")
    hermes_home = tmp_path / "hermes-home"
    worktree = tmp_path / "fresh-worktree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    if site.ENABLE_USER_SITE and site.USER_BASE:
        cli_env.setdefault("PYTHONUSERBASE", site.USER_BASE)
    cli_env.update(fake_home_env(tmp_path), HERMES_HOME=str(hermes_home))
    PM.ensure_zf_profiles()
    for role in PM.ZF_PROFILES:
        link = hermes_home / "profiles" / role / "plugins" / "zerofactory"
        link.unlink()
        link.symlink_to(hermes_home / "missing-install", target_is_directory=True)
    PM.ensure_plugin_symlinks()

    assert not (worktree / ".hermes").exists()
    for role in PM.ZF_PROFILES:
        link = hermes_home / "profiles" / role / "plugins" / "zerofactory"
        assert link.resolve(strict=True) == PM.get_plugin_root().resolve()
        result = subprocess.run(
            [hermes_bin, "-p", role, "zerofactory", "list"],
            cwd=worktree,
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{role} via {hermes_bin}: {result.stderr}"
        assert "Zero Factory Kanban (0 tasks):" in result.stdout


def _registered_subcommands() -> set[str]:
    """Subcommand names of the real `hermes zerofactory` parser."""
    import argparse

    import __init__ as zf_cli

    parser = argparse.ArgumentParser(prog="hermes zerofactory")

    class Ctx:
        def register_cli_command(self, name, help, setup_fn, handler_fn):
            setup_fn(parser)

    zf_cli.register(Ctx())
    choices = next(
        action.choices
        for action in parser._actions
        if hasattr(action, "choices") and action.choices and "list" in action.choices
    )
    return set(choices)


def test_goldfish_template_posts_audits_but_cannot_change_board_state():
    """The auditor's terminal exists for its audit; every other command is denied."""
    from fnmatch import fnmatchcase

    # This tree's template: in a task worktree get_plugin_root() resolves to the
    # primary checkout, whose working tree can be older than the tree under test.
    template_path = (
        Path(__file__).resolve().parents[2]
        / "templates"
        / "zf-goldfish"
        / "config.yaml"
    )
    template = yaml.safe_load(template_path.read_text(encoding="utf-8"))
    assert template["toolsets"] == ["file", "terminal"]
    assert "terminal" not in template["agent"]["disabled_toolsets"]

    deny = template["approvals"]["deny"]
    commands = _registered_subcommands()
    assert {"list", "stats", "comment"} <= commands
    for name in sorted(commands):
        # list, stats and comment serve the audit; every other command changes board state.
        changing = name not in {"list", "stats", "comment"}
        for prefix in ("hermes zerofactory", "hermes -p zf-goldfish zerofactory"):
            command = f"{prefix} {name} --probe"
            denied = any(fnmatchcase(command, rule) for rule in deny)
            assert denied == changing, command
    # Hermes strips a profile flag placed after the plugin name, so deny that form outright.
    for command in (
        "hermes zerofactory --profile zf-goldfish move x",
        "hermes zerofactory -p zf-goldfish move x",
    ):
        assert any(fnmatchcase(command, rule) for rule in deny), command


if __name__ == "__main__":
    unittest.main()
