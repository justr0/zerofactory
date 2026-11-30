"""Unit tests for dispatcher/slop_gate.py: deterministic anti-slop gate and Diff Hygiene Scorecard."""

import subprocess
from pathlib import Path

import pytest

import dispatcher.slop_gate as slop_gate
from dispatcher.context_builder import digest_reviewer_git_context
from dispatcher.slop_gate import (
    DEFAULT_MAX_DIFF_LINES,
    _python_test_statuses,
    analyze_workspace_diff,
    build_diff_hygiene_scorecard,
    extract_do_not_touch_patterns,
    is_dependency_file,
    is_test_file,
    run_deterministic_slop_gate,
)

DEFAULT_BASE = "def test_greet():\n" + "".join(
    f"    assert {i} == {i}\n" for i in range(12)
)


def _init_repo(tmp_path, base_test_source=None, base_js_source=None):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        DEFAULT_BASE if base_test_source is None else base_test_source
    )
    if base_js_source is not None:
        (repo / "tests" / "ui.test.js").write_text(base_js_source)
    git("add", ".")
    git("commit", "-m", "initial")
    git("checkout", "-b", "task/slop-test")
    return repo


def _commit_changes(repo, message):
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", message], cwd=str(repo), check=True, capture_output=True
    )


def _diff(repo, work=True):
    return analyze_workspace_diff(repo, target_branch="main", include_working_tree=work)


def _gate(repo, **kw):
    return run_deterministic_slop_gate(repo, target_branch="main", **kw)


def _both_modes(repo, message):
    for work in (True, False):
        yield _diff(repo, work)
        if work:
            _commit_changes(repo, message)


def _pairs(report, rule):
    return [(f.file, f.line) for f in report.errors if f.rule == rule]


def _files(report, rule):
    return [f.file for f in report.errors if f.rule == rule]


def _nof(report, *rules):
    return [f for f in report.errors if f.rule in rules]


def assert_test_findings_in_both_modes(repo, expected, message):
    for report in _both_modes(repo, message):
        assert _pairs(report, "assertion_free_test") == expected


def test_file_classifiers():
    assert is_test_file("tests/unit/test_foo.py")
    assert is_test_file("src/utils.test.ts")
    assert is_test_file("pkg/foo_test.go")
    assert not is_test_file("dispatcher/slop_gate.py")
    assert is_dependency_file("package.json")
    assert is_dependency_file("pyproject.toml")
    assert is_dependency_file("requirements-dev.txt")
    assert not is_dependency_file("dispatcher/slop_gate.py")


def test_slop_gate_passes_clean_diff(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text(
        "def greet(name: str = 'world') -> str:\n    return f'hi {name}'\n"
    )
    passed, msg, code = _gate(repo)
    assert (passed, code) == (True, 0)
    assert "Slop gate passed" in msg


def test_slop_gate_blocks_debugger_todo_and_skipped_test(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text(
        "def run():\n    breakpoint()\n    # TODO: implement real logic\n    return 1\n"
    )
    (repo / "tests" / "test_app.py").write_text(
        "import pytest\n\n@pytest.mark.skip(reason='flaky')\ndef test_greet():\n    assert True\n"
    )
    passed, msg, code = _gate(repo)
    assert (passed, code) == (False, 1)
    assert "[debug_leftover] feature.py:2" in msg
    assert "[placeholder_todo] feature.py:3" in msg
    assert "[test_disabled] tests/test_app.py:3" in msg


def test_slop_gate_fails_when_git_diff_fails(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "bad.py").write_text("breakpoint()\n")
    real_run = subprocess.run

    def fail_diff(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if "diff" in command:
            return subprocess.CompletedProcess(command, 1, "", "forced diff failure")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_diff)
    passed, msg, code = _gate(repo)
    assert (passed, code) == (False, 1)
    assert "[diff_inspection_failed]" in msg and "forced diff failure" in msg


def test_slop_gate_skip_env_and_non_git(tmp_path, monkeypatch):
    empty = tmp_path / "not_a_repo"
    empty.mkdir()
    assert _gate(empty)[::2] == (True, 0)
    repo = _init_repo(tmp_path)
    (repo / "bad.py").write_text("breakpoint()\n")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SLOP_GATE", "1")
    passed, msg, code = _gate(repo)
    assert (passed, code) == (True, 0)
    assert "ZEROFACTORY_SKIP_SLOP_GATE" in msg


def test_slop_gate_optional_diff_budget(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(30)) + "\n")
    monkeypatch.setenv("ZEROFACTORY_MAX_DIFF_LINES", "20")
    passed, msg, code = _gate(repo, skip_untested_check=True)
    assert (passed, code) == (False, 1)
    assert "[diff_budget_exceeded]" in msg
    monkeypatch.setenv("ZEROFACTORY_MAX_DIFF_LINES", "0")
    assert _gate(repo, skip_untested_check=True)[0] is True
    monkeypatch.delenv("ZEROFACTORY_MAX_DIFF_LINES", raising=False)
    assert DEFAULT_MAX_DIFF_LINES == 800
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(805)) + "\n")
    passed, msg, _ = _gate(repo, skip_untested_check=True)
    assert passed is False and "[diff_budget_exceeded]" in msg


