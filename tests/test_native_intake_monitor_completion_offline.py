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
        }
        self.units = {
            "intake.timer": self.timer,
            "intake.service": self.consumer,
            "dispatcher.service": {"LoadState": "loaded", "ActiveState": "active"},
        }
        self.enterContext(patch.object(monitor.subprocess, "run", self.systemctl))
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
        problem = "no consumer completion has been recorded"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)

        self.uptime = 112
        self.timer["LastTriggerUSecMonotonic"] = "1min 51s"
        self.assert_observation(consumer_problem=problem)

        self.timer["ActiveEnterTimestampMonotonic"] = "112000000"
        self.timer["LastTriggerUSecMonotonic"] = "0"
        self.assert_observation(consumer_problem=problem)

        self.uptime = 113
        self.timer["LastTriggerUSecMonotonic"] = "1min 52s"
        self.units["intake.service"] = None
        self.assert_observation(
            consumer_problem=f"could not query unit with user systemd; {problem}"
        )
        self.units["intake.service"] = self.consumer
        self.assert_observation(consumer_problem=problem)

        self.consumer.update(ActiveState="failed", Result="resources")
        self.assert_observation(
            consumer_problem=f"last consumer result: resources; {problem}"
        )
        self.consumer.update(
            ActiveState="inactive",
            Result="success",
            ExecMainExitTimestampMonotonic="113000001",
        )
        checkpoint = self.checkpoint.read_bytes()
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(monitor.main(self.argv), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not complete observation", err.getvalue())
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)

        self.consumer["ExecMainExitTimestampMonotonic"] = "113000000"
        self.assert_observation(event="resolved", reason="condition cleared")
        self.assert_observation()

    def test_transient_startup_query_failure_resolves_before_completion(self):
        self.assert_observation()
        self.timer["LastTriggerUSecMonotonic"] = "1min 48s"
        self.units["intake.service"] = None
        problem = "could not query unit with user systemd"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)
        self.units["intake.service"] = self.consumer
        self.assert_observation(event="resolved", reason="condition cleared")
        self.consumer["ExecMainExitTimestampMonotonic"] = "109000000"
        self.assert_observation()
        self.uptime = 111
        self.assert_observation()

    def test_zero_timer_start_does_not_grant_startup_grace(self):
        self.uptime = 5
        self.timer["ActiveEnterTimestampMonotonic"] = "0"
        problem = "no consumer completion has been recorded"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)

    def test_consumer_failure_during_startup_grace_alerts_immediately(self):
        self.timer["LastTriggerUSecMonotonic"] = "1min 48s"
        self.consumer.update(ActiveState="failed", Result="resources")
        problem = "last consumer result: resources"
        self.assert_observation(event="alert", reason=problem, consumer_problem=problem)
