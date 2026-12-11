"""Parity matrix builder: scenario x host cells, table and exit code.

Pure data — fake hosts and scenarios in ``test_parity_matrix.py`` prove the
cell semantics, the unsupported rendering and the exit code without any
process or browser.
"""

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
        """Zero only when every required host passed every scenario cell.

        Anything else on a required host exits non-zero: a ``FAIL``, an
        ``UNSUPPORTED`` cell (e.g. the host's driver never started), or a
        required host missing from the matrix entirely. ``webapp`` stays
        safe because it is not a required host.
        """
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

    ``run_cell`` returns ``PASS``, ``FAIL`` or ``UNSUPPORTED`` and may record
    an error message in ``errors``. New hosts and new scenarios need no
    change here: both lists are data.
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
    columns = list(matrix.hosts)
    header = ["scenario", *columns]
    widths = [len(name) for name in header]
    for scenario in matrix.scenarios:
        widths[0] = max(widths[0], len(scenario))
    for index, host in enumerate(columns, start=1):
        widest = max(
            (len(matrix.cell(host, scenario)) for scenario in matrix.scenarios),
            default=len(UNSUPPORTED),
        )
        widths[index] = max(widths[index], widest)
    rows = ["  ".join(name.ljust(widths[i]) for i, name in enumerate(header))]
    rows.append("  ".join("-" * width for width in widths))
    for scenario in matrix.scenarios:
        rows.append(
            "  ".join(
                [scenario.ljust(widths[0])]
                + [
                    matrix.cell(host, scenario).ljust(widths[i])
                    for i, host in enumerate(columns, start=1)
                ]
            )
        )
    return "\n".join(rows)