def test_slop_gate_do_not_touch_violation(tmp_path):
    spec = (
        "## Implementation Plan\n- Update `app.py`\n\n## Do Not Touch / Non-Goals\n"
        "- Do not modify `dispatcher/state_machine.py` or `dashboard/dist/*`.\n"
        "- Keep `package-lock.json` untouched.\n\n## Verification\n- Run `pytest -v`\n"
    )
    patterns = extract_do_not_touch_patterns(spec)
    assert "dispatcher/state_machine.py" in patterns
    assert "dashboard/dist/*" in patterns
    assert "package-lock.json" in patterns
    assert "pytest -v" not in patterns
    repo = _init_repo(tmp_path)
    (repo / "dashboard" / "dist").mkdir(parents=True)
    (repo / "dashboard" / "dist" / "index.js").write_text("console.log('touched');\n")
    (repo / "dispatcher").mkdir()
    (repo / "dispatcher" / "state_machine.py").write_text("X = 1\n")
    passed, msg, code = _gate(repo, spec_text=spec)
    assert (passed, code) == (False, 1)
    assert "[do_not_touch_violation] dashboard/dist/index.js" in msg
    assert "[do_not_touch_violation] dispatcher/state_machine.py" in msg


def test_slop_gate_assertion_free_and_mock_heavy_tests(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "from unittest.mock import MagicMock, patch\n\ndef test_no_assert():\n    x = 1 + 1\n"
        "    # comment only, no assert\n\ndef test_heavy_mocks():\n    m1 = MagicMock()\n"
        "    m2 = MagicMock()\n    m3 = MagicMock()\n    m4 = MagicMock()\n    assert m1 is not None\n"
    )
    (repo / "tests" / "ui.test.js").write_text(
        "test('renders without crashing', () => {\n  const el = document.createElement('div');\n});\n"
    )
    passed, msg, code = _gate(repo)
    assert (passed, code) == (False, 1)
    assert "[assertion_free_test] tests/test_new.py:3" in msg
    assert "[assertion_free_test] tests/ui.test.js:1" in msg
    (repo / "tests" / "test_new.py").write_text(
        "from unittest.mock import MagicMock\n\ndef test_heavy_mocks():\n    m1 = MagicMock()\n"
        "    m2 = MagicMock()\n    m3 = MagicMock()\n    m4 = MagicMock()\n    assert m1 is not None\n"
    )
    (repo / "tests" / "ui.test.js").unlink()
    _commit_changes(repo, "test: add mock heavy test")
    scorecard = build_diff_hygiene_scorecard(repo, target_branch="main")
    assert "[mock_heavy_test]" in scorecard and "4 mocks vs 1 assertions" in scorecard


