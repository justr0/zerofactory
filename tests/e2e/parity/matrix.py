"""Parity matrix builder: scenario x host cells, table and exit code.
Fake hosts/scenarios in ``test_parity_matrix.py`` prove it without a browser."""

from __future__ import annotations

from dataclasses import dataclass, field

PASS = "pass"
FAIL = "fail"
UNSUPPORTED = "unsupported"


@dataclass
class MatrixResult:
    """One verdict per (host, scenario) cell plus the errors behind fails."""

    hosts: list[str]
    scenarios: list[str]
    cells: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: dict[str, dict[str, str]] = field(default_factory=dict)

    def cell(self, host: str, scenario: str) -> str:
        return self.cells[host][scenario]

    def error(self, host: str, scenario: str) -> str | None:
        return self.errors.get(host, {}).get(scenario)

    def exit_code(self, required_hosts: list[str]) -> int:
        """Zero only when every required host passed every cell: a FAIL, an
        UNSUPPORTED cell, a missing required host or an empty required
        matrix all exit non-zero. ``webapp`` is not required."""
        if required_hosts and (not self.cells or not self.scenarios):
            return 1
        for host in required_hosts:
            cells = self.cells.get(host, {})
            if any(cells.get(scenario) != PASS for scenario in self.scenarios):
                return 1
        return 0


def build_matrix(
    hosts: list[str],
    scenarios: list[str],
    run_cell,
) -> MatrixResult:
    """Fill the matrix by asking ``run_cell(host, scenario)`` for every cell.

    ``run_cell`` returns PASS/FAIL/UNSUPPORTED and may record an error in
    ``errors``. New hosts and scenarios are data: no change here or in drivers.
    """
    matrix = MatrixResult(hosts=list(hosts), scenarios=list(scenarios))
    for host in hosts:
        matrix.cells[host] = {}
        matrix.errors[host] = {}
        for scenario in scenarios:
            matrix.cells[host][scenario] = run_cell(host, scenario)
    return matrix


def format_matrix(matrix: MatrixResult) -> str:
    """Render the scenario x host table printed to stdout."""
    header = ["scenario", *matrix.hosts]
    widths = [max([len(header[0]), *(len(s) for s in matrix.scenarios)])]
    for host in matrix.hosts:
        cells = [matrix.cell(host, s) for s in matrix.scenarios]
        widths.append(
            max([len(host), *(len(cell) for cell in cells), len(UNSUPPORTED)])
        )
    rows = ["  ".join(name.ljust(w) for name, w in zip(header, widths))]
    rows.append("  ".join("-" * w for w in widths))
    for scenario in matrix.scenarios:
        rows.append(
            "  ".join(
                [scenario.ljust(widths[0])]
                + [
                    matrix.cell(host, scenario).ljust(w)
                    for host, w in zip(matrix.hosts, widths[1:])
                ]
            )
        )
    return "\n".join(rows)
