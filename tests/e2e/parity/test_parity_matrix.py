"""Unit tests for the parity matrix builder: cell semantics and exit code."""

from __future__ import annotations

from tests.e2e.parity.matrix import (
    FAIL,
    PASS,
    UNSUPPORTED,
    build_matrix,
)

HOSTS = ["fake-a", "fake-b"]
SCENARIOS = ["s_one", "s_two", "s_three"]
NO_CELL = ("nobody", "nowhere")


def fake_run_cell(unsupported_cell: tuple[str, str], failing_cell: tuple[str, str]):
    """A fake cell runner over the fake hosts/scenarios."""

    def run_cell(host: str, scenario: str) -> str:
        if (host, scenario) == unsupported_cell:
            return UNSUPPORTED
        if (host, scenario) == failing_cell:
            return FAIL
        return PASS

    return run_cell


def test_matrix_cells_cover_every_host_scenario_pair() -> None:
    matrix = build_matrix(
        HOSTS, SCENARIOS, fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    )
    assert matrix.cell("fake-a", "s_two") == UNSUPPORTED
    assert matrix.cell("fake-b", "s_one") == FAIL
    assert matrix.cell("fake-a", "s_one") == PASS
    assert matrix.cell("fake-b", "s_three") == PASS
    # The runner contract: run_cell may record the message behind a FAIL.
    matrix.errors = {"fake-b": {"s_one": "ValueError: boom"}}
    assert matrix.error("fake-b", "s_one") == "ValueError: boom"
    assert matrix.error("fake-a", "s_one") is None


def test_exit_code_fails_any_non_pass_or_missing_required_host() -> None:
    # A required host that fails a scenario, or whose cell is unsupported: not green.
    matrix = build_matrix(
        HOSTS, SCENARIOS, fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    )
    assert matrix.exit_code(["fake-b"]) == 1
    assert matrix.exit_code(["fake-a"]) == 1
    assert matrix.exit_code(HOSTS) == 1
    # No required hosts: nothing to gate.
    assert matrix.exit_code([]) == 0
    # A driver-unavailable host yields unsupported cells: the gate stays red.
    matrix = build_matrix(["legacy"], SCENARIOS, lambda _h, _s: UNSUPPORTED)
    assert matrix.exit_code(["legacy"]) == 1
    assert matrix.exit_code([]) == 0
    # A required host that never produced cells must not count as passed.
    run_cell = fake_run_cell(NO_CELL, NO_CELL)
    matrix = build_matrix(["fake-a"], SCENARIOS, run_cell)
    assert matrix.exit_code(["fake-a"]) == 0
    assert matrix.exit_code(["fake-b"]) == 1
    # An empty required matrix (zero scenario cells) is not a pass either.
    assert build_matrix(["fake-a"], [], run_cell).exit_code(["fake-a"]) == 1