# Long fixture tables below are hand-packed test data; fmt: off keeps the formatter
# from exploding them (repo lint ignores E501).
# fmt: off
_MATCH_BASE = "def test_conditional():\n    match len(()):\n        case 1:\n            def helper():\n                return len(())\n            helper()\n"
_EAGER_BASE = "def verify():\n    assert 1 == 1\n\ndef noop():\n    pass\n\ncheck = verify\nrun_check = check\ncheck = noop\nrun_noop = check\n\ndef test_passing():\n    run_check()\n    added = 1\n\ndef test_failing():\n    run_noop()\n    added = 1\n"
_EAGER_TASK = _EAGER_BASE.replace("def test_passing():\n", "def test_passing():  # header re-added\n").replace("def test_failing():\n", "def test_failing():  # header re-added\n").replace("def test_passing():  # header re-added\n    run_check()\n    added = 1\n", "def test_passing():  # header re-added\n    run_check()\n    added = 1\n    added2 = 2\n").replace("def test_failing():  # header re-added\n    run_noop()\n    added = 1\n", "def test_failing():  # header re-added\n    run_noop()\n    added = 1\n    added2 = 2\n")
_EAGER_FAILING_LINE = next(i for i, s in enumerate(_EAGER_TASK.splitlines()) if s.startswith("def test_failing")) + 1
_SHADOW_BASE = "def verify():\n    assert 1 == 1\n"
_SHADOW_TASK = "def verify():\n    assert 1 == 1\n\ndef test_fixture_shadow(verify):\n    verify()\n    added = 1\n"
_SHADOW_LINE = next(i for i, s in enumerate(_SHADOW_TASK.splitlines()) if s.startswith("def test_fixture_shadow")) + 1
_REBIND_BASE = (
    "def exercise():\n"
    "    pass\n\n"
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def check():\n"
    "    assert 1 == 1\n\n"
    "def noop():\n"
    "    pass\n\n"
    "exercise = verify\n"
    "check = noop\n\n"
    "def test_existing():\n"
    "    exercise()\n"
)
_REBIND_TASK = _REBIND_BASE + (
    "\ndef test_new_calls_check():\n"
    "    check()\n"
)
_REBIND_EXISTING_LINE = next(i for i, s in enumerate(_REBIND_BASE.splitlines()) if s.startswith("def test_existing")) + 1
_REBIND_NEW_LINE = next(i for i, s in enumerate(_REBIND_TASK.splitlines()) if s.startswith("def test_new_calls_check")) + 1
_ALIAS_BASE = "def check():\n    assert 1 == 1\n\ndef noop():\n    pass\n\nrun_check = noop\nrun_check = check\n\nrun_noop = check\nrun_noop = noop\n\ndef test_passing():\n    run_check()\n    extra = 1\n\ndef test_failing():\n    run_noop()\n    extra = 1\n"
_ALIAS_TASK = "def check():\n    assert 1 == 1\n\ndef noop():\n    pass\n\nrun_check = noop\nrun_check = check\n\nrun_noop = check\nrun_noop = noop\n\ndef test_passing():  # signature re-added\n    run_check()\n    extra = 1\n    added = 2\n\ndef test_failing():  # signature re-added\n    run_noop()\n    extra = 1\n    added = 2\n"
_ALIAS_FAILING_LINE = next(i for i, s in enumerate(_ALIAS_TASK.splitlines()) if s.startswith("def test_failing")) + 1
_UNICODE_SEP_CASE = "# U+2028 is not a Git line break: \u2028 keep this on one line\ndef test_no_assert():\n    result = 1 + 1\n"
_UNICODE_SEP_LINE = (DEFAULT_BASE + _UNICODE_SEP_CASE).split("\n").index("def test_no_assert():") + 1
N1 = [("tests/test_new.py", 1)]
N14 = [("tests/test_new.py", 1), ("tests/test_new.py", 4)]
N15 = [("tests/test_new.py", 1), ("tests/test_new.py", 5)]

