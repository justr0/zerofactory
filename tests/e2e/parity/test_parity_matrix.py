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


def test_run_cell_recorded_errors_surface_through_error() -> None:
    """The runner contract: run_cell may record the message behind a FAIL."""
    cell_errors: dict[str, dict[str, str]] = {host: {} for host in HOSTS}

    def run_cell(host: str, scenario: str) -> str:
        if (host, scenario) == ("fake-b", "s_one"):
            cell_errors[host][scenario] = "ValueError: boom"
            return FAIL
        return PASS

    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    matrix.errors = cell_errors
    assert matrix.error("fake-b", "s_one") == "ValueError: boom"
    assert matrix.error("fake-a", "s_one") is None
    assert matrix.error("fake-b", "s_three") is None


def test_exit_code_is_zero_only_when_required_hosts_pass_every_cell() -> None:
    run_cell, _calls = fake_run_cell(NO_CELL, NO_CELL)
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    assert matrix.exit_code(HOSTS) == 0


def test_exit_code_fails_a_required_host_with_any_non_pass_cell() -> None:
    run_cell, _calls = fake_run_cell(("fake-a", "s_two"), ("fake-b", "s_one"))
    matrix = build_matrix(HOSTS, SCENARIOS, run_cell)
    # A required host that fails a scenario: non-zero.
    assert matrix.exit_code(["fake-b"]) == 1
    # A required host whose cell is unsupported (driver never started):
    # not a green gate either — non-zero.
    assert matrix.exit_code(["fake-a"]) == 1
    assert matrix.exit_code(HOSTS) == 1
    # No required hosts: nothing to gate.
    assert matrix.exit_code([]) == 0


def test_exit_code_fails_unsupported_or_missing_required_hosts() -> None:
    matrix = build_matrix(["legacy"], SCENARIOS, lambda _h, _s: UNSUPPORTED)
    # A driver-unavailable host yields unsupported cells: the gate stays red.
    assert matrix.exit_code(["legacy"]) == 1
    # Not required: the declared-but-unavailable webapp column never turns
    # the required legacy/standalone gate red.
    assert matrix.exit_code([]) == 0
    # A required host that never produced cells must not count as passed.
    run_cell, _calls = fake_run_cell(NO_CELL, NO_CELL)
    matrix = build_matrix(["fake-a"], SCENARIOS, run_cell)
    assert matrix.exit_code(["fake-a"]) == 0
    assert matrix.exit_code(["fake-b"]) == 1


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
