from __future__ import annotations

from dataclasses import dataclass, field

PASS = "pass"
FAIL = "fail"
UNSUPPORTED = "unsupported"


@dataclass
class MatrixResult:
    hosts: list[str]
    scenarios: list[str]
    cells: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: dict[str, dict[str, str]] = field(default_factory=dict)

    def exit_code(self, required_hosts: list[str]) -> int:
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
    matrix = MatrixResult(hosts=list(hosts), scenarios=list(scenarios))
    for host in hosts:
        matrix.cells[host] = {}
        matrix.errors[host] = {}
        for scenario in scenarios:
            matrix.cells[host][scenario] = run_cell(host, scenario)
    return matrix


def format_matrix(matrix: MatrixResult) -> str:
    headers = ["scenario", *matrix.hosts]
    rows = [
        [scenario, *(matrix.cells[host][scenario] for host in matrix.hosts)]
        for scenario in matrix.scenarios
    ]
    widths = [max(len(headers[0]), *(len(row[0]) for row in rows))]
    widths.extend(
        max(len(host), len(UNSUPPORTED), *(len(row[i + 1]) for row in rows))
        for i, host in enumerate(matrix.hosts)
    )
    rows = [headers, ["-" * width for width in widths], *rows]
    return "\n".join(
        "  ".join(value.ljust(width) for value, width in zip(row, widths))
        for row in rows
    )
