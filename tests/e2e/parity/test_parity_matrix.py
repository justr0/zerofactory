from __future__ import annotations

from tests.e2e.parity.matrix import FAIL, PASS, UNSUPPORTED, build_matrix


def test_matrix_cells_and_exit_codes_cover_all_host_scenario_pairs() -> None:
    hosts, scenarios = ["fake-a", "fake-b"], ["s_one", "s_two", "s_three"]
    outcomes = {("fake-a", "s_two"): UNSUPPORTED, ("fake-b", "s_one"): FAIL}
    matrix = build_matrix(hosts, scenarios, lambda h, s: outcomes.get((h, s), PASS))
    assert matrix.cells == {
        "fake-a": {"s_one": PASS, "s_two": UNSUPPORTED, "s_three": PASS},
        "fake-b": {"s_one": FAIL, "s_two": PASS, "s_three": PASS},
    }
    assert [matrix.exit_code([host]) for host in hosts] == [1, 1]
    assert build_matrix(hosts, scenarios, lambda *_: PASS).exit_code(hosts) == 0
    unsupported = build_matrix(["legacy"], scenarios, lambda *_: UNSUPPORTED)
    assert unsupported.exit_code(["legacy"]) == 1
    missing = build_matrix(["fake-a"], scenarios, lambda *_: PASS)
    assert missing.exit_code(["fake-b"]) == 1
    empty = build_matrix(["fake-a"], [], lambda *_: PASS)
    assert empty.exit_code(["fake-a"]) == 1
