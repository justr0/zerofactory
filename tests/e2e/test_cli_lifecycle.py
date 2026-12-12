"""End-to-End validation of all Zero Factory CLI commands."""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import __init__ as zf_cli
from dashboard.plugin_api import init_db
from tests.conftest import HOME_ENV_KEYS, fake_home_env, force_rmtree


class TestZeroFactoryCLIE2E(unittest.TestCase):
    """End-to-End validation of all Zero Factory CLI commands."""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="zf-cli-e2e-")
        self.db_path = Path(self.td) / "cli_test.db"
        self.lock_path = Path(self.td) / "cli_lock.lock"
        self.fake_home = Path(self.td) / "home"
        self.fake_home.mkdir(parents=True)

        self.orig_env = {
            "ZEROFACTORY_DB": os.environ.get("ZEROFACTORY_DB"),
            "ZEROFACTORY_LOCK_PATH": os.environ.get("ZEROFACTORY_LOCK_PATH"),
            "ZEROFACTORY_DISABLE_DISPATCHER": os.environ.get(
                "ZEROFACTORY_DISABLE_DISPATCHER"
            ),
            "ZEROFACTORY_SKIP_WORKER_SPAWN": os.environ.get(
                "ZEROFACTORY_SKIP_WORKER_SPAWN"
            ),
            "ZEROFACTORY_SKIP_GIT": os.environ.get("ZEROFACTORY_SKIP_GIT"),
            **{key: os.environ.get(key) for key in HOME_ENV_KEYS},
            "HERMES_PROFILE": os.environ.get("HERMES_PROFILE"),
            "HERMES_HOME": os.environ.get("HERMES_HOME"),
        }

        os.environ["ZEROFACTORY_DB"] = str(self.db_path)
        os.environ["ZEROFACTORY_LOCK_PATH"] = str(self.lock_path)
        os.environ["ZEROFACTORY_DISABLE_DISPATCHER"] = "1"
        os.environ["ZEROFACTORY_SKIP_WORKER_SPAWN"] = "1"
        os.environ["ZEROFACTORY_SKIP_GIT"] = "1"
        os.environ.update(fake_home_env(self.fake_home))
        # Pop HERMES_HOME (set in factory worker sessions) so get_hermes_home()
        # falls back to Path.home()/.hermes, which tracks the fake home.
        # NOTE: setting it to the scratch path instead would break
        # get_hermes_home() because TMPDIR itself lives under
        # ~/.hermes/profiles/<profile>/cache/scratch.
        os.environ.pop("HERMES_HOME", None)
        init_db(force=True)

        # Build real CLI parser via __init__.register
        self.parser = argparse.ArgumentParser(prog="hermes zerofactory")
        self.cli_handler = None

        class MockCtx:
            def register_cli_command(ctx_self, name, help, setup_fn, handler_fn):
                setup_fn(self.parser)
                self.cli_handler = handler_fn

        zf_cli.register(MockCtx())
        self.assertIsNotNone(self.cli_handler, "CLI handler must be registered")

    def tearDown(self):
        for k, v in self.orig_env.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        force_rmtree(self.td)

    def _run_cli(self, args_list: list[str]) -> str:
        """Parse arguments and execute the CLI handler, returning captured stdout."""
        args = self.parser.parse_args(args_list)
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.cli_handler(args)
        return buf.getvalue()

    def test_01_cli_setup_and_sync_profiles(self):
        """CLI setup bootstraps profiles and sync-profiles updates templates."""
        # 1. Setup profiles
        out = self._run_cli(["setup"])
        self.assertIn("Zero Factory Profiles Setup", out)
        profiles_dir = self.fake_home / ".hermes" / "profiles"
        self.assertTrue(profiles_dir.exists())
        for prof in ("zf-orchestrator", "zf-builder", "zf-reviewer"):
            self.assertTrue((profiles_dir / prof).is_dir())
            self.assertTrue((profiles_dir / prof / "SOUL.md").is_file())
            self.assertTrue((profiles_dir / prof / "config.yaml").is_file())

        # 2. Sync profiles
        out_sync = self._run_cli(["sync-profiles"])
        self.assertIn("Zero Factory Profiles Synced", out_sync)

    def test_cli_cold_dispatch_and_watchdog(self):
        commands = (
            (["dispatch"], "Dispatch result: Dispatch cycle complete:"),
            (["cron", "run", "zero-factory-task-queue-check"], "Dispatched cycle:"),
        )
        identities = {
            "HERMES_PROFILE": "zf-gatekeeper",
            "HERMES_KANBAN_TASK": "task-under-dispatch",
            "ZEROFACTORY_WORKER_EXECUTION_ID": "a" * 32,
        }
        for args, success in commands:
            db = self.db_path.with_name(f"{args[0]}-cold.db")
            lock = db.with_suffix(".lock")
            with patch.dict(
                os.environ, ZEROFACTORY_DB=str(db), ZEROFACTORY_LOCK_PATH=str(lock)
            ):
                for key in identities:
                    os.environ.pop(key, None)
                for key, value in identities.items():
                    with (
                        self.subTest(command=args, identity=key),
                        patch.dict(os.environ, {key: value}),
                    ):
                        self.assertEqual(
                            self._run_cli(args).strip(),
                            "Dispatch skipped: dispatcher_disabled",
                        )
                        self.assertFalse(db.exists())
                        self.assertFalse(lock.exists())
                os.environ["HERMES_PROFILE"] = "default"
                self.assertIn(success, self._run_cli(args))
                uri = f"{db.as_uri()}?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as conn:
                    self.assertIsNone(conn.execute("SELECT 1 FROM tasks").fetchone())

    def test_spec_cli_actor_override_does_not_grant_operator_authority(self):
        from fastapi import HTTPException

        from dispatcher.worker_handoff import EXECUTION_ID_ENV

        def snapshot():
            with closing(sqlite3.connect(self.db_path)) as conn:
                return tuple(
                    conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                    for table in ("tasks", "task_comments", "task_activity")
                )

        gate = {
            "awaiting_approval": True,
            "specification": "Draft",
            "revision_count": 3,
        }
        parked = {
            "egm": True,
            "triage_phase": "goldfish_auditing",
            "specification": "Draft",
            "permanently_blocked": True,
            "worker_failure_retries": 3,
            "orchestrator_recovery_count": 1,
        }
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks (id, title, status, assignee, priority, metadata, created_at, updated_at) "
                "VALUES (?, ?, ?, 'human', 'P2', ?, 1, 1)",
                (
                    ("gate", "Audited draft", "triage", json.dumps(gate)),
                    ("parked", "Failed audit", "blocked", json.dumps(parked)),
                ),
            )
        initial = snapshot()
        with patch.dict(os.environ):
            for key in ("HERMES_HOME", "HERMES_PROFILE", EXECUTION_ID_ENV):
                os.environ.pop(key, None)
            for identity in (
                {"HERMES_PROFILE": "zf-orchestrator"},
                {EXECUTION_ID_ENV: "a" * 32},
            ):
                with (
                    self.subTest(identity=next(iter(identity))),
                    patch.dict(os.environ, identity),
                ):
                    for args, status in (
                        (["triage", "gate", "--mode", "egm"], 403),
                        (["reject", "gate", "--feedback", "Revise"], 403),
                        (["approve", "gate"], 403),
                        (["move", "gate", "done"], 409),
                        (["move", "gate", "done", "--no-pr"], 400),
                    ):
                        with self.assertRaises(HTTPException) as refused:
                            self._run_cli([*args, "--actor", "user"])
                        self.assertEqual(refused.exception.status_code, status)
                        self.assertEqual(snapshot(), initial)
                    with self.assertRaises(SystemExit) as refused:
                        self._run_cli(["recover", "parked", "--actor", "user"])
                    self.assertEqual(refused.exception.code, 1)
                    self.assertEqual(snapshot(), initial)

            out = self._run_cli(["reject", "gate", "--feedback", "Human revision four"])
            self.assertIn("Revision requested", out)
            out = self._run_cli(["recover", "parked"])
            self.assertIn("back to todo for zf-goldfish", out)

        with closing(sqlite3.connect(self.db_path)) as conn:
            gate, recovered = conn.execute(
                "SELECT status, assignee, metadata FROM tasks "
                "WHERE id IN ('gate', 'parked') ORDER BY id"
            ).fetchall()
        self.assertEqual(gate[1], "zf-orchestrator")
        self.assertEqual(json.loads(gate[2])["revision_count"], 4)
        self.assertEqual(recovered[:2], ("todo", "zf-goldfish"))
        recovered_metadata = json.loads(recovered[2])
        self.assertEqual(recovered_metadata["recovered_by"], "user")
        self.assertEqual(recovered_metadata["orchestrator_recovery_count"], 1)

    def test_cli_move_reports_with_the_dispatch_handoff_token(self):
        """A worker's `move done` carries the token of its own dispatch, or is rejected.

        Nothing here is hand-seeded: the scheduler's real claim puts the header on the
        prompt, the real spawner builds the launched argv and env, Hermes persists
        that prompt as the worker session's first user message, and the CLI reads the
        token back from that transcript. The route's stale-report gate is unchanged.
        """
        import dispatcher as dispatcher_mod
        import dispatcher.process_manager as process_manager
        import dispatcher.worker_spawner as spawner_mod
        from dispatcher.worker_handoff import token_from_prompt
        from tests.unit.dispatcher.test_reviewer_prompt import mock_worker_identity

        self._run_cli(["board", "create", "https://github.com/example/handoff.git"])
        out_create = self._run_cli(
            [
                "create",
                "Handoff token task",
                "--board",
                "example-handoff",
                "--status",
                "todo",
                "--assignee",
                "zf-builder",
            ]
        )
        task_id = [part for part in out_create.split() if part.startswith("zf-")][
            0
        ].rstrip(":")
        profile_db = self.fake_home / ".hermes" / "profiles" / "zf-builder" / "state.db"
        profile_db.parent.mkdir(parents=True)
        with sqlite3.connect(str(profile_db)) as conn:
            conn.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT)"
            )
            conn.execute(
                "CREATE TABLE sessions (id TEXT, started_at REAL, title TEXT, cwd TEXT)"
            )

        # Keep this test's synthetic children out of the shared registry.
        self.enterContext(patch.dict(spawner_mod._active_workers, clear=True))

        def worker_group_gone(proc, pid, identity):
            assert proc is not None and proc.pid == pid == identity["pid"]
            assert identity == process_manager.get_worker_process_identity(
                task_id, db_path=self.db_path
            )
            return proc.poll() is not None

        self.enterContext(
            patch.object(
                process_manager, "_worker_process_group_gone", worker_group_gone
            )
        )

        launched = []
        launch_marker = "zf-e2e-worker-launch"
        starting = {"session": None}
        next_pid = count(424242)

        def worker_launch_marker(cmd, exit_prefix, *, report_launch=False):
            assert report_launch
            return [launch_marker, str(exit_prefix), *cmd]

        def popen(argv, *, stdin, env, cwd, **_kwargs):
            assert argv[0] == launch_marker
            exit_prefix, *cmd = argv[1:]
            assert cmd[cmd.index("--query-file") + 1] == "-"
            prompt = stdin.read().decode("utf-8")
            launched.append((env, prompt))
            # Hermes persists the prompt read from stdin as the first user message.
            with sqlite3.connect(str(profile_db)) as conn:
                conn.execute(
                    "INSERT INTO sessions VALUES (?, ?, '', ?)",
                    (starting["session"], time.time(), cwd),
                )
                conn.execute(
                    "INSERT INTO messages VALUES (?, 'user', ?)",
                    (starting["session"], prompt),
                )
            Path(f"{exit_prefix}.spawn").write_text(
                '{"started": true}', encoding="utf-8"
            )
            return SimpleNamespace(pid=next(next_pid), poll=Mock(return_value=None))

        def tracked():
            """The task's status and metadata as the dispatcher tracks them."""
            with sqlite3.connect(str(self.db_path)) as conn:
                row = conn.execute(
                    "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            return row[0], json.loads(row[1] or "{}")

        def dispatch(session):
            """Dispatch the task for real; the worker's Hermes session `session`
            starts and persists the launched prompt as its first user message."""
            if tracked()[0] == "running":
                spawner_mod._active_workers[task_id].poll.return_value = 0
                # Requeue through the real stop-and-transition path; the last
                # synthetic child has already exited and has no descendants.
                self.assertEqual(
                    self._run_cli(["move", task_id, "todo", "--actor", "user"]).strip(),
                    f"Moved task {task_id} to todo",
                )
            launched.clear()
            starting["session"] = session
            # The fake wrapper acknowledges exec; prompt transport, scheduler
            # attachment and session lookup are the real implementations.
            subprocess_stub = SimpleNamespace(Popen=popen, STDOUT=subprocess.STDOUT)
            with (
                patch.dict(os.environ),
                patch.object(spawner_mod, "build_shell_wrapper", worker_launch_marker),
                patch.object(
                    spawner_mod, "worker_identity_capture_supported", return_value=True
                ),
                patch.object(
                    spawner_mod,
                    "_worker_identity_for_process",
                    side_effect=lambda proc, db, token: mock_worker_identity(
                        proc.pid, db, token
                    ),
                ),
                patch.object(spawner_mod, "_spawn_windows_job_process", popen),
                patch.object(spawner_mod, "subprocess", subprocess_stub),
            ):
                os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
                os.environ.pop("ZEROFACTORY_WORKER_COMMAND", None)
                os.environ.pop("ZEROFACTORY_WORKER_ARGS", None)
                self.assertTrue(dispatcher_mod.run_dispatch_cycle(self.db_path)["ok"])
            self.assertEqual(len(launched), 1, "one worker per dispatch")
            env, prompt = launched[0]
            status, meta = tracked()
            self.assertEqual(status, "running")
            token = meta["worker_execution_id"]
            self.assertEqual(env["ZEROFACTORY_WORKER_EXECUTION_ID"], token)
            self.assertEqual(
                meta["worker_process_identity"]["token"],
                env["ZEROFACTORY_WORKER_GROUP_TOKEN"],
            )
            # The header sits above the untouched task body, as the parser expects.
            self.assertEqual(token_from_prompt(prompt), token)
            self.assertIn(f"Task ID: {task_id}", prompt)
            return token

        def report(session, *extra, env=None):
            """A command of session `session` in the worker's own gateway environment:
            its session id, and never another process's handoff variable."""
            environ = dict(os.environ)
            environ.pop("ZEROFACTORY_WORKER_EXECUTION_ID", None)
            environ.pop("HERMES_SESSION_ID", None)
            environ.update({"HERMES_SESSION_ID": session, **(env or {})})
            with patch.dict(os.environ, environ, clear=True):
                try:
                    return self._run_cli(
                        ["move", task_id, "done", "--actor", "zf-builder", *extra]
                    ).strip()
                except SystemExit as exc:
                    return f"exit {exc.code}"

        with sqlite3.connect(str(profile_db)) as conn:
            conn.execute(
                "INSERT INTO messages VALUES ('sess-other', 'user', ?)",
                (f"Task ID: {task_id}\n dispatched by an older dispatcher: no header",),
            )

        # A zombie of the first dispatch, then the live worker's own dispatch.
        stale = dispatch("sess-stale")
        current = dispatch("sess-worker")
        self.assertNotEqual(stale, current)

        # Without the current token the completion report is still rejected.
        for session in ("sess-stale", "sess-other"):
            assert report(session) == "exit 1", session
        status, meta = tracked()
        assert status == "running" and meta["worker_execution_id"] == current
        assert not meta.get("awaiting_pr")

        # The worker's own session carries the token of its latest dispatch.
        assert report("sess-worker") == f"Moved task {task_id} to done"
        status, meta = tracked()
        assert status == "running" and meta["awaiting_pr"] is True
        assert meta["worker_execution_id"] == current

        # A worker whose transcript has no token passes it by flag, or by env.
        later = dispatch("sess-flag")
        assert (
            report("sess-other", "--execution-id", later)
            == f"Moved task {task_id} to done"
        )
        again = dispatch("sess-env")
        assert (
            report("sess-other", env={"ZEROFACTORY_WORKER_EXECUTION_ID": again})
            == f"Moved task {task_id} to done"
        )

        # A stale env token outranks the transcript even where the transcript holds
        # the current one: precedence is env over session, not "whichever matches".
        newest = dispatch("sess-newest")
        assert (
            report("sess-newest", env={"ZEROFACTORY_WORKER_EXECUTION_ID": stale})
            == "exit 1"
        )
        status, meta = tracked()
        assert status == "running" and meta["worker_execution_id"] == newest
        assert not meta.get("awaiting_pr")
        assert report("sess-newest") == f"Moved task {task_id} to done"

    def _seed_running_egm(self, task_id, role, phase, token, **extra):
        metadata = dict(
            egm=True, triage_phase=phase, worker_execution_id=token, **extra
        )
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
                "VALUES (?, 'Triage task', 'running', ?, ?, 1, 1)",
                (task_id, role, json.dumps(metadata)),
            )
        return metadata

    def _egm_metadata(self, task_id):
        with closing(sqlite3.connect(self.db_path)) as conn:
            raw = conn.execute(
                "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()[0]
        return json.loads(raw)

    def test_cli_egm_draft_uses_dispatch_handoff_context(self):
        from fastapi import HTTPException

        from dispatcher.worker_handoff import with_execution_token

        draft_id = "zf-draft"
        draft_token, stale = "a" * 32, "c" * 32
        profile_db = (
            self.fake_home / ".hermes" / "profiles" / "zf-orchestrator" / "state.db"
        )
        profile_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(profile_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT)"
            )
            conn.executemany(
                "INSERT INTO messages VALUES (?, 'user', ?)",
                [
                    ("old", with_execution_token("Draft this spec", stale)),
                    ("current", with_execution_token("Draft this spec", draft_token)),
                ],
            )

        self._seed_running_egm(
            draft_id, "zf-orchestrator", "elephant_drafting", draft_token
        )
        draft_args = ["update", draft_id, "--specification", "Fresh draft"]
        with patch.dict(
            os.environ,
            HERMES_PROFILE="zf-orchestrator",
            HERMES_SESSION_ID="old",
            ZEROFACTORY_WORKER_EXECUTION_ID="",
        ):
            with self.assertRaises(HTTPException) as stale_update:
                self._run_cli(draft_args)
            assert stale_update.exception.status_code == 409
            os.environ["HERMES_SESSION_ID"] = "current"
            assert f"Updated task {draft_id}" in self._run_cli(draft_args)
            assert f"Updated task {draft_id}" in self._run_cli(
                ["update", draft_id, "--title", "Renamed without resubmitting a draft"]
            )

        meta = self._egm_metadata(draft_id)
        self.assertEqual(meta["specification"], "Fresh draft")
        self.assertEqual(meta["egm_draft_saved"], draft_token)

    def _egm_prompt_command(self, prompt, marker):
        """Arguments of the orchestrator prompt line that carries `marker`."""
        from dispatcher.worker_handoff import EXECUTION_ID_ENV

        line = next(line for line in prompt.splitlines() if marker in line)
        os.environ[EXECUTION_ID_ENV] = "c" * 32  # another worker's gateway env
        return shlex.split(line[line.index("hermes zerofactory ") :])[2:]

    def test_cli_egm_prompt_saves_the_draft_from_a_file(self):
        task_id, token = "zf-draft-file", "a" * 32
        metadata = self._seed_running_egm(
            task_id, "zf-orchestrator", "elephant_drafting", token
        )
        prompt, _env = self._capture_egm_adapter_launch(
            task_id, "zf-orchestrator", metadata
        )
        args = self._egm_prompt_command(prompt, "--specification-file")
        spec_file = Path(args[args.index("--specification-file") + 1])
        self.assertEqual(spec_file.name, f"zf-orchestrator-spec-{task_id}.md")
        self.assertEqual(args[args.index("--execution-id") + 1], token)
        spec = '## Spec\n\nRun `pytest -q` in $(pwd) before "commit".\n'
        spec_file.parent.mkdir(parents=True, exist_ok=True)
        spec_file.write_text(spec, encoding="utf-8")

        self.assertIn(f"Updated task {task_id}", self._run_cli(args))

        meta = self._egm_metadata(task_id)
        self.assertEqual(meta["specification"], spec)
        self.assertEqual(meta["egm_draft_saved"], token)

    def test_cli_egm_prompt_asks_the_human_from_a_file(self):
        task_id, token = "zf-ask-file", "b" * 32
        metadata = self._seed_running_egm(
            task_id, "zf-orchestrator", "elephant_drafting", token
        )
        prompt, _env = self._capture_egm_adapter_launch(
            task_id, "zf-orchestrator", metadata
        )
        args = self._egm_prompt_command(prompt, "--interview-question")
        question_file = Path(args[args.index("--body-file") + 1])
        self.assertEqual(question_file.name, f"zf-orchestrator-interview-{task_id}.md")
        self.assertEqual(args[args.index("--execution-id") + 1], token)
        question = (
            "Search with `git grep $(pwd)` or plain text?\n- [ ] **Option A:** `x`\n"
        )
        question_file.parent.mkdir(parents=True, exist_ok=True)
        question_file.write_text(question, encoding="utf-8")

        self.assertIn(f"Added comment to task {task_id}", self._run_cli(args))

        with closing(sqlite3.connect(self.db_path)) as conn:
            ((author, body),) = conn.execute(
                "SELECT author, body FROM task_comments WHERE task_id = ?", (task_id,)
            ).fetchall()
        self.assertEqual(author, "zf-orchestrator")
        for line in question.splitlines():
            self.assertIn(line, body)

    def _capture_egm_adapter_launch(self, task_id, role, metadata):
        from dispatcher import worker_spawner
        from tests.unit.dispatcher.test_reviewer_prompt import mock_worker_identity

        launches = []

        def launch(_argv, *, stdin, env, **_kwargs):
            launches.append((stdin.read().decode(), env))
            return SimpleNamespace(pid=424242, poll=Mock(return_value=None))

        with (
            patch.dict(
                os.environ,
                HERMES_HOME=str(self.fake_home / ".hermes"),
                ZEROFACTORY_WORKER_COMMAND="test-adapter",
                ZEROFACTORY_WORKER_ARGS='["--prompt-file", "{prompt_file}"]',
            ),
            patch.dict(worker_spawner._active_workers, clear=True),
            patch.multiple(
                worker_spawner,
                worker_identity_capture_supported=lambda: True,
                _worker_identity_for_process=lambda proc, db, token: (
                    mock_worker_identity(proc.pid, db, token)
                ),
                _wait_for_worker_launch=Mock(),
                _spawn_windows_job_process=launch,
                subprocess=SimpleNamespace(Popen=launch, STDOUT=subprocess.STDOUT),
            ),
        ):
            os.environ.pop("ZEROFACTORY_SKIP_WORKER_SPAWN", None)
            worker_spawner.spawn_agent_worker(
                task_id,
                "Triage task",
                "Review this draft",
                "P1",
                role,
                self.td,
                None,
                metadata=json.dumps(metadata),
                db_path=self.db_path,
            )
        (launched,) = launches
        return launched

    def test_cli_goldfish_runs_prompted_audit_without_specialist_profile(self):
        from fastapi import HTTPException

        from dispatcher.worker_handoff import EXECUTION_ID_ENV

        def persisted(task_id):
            with closing(sqlite3.connect(self.db_path)) as conn:
                comments = conn.execute(
                    "SELECT author, body FROM task_comments WHERE task_id = ?",
                    (task_id,),
                ).fetchall()
            return self._egm_metadata(task_id), comments

        for verdict, heading, token in (
            ("approved", "### SPEC AUDIT: APPROVED", "a" * 32),
            ("revision-requested", "### SPEC AUDIT: REVISION REQUESTED", "b" * 32),
        ):
            with self.subTest(verdict=verdict):
                task_id = f"zf-audit-{verdict}"
                role = "zf-goldfish"
                metadata = self._seed_running_egm(
                    task_id, role, "goldfish_auditing", token, specification="Draft"
                )
                prompt, env = self._capture_egm_adapter_launch(task_id, role, metadata)
                command = next(
                    line.strip()
                    for line in prompt.splitlines()
                    if f"--audit-verdict {verdict} --execution-id {token}" in line
                )
                args = shlex.split(command)[2:]
                flag = args.index("--execution-id")
                bare = args[:flag] + args[flag + 2 :]
                report_path = Path(args[args.index("--body-file") + 1])
                self.assertEqual(
                    report_path,
                    self.fake_home
                    / ".hermes"
                    / "profiles"
                    / role
                    / "cache"
                    / "scratch"
                    / f"zf-goldfish-audit-{task_id}.md",
                )
                # Backticks, $(...) and quotes must reach the task as text.
                report = 'Findings: `git log`, "$(id)" and "quotes" stay text.'
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(report, encoding="utf-8")
                self.assertNotIn("HERMES_PROFILE", env)
                self.assertEqual(env[EXECUTION_ID_ENV], token)
                with patch.dict(os.environ, env, clear=True):
                    self.assertIsNone(zf_cli.get_active_profile())
                    with (
                        redirect_stderr(io.StringIO()),
                        self.assertRaises(SystemExit) as invalid,
                    ):
                        self._run_cli([*bare[:-1], "rejected"])
                    assert invalid.exception.code == 2
                    del os.environ[EXECUTION_ID_ENV]
                    # Without the flag the report needs the dispatched worker's env.
                    for supplied in (None, "c" * 32):
                        if supplied is not None:
                            os.environ[EXECUTION_ID_ENV] = supplied
                        with self.assertRaises(HTTPException) as refused:
                            self._run_cli(bare)
                        assert refused.exception.status_code == 409
                    # The documented command carries its token: a stale gateway env
                    # (another worker's ID) cannot make it fail or post as that worker.
                    os.environ[EXECUTION_ID_ENV] = "c" * 32
                    self.assertIn(
                        f"Added comment to task {task_id}", self._run_cli(args)
                    )
                self.assertEqual(
                    persisted(task_id),
                    (
                        {**metadata, "egm_audit_saved": token},
                        [("zf-goldfish", f"{heading}\n\n{report}")],
                    ),
                )

    def test_cli_comment_body_file(self):
        """`--body-file` posts a UTF-8 file verbatim and rejects every misuse."""
        seen = []
        task_id = "zf-body-file"
        report = Path(self.td) / "report.md"

        def exit_code(args_list):
            with (
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as stopped,
            ):
                self._run_cli(args_list)
            return stopped.exception.code

        with patch.object(
            zf_cli,
            "_add_comment",
            side_effect=lambda tid, payload: seen.append(payload),
        ):
            body = '### 🔴 Blocker — audit\n\n`code`, $(id) and "quotes".\n'
            report.write_text(body, encoding="utf-8")
            self.assertIn(
                f"Added comment to task {task_id}",
                self._run_cli(["comment", task_id, "--body-file", str(report)]),
            )
            self.assertEqual(seen[-1].body, body)

            self.assertEqual(
                exit_code(["comment", task_id, "inline", "--body-file", str(report)]),
                2,
            )
            self.assertEqual(exit_code(["comment", task_id]), 2)
            self.assertEqual(
                exit_code(
                    ["comment", task_id, "--body-file", str(Path(self.td) / "nope.md")]
                ),
                1,
            )
            report.write_text(" \n\t\n", encoding="utf-8")
            self.assertEqual(
                exit_code(["comment", task_id, "--body-file", str(report)]), 1
            )
            report.write_bytes(b"\xff\xfe\x00bad")
            self.assertEqual(
                exit_code(["comment", task_id, "--body-file", str(report)]), 1
            )
            self.assertEqual(len(seen), 1)

    def test_cli_text_file_options(self):
        """`--*-file` options deliver a UTF-8 file verbatim and reject misuse."""
        seen = []
        text = 'Rule `x`, "$(id)" and "quotes".\n\n— línea\n'
        report = Path(self.td) / "text.md"

        def exit_code(args_list):
            with (
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as stopped,
            ):
                self._run_cli(args_list)
            return stopped.exception.code

        def request():
            _, args, kwargs = seen[-1]
            return kwargs["req"] if "req" in kwargs else args[1]

        cases = [
            (
                "update-description",
                ["update", "t", "--description-file"],
                "_update_task",
                "description",
            ),
            (
                "update-specification",
                ["update", "t", "--specification-file"],
                "_update_task",
                "specification",
            ),
            (
                "memory",
                ["memory", "add", "--board", "b", "--content-file"],
                "_create_memory",
                "content",
            ),
            (
                "recover",
                ["recover", "t", "--guidance-file"],
                "_recover_task",
                "guidance",
            ),
            ("block", ["block", "t", "--reason-file"], "_move_task", "reason"),
            (
                "report-title",
                ["report-bug", "--task", "t", "--title-file"],
                "_report_task_bug",
                "title",
            ),
            (
                "report-body",
                ["report-bug", "--task", "t", "--title", "Title", "--body-file"],
                "_report_task_bug",
                "body",
            ),
        ]
        results = {
            "_update_task": {},
            "_create_memory": {"memory": {"id": "m1", "category": "decision"}},
            "_recover_task": {
                "status": "todo",
                "assignee": "zf-builder",
                "orchestrator_recovery_count": 1,
            },
            "_move_task": {"status": "blocked"},
            "_report_task_bug": {"ok": True},
        }
        patches = [
            patch.object(
                zf_cli,
                name,
                side_effect=lambda *a, _name=name, **kw: (
                    seen.append((_name, a, kw)) or results[_name]
                ),
            )
            for name in results
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            for name, args_list, func, field in cases:
                with self.subTest(case=name):
                    seen.clear()
                    report.write_text(text, encoding="utf-8")
                    self._run_cli([*args_list, str(report)])
                    self.assertEqual(seen[-1][0], func)
                    self.assertEqual(getattr(request(), field), text)

                    for bad in (self.td, " \n\t\n", b"\xff\xfe\x00bad"):
                        with self.subTest(case=name, bad=bad):
                            seen.clear()
                            if isinstance(bad, bytes):
                                report.write_bytes(bad)
                                code = exit_code([*args_list, str(report)])
                            elif bad == self.td:
                                code = exit_code(
                                    [*args_list, str(Path(bad) / "nope.txt")]
                                )
                            else:
                                report.write_text(bad, encoding="utf-8")
                                code = exit_code([*args_list, str(report)])
                            self.assertEqual(code, 1)
                            self.assertEqual(seen, [])

            both = [
                [
                    "update",
                    "t",
                    "--description",
                    "x",
                    "--description-file",
                    str(report),
                ],
                [
                    "update",
                    "t",
                    "--specification",
                    "x",
                    "--specification-file",
                    str(report),
                ],
                ["memory", "add", "--board", "b", "x", "--content-file", str(report)],
                ["recover", "t", "--guidance", "x", "--guidance-file", str(report)],
                ["block", "t", "--reason", "x", "--reason-file", str(report)],
                [
                    "report-bug",
                    "--task",
                    "t",
                    "--title",
                    "x",
                    "--title-file",
                    str(report),
                ],
                [
                    "report-bug",
                    "--task",
                    "t",
                    "--title",
                    "T",
                    "--body",
                    "x",
                    "--body-file",
                    str(report),
                ],
                ["memory", "add", "--board", "b"],
                ["report-bug", "--task", "t"],
            ]
            for args_list in both:
                with self.subTest(misuse=args_list):
                    seen.clear()
                    self.assertEqual(exit_code(args_list), 2)
                    self.assertEqual(seen, [])

    def test_cli_block_never_invents_an_execution_id(self):
        """Block forwards the worker context, but never invents an execution ID."""
        token = "trusted-execution-token"
        with (
            patch.dict(
                os.environ,
                {
                    "ZEROFACTORY_WORKER_EXECUTION_ID": token,
                    "HERMES_SESSION_ID": "",
                },
            ),
            patch.object(
                zf_cli, "_move_task", return_value={"status": "blocked"}
            ) as move,
        ):
            self._run_cli(
                [
                    "block",
                    "zf-task",
                    "--reason",
                    "review-required",
                    "--actor",
                    "zf-builder",
                ]
            )

        request = move.call_args.args[1]
        self.assertEqual(request.worker_execution_id, token)
        self.assertEqual(request.status, "blocked")

        # An actor name alone is not a worker identity.
        with (
            patch.dict(
                os.environ,
                {"ZEROFACTORY_WORKER_EXECUTION_ID": "", "HERMES_SESSION_ID": ""},
            ),
            patch.object(
                zf_cli, "_move_task", return_value={"status": "blocked"}
            ) as move,
        ):
            self._run_cli(["block", "zf-task", "--actor", "zf-builder"])
        self.assertIsNone(move.call_args.args[1].worker_execution_id)

    def test_cli_operator_execution_ids_reach_move_route_unchanged(self):
        """Operator flags retain empty/padded values for the move route to reject."""
        from fastapi import HTTPException

        from dispatcher import process_manager
        from dispatcher.worker_handoff import EXECUTION_ID_ENV
        from tests.unit.dispatcher.test_reviewer_prompt import mock_worker_identity

        token = "d" * 32
        cases = (None, token, "", f" {token} ")
        with patch.dict(os.environ, {EXECUTION_ID_ENV: "", "HERMES_SESSION_ID": ""}):
            for command in ("move", "block"):
                for index, supplied in enumerate(cases):
                    task_id = f"cli-{command}-execution-{index}"
                    pid = 4242
                    metadata = {
                        "worker_execution_id": token,
                        "worker_pid": pid,
                        "worker_process_identity": mock_worker_identity(
                            pid, self.db_path, token
                        ),
                    }
                    with closing(sqlite3.connect(self.db_path)) as conn, conn:
                        conn.execute(
                            "INSERT INTO tasks (id, title, status, assignee, metadata, "
                            "worker_pid, started_at, created_at, updated_at) "
                            "VALUES (?, 'Operator execution test', 'running', 'zf-builder', ?, ?, ?, 1, 1)",
                            (task_id, json.dumps(metadata), pid, 1_800_000_000),
                        )
                    args = (
                        ["move", task_id, "blocked", "--actor", "user"]
                        if command == "move"
                        else ["block", task_id, "--actor", "user"]
                    )
                    if supplied is not None:
                        args.extend(("--execution-id", supplied))
                    with (
                        patch.object(
                            process_manager,
                            "terminate_worker_process",
                            return_value=True,
                        ) as terminate,
                        patch.object(process_manager, "cleanup_stopped_task_worker"),
                    ):
                        with closing(sqlite3.connect(self.db_path)) as conn:
                            before = (
                                conn.execute(
                                    "SELECT status, assignee, worker_pid, started_at, metadata "
                                    "FROM tasks WHERE id = ?",
                                    (task_id,),
                                ).fetchone(),
                                conn.execute(
                                    "SELECT action, actor, details FROM task_activity "
                                    "WHERE task_id = ? ORDER BY id",
                                    (task_id,),
                                ).fetchall(),
                            )
                        if supplied in ("", f" {token} "):
                            with self.assertRaises(HTTPException) as refusal:
                                self._run_cli(args)
                            self.assertEqual(refusal.exception.status_code, 409)
                            self.assertIn("does not match", refusal.exception.detail)
                            terminate.assert_not_called()
                            with closing(sqlite3.connect(self.db_path)) as conn:
                                after = (
                                    conn.execute(
                                        "SELECT status, assignee, worker_pid, started_at, metadata "
                                        "FROM tasks WHERE id = ?",
                                        (task_id,),
                                    ).fetchone(),
                                    conn.execute(
                                        "SELECT action, actor, details FROM task_activity "
                                        "WHERE task_id = ? ORDER BY id",
                                        (task_id,),
                                    ).fetchall(),
                                )
                            self.assertEqual(after, before)
                        else:
                            output = self._run_cli(args)
                            self.assertIn(task_id, output)
                            with closing(sqlite3.connect(self.db_path)) as conn:
                                saved = conn.execute(
                                    "SELECT status, metadata FROM tasks WHERE id = ?",
                                    (task_id,),
                                ).fetchone()
                            self.assertEqual(saved[0], "blocked")
                            self.assertNotIn(
                                "worker_execution_id", json.loads(saved[1] or "{}")
                            )
                            terminate.assert_called_once()

    def test_cli_block_carries_the_dispatch_token(self):
        """The token on the command wins over another worker's token in the environment."""
        from dispatcher.worker_handoff import EXECUTION_ID_ENV

        task_id, token = "zf-block-token", "d" * 32
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, title, status, assignee, metadata, created_at, updated_at) "
                "VALUES (?, 'Fix the banner', 'running', 'zf-builder', ?, 1, 1)",
                (task_id, json.dumps({"worker_execution_id": token})),
            )
        args = [
            "block",
            task_id,
            "--reason",
            "review-required",
            "--actor",
            "zf-builder",
        ]
        real_move = zf_cli._move_task
        results = []

        def record(task_id, req):
            results.append(real_move(task_id, req))
            return results[-1]

        with (
            patch.dict(os.environ, {EXECUTION_ID_ENV: "c" * 32}),
            patch.object(zf_cli, "_move_task", side_effect=record),
            redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ignored:
                self._run_cli(args)
            self.assertEqual(ignored.exception.code, 1)
            self.assertTrue(results[-1]["ignored"])
            self._run_cli([*args, "--execution-id", token])
            self.assertFalse(results[-1].get("ignored"))

    def test_cli_block_reports_pending_teardown_truthfully(self):
        with patch.object(
            zf_cli,
            "_move_task",
            return_value={
                "ok": True,
                "status": "running",
                "outcome": "pending",
                "pending_transition": True,
            },
        ):
            output = self._run_cli(
                [
                    "block",
                    "zf-task",
                    "--reason",
                    "review-required",
                    "--actor",
                    "zf-builder",
                ]
            )

        self.assertIn("pending worker teardown", output)
        self.assertIn("task remains running", output)
        self.assertNotIn("marked as BLOCKED", output)

    def test_cli_move_reports_pending_block_teardown_truthfully(self):
        with patch.object(
            zf_cli,
            "_move_task",
            return_value={
                "ok": True,
                "status": "running",
                "outcome": "pending",
                "pending_transition": True,
            },
        ):
            output = self._run_cli(
                [
                    "move",
                    "zf-task",
                    "blocked",
                    "--reason",
                    "review-required",
                    "--actor",
                    "zf-builder",
                ]
            )

        self.assertIn("pending worker teardown", output)
        self.assertIn("task remains running", output)
        self.assertNotIn("Moved task zf-task", output)

    def test_cli_move_rejects_unconfirmed_worker_stop(self):
        stderr = io.StringIO()
        stdout = io.StringIO()
        with (
            patch.object(
                zf_cli,
                "_move_task",
                return_value={
                    "ok": False,
                    "status": "blocked",
                    "outcome": "unconfirmed",
                    "reason": "Worker stop remains unconfirmed",
                },
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            self.cli_handler(
                self.parser.parse_args(
                    ["move", "zf-task", "done", "--actor", "zf-builder"]
                )
            )

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("was not completed", stderr.getvalue())
        self.assertIn("Worker stop remains unconfirmed", stderr.getvalue())
        self.assertNotIn("Moved task zf-task", stdout.getvalue())

    def test_cli_update_status_rejects_unconfirmed_worker_stop(self):
        stderr = io.StringIO()
        stdout = io.StringIO()
        with (
            patch.object(zf_cli, "_update_task", return_value={}),
            patch.object(
                zf_cli,
                "_move_task",
                return_value={
                    "ok": False,
                    "status": "running",
                    "outcome": "unconfirmed",
                    "reason": "Worker stop remains unconfirmed",
                },
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            self.cli_handler(
                self.parser.parse_args(["update", "zf-task", "--status", "done"])
            )

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("was not completed", stderr.getvalue())
        self.assertIn("Worker stop remains unconfirmed", stderr.getvalue())
        self.assertNotIn("Updated task zf-task", stdout.getvalue())

    def test_cli_update_status_reports_successful_transition(self):
        with (
            patch.object(zf_cli, "_update_task", return_value={}),
            patch.object(
                zf_cli, "_move_task", return_value={"ok": True, "status": "done"}
            ) as move_task,
        ):
            output = self._run_cli(["update", "zf-task", "--status", "done"])

        self.assertIn("Updated task zf-task", output)
        move_task.assert_called_once()
        self.assertEqual(move_task.call_args.args[1].status, "done")

    def test_cli_block_rejects_ignored_stale_or_missing_execution_context(self):
        stderr = io.StringIO()
        with (
            patch.object(
                zf_cli,
                "_move_task",
                return_value={
                    "ok": True,
                    "status": "running",
                    "ignored": True,
                    "outcome": "ignored",
                    "reason": "no matching dispatcher-tracked worker execution",
                },
            ),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            self._run_cli(
                [
                    "block",
                    "zf-task",
                    "--reason",
                    "review-required",
                    "--actor",
                    "zf-builder",
                ]
            )

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("was ignored", stderr.getvalue())
        self.assertIn(
            "no matching dispatcher-tracked worker execution", stderr.getvalue()
        )

    def test_cli_migrate_status(self):
        """Migration status uses the module-level time import in cmd_run."""
        out = self._run_cli(["migrate", "--status"])
        self.assertIn("Zero Factory Migration Status:", out)
        self.assertIn("Applied At", out)

    def test_02_cli_board_crud(self):
        """CLI board create, list, and delete workflow."""
        # Create board
        out_create = self._run_cli(
            [
                "board",
                "create",
                "https://github.com/example/cli-demo.git",
                "--description",
                "Demo Board",
            ]
        )
        self.assertIn("Created board: example-cli-demo", out_create)

        # List boards
        out_list = self._run_cli(["board", "list"])
        self.assertIn("example-cli-demo", out_list)
        self.assertIn("https://github.com/example/cli-demo.git", out_list)

        # Delete board
        out_delete = self._run_cli(["board", "delete", "example-cli-demo"])
        self.assertIn("Deleted board 'example-cli-demo'", out_delete)

        # Verify board is gone
        out_list2 = self._run_cli(["board", "list"])
        self.assertNotIn("example-cli-demo", out_list2)

    def test_03_cli_task_lifecycle_create_move_block_comment(self):
        """CLI task lifecycle: create with description-file & dedup, move, block, comment, list, stats."""
        # Setup board first
        self._run_cli(["board", "create", "https://github.com/example/workflow.git"])

        # 1. Create with description file
        desc_file = Path(self.td) / "task_desc.md"
        desc_file.write_text(
            "Detailed multi-line\ntask description with 'quotes' and $special chars.\n",
            encoding="utf-8",
        )

        out_create = self._run_cli(
            [
                "create",
                "CLI Feature Task",
                "--board",
                "example-workflow",
                "--description-file",
                str(desc_file),
                "--priority",
                "P1",
                "--status",
                "triage",
                "--assignee",
                "zf-builder",
                "--files",
                "app/main.py,app/test.py",
                "--category",
                "bug-fix",
                "--actor",
                "test-engineer",
            ]
        )
        self.assertIn("Created task zf-", out_create)
        task_id = [part for part in out_create.split() if part.startswith("zf-")][
            0
        ].rstrip(":")

        # 2. Deduplication check: re-creating identical fingerprint is skipped
        out_dup = self._run_cli(
            [
                "create",
                "CLI Feature Task Duplicate",
                "--board",
                "example-workflow",
                "--files",
                "app/main.py,app/test.py",
                "--category",
                "bug-fix",
            ]
        )
        self.assertIn("[Duplicate Skipped]", out_dup)

        # 3. List tasks
        out_list = self._run_cli(
            ["list", "--board", "example-workflow", "--status", "triage"]
        )
        self.assertIn(task_id, out_list)
        self.assertIn("CLI Feature Task", out_list)

        # 4. Move task
        out_move = self._run_cli(
            ["move", task_id, "todo", "--actor", "zf-orchestrator"]
        )
        self.assertIn(f"Moved task {task_id} to todo", out_move)

        # 5. Block task with reason
        out_block = self._run_cli(
            [
                "block",
                task_id,
                "--reason",
                "Waiting on Database Migration",
                "--actor",
                "user",
            ]
        )
        self.assertIn(
            f"Task {task_id} marked as BLOCKED (Waiting on Database Migration)",
            out_block,
        )

        # 6. Add comment
        out_comment = self._run_cli(
            [
                "comment",
                task_id,
                "Database migration has landed",
                "--author",
                "dba-team",
            ]
        )
        self.assertIn(f"Added comment to task {task_id}", out_comment)

        # 7. Move with --assignee (human in todo normalizes to zf-builder; valid AI assignee like zf-reviewer is preserved)
        out_move_assignee = self._run_cli(
            ["move", task_id, "todo", "--assignee", "human"]
        )
        self.assertIn(f"Moved task {task_id} to todo", out_move_assignee)
        with sqlite3.connect(str(self.db_path)) as conn:
            r = conn.execute(
                "SELECT status, assignee FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(r[0], "todo")
            self.assertEqual(r[1], "zf-builder")

        # 8. Update command
        out_update = self._run_cli(
            [
                "update",
                task_id,
                "--description",
                "Updated specification content",
                "--assignee",
                "zf-builder",
                "--priority",
                "P0",
            ]
        )
        self.assertIn(f"Updated task {task_id}", out_update)
        with sqlite3.connect(str(self.db_path)) as conn:
            r = conn.execute(
                "SELECT description, assignee, priority FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            self.assertEqual(r[0], "Updated specification content")
            self.assertEqual(r[1], "zf-builder")
            self.assertEqual(r[2], "P0")

        out_no_pr = self._run_cli(["move", task_id, "done", "--no-pr"])
        self.assertIn(f"Moved task {task_id} to done", out_no_pr)
        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT status, metadata FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            self.assertEqual(row[0], "done")
            self.assertIn('"no_pr_decision"', row[1])

        # 9. Check stats
        out_stats = self._run_cli(["stats"])
        self.assertIn("Zero Factory Kanban Statistics", out_stats)
        self.assertIn("Total Tasks:     1", out_stats)

    def test_04_cli_check_stuck_and_reap(self):
        """CLI check-stuck audits and safely stops an identified stuck worker."""
        import sys
        import uuid

        from dispatcher import process_manager

        self._run_cli(["board", "create", "https://github.com/example/stuck.git"])

        token = uuid.uuid4().hex
        worker_env = os.environ.copy()
        worker_env[process_manager._WORKER_GROUP_TOKEN_ENV] = token
        worker = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=worker_env,
            start_new_session=True,
        )

        def cleanup_worker():
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=10)

        self.addCleanup(cleanup_worker)
        identity = process_manager._worker_identity_for_process(
            worker, self.db_path, token
        )
        self.assertIsNotNone(identity)
        execution_id = "exec-zf-stuck-1"
        metadata = json.dumps(
            {
                "worker_execution_id": execution_id,
                "worker_pid": worker.pid,
                "worker_process_identity": identity,
                "running_since": 1000,
            }
        )

        # Persist the genuine database-scoped process identity so --reap can
        # terminate this worker without weakening the unknown-identity guard.
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, board_slug, title, status, assignee, priority, metadata,
                    created_at, updated_at
                )
                VALUES (
                    'zf-stuck-1', 'example-stuck', 'Hung Task Test', 'running',
                    'zf-builder', 'P1', ?, 1000, 1000
                )
                """,
                (metadata,),
            )
            conn.commit()

        # check-stuck inspection
        out_check = self._run_cli(
            ["check-stuck", "--timeout", "60", "--inactivity", "60"]
        )
        self.assertIn("zf-stuck-1", out_check)
        self.assertIn("STUCK", out_check)

        # check-stuck with reap
        out_reap = self._run_cli(
            ["check-stuck", "--timeout", "60", "--inactivity", "60", "--reap"]
        )
        self.assertIn("Reaped 1 stuck task", out_reap)
        self.assertIn("zf-stuck-1", out_reap)

        # Verify task is now blocked in DB
        with sqlite3.connect(str(self.db_path)) as conn:
            status = conn.execute(
                "SELECT status FROM tasks WHERE id = 'zf-stuck-1'"
            ).fetchone()[0]
            self.assertEqual(status, "blocked")

    def test_06_cli_setup_repo(self):
        """CLI setup-repo command creates P0 setup task."""
        # Create board first
        self._run_cli(
            ["board", "create", "https://github.com/setup-cli/repo-setup.git"]
        )

        # Run setup-repo command
        out = self._run_cli(["setup-repo", "--board", "setup-cli-repo-setup"])
        self.assertTrue(
            "Created P0 precommit setup task" in out
            or "Precommit setup task already active" in out
        )

        # Verify task in DB
        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT title, priority, assignee, status FROM tasks WHERE board_slug = 'setup-cli-repo-setup'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "chore(repo): setup Zero Factory precommit script")
            self.assertEqual(row[1], "P0")
            self.assertEqual(row[2], "zf-builder")
            self.assertEqual(row[3], "todo")

    def test_07_cli_setup_openwiki(self):
        """CLI setup-openwiki command creates P0 setup task."""
        # Create board first
        self._run_cli(
            ["board", "create", "https://github.com/setup-cli/openwiki-cli.git"]
        )

        # Run setup-openwiki command
        out = self._run_cli(["setup-openwiki", "--board", "setup-cli-openwiki-cli"])
        self.assertTrue(
            "Created P0 OpenWiki setup task" in out
            or "OpenWiki setup task already active" in out
        )

        # Verify task in DB
        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT title, priority, assignee, status FROM tasks WHERE board_slug = 'setup-cli-openwiki-cli'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(
                row[0],
                "chore(repo): setup OpenWiki machine-readable agent documentation",
            )
            self.assertEqual(row[1], "P0")
            self.assertEqual(row[2], "zf-builder")
            self.assertEqual(row[3], "todo")


if __name__ == "__main__":
    unittest.main()
