from __future__ import annotations

from dataclasses import dataclass, field

PASS = "pass"
FAIL = "fail"
UNSUPPORTED = "unsupported"


@dataclass
class MatrixResult:
    hosts: list[str]
    scenarios: list[str]
    host_scenarios: dict[str, list[str]] = field(default_factory=dict)
    cells: dict[str, dict[str, str]] = field(default_factory=dict)

    def rows_for(self, host: str) -> list[str]:
        """The rows applicable to a selected host."""
        return self.host_scenarios[host]

    def exit_code(self, required_hosts: list[str]) -> int:
        for host in required_hosts:
            rows = self.host_scenarios.get(host)
            cells = self.cells.get(host, {})
            if not rows or any(cells.get(scenario) != PASS for scenario in rows):
                return 1
        return 0


def build_matrix(
    hosts: list[str],
    scenarios: list[str],
    run_cell,
    *,
    scenario_hosts: dict[str, set[str]] | None = None,
) -> MatrixResult:
    """Inapplicable cells are omitted; applicable unsupported cells fail required hosts."""
    restrictions = scenario_hosts or {}
    matrix = MatrixResult(hosts=list(hosts), scenarios=list(scenarios))
    for host in hosts:
        rows = matrix.host_scenarios[host] = [
            scenario
            for scenario in scenarios
            if scenario not in restrictions or host in restrictions[scenario]
        ]
        matrix.cells[host] = {scenario: run_cell(host, scenario) for scenario in rows}
    return matrix


def format_matrix(matrix: MatrixResult) -> str:
    headers = ["scenario", *matrix.hosts]
    rows = [
        [
            scenario,
            *(matrix.cells[host].get(scenario, UNSUPPORTED) for host in matrix.hosts),
        ]
        for scenario in matrix.scenarios
    ]
    widths = [max(map(len, values)) for values in zip(headers, *rows)]
    for index in range(1, len(widths)):
        widths[index] = max(widths[index], len(UNSUPPORTED))
    rows = [headers, ["-" * width for width in widths], *rows]
    return "\n".join(
        "  ".join(value.ljust(width) for value, width in zip(row, widths))
        for row in rows
    )
