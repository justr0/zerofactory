"""Unit tests for the parity matrix builder.

Two fake hosts and three fake scenarios prove the cell semantics — including
the unsupported cell — and the exit code, without any process or browser.
"""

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


def test_matrix_errors_record_failures_and_only_failures() -> None:
    run_cell, _calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    assert matrix.errors["fake-a"] == {} and matrix.errors["fake-b"] == {}
    matrix.errors["fake-b"]["s_two"] = "boom"
    assert matrix.error("fake-b", "s_two") == "boom"
    assert matrix.error("fake-a", "s_one") is None
    assert matrix.error("fake-b", "s_one") is None


def test_exit_code_non_zero_only_for_a_required_host_failure() -> None:
    run_cell, _calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    # The failing host is required: non-zero.
    assert matrix.exit_code(["fake-b"]) == 1
    # Both hosts required, one fails: non-zero.
    assert matrix.exit_code(HOSTS) == 1
    # The unsupported-only host is not required: the run still exits zero.
    assert matrix.exit_code(["fake-a"]) == 0
    # No required hosts: an unsupported matrix never fails the gate.
    assert matrix.exit_code([]) == 0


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
