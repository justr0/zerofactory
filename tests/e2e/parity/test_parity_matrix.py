from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests.e2e.parity import fixtures, runner, scenarios
from tests.e2e.parity.matrix import (
    FAIL,
    PASS,
    UNSUPPORTED,
    build_matrix,
    format_matrix,
)
from tests.e2e.parity.scenarios import PROFILE_SCOPE, SCENARIOS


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


@pytest.mark.parametrize("profile_result", [PASS, FAIL, UNSUPPORTED, None])
def test_profile_row_does_not_change_canonical_host_requirements(
    profile_result,
) -> None:
    canonical = ["legacy", "standalone"]
    hosts = [*canonical, "webapp"]

    def run_cell(host, scenario):
        if scenario != PROFILE_SCOPE:
            return PASS
        assert host == "webapp"
        return profile_result

    matrix = build_matrix(
        hosts, list(SCENARIOS), run_cell, scenario_hosts={PROFILE_SCOPE: {"webapp"}}
    )
    if profile_result is None:
        del matrix.cells["webapp"][PROFILE_SCOPE]

    assert matrix.exit_code(canonical) == 0
    assert matrix.exit_code(hosts) == int(profile_result != PASS)
    assert all(PROFILE_SCOPE not in matrix.cells[host] for host in canonical)


def test_explicit_profile_only_row_is_visible_without_an_applicable_host() -> None:
    def unexpected_cell(host, scenario):
        pytest.fail(f"ran inapplicable cell {host}/{scenario}")

    matrix = build_matrix(
        ["legacy"],
        [PROFILE_SCOPE],
        unexpected_cell,
        scenario_hosts={PROFILE_SCOPE: {"webapp"}},
    )
    assert format_matrix(matrix).splitlines()[-1].split() == [
        PROFILE_SCOPE,
        UNSUPPORTED,
    ]
    assert matrix.exit_code(["legacy"]) == 1


def test_explicit_webapp_profile_row_reports_missing_second_profile(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    # Only the host and browser startup are doubled. Dispatch, the actual
    # profile scenario, and supervisor report publication run normally.
    handle = SimpleNamespace(
        name="webapp",
        base_url="http://127.0.0.1/zerofactory",
        profile=None,
        traffic_failed=False,
        open_page=lambda *_: object(),
    )
    driver = SimpleNamespace(available=lambda: None, start=lambda _: handle)
    monkeypatch.setattr(runner, "driver_for", lambda _: driver)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: object()))
    expect = SimpleNamespace(set_options=lambda **_: None)

    def tooling():
        return lambda: SimpleNamespace(start=lambda: playwright), expect, "/chromium"

    monkeypatch.setattr(runner, "_require_tooling", tooling)

    code = runner.main(
        ["--hosts", "webapp", "--scenarios", PROFILE_SCOPE, "--required", "webapp"]
    )

    captured = capfd.readouterr()
    assert code == 1, captured
    report = json.loads(captured.out.split("--- parity matrix JSON ---\n", 1)[1])
    assert report["cells"]["webapp"] == {PROFILE_SCOPE: UNSUPPORTED}
    assert report["errors"]["webapp"][PROFILE_SCOPE] == (
        "the webapp scratch home has no second profile"
    )


@pytest.mark.parametrize(
    "marker_on_default, error",
    [(True, "default board exposed"), (False, "scoped board response omitted")],
)
def test_profile_scope_rejects_the_wrong_board_response(
    tmp_path, monkeypatch, marker_on_default, error
):
    origin = "http://127.0.0.1"

    class BoardPage:
        @contextmanager
        def expect_response(self, matches):
            observed = SimpleNamespace()
            yield observed
            assert matches(self.response)
            observed.value = self.response

        def open_board(self, url):
            # Both mounts answer with the same tasks, even when the request
            # correctly names the second profile.
            tasks = [{"id": fixtures.TODO_ID}]
            if marker_on_default:
                tasks.append({"id": fixtures.PROFILE_MARKER_ID})
            query = urlsplit(url).query
            api_url = f"{origin}/api/plugins/zerofactory/tasks"
            self.response = SimpleNamespace(
                url=f"{api_url}?{query}" if query else api_url,
                request=SimpleNamespace(method="GET"),
                status=200,
                json=lambda: {"ok": True, "tasks": tasks},
            )

    monkeypatch.setattr(scenarios, "open_webapp_board", BoardPage.open_board)
    ctx = scenarios.ScenarioContext(
        "webapp",
        f"{origin}/zerofactory",
        BoardPage(),
        None,
        tmp_path / "unused.db",
        {},
        None,
        profile="parity-second",
    )
    with pytest.raises(AssertionError, match=error):
        scenarios.profile_scope(ctx)