NEW_TEST_CASES = {
    "add-assertion-free": ("def test_t():\n    result = 1 + 1\n", N1),
    "add-with-assertion": ("def test_t():\n    assert 1 + 1 == 2\n", []),
    "unused-nested-helper": ("def test_t():\n    def unused_helper():\n        assert False\n    len(())\n\ndef test_u():\n    def check_result():\n        assert True\n    check_result()\n", N1),
    "directly-called-helper": ("def test_t():\n    def check_result(value):\n        assert value == 2\n    check_result(1 + 1)\n\ndef test_u():\n    def unused_helper():\n        assert False\n    value = 1\n", [("tests/test_new.py", 6)]),
    "module-level-alias": ("def verify():\n    assert True\n\nalias = verify\n\ndef test_t():\n    alias()\n", []),
    "bare-assert-helper": ("def assert_equal(a, b):\n    assert a == b\n\ndef test_t():\n    assert_equal(1 + 1, 2)\n", []),
    "lexical-scope-helper": ("def test_t():\n    def verify():\n        assert True\n    def exercise():\n        verify()\n    def wrapper():\n        def verify():\n            pass\n        exercise()\n    wrapper()\n", []),
    "alias-to-assertion-helper": ("def test_t():\n    def verify(value):\n        assert value == 2\n    run_check = verify\n    run_check(1 + 1)\n", []),
    "unreachable-assertion-helper": ("def test_t():\n    def verify():\n        assert False\n    def unused_helper():\n        verify()\n    result = 1\n", N1),
    "nested-local-helper": ("def test_t():\n    def exercise():\n        def verify():\n            assert 1 + 1 == 2\n        verify()\n    exercise()\n", []),
    "helper-nested-in-helper": ("def test_t():\n    def exercise():\n        def run_check():\n            def verify():\n                assert 1 + 1 == 2\n            verify()\n        run_check()\n    exercise()\n", []),
    "two-hop-local-helper": ("def test_t():\n    def exercise_case():\n        check_result()\n    def check_result():\n        assert 1 + 1 == 2\n    exercise_case()\n", []),
    "local-chain-only": ("def test_t():\n    def arrange():\n        exercise_case()\n    def exercise_case():\n        check_result()\n    def check_result():\n        assert 1 + 1 == 2\n    arrange()\n\ndef test_u():\n    def unused_helper():\n        assert False\n    value = 1\n", [("tests/test_new.py", 10)]),
    "multiline-call-assertion": ("from unittest.mock import Mock\n\ndef test_t():\n    spy = Mock()\n    spy()\n    (\n        spy\n    ).assert_called_once()\n", []),
    "serialization-vs-playwright": ("def test_t(value):\n    value.to_json()\n    value.assertion_count()\n\ndef test_u():\n    should()\n\ndef test_v(page):\n    expect(page.get_by_text('Ready')).to_be_visible()\n", N15),
    "bom-and-label-assert": ("\ufeffdef test_t():\n    value = 1\n\ndef test_u(label='assert'):\n    value = 1\n\ndef test_v(page):\n    expect(page.get_by_text('Ready')).to_be_visible()\n", N14),
}

MODIFIED_APP_CASES = {
    "keep-assertions-on-modify": (DEFAULT_BASE.replace("def test_greet():\n", "def test_greet(value=1):\n    result = value\n", 1), []),
    "multiline-signature-modify": (DEFAULT_BASE.replace("def test_greet():\n", "def test_greet(\nvalue: int = 1,\n):\n    result = value\n", 1), []),
    "same-name-test-new-class": (DEFAULT_BASE + "\nclass TestAdded:\n    def test_greet(self):\n        result = 'no assertion'\n", [("tests/test_app.py", 16)]),
    "unicode-separator-line-numbers": (DEFAULT_BASE + _UNICODE_SEP_CASE, [("tests/test_app.py", _UNICODE_SEP_LINE)]),
}

