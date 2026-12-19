"""Exercise the acceptance wait without a sandbox or wall-clock sleeps."""

import unittest
from unittest.mock import Mock

from tests.unit.dispatcher.native_lane_wait import wait_for_package


class FakeClock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class NativePackageWaitTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def wait(self, observe, read_receipt):
        return wait_for_package(
            observe,
            read_receipt,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    def test_slow_package_succeeds_without_collecting_diagnostics(self):
        def observe():
            phase = "packaged" if self.clock.now >= 112 else "running"
            return {"native": phase}

        receipt = Mock()
        self.assertEqual(self.wait(observe, receipt), {"native": "packaged"})
        self.assertGreaterEqual(self.clock.now, 112)
        receipt.assert_not_called()

    def test_deadline_reports_last_board_snapshot_and_broker_receipt(self):
        def observe():
            phase = "starting" if self.clock.now < 101 else "running"
            return {"native": phase}

        receipt = Mock(return_value='{"number": 1, "phase": "build_ok"}\n')
        with self.assertRaises(AssertionError) as failure:
            self.wait(observe, receipt)

        self.assertEqual(self.clock.now, 130)
        message = str(failure.exception)
        self.assertIn("native package wait timed out after 30s", message)
        self.assertIn("last board snapshot: {'native': 'running'}", message)
        self.assertIn('broker receipt: {"number": 1, "phase": "build_ok"}', message)
        receipt.assert_called_once_with()

    def test_bad_terminal_phase_fails_without_waiting_for_deadline(self):
        observe = Mock(return_value={"native": "held"})
        receipt = Mock(return_value='{"number": 1, "phase": "build_failed"}')
        with self.assertRaises(AssertionError) as failure:
            self.wait(observe, receipt)

        self.assertEqual(self.clock.now, 100)
        observe.assert_called_once_with()
        message = str(failure.exception)
        self.assertIn("native package wait stopped at unexpected phase 'held'", message)
        self.assertIn("last board snapshot: {'native': 'held'}", message)
        self.assertIn('broker receipt: {"number": 1, "phase": "build_failed"}', message)

    def test_missing_receipt_does_not_mask_timeout(self):
        receipt = Mock(side_effect=FileNotFoundError)
        with self.assertRaises(AssertionError) as failure:
            self.wait(lambda: {"native": "starting"}, receipt)

        message = str(failure.exception)
        self.assertIn("native package wait timed out after 30s", message)
        self.assertIn("last board snapshot: {'native': 'starting'}", message)
        self.assertIn("broker receipt: absent", message)
