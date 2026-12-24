"""Offline consumer completion checks.

Run with python -BS -m unittest tests.test_native_intake_monitor_completion_offline.
"""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dispatcher import native_intake_monitor as monitor

_NO_COMPLETION = "no consumer completion has been recorded"
_FAILED_EXIT = "last consumer result: exit-code"
_UNSUCCESSFUL_EXIT = "last consumer result was unsuccessful"


class NativeIntakeMonitorCompletionOffline(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / "monitor"
        state.mkdir(mode=0o700)
        self.checkpoint = state / "monitor.json"
        self.argv = [
            "--db",
            str(root / "board.db"),
            "--queue",
            str(root / "queue"),
            "--profiles",
            str(root / "profiles.json"),
            "--attempts",
            str(root / "attempts"),
            "--state",
            str(state),
            "--timer",
            "intake.timer",
            "--consumer",
            "intake.service",
            "--dispatcher",
            "dispatcher.service",
            "--max-timer-age-seconds",
            "10",
        ]
        self.uptime = 109
        self.boot = "11111111-1111-1111-1111-111111111111"
        self.timer = {
            "LoadState": "loaded",
            "ActiveState": "active",
            "ActiveEnterTimestampMonotonic": "100000000",
            "LastTriggerUSecMonotonic": "0",
        }
        self.consumer = {
            "LoadState": "loaded",
            "ActiveState": "inactive",
            "Result": "success",
            "ExecMainExitTimestampMonotonic": "0",
            "ExecMainCode": "0",
            "ExecMainStatus": "0",
        }
        self.units = {
            "intake.timer": self.timer,
            "intake.service": self.consumer,
            "dispatcher.service": {"LoadState": "loaded", "ActiveState": "active"},
        }
        self.enterContext(patch.object(monitor.subprocess, "run", self.systemctl))
        self.enterContext(patch.object(monitor, "boot_id", lambda: self.boot))
        self.enterContext(
            patch.object(
                monitor.native_intake_status,
                "_report",
                return_value={"profiles": [], "requests": []},
            )
        )
        self.enterContext(
            patch.object(
                monitor,
                "time",
                SimpleNamespace(
                    time=lambda: 1_700_000_000 + self.uptime,
                    monotonic_ns=lambda: self.uptime * 10**9,
                ),
            )
        )

    def systemctl(self, cmd, **kwargs):
        fields = self.units[cmd[-1]]
        if fields is None:
            return subprocess.CompletedProcess(cmd, 1, stdout="")
        properties = next(arg for arg in cmd if arg.startswith("--property="))
        output = "".join(
            f"{key}={fields[key]}\n"
            for key in properties.removeprefix("--property=").split(",")
            if key in fields
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    def set_consumer_exit(self, *, result="success", status="0"):
        self.consumer.update(
            ActiveState="inactive" if result == "success" else "failed",
            Result=result,
            ExecMainExitTimestampMonotonic=str(self.uptime * 1_000_000),
            ExecMainCode="1",
            ExecMainStatus=status,
        )

    def set_consumer_no_exit(self, *, active_state="inactive"):
        self.consumer.update(
            ActiveState=active_state,
            Result="success",
            ExecMainExitTimestampMonotonic="0",
            ExecMainCode="0",
            ExecMainStatus="0",
        )

    def assert_rejected_observation(self):
        before = self.checkpoint.stat().st_ino, self.checkpoint.read_bytes()
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(monitor.main(self.argv), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not complete observation", err.getvalue())
        self.assertEqual(
            (self.checkpoint.stat().st_ino, self.checkpoint.read_bytes()), before
        )

    def assert_observation(self, *, event=None, reason=None, consumer_problem=None):
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            result = monitor.main(self.argv)
        self.assertEqual(result, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        expected = []
        if event is not None:
            expected.append(
                {
                    "event": event,
                    "kind": "consumer",
                    "subject": "consumer",
                    "reason": reason,
                }
            )
        self.assertEqual(
            [json.loads(line) for line in out.getvalue().splitlines()], expected
        )
        self.assertEqual(
            json.loads(self.checkpoint.read_text())["health"],
            {"consumer": consumer_problem} if consumer_problem else {},
        )

    def test_missing_completion_alerts_once_and_requires_real_completion(self):
        self.assert_observation()

        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.consumer["ActiveState"] = "activating"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

        self.uptime = 112
        self.timer["LastTriggerUSecMonotonic"] = "1min 51s"
        self.assert_observation(consumer_problem=_NO_COMPLETION)

        self.timer["ActiveEnterTimestampMonotonic"] = "112000000"
        self.timer["LastTriggerUSecMonotonic"] = "0"
        self.assert_observation(consumer_problem=_NO_COMPLETION)

        self.uptime = 113
        self.timer["LastTriggerUSecMonotonic"] = "1min 52s"
        self.units["intake.service"] = None
        self.assert_observation(
            consumer_problem=f"could not query unit with user systemd; {_NO_COMPLETION}"
        )
        self.units["intake.service"] = self.consumer
        self.assert_observation(consumer_problem=_NO_COMPLETION)

        self.set_consumer_exit(result="exit-code", status="7")
        self.assert_observation(consumer_problem=f"{_FAILED_EXIT}; {_NO_COMPLETION}")

        self.uptime = 114
        self.set_consumer_exit()
        self.assert_observation(event="resolved", reason="condition cleared")
        self.assert_observation()

    def test_reset_failed_before_first_observed_exit_cannot_clear_completion_alarm(
        self,
    ):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

        self.uptime = 112
        self.set_consumer_exit(result="exit-code", status="7")
        # reset-failed clears Result, not the old positive timestamp or exit status.
        self.consumer.update(ActiveState="inactive", Result="success")
        self.assert_observation(
            consumer_problem=f"{_UNSUCCESSFUL_EXIT}; {_NO_COMPLETION}"
        )

        self.uptime = 113
        self.set_consumer_exit()
        self.assert_observation(event="resolved", reason="condition cleared")

    def test_activating_main_exit_does_not_resolve_missing_completion(self):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

        self.uptime = 112
        self.set_consumer_exit()
        for state in ("activating", "deactivating"):
            with self.subTest(state=state):
                self.consumer["ActiveState"] = state
                self.assert_observation(consumer_problem=_NO_COMPLETION)

        self.uptime = 113
        self.consumer["ActiveState"] = "inactive"
        self.assert_observation(event="resolved", reason="condition cleared")
        self.assert_observation()

    def test_failed_post_start_requires_a_newer_successful_main_exit(self):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.set_consumer_exit()
        self.consumer["ActiveState"] = "activating"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

        self.uptime = 112
        # ExecStartPost failed; the main process's successful exit is unchanged.
        self.consumer.update(ActiveState="failed", Result="exit-code")
        failure = f"{_FAILED_EXIT}; {_NO_COMPLETION}"
        self.assert_observation(consumer_problem=failure)
        self.consumer.update(ActiveState="inactive", Result="success")
        self.assert_observation(consumer_problem=failure)

        self.uptime = 113
        self.set_consumer_exit()
        self.consumer["ActiveState"] = "activating"
        self.assert_observation(consumer_problem=failure)
        self.consumer["ActiveState"] = "active"
        self.assert_observation(event="resolved", reason="condition cleared")

    def assert_reset_failed_requires_newer_exit(self, result, *, resets_timestamp):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.set_consumer_exit()
        self.assert_observation()

        self.uptime = 112
        if resets_timestamp:
            self.set_consumer_no_exit()
        self.consumer.update(ActiveState="failed", Result=result)
        failure = f"last consumer result: {result}"
        self.assert_observation(event="alert", reason=failure, consumer_problem=failure)

        self.uptime = 113
        self.consumer.update(ActiveState="inactive", Result="success")
        self.assert_observation(consumer_problem=failure)
        # Neither an older sample nor the pre-failure successful exit proves recovery.
        self.consumer.update(ExecMainCode="1", ExecMainStatus="0")
        for timestamp in ("110000000", "111000000"):
            with self.subTest(timestamp=timestamp):
                self.consumer["ExecMainExitTimestampMonotonic"] = timestamp
                self.assert_observation(consumer_problem=failure)

        self.set_consumer_exit()
        self.assert_observation(event="resolved", reason="condition cleared")
        self.assert_observation()

    def test_start_limit_failure_cannot_reuse_prior_successful_exit(self):
        self.assert_reset_failed_requires_newer_exit(
            "start-limit-hit", resets_timestamp=False
        )

    def test_setup_failure_cannot_erase_prior_successful_exit(self):
        self.assert_reset_failed_requires_newer_exit("resources", resets_timestamp=True)

    def test_success_survives_recurring_activation_but_failure_requires_success(self):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.set_consumer_exit()
        self.assert_observation()

        self.uptime = 120
        self.timer["LastTriggerUSecMonotonic"] = "2min"
        self.set_consumer_no_exit(active_state="activating")
        self.assert_observation()

        self.set_consumer_exit()
        self.consumer["ActiveState"] = "activating"
        self.assert_observation()

        self.units["intake.service"] = None
        problem = "could not query unit with user systemd"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)
        self.units["intake.service"] = self.consumer
        self.assert_observation(event="resolved", reason="condition cleared")

        self.uptime = 121
        self.set_consumer_exit(result="exit-code", status="7")
        self.assert_observation(
            event="alert", reason=_FAILED_EXIT, consumer_problem=_FAILED_EXIT
        )

        self.uptime = 130
        self.timer["LastTriggerUSecMonotonic"] = "2min 10s"
        self.set_consumer_no_exit(active_state="activating")
        self.assert_observation(consumer_problem=_FAILED_EXIT)

        self.uptime = 131
        self.set_consumer_exit()
        self.assert_observation(event="resolved", reason="condition cleared")
        self.assert_observation()

    def observe_first_success(self):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.set_consumer_exit()
        self.assert_observation()
        self.uptime = 112
        self.set_consumer_no_exit()

    def test_prior_success_does_not_apply_after_reboot(self):
        self.observe_first_success()
        self.boot = "22222222-2222-2222-2222-222222222222"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

    def test_prior_success_does_not_apply_to_replacement_consumer(self):
        self.observe_first_success()
        new_unit = "replacement.service"
        self.argv[self.argv.index("--consumer") + 1] = new_unit
        self.units[new_unit] = self.consumer.copy()
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

    def test_invalid_exit_samples_do_not_emit_or_checkpoint(self):
        self.uptime = 111
        self.timer["LastTriggerUSecMonotonic"] = "1min 50s"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

        self.uptime = 112
        for result, status in (("success", "0"), ("exit-code", "7")):
            self.set_consumer_exit(result=result, status=status)
            for timestamp in ("1s", "", "-1", "１", "112000001"):
                with self.subTest(result=result, timestamp=timestamp):
                    self.consumer["ExecMainExitTimestampMonotonic"] = timestamp
                    self.assert_rejected_observation()

        self.set_consumer_exit()
        self.assert_observation(event="resolved", reason="condition cleared")

    def test_transient_startup_query_failure_resolves_before_completion(self):
        self.assert_observation()
        self.timer["LastTriggerUSecMonotonic"] = "1min 48s"
        self.units["intake.service"] = None
        problem = "could not query unit with user systemd"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)
        self.units["intake.service"] = self.consumer
        self.assert_observation(event="resolved", reason="condition cleared")
        self.set_consumer_exit()
        self.assert_observation()
        self.uptime = 111
        self.assert_observation()

    def test_zero_timer_start_does_not_grant_startup_grace(self):
        self.uptime = 5
        self.timer["ActiveEnterTimestampMonotonic"] = "0"
        self.assert_observation(
            event="alert", reason=_NO_COMPLETION, consumer_problem=_NO_COMPLETION
        )

    def test_consumer_failure_during_startup_grace_alerts_immediately(self):
        self.timer["LastTriggerUSecMonotonic"] = "1min 48s"
        self.consumer.update(ActiveState="failed", Result="resources")
        problem = "last consumer result: resources"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)