TRACKED_CASES = {
    "no-op-alias-reassignment": (
        "def test_greet():\n    def exercise():\n        pass\n    def verify():\n        assert False\n    exercise()\n",
        "def test_greet(value=1):\n    result = value\n    def exercise():\n        pass\n    def verify():\n        assert False\n    exercise()\n",
        "def test_new_called_noop_with_unused_assertion():\n    def exercise():\n        pass\n    def verify():\n        assert False\n    exercise()\n",
        [("tests/test_app.py", 1), ("tests/test_new.py", 1)],
    ),
    "assert-text-in-args": ("def test_greet():\n    print('assert')\n", "def test_greet(value=1):\n    result = value\n    print('assert')\n", None, [("tests/test_app.py", 1)]),
    "unrelated-calls-in-modified": ("def test_greet():\n    def unused_helper():\n        assert False\n    value = 1\n", "def test_greet(value=1):\n    def unused_helper():\n        assert False\n    len(())\n", None, [("tests/test_app.py", 1)]),
    "tracked-noop-alias-reassign": (
        "def verify():\n    assert 1 == 1\n\ndef noop():\n    pass\n\ndef test_modified():\n    run_check = verify\n    run_check()\n",
        "def verify():\n    assert 1 == 1\n\ndef noop():\n    pass\n\ndef test_modified():\n    run_check = verify\n    run_check()\n    run_check = noop\n",
        None, [],
    ),
    "match-case-unchanged-helper": (_MATCH_BASE, _MATCH_BASE + "\ndef test_new():\n    assert True\n", None, []),
    "alias-final-binding": (_ALIAS_BASE, _ALIAS_TASK, None, [("tests/test_app.py", _ALIAS_FAILING_LINE)]),
    "eager-alias-copy-order": (_EAGER_BASE, _EAGER_TASK, None, [("tests/test_app.py", _EAGER_FAILING_LINE)]),
    "fixture-param-shadows-module-helper": (_SHADOW_BASE, _SHADOW_TASK, None, [("tests/test_app.py", _SHADOW_LINE)]),
    "def-rebind-beats-original": (
        _REBIND_BASE,
        _REBIND_BASE.replace(
            "def test_existing():\n    exercise()\n",
            "def test_existing():  # header re-added\n    exercise()\n    added = 1\n",
        ),
        None,
        [],
    ),
    "def-rebind-new-test-flagged": (
        _REBIND_BASE,
        None,
        _REBIND_TASK.split("def test_new_calls_check")[0] + "def test_new_calls_check():\n    check()\n",
        [("tests/test_new.py", _REBIND_NEW_LINE)],
    ),
    "unchanged-assertion-via-alias": (
        "def test_greet():\n    def verify(value):\n        assert value == 'hi'\n    run_check = verify\n    run_check('hi')\n",
        "def test_greet(value='hi'):\n    result = value\n    def verify(value):\n        assert value == 'hi'\n    run_check = verify\n    run_check(value)\n",
        None, [],
    ),
    "test-source-in-string": ('SOURCE = """def test_sample():\n    value = 1\n"""\n', 'SOURCE = """def test_sample(value=1):\n    value = 1\n"""\n', None, []),
    "signature-change-keeps-helper": (
        "def test_greet():\n    def check_result(value):\n        assert value == 'hi'\n    check_result('hi')\n",
        "def test_greet(\n    value: str = 'hi',\n):\n    def check_result(value):\n        assert value == 'hi'\n    check_result(value)\n",
        None, [],
    ),
    "signature-change-nested-helper": (
        "def test_greet():\n    def exercise():\n        def run_check():\n            def verify():\n                assert True\n            verify()\n        run_check()\n    exercise()\n",
        "def test_greet(\n    value: str = 'hi',\n):\n    result = value\n    def exercise():\n        def run_check():\n            def verify():\n                assert True\n            verify()\n        run_check()\n    exercise()\n",
        None, [],
    ),
    "same-name-before-unchanged": (
        "if False:\n    def test_case():\n        assert True\n",
        "if True:\n    def test_case():\n        result = 1\n\nif False:\n    def test_case():\n        assert True\n",
        None, [("tests/test_app.py", 2)],
    ),
}
# fmt: on

BOTH_MODES_CASES = {
    **{c: (None, None, new, exp) for c, (new, exp) in NEW_TEST_CASES.items()},
    **{c: (None, app, None, exp) for c, (app, exp) in MODIFIED_APP_CASES.items()},
    **TRACKED_CASES,
}


@pytest.mark.parametrize(
    ("case", "base", "app", "new", "expected"),
    [(case, *rest) for case, rest in BOTH_MODES_CASES.items()],
    ids=list(BOTH_MODES_CASES),
)
def test_both_modes_gate_findings(tmp_path, case, base, app, new, expected):
    repo = _init_repo(tmp_path, base_test_source=base)
    if app is not None:
        (repo / "tests" / "test_app.py").write_text(app)
    if new is not None:
        (repo / "tests" / "test_new.py").write_text(new)
    assert_test_findings_in_both_modes(repo, expected, case)


def _chain_source(head, last):
    lines = list(head)
    for i in range(1, last + 1):
        lines += [f"def h{i}():", f"    h{i - 1}()", f"    h{i - 1}()"]
    lines += ["", "def test_deep():", f"    h{last}()"]
    return "\n".join(lines) + "\n"


