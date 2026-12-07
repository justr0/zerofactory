"""Unit tests for paths.py profile-path and assignee resolution."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

import dispatcher as D
import paths as P
from dashboard.plugin_api import (
    PROFILE_MAP as PA_PROFILE_MAP,
)
from dashboard.plugin_api import (
    VALID_ASSIGNEES as PA_VALID_ASSIGNEES,
)
from dashboard.plugin_api import (
    get_profile_state_db,
)
from dashboard.plugin_api import (
    normalize_assignee as PA_normalize_assignee,
)


class TestPathsResolution(unittest.TestCase):
    """Dedup + correctness tests for shared profile-path / assignee helpers in paths.py."""

    def _mk(self, base: Path, *parts: str) -> Path:
        """Create base/parts... and return the file path."""
        p = base.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch(exist_ok=True)
        return p

    def test_resolve_local_git_checkout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            checkout = root / "checkout"
            checkout.mkdir()
            (checkout / ".git").mkdir()
            self.assertEqual(P.resolve_local_git_checkout(checkout), checkout.resolve())
            self.assertIsNone(P.resolve_local_git_checkout(root))

    @contextlib.contextmanager
    def _with_fake_home(self, home_root: Path, plugin_root):
        """Redirect paths.Path.home to home_root and the plugin-relative root
        to plugin_root, and clear HERMES_HOME so paths.get_hermes_home() falls
        back to the mocked Path.home(); an inherited HERMES_HOME would
        otherwise win over the fake home and make resolution hit real
        on-disk state.db files.
        """
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch("pathlib.Path.home", return_value=home_root))
            stack.enter_context(
                mock.patch.object(P, "_plugin_profiles_root", return_value=plugin_root)
            )
            stack.enter_context(mock.patch.dict(os.environ, {"HERMES_HOME": ""}))
            yield

    # --- state.db resolution strategy --------------------------------------

    def test_state_db_per_profile(self):
        """Per-profile path wins when it exists (primary layout)."""
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            self._mk(home_root, ".hermes", "profiles", "zf-builder", "state.db")
            with self._with_fake_home(home_root, plugin_root=None):
                self.assertEqual(
                    P.resolve_profile_state_db("zf-builder"),
                    home_root / ".hermes" / "profiles" / "zf-builder" / "state.db",
                )

    def test_state_db_plugin_relative_fallback(self):
        """Plugin-relative fallback is returned when ONLY that exists."""
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            plugin_root = Path(td) / "plugin_profiles"
            self._mk(plugin_root, "zf-builder", "state.db")
            with self._with_fake_home(home_root, plugin_root=plugin_root):
                self.assertEqual(
                    P.resolve_profile_state_db("zf-builder"),
                    plugin_root / "zf-builder" / "state.db",
                )

    def test_state_db_global_fallback_and_none(self):
        """Global ~/.hermes/state.db is the last resort, and None when nothing exists."""
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            self._mk(home_root, ".hermes", "state.db")
            with self._with_fake_home(home_root, plugin_root=None):
                self.assertEqual(
                    P.resolve_profile_state_db("zf-builder"),
                    home_root / ".hermes" / "state.db",
                )

        # Nothing present -> None.
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            with self._with_fake_home(home_root, plugin_root=None):
                self.assertIsNone(P.resolve_profile_state_db("zf-builder"))

    def test_state_db_priority(self):
        """Resolution priority: canonical beats plugin-relative beats global."""
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            plugin_root = Path(td) / "plugin_profiles"
            self._mk(home_root, ".hermes", "state.db")
            self._mk(plugin_root, "zf-builder", "state.db")
            self._mk(home_root, ".hermes", "profiles", "zf-builder", "state.db")
            with self._with_fake_home(home_root, plugin_root=plugin_root):
                self.assertEqual(
                    P.resolve_profile_state_db("zf-builder"),
                    home_root / ".hermes" / "profiles" / "zf-builder" / "state.db",
                )
                # Remove the canonical one; plugin-relative now wins over global.
                (
                    home_root / ".hermes" / "profiles" / "zf-builder" / "state.db"
                ).unlink()
                self.assertEqual(
                    P.resolve_profile_state_db("zf-builder"),
                    plugin_root / "zf-builder" / "state.db",
                )

    # --- assignee normalization --------------------------------------------

    def test_normalize_assignee_roundtrip_and_unknown(self):
        """Round-trips valid profiles and maps unknown/empty assignees to unassigned."""
        self.assertEqual(P.normalize_assignee("zf-builder"), "zf-builder")
        self.assertEqual(P.normalize_assignee("zf-reviewer"), "zf-reviewer")
        self.assertEqual(P.normalize_assignee("zf-orchestrator"), "zf-orchestrator")
        self.assertEqual(P.normalize_assignee("human"), "human")
        self.assertEqual(P.normalize_assignee("unassigned"), "unassigned")
        self.assertEqual(P.normalize_assignee(None), "unassigned")
        self.assertEqual(P.normalize_assignee(""), "unassigned")
        self.assertEqual(P.normalize_assignee("antigravity"), "unassigned")
        self.assertEqual(P.normalize_assignee("some-custom-tool"), "unassigned")

    def test_resolve_status_assignee_and_stage_derivation(self):
        """Verify resolve_status_assignee, derive_task_stage (13 stages), and derive_ui_column (4 columns)."""
        # resolve_status_assignee
        self.assertEqual(P.resolve_status_assignee("triage"), "human")
        self.assertEqual(
            P.resolve_status_assignee("triage", target_assignee="zf-orchestrator"),
            "zf-orchestrator",
        )
        self.assertEqual(
            P.resolve_status_assignee("todo", current_assignee="human"), "zf-builder"
        )
        self.assertEqual(
            P.resolve_status_assignee("todo", current_assignee="unassigned"),
            "zf-builder",
        )
        self.assertEqual(
            P.resolve_status_assignee("todo", target_assignee="zf-reviewer"),
            "zf-reviewer",
        )
        self.assertEqual(
            P.resolve_status_assignee(
                "todo",
                target_assignee="zf-orchestrator",
                metadata={"triage_phase": "recovery"},
            ),
            "zf-orchestrator",
        )
        self.assertEqual(
            P.resolve_status_assignee(
                "todo",
                target_assignee="zf-orchestrator",
                metadata={"triage_phase": "elephant_drafting"},
            ),
            "zf-builder",
        )
        self.assertEqual(
            P.resolve_status_assignee("blocked", current_assignee="zf-builder"), "human"
        )

        # derive_task_stage and derive_ui_column across all 13 stages
        cases = [
            ("triage", "human", None, {}, "triage", "human"),
            (
                "triage",
                "human",
                None,
                {"awaiting_interview": True},
                "interview",
                "human",
            ),
            (
                "triage",
                "human",
                None,
                {"triage_phase": "human_approval"},
                "spec_approval",
                "human",
            ),
            ("triage", "zf-orchestrator", None, {}, "grill", "todo"),
            (
                "triage",
                "zf-orchestrator",
                None,
                {"triage_phase": "elephant_drafting"},
                "spec_draft",
                "todo",
            ),
            (
                "todo",
                "zf-goldfish",
                None,
                {"triage_phase": "goldfish_auditing"},
                "spec_audit",
                "todo",
            ),
            ("todo", "zf-builder", None, {}, "building", "todo"),
            (
                "todo",
                "zf-reviewer",
                "https://github.com/o/r/pull/1",
                {},
                "review",
                "todo",
            ),
            (
                "todo",
                "zf-orchestrator",
                None,
                {"triage_phase": "recovery"},
                "recovery",
                "todo",
            ),
            (
                "running",
                "zf-builder",
                None,
                {"awaiting_pr": True},
                "packaging",
                "running",
            ),
            ("running", "zf-builder", None, {}, "building", "running"),
            (
                "running",
                "zf-orchestrator",
                None,
                {"triage_phase": "recovery"},
                "recovery",
                "running",
            ),
            (
                "blocked",
                "human",
                "https://github.com/o/r/pull/1",
                {},
                "awaiting_merge",
                "human",
            ),
            ("blocked", "human", None, {}, "blocked", "human"),
            ("done", "zf-builder", None, {}, "done", "done"),
        ]
        for status, asgn, pr_url, meta, exp_stage, exp_col in cases:
            stage = P.derive_task_stage(status, asgn, pr_url, meta)
            self.assertEqual(stage, exp_stage)
            self.assertEqual(P.derive_ui_column(status, stage), exp_col)

    def test_task_metadata_coercion_for_assignee_and_stage(self):
        """Both task helpers accept object metadata and ignore invalid/non-object JSON."""
        for metadata, expected_assignee, expected_stage in (
            ({"triage_phase": "recovery"}, "zf-orchestrator", "recovery"),
            ('{"triage_phase":"recovery"}', "zf-orchestrator", "recovery"),
            ("{invalid", "zf-builder", "grill"),
            ("[]", "zf-builder", "grill"),
            ("", "zf-builder", "grill"),
        ):
            with self.subTest(metadata=metadata):
                self.assertEqual(
                    P.resolve_status_assignee(
                        "todo", target_assignee="zf-orchestrator", metadata=metadata
                    ),
                    expected_assignee,
                )
                self.assertEqual(
                    P.derive_task_stage("todo", "zf-orchestrator", metadata=metadata),
                    expected_stage,
                )
        self.assertEqual(
            P.derive_task_stage("done", "zf-builder", metadata="{invalid"), "done"
        )

    def test_dispatcher_and_dashboard_agree(self):
        """The dispatcher's spawn-path resolver and dashboard's get_profile_state_db agree."""
        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            plugin_root = Path(td) / "plugin_profiles"
            self._mk(plugin_root, "zf-reviewer", "state.db")
            with self._with_fake_home(home_root, plugin_root=plugin_root):
                expected = plugin_root / "zf-reviewer" / "state.db"
                self.assertEqual(D.resolve_profile_state_db("zf-reviewer"), expected)
                self.assertEqual(get_profile_state_db("zf-reviewer"), expected)
                self.assertIs(D.resolve_profile_state_db, P.resolve_profile_state_db)
                self.assertEqual(
                    get_profile_state_db("zf-reviewer"),
                    P.resolve_profile_state_db("zf-reviewer"),
                )

    def test_single_source_of_truth_identity(self):
        """dispatcher and dashboard re-export the SAME objects from paths.py."""
        self.assertIs(D.PROFILE_MAP, P.PROFILE_MAP)
        self.assertIs(PA_PROFILE_MAP, P.PROFILE_MAP)
        self.assertIs(D.normalize_assignee, P.normalize_assignee)
        self.assertIs(PA_normalize_assignee, P.normalize_assignee)
        self.assertIs(PA_VALID_ASSIGNEES, P.VALID_ASSIGNEES)
        self.assertCountEqual(
            PA_VALID_ASSIGNEES,
            {
                "unassigned",
                "human",
                "zf-builder",
                "zf-reviewer",
                "zf-orchestrator",
                "zf-goldfish",
            },
        )
        self.assertCountEqual(
            D.VALID_PROFILES,
            {"zf-builder", "zf-reviewer", "zf-orchestrator", "zf-goldfish"},
        )
        self.assertNotIn("unassigned", D.VALID_PROFILES)

    def test_workspace_paths(self):
        """Test default and overridden workspace directories."""
        import os

        with tempfile.TemporaryDirectory() as td:
            home_root = Path(td) / "home"
            with mock.patch("pathlib.Path.home", return_value=home_root):
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(
                        P.get_workspaces_root(),
                        home_root / ".zerofactory" / "workspaces",
                    )
                    self.assertEqual(
                        P.get_board_repos_dir("my-board"),
                        home_root
                        / ".zerofactory"
                        / "workspaces"
                        / "my-board"
                        / "repos",
                    )
                    self.assertEqual(
                        P.get_board_worktrees_dir("my-board"),
                        home_root
                        / ".zerofactory"
                        / "workspaces"
                        / "my-board"
                        / "worktrees",
                    )

                custom_ws = Path(td) / "custom_workspaces"
                with mock.patch.dict(
                    os.environ, {"ZEROFACTORY_WORKSPACES_DIR": str(custom_ws)}
                ):
                    self.assertEqual(P.get_workspaces_root(), custom_ws.resolve())
                    self.assertEqual(
                        P.get_board_repos_dir("my-board"),
                        custom_ws.resolve() / "my-board" / "repos",
                    )
                    self.assertEqual(
                        P.get_board_worktrees_dir("my-board"),
                        custom_ws.resolve() / "my-board" / "worktrees",
                    )

    def test_hermes_home_respected_across_modules(self):
        import os
        import dispatcher.config as disp_cfg
        import migrations.runner as mig_runner
        import scripts.zf_openwiki_gate as ow_gate
        import dashboard.routes.stats as stats_route

        with tempfile.TemporaryDirectory() as td:
            hermes_home = Path(td) / "custom_hermes"
            hermes_home.mkdir()
            with mock.patch.dict(
                os.environ, {"HERMES_HOME": str(hermes_home)}, clear=False
            ):
                os.environ.pop("ZEROFACTORY_DB", None)
                os.environ.pop("OPENWIKI_STATE_FILE", None)
                expected_db = hermes_home.resolve() / "zerofactory.db"
                self.assertEqual(disp_cfg.get_db_path(), expected_db)
                self.assertEqual(mig_runner._resolve_default_db_path(), expected_db)
                self.assertEqual(P.get_zerofactory_db_path(), expected_db)
                self.assertEqual(
                    ow_gate._get_state_file(),
                    hermes_home.resolve() / "openwiki_state.json",
                )
                self.assertEqual(
                    stats_route._get_orchestrator_executions_db_path(),
                    str(
                        hermes_home.resolve()
                        / "profiles"
                        / "zf-orchestrator"
                        / "cron"
                        / "executions.db"
                    ),
                )

    def test_get_zerofactory_db_path_strips_only_zf_profiles(self):
        import os
        import dashboard.db as dash_db
        import dispatcher.config as disp_cfg

        with tempfile.TemporaryDirectory() as td:
            hermes_root = Path(td) / "hermes"
            zf_reviewer_home = hermes_root / "profiles" / "zf-reviewer"
            work_profile_home = hermes_root / "profiles" / "work"
            zf_reviewer_home.mkdir(parents=True)
            work_profile_home.mkdir(parents=True)

            # Specialist profile: resolves to shared root zerofactory.db
            with mock.patch.dict(
                os.environ, {"HERMES_HOME": str(zf_reviewer_home)}, clear=False
            ):
                os.environ.pop("ZEROFACTORY_DB", None)
                expected = hermes_root.resolve() / "zerofactory.db"
                self.assertEqual(P.get_zerofactory_db_path(), expected)
                self.assertEqual(dash_db.get_db_path(), expected)
                self.assertEqual(disp_cfg.get_db_path(), expected)

            # Non-zf user profile: preserves HERMES_HOME verbatim
            with mock.patch.dict(
                os.environ, {"HERMES_HOME": str(work_profile_home)}, clear=False
            ):
                os.environ.pop("ZEROFACTORY_DB", None)
                self.assertEqual(
                    P.get_zerofactory_db_path(),
                    work_profile_home.resolve() / "zerofactory.db",
                )

            # Explicit ZEROFACTORY_DB override always wins
            override = Path(td) / "override.db"
            with mock.patch.dict(
                os.environ,
                {
                    "HERMES_HOME": str(zf_reviewer_home),
                    "ZEROFACTORY_DB": str(override),
                },
                clear=False,
            ):
                self.assertEqual(P.get_zerofactory_db_path(), override)

    def test_bound_hermes_home_keeps_raw_relocated_profile_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "scoped"
            profile = root / "profiles" / "zf-reviewer"
            profile.parent.mkdir(parents=True)
            relocated = Path(td) / "relocated"
            relocated.mkdir()
            try:
                profile.symlink_to(relocated, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")

            constants = ModuleType("hermes_constants")
            constants.get_hermes_home_override = lambda: str(profile)
            ambient = Path(td) / "ambient"
            env = {"HERMES_HOME": str(ambient), "HERMES_PROFILE": "default"}
            with (
                mock.patch.dict(sys.modules, {"hermes_constants": constants}),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                self.assertEqual(P.get_active_profile(), "zf-reviewer")
                self.assertEqual(P.get_hermes_home(), relocated.resolve())
                self.assertEqual(P.get_hermes_profiles_root(), root.resolve() / "profiles")
                self.assertEqual(
                    P.get_zerofactory_db_path(), root.resolve() / "zerofactory.db"
                )
                marker_root = root.resolve() / "zerofactory-stop-markers"
                self.assertEqual(P.get_zerofactory_stop_marker_root(), marker_root)
                with self.assertRaisesRegex(
                    ValueError, "reserved stop-marker directory"
                ):
                    P.validate_zerofactory_db_path(marker_root / "board.db")

    def test_bound_operator_home_does_not_inherit_ambient_profile(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "operator"
            constants = ModuleType("hermes_constants")
            constants.get_hermes_home_override = lambda: str(home)
            env = {"HERMES_HOME": td, "HERMES_PROFILE": "zf-reviewer"}
            with (
                mock.patch.dict(sys.modules, {"hermes_constants": constants}),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                self.assertIsNone(P.get_active_profile())
                self.assertEqual(
                    P.get_zerofactory_db_path(), home.resolve() / "zerofactory.db"
                )
                # Older Hermes has no context hook; standalone behavior remains intact.
                del constants.get_hermes_home_override
                self.assertEqual(P.get_active_profile(), "zf-reviewer")
                self.assertEqual(
                    P.get_zerofactory_db_path(), Path(td).resolve() / "zerofactory.db"
                )

    def test_stop_marker_root_shares_base_for_symlinked_profile_home(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hermes"
            profile = root / "profiles" / "zf-reviewer"
            relocated_profile = Path(td) / "relocated" / "reviewer"
            relocated_profile.mkdir(parents=True)
            profile.parent.mkdir(parents=True)
            try:
                profile.symlink_to(relocated_profile, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(profile)}):
                profile_marker_root = P.get_zerofactory_stop_marker_root()
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(root)}):
                gateway_marker_root = P.get_zerofactory_stop_marker_root()

            expected = root.resolve() / "zerofactory-stop-markers"
            self.assertEqual(profile_marker_root, expected)
            self.assertEqual(gateway_marker_root, expected)

    def test_stop_marker_root_resolves_profile_home_alias(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hermes"
            profile = root / "profiles" / "zf-reviewer"
            profile.mkdir(parents=True)
            alias = Path(td) / "profile-alias"
            try:
                alias.symlink_to(profile, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlinks are unavailable: {exc}")

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(alias)}):
                self.assertEqual(P.get_hermes_home(), profile.resolve())
                marker_root = P.get_zerofactory_stop_marker_root()

            self.assertEqual(marker_root, root.resolve() / "zerofactory-stop-markers")


    def test_stop_marker_root_normalizes_every_profile_home(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hermes"
            (root / "profiles" / "personal").mkdir(parents=True)
            (root / "profiles" / "zf-reviewer").mkdir(parents=True)

            for name in ("personal", "zf-reviewer", "custom"):
                profile_home = root / "profiles" / name
                profile_home.mkdir(parents=True, exist_ok=True)
                with mock.patch.dict(os.environ, {"HERMES_HOME": str(profile_home)}):
                    self.assertEqual(
                        P.get_zerofactory_stop_marker_root(),
                        root.resolve() / "zerofactory-stop-markers",
                    )

    def test_validate_zerofactory_db_path_rejects_reserved_and_aliased_paths(self):
        with tempfile.TemporaryDirectory() as td:
            hermes_home = Path(td) / "hermes"
            marker_root = hermes_home / "zerofactory-stop-markers"
            marker_root.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}):
                self.assertIsNone(
                    P.validate_zerofactory_db_path(hermes_home / "zerofactory.db")
                )
                with self.assertRaisesRegex(
                    ValueError, "reserved stop-marker directory"
                ):
                    P.validate_zerofactory_db_path(marker_root / "board.db")

                alias = Path(td) / "board-alias.db"
                try:
                    alias.symlink_to(marker_root / "board.db")
                except OSError as exc:
                    self.skipTest(f"symlinks are unavailable: {exc}")
                with self.assertRaisesRegex(
                    ValueError, "reserved stop-marker directory"
                ):
                    P.validate_zerofactory_db_path(alias)
if __name__ == "__main__":
    unittest.main()
