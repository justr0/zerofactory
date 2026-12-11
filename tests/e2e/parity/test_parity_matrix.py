"""Unit tests for the parity matrix builder: cell semantics and exit code."""

from __future__ import annotations

from tests.e2e.parity.matrix import (
    FAIL,
    PASS,
    UNSUPPORTED,
    build_matrix,
    format_matrix,
)

HOSTS = ["fake-a", "fake-b"]
SCENARIOS = ["s_one", "s_two", "s_three"]

NO_CELL = ("nobody", "nowhere")


def fake_run_cell(unsupported_cell: tuple[str, str], failing_cell: tuple[str, str]):
    """A fake cell runner over the fake hosts/scenarios, with its call log."""
    calls: list[tuple[str, str]] = []

    def run_cell(host: str, scenario: str) -> str:
        calls.append((host, scenario))
        if (host, scenario) == unsupported_cell:
            return UNSUPPORTED
        if (host, scenario) == failing_cell:
            return FAIL
        return PASS

    return run_cell, calls


def test_matrix_cells_cover_every_host_scenario_pair() -> None:
    run_cell, calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    assert matrix.cell("fake-a", "s_two") == UNSUPPORTED
    assert matrix.cell("fake-b", "s_one") == FAIL
    assert matrix.cell("fake-a", "s_one") == PASS
    assert matrix.cell("fake-b", "s_three") == PASS
    # Every pair was asked exactly once.
    assert sorted(calls) == sorted(
        (host, scenario) for host in HOSTS for scenario in SCENARIOS
    )
    # The runner contract: run_cell may record the message behind a FAIL.
    matrix.errors = {"fake-b": {"s_one": "ValueError: boom"}}
    assert matrix.error("fake-b", "s_one") == "ValueError: boom"
    assert matrix.error("fake-a", "s_one") is None


def test_exit_code_fails_any_non_pass_or_missing_required_host() -> None:
    # A required host that fails a scenario, or whose cell is unsupported: not green.
    run_cell, _calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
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
    run_cell, _calls = fake_run_cell(NO_CELL, NO_CELL)
    matrix = build_matrix(["fake-a"], SCENARIOS, run_cell)
    assert matrix.exit_code(["fake-a"]) == 0
    assert matrix.exit_code(["fake-b"]) == 1
    # An empty required matrix (zero scenario cells) is not a pass either.
    assert build_matrix(["fake-a"], [], run_cell).exit_code(["fake-a"]) == 1


def test_format_matrix_renders_rows_columns_and_unsupported() -> None:
    run_cell, _calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    table = format_matrix(matrix)
    lines = table.splitlines()
    assert lines[0].split() == ["scenario", "fake-a", "fake-b"]
    # One row per scenario: header, separator, then the rows in order.
    assert [line.split()[0] for line in lines[2:]] == SCENARIOS
    s_two = next(line for line in lines if line.startswith("s_two"))
    assert UNSUPPORTED in s_two and "pass" in s_two
    s_one = next(line for line in lines if line.startswith("s_one"))
    assert FAIL in s_one