_DEEP_CHAIN = _chain_source(["def h0():", "    pass"], 40)
_NEG_CYCLE = _chain_source(["def h0():", "    h0()"], 30)
_DEEP_LINE = _DEEP_CHAIN.splitlines().index("def test_deep():") + 1
_NEG_LINE = _NEG_CYCLE.splitlines().index("def test_deep():") + 1

# fmt: off
WORK_BOUND_CASES = [
    pytest.param(_DEEP_CHAIN, {_DEEP_LINE: False}, 130, "helper walk must stay linear (42 scopes, unique lookups)", [("tests/test_new.py", _DEEP_LINE)], id="repeated-helper-chain"),
    pytest.param(_NEG_CYCLE, {_NEG_LINE: False}, 100, "negative cycles must not re-expand (32 scopes, unique lookups)", None, id="negative-cycle"),
    pytest.param("def test_many_unresolved():\n" + "    len(())\n" * 200 + "    assert True\n", {1: True}, 8, "per-call lookups must not rescan scope bodies", None, id="unresolved-calls"),
    pytest.param("def test_many_distinct():\n" + "".join(f"    f{i}()\n" for i in range(200)) + "    assert True\n", {1: True}, 8, "distinct unresolved names must not rescan scope bodies", None, id="distinct-unresolved-calls"),
    pytest.param("def a():\n    b()\n    assert 1 == 1\n\ndef b():\n    a()\n\ndef test_first():\n    a()\n\ndef test_second():\n    b()\n", {8: True, 11: True}, 14, "cycle-suppressed negative must not leak across tests", None, id="recursive-cycle"),
]
# fmt: on


@pytest.mark.parametrize(
    ("source", "statuses_expected", "bound", "bound_msg", "modes_expected"),
    WORK_BOUND_CASES,
)
def test_helper_walk_stays_bounded(
    tmp_path, source, statuses_expected, bound, bound_msg, modes_expected
):
    if modes_expected is not None:
        repo = _init_repo(tmp_path)
        (repo / "tests" / "test_new.py").write_text(source)
        assert_test_findings_in_both_modes(repo, modes_expected, "helper chain")
    stats = {}
    statuses = _python_test_statuses(source, stats)
    for line, has_assertion in statuses_expected.items():
        assert statuses[line] is has_assertion, bound_msg
    assert stats["scope_evaluations"] <= bound, bound_msg


def test_distinct_unresolved_names_traversal_growth(monkeypatch):
    """Actual AST traversal must grow ~linearly with distinct unresolved calls.

    Counters like scope_evaluations are build-granular; this reproduces the
    reviewer's ast.iter_child_nodes measurement so any body-rescanning
    regression fails here regardless of counter semantics.
    """
    import ast as ast_mod

    counts = {"n": 0}
    original = ast_mod.iter_child_nodes

    def counting_iter(node):
        counts["n"] += 1
        return original(node)

    monkeypatch.setattr(ast_mod, "iter_child_nodes", counting_iter)

    def source(n):
        return (
            "def test_many_distinct():\n"
            + "".join(f"    f{i}()\n" for i in range(n))
            + "    assert True\n"
        )

    small_stats = {}
    _python_test_statuses(source(50), small_stats)
    small = counts["n"]
    counts["n"] = 0
    big_stats = {}
    statuses = _python_test_statuses(source(200), big_stats)
    big = counts["n"]

    assert statuses[1] is True
    assert small_stats["scope_evaluations"] <= 8
    assert big_stats["scope_evaluations"] <= 8
    assert big <= 4.5 * small + 200, (
        f"traversal must stay ~linear: 50 calls={small}, 200 calls={big}"
    )


