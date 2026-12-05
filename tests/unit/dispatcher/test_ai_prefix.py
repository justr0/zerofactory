"""Unit tests for the `[AI:<role>]` attribution prefix applied to agent-authored GitHub PRs/comments."""

import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from dispatcher import ai_prefix
from tests.unit.dispatcher.test_egm_triage import reap_mock_worker


class TestAiPrefix:
    def test_plain_text_is_prefixed(self):
        assert ai_prefix("feat(auth): add JWT token generator") == (
            "[AI:zf-builder] feat(auth): add JWT token generator"
        )

    def test_idempotent_on_existing_prefix(self):
        assert ai_prefix("[AI:zf-builder] Fix bug") == "[AI:zf-builder] Fix bug"
        assert ai_prefix("[AI:zf-reviewer] Fix bug") == "[AI:zf-reviewer] Fix bug"

    def test_custom_role(self):
        assert (
            ai_prefix("review notes", role="zf-reviewer")
            == "[AI:zf-reviewer] review notes"
        )

    def test_empty_and_blank_input_unchanged(self):
        assert ai_prefix("") == ""
        assert ai_prefix("   ") == "   "

    def test_multiline_pr_body_prefixed_once(self):
        body = "chore: fix tests\n\nAutomated PR for task zf-abc\n\nCompleted by: @zf-builder"
        prefixed = ai_prefix(body)
        assert prefixed == "[AI:zf-builder] " + body
        assert prefixed.count("[AI:zf-builder]") == 1

    def test_leading_whitespace_stripped_before_prefix(self):
        assert ai_prefix("\n  indented body") == "[AI:zf-builder] indented body"


class TestDispatcherPrCreationUsesAiPrefix:
    """The dispatcher's `gh pr create` call must prefix title and body with `[AI:<role>]`."""

    def test_pr_create_command_captures_ai_prefixed_title_and_body(self, request):
        """Exercise the scheduler PR-open code path via the fake-gh e2e pattern."""
        try:
            from tests.e2e.test_multi_agent_workflow import TestMultiAgentLifecycleE2E
        except (ImportError, ModuleNotFoundError):
            from zerofactory.tests.e2e.test_multi_agent_workflow import (
                TestMultiAgentLifecycleE2E,
            )

        case = TestMultiAgentLifecycleE2E(
            "test_01_full_delivery_cycle_builder_review_rounds_approval_and_merge"
        )
        request.addfinalizer(case.doCleanups)
        # Reuse setUp to create db + board + repo, then drive the same
        # builder-finished -> dispatch -> PR-opened sequence as test_01.
        case.setUp()
        try:
            from dashboard.plugin_api import TaskCreate, create_task, get_task

            t_res = create_task(
                TaskCreate(
                    board_slug=case.board_slug,
                    title="Implement Feature X",
                    description="desc",
                    status="todo",
                    assignee="zf-builder",
                    priority="P1",
                )
            )
            task_id = t_res["id"]

            import dispatcher

            with patch.object(
                dispatcher, "spawn_agent_worker", return_value=(4242, "sess-builder")
            ) as spawn:
                assert dispatcher.run_dispatch_cycle(case.db_path)["ok"]
            spawn.assert_called_once()
            t_info = get_task(task_id)["task"]
            assert (t_info["status"], t_info["assignee"]) == ("running", "zf-builder")
            worktree_path = Path(t_info["workspace_path"])

            (worktree_path / "feature.py").write_text("def f(): pass\n")
            case._git(worktree_path, "add", ".")
            case._git(worktree_path, "commit", "-m", "feat: implement feature")
            reap_mock_worker(case.db_path, task_id, int(time.time()))
            assert get_task(task_id)["task"]["metadata"]["awaiting_pr"] is True

            pr_url = "https://github.com/example/repo/pull/900"
            captured = []
            orig_run = subprocess.run

            def mock_gh_run(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "gh":
                    captured.append(list(cmd))
                    if "create" in cmd:
                        return subprocess.CompletedProcess(
                            args=cmd, returncode=0, stdout=pr_url, stderr=""
                        )
                    if "view" in cmd:
                        # Fail the branch lookup so the scheduler falls through
                        # to the `gh pr create` code path (fresh PR, no URL yet).
                        return subprocess.CompletedProcess(
                            args=cmd, returncode=1, stdout="", stderr="not found"
                        )
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout="", stderr=""
                    )
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
                    if cmd[1] == "push":
                        return subprocess.CompletedProcess(
                            args=cmd, returncode=0, stdout="", stderr=""
                        )
                    return orig_run(cmd, *args, **kwargs)
                return orig_run(cmd, *args, **kwargs)

            with patch("subprocess.run", side_effect=mock_gh_run):
                res = dispatcher.run_dispatch_cycle(case.db_path)
            assert res["ok"]

            create_cmds = [c for c in captured if "create" in c]
            assert create_cmds, "gh pr create was never invoked"
            cmd = create_cmds[0]
            title = cmd[cmd.index("--title") + 1]
            body = cmd[cmd.index("--body") + 1]
            assert title.startswith("[AI:zf-builder]"), (
                f"PR title missing [AI:zf-builder] prefix: {title!r}"
            )
            assert body.startswith("[AI:zf-builder] "), (
                f"PR body missing [AI:zf-builder] prefix: {body!r}"
            )
            assert title.count("[AI:zf-builder]") == 1
            assert body.count("[AI:zf-builder]") == 1

            t_info2 = get_task(task_id)["task"]
            assert t_info2["assignee"] == "zf-reviewer"
            assert t_info2["pr_url"] == pr_url
        finally:
            case.tearDown()
