"""Self-test for the suite-wide signal firewall (tests/conftest.py).

Regression guard for zf-jz-e274ee61: a `kill(-1, SIGTERM)` broadcast from
inside this suite TERMed every process the user owned and took down the
desktop session on 2026-11-29. The firewall wraps os.kill/os.killpg so any
broadcast-class target fails the test instead of signalling anything.
"""

import os

import pytest


@pytest.mark.skipif(os.name != "posix", reason="firewall is installed on POSIX only")
class TestSignalFirewall:
    def test_refuses_broadcast_class_targets(self) -> None:
        # kill(-1, sig) / killpg(1, sig): every signalable process.
        with pytest.raises(AssertionError):
            os.kill(-1, 15)
        with pytest.raises(AssertionError):
            os.killpg(1, 15)
        # kill(0, sig) / killpg(0, sig): the caller's own process group.
        with pytest.raises(AssertionError):
            os.kill(0, 15)
        with pytest.raises(AssertionError):
            os.killpg(0, 15)

    def test_allows_sig0_probes(self) -> None:
        # Liveness probes send no signal and must pass through untouched.
        os.kill(os.getpid(), 0)
        os.killpg(os.getpgrp(), 0)

    def test_refuses_non_int_and_bool_targets(self) -> None:
        with pytest.raises(AssertionError):
            os.kill("7171", 15)  # type: ignore[arg-type]
        with pytest.raises(AssertionError):
            os.kill(True, 15)  # type: ignore[arg-type]