def test_multiline_javascript_template_title_is_detected(tmp_path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "ui.test.js"
    test_file.write_text('test("existing test", () => { expect(true).toBe(true); });\n')
    _commit_changes(repo, "add existing javascript test")
    test_file.write_text(
        test_file.read_text()
        + "test(`a multiline\n   template title`,\n  () => {\n"
        + "    const element = document.createElement('div');\n  },\n);\n"
    )
    assert_test_findings_in_both_modes(
        repo, [("tests/ui.test.js", 2)], "add multiline title"
    )


def test_committed_analysis_reads_test_source_from_head(tmp_path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_text("def test_no_assert():\n    result = 1 + 1\n")
    _commit_changes(repo, "add assertion-free test")
    test_file.write_text(test_file.read_text() + "    assert result == 2\n")
    assert _pairs(_diff(repo), "assertion_free_test") == []
    assert _pairs(_diff(repo, work=False), "assertion_free_test") == [
        ("tests/test_new.py", 1)
    ]


def test_untracked_test_with_invalid_utf8_fails_inspection(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_invalid.py").write_bytes(
        b'def test_invalid():\n    value = "bad" \xff\n'
    )
    (repo / "tests" / "test_latin.py").write_bytes(
        b"# coding: latin-1\n# caf\xe9\n\ndef test_latin_source():\n    assert 'caf\xe9' == 'caf\xe9'\n"
    )
    (repo / "notes.txt").write_bytes(b"unrelated non-UTF-8 note: \xff")
    (repo / "legacy.py").write_bytes(b"# coding: latin-1\n# caf\xe9\nbreakpoint()\n")
    (repo / "bom.py").write_bytes(
        b"\xef\xbb\xbf# coding: utf-8\n# valid BOM source\nbreakpoint()\n"
    )
    report = _diff(repo)
    assert _files(report, "diff_inspection_failed") == ["tests/test_invalid.py"]
    assert [(f.file, f.line) for f in report.errors if f.rule == "debug_leftover"] == [
        ("bom.py", 3),
        ("legacy.py", 3),
    ]
    assert report.prod_code_lines_added == 6


def test_tracked_body_only_invalid_test_source_fails_in_both_modes(tmp_path):
    repo = _init_repo(
        tmp_path,
        base_js_source='test("baseline", () => {\n  expect(true).toBe(true);\n});\n',
    )
    test_app = repo / "tests" / "test_app.py"
    test_app.write_bytes(test_app.read_bytes() + b"    # malformed \xff\n")
    ui_js = repo / "tests" / "ui.test.js"
    ui_js.write_bytes(
        ui_js.read_bytes().replace(b"});\n", b"  // malformed \xff\n});\n")
    )
    for report in _both_modes(repo, "add malformed bytes to existing test bodies"):
        assert sorted(_files(report, "diff_inspection_failed")) == [
            "tests/test_app.py",
            "tests/ui.test.js",
        ]


def test_python_test_body_edit_does_not_parse_full_post_image(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(test_file.read_text() + "    result = 'updated'\n")

    def unexpected_parse(_lines):
        raise AssertionError("test body-only edit should not trigger AST parsing")

    monkeypatch.setattr(slop_gate, "_python_test_statuses", unexpected_parse)
    assert _nof(_diff(repo), "assertion_free_test", "diff_inspection_failed") == []


def test_untracked_python_test_source_is_reused_for_assertion_inspection(
    tmp_path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_text("def test_new():\n    assert True\n")
    original_read_bytes = Path.read_bytes
    reads = []

    def count_reads(path):
        if path == test_file:
            reads.append(path)
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", count_reads)
    assert _nof(_diff(repo), "assertion_free_test", "diff_inspection_failed") == []
    assert reads == [test_file]


def test_tracked_invalid_production_source_fails_in_both_modes(tmp_path):
    repo = _init_repo(tmp_path)
    app_file = repo / "app.py"
    app_file.write_bytes(app_file.read_bytes() + b"# malformed \xff\n")
    for report in _both_modes(repo, "add invalid byte to production source"):
        assert _files(report, "diff_inspection_failed") == ["app.py"]


def test_new_test_with_invalid_syntax_fails_inspection_in_both_modes(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_invalid.py").write_text(
        "def test_no_assert():\n    result = 1\ndef unfinished(:\n"
    )
    for report in _both_modes(repo, "add syntactically invalid test source"):
        assert _files(report, "diff_inspection_failed") == ["tests/test_invalid.py"]


def test_latin1_test_source_is_supported_when_untracked_and_committed(tmp_path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_latin.py"
    test_file.write_bytes(
        b"# coding: latin-1\n# caf\xe9\n\ndef test_latin_source():\n    assert 'caf\xe9' == 'caf\xe9'\n"
    )
    assert _nof(_diff(repo), "diff_inspection_failed", "assertion_free_test") == []
    _commit_changes(repo, "add Latin-1 test source")
    assert [
        f.file
        for f in _diff(repo, work=False).errors
        if f.file == "tests/test_latin.py"
    ] == []


def test_assertion_free_finding_uses_post_image_line_with_context(
    tmp_path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text() + "\ndef test_no_assert():\n    result = 1 + 1\n"
    )
    expected_line = len(test_file.read_text().splitlines()) - 1
    real_run = subprocess.run

    def run_with_context(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if "-U0" in command:
            command = ["-U2" if part == "-U0" else part for part in command]
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_with_context)
    assert _pairs(_diff(repo), "assertion_free_test") == [
        ("tests/test_app.py", expected_line)
    ]


def test_slop_gate_untested_production_diff(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "README.md").write_text(
        "\n".join(f"Doc line {i}" for i in range(30)) + "\n"
    )
    assert _gate(repo)[0] is True
    (repo / "service.py").write_text(
        "\n".join(f"def fn_{i}(): return {i}" for i in range(25)) + "\n"
    )
    passed, msg, _ = _gate(repo)
    assert passed is False and "[untested_production_diff]" in msg
    assert _gate(repo, skip_untested_check=True)[0] is True
    (repo / "tests" / "test_service.py").write_text(
        "from service import fn_0\n\ndef test_fn_0():\n    assert fn_0() == 0\n"
    )
    assert _gate(repo)[0] is True


def test_scorecard_surfaces_warnings_and_truncation(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text(
        "def greet():\n    try:\n        return 'hi'  # noqa\n    except ValueError:\n        pass\n"
    )
    (repo / "package.json").write_text('{"name": "demo"}\n')
    (repo / "tests" / "test_app.py").write_text("def test_greet():\n    assert True\n")
    _commit_changes(repo, "feat: noisy change")
    report = _diff(repo, work=False)
    assert "package.json" in report.dependency_files_touched
    warning_rules = {w.rule for w in report.warnings}
    scorecard = build_diff_hygiene_scorecard(
        repo, target_branch="main", is_diff_truncated=True
    )
    assert "Diff Hygiene Scorecard" in scorecard
    assert "Dependency Manifests Modified" in scorecard
    assert "`package.json`" in scorecard and "Truncated Preview" in scorecard
    for rule in ("suppressor_added", "empty_except", "net_test_deletion"):
        assert rule in warning_rules and rule in scorecard
    ctx = digest_reviewer_git_context(repo, target_branch="main")
    assert "Diff Hygiene Scorecard" in ctx and "Dependency Manifests Modified" in ctx


def test_record_rejection_memory_and_reject_task_loop(initialized_db):
    """Human spec rejection automatically records a deduplicated rejected_path memory."""
    import time

    from dashboard.models import TaskRejectRequest
    from dashboard.plugin_api import get_db_conn, record_rejection_memory, reject_task

    now = int(time.time())
    task_id = "zf-reject-mem-1"
    feedback = "Do not add a custom Redis wrapper; reuse the existing SQLite cache."
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at)"
            " VALUES ('slop-board', 'Slop Board', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, priority,"
            " created_at, updated_at)"
            " VALUES (?, 'slop-board', 'Add caching layer', 'triage', 'human', 'P1', ?, ?)",
            (task_id, now, now),
        )
        conn.commit()
    reject_task(task_id, TaskRejectRequest(feedback=feedback, actor="alice"))
    with get_db_conn() as conn:
        rows = conn.execute(
            "SELECT category, content, tags, author FROM board_memories"
            " WHERE board_slug = 'slop-board'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["category"] == "rejected_path"
        assert "Add caching layer" in rows[0]["content"]
        assert "reuse the existing SQLite cache" in rows[0]["content"]
        assert "human-rejection" in rows[0]["tags"]
        assert rows[0]["author"] == "alice"

        def record(feedback_value):
            return record_rejection_memory(
                conn,
                board_slug="slop-board",
                feedback=feedback_value,
                task_id=task_id,
                task_title="Add caching layer",
                author="alice",
            )

        # Duplicate feedback is deduplicated; trivial short feedback (<10 chars) is ignored
        assert record(feedback) == []
        assert record("no") == []
