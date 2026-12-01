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


def test_slop_gate_passes_clean_diff(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text(
        "def greet(name: str = 'world') -> str:\n    return f'hi {name}'\n"
    )
    passed, msg, code = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed is True
    assert code == 0
    assert "Slop gate passed" in msg


def test_slop_gate_blocks_debugger_todo_and_skipped_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    # Untracked new production file with debugger + placeholder comment
    (repo / "feature.py").write_text(
        "def run():\n"
        "    breakpoint()\n"
        "    # " + "TODO" + ": implement real logic\n"
        "    return 1\n"
    )
    # Modified test file with skipped test
    (repo / "tests" / "test_app.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='flaky')\n"
        "def test_greet():\n"
        "    assert True\n"
    )

    passed, msg, code = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed is False
    assert code == 1
    assert "[debug_leftover] feature.py:2" in msg
    assert "[placeholder_todo] feature.py:3" in msg
    assert "[test_disabled] tests/test_app.py:3" in msg


def test_slop_gate_fails_when_git_diff_fails(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "bad.py").write_text("breakpoint()\n")
    real_run = subprocess.run

    def fail_diff(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if "diff" in command:
            return subprocess.CompletedProcess(command, 1, "", "forced diff failure")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_diff)
    passed, msg, code = run_deterministic_slop_gate(repo, target_branch="main")

    assert passed is False
    assert code == 1
    assert "[diff_inspection_failed]" in msg
    assert "forced diff failure" in msg


def test_slop_gate_skip_env_and_non_git(tmp_path: Path, monkeypatch):
    # Non-git directory passes safely
    empty = tmp_path / "not_a_repo"
    empty.mkdir()
    passed, _, code = run_deterministic_slop_gate(empty)
    assert passed is True
    assert code == 0

    # ZEROFACTORY_SKIP_SLOP_GATE bypasses errors
    repo = _init_repo(tmp_path)
    (repo / "bad.py").write_text("breakpoint()\n")
    monkeypatch.setenv("ZEROFACTORY_SKIP_SLOP_GATE", "1")
    passed, msg, code = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed is True
    assert code == 0
    assert "ZEROFACTORY_SKIP_SLOP_GATE" in msg


def test_slop_gate_optional_diff_budget(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(30)) + "\n")
    monkeypatch.setenv("ZEROFACTORY_MAX_DIFF_LINES", "20")

    passed, msg, code = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True
    )
    assert passed is False
    assert code == 1
    assert "[diff_budget_exceeded]" in msg

    # Setting ZEROFACTORY_MAX_DIFF_LINES=0 disables the hard diff cap
    monkeypatch.setenv("ZEROFACTORY_MAX_DIFF_LINES", "0")
    passed_unbounded, _, _ = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True
    )
    assert passed_unbounded is True

    # Default cap (800 net lines) applies when ZEROFACTORY_MAX_DIFF_LINES is unset
    monkeypatch.delenv("ZEROFACTORY_MAX_DIFF_LINES", raising=False)
    assert DEFAULT_MAX_DIFF_LINES == 800
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(805)) + "\n")
    passed_default, msg_default, _ = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True
    )
    assert passed_default is False
    assert "[diff_budget_exceeded]" in msg_default


def test_slop_gate_do_not_touch_violation(tmp_path: Path):
    spec = (
        "## Implementation Plan\n"
        "- Update `app.py`\n\n"
        "## Do Not Touch / Non-Goals\n"
        "- Do not modify `dispatcher/state_machine.py` or `dashboard/dist/*`.\n"
        "- Keep `package-lock.json` untouched.\n\n"
        "## Verification\n"
        "- Run `pytest -v`\n"
    )
    patterns = extract_do_not_touch_patterns(spec)
    assert "dispatcher/state_machine.py" in patterns
    assert "dashboard/dist/*" in patterns
    assert "package-lock.json" in patterns
    assert "pytest -v" not in patterns

    repo = _init_repo(tmp_path)
    # Modify an excluded path (dashboard/dist/index.js) and a regular forbidden path
    (repo / "dashboard" / "dist").mkdir(parents=True)
    (repo / "dashboard" / "dist" / "index.js").write_text("console.log('touched');\n")
    (repo / "dispatcher").mkdir()
    (repo / "dispatcher" / "state_machine.py").write_text("X = 1\n")

    passed, msg, code = run_deterministic_slop_gate(
        repo, target_branch="main", spec_text=spec
    )
    assert passed is False
    assert code == 1
    assert "[do_not_touch_violation] dashboard/dist/index.js" in msg
    assert "[do_not_touch_violation] dispatcher/state_machine.py" in msg


def test_slop_gate_assertion_free_and_mock_heavy_tests(tmp_path: Path):
    repo = _init_repo(tmp_path)
    # Add an assertion-free Python test function and a mock-heavy test function
    (repo / "tests" / "test_new.py").write_text(
        "from unittest.mock import MagicMock, patch\n\n"
        "def test_no_assert():\n"
        "    x = 1 + 1\n"
        "    # comment only, no assert\n\n"
        "def test_heavy_mocks():\n"
        "    m1 = MagicMock()\n"
        "    m2 = MagicMock()\n"
        "    m3 = MagicMock()\n"
        "    m4 = MagicMock()\n"
        "    assert m1 is not None\n"
    )
    # Also add an assertion-free JS test
    (repo / "tests" / "ui.test.js").write_text(
        "test('renders without crashing', () => {\n"
        "  const el = document.createElement('div');\n"
        "});\n"
    )

    passed, msg, code = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed is False
    assert code == 1
    assert "[assertion_free_test] tests/test_new.py:3" in msg
    assert "[assertion_free_test] tests/ui.test.js:1" in msg

    # Fix assertions and commit to verify mock_heavy_test warning in scorecard
    (repo / "tests" / "test_new.py").write_text(
        "from unittest.mock import MagicMock\n\n"
        "def test_heavy_mocks():\n"
        "    m1 = MagicMock()\n"
        "    m2 = MagicMock()\n"
        "    m3 = MagicMock()\n"
        "    m4 = MagicMock()\n"
        "    assert m1 is not None\n"
    )
    (repo / "tests" / "ui.test.js").unlink()
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "test: add mock heavy test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    scorecard = build_diff_hygiene_scorecard(repo, target_branch="main")
    assert "[mock_heavy_test]" in scorecard
    assert "4 mocks vs 1 assertions" in scorecard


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
_LOCAL_REBIND_TASK = "def test_local_rebind_after_call():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    run_check = verify\n    run_check()\n    verify = noop\n    added = 1\n"
_BEFORE_BIND_BASE = "def test_modified():\n    def noop():\n        pass\n    def check():\n        assert 1 == 1\n    check()\n    check = noop\n"
_BEFORE_BIND_APP = _BEFORE_BIND_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check = noop\n", "    check = noop\n    added = 1\n")
_BEFORE_BIND_NEW = "def test_new_before_def():\n    def check():\n        pass\n    check()\n    def check():\n        assert 1 == 1\n    added = 1\n"
_BEFORE_BIND_NEW_LINE = next(i for i, s in enumerate(_BEFORE_BIND_NEW.splitlines()) if s.startswith("def test_new_before_def")) + 1
_LAMBDA_BASE = "def test_modified():\n    def verify():\n        assert 1 == 1\n    check = lambda: verify()\n    check()\n"
_LAMBDA_APP = _LAMBDA_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check()\n", "    check()\n    added = 1\n")
_LAMBDA_NEW = "def test_new_lambda_overwrite():\n    def verify():\n        assert 1 == 1\n    check = verify\n    check = lambda: None\n    check()\n"
_LAMBDA_NEW_LINE = next(i for i, s in enumerate(_LAMBDA_NEW.splitlines()) if s.startswith("def test_new_lambda_overwrite")) + 1
_LAMBDA_REBIND_NEW = "def test_lambda_rebind_between_calls():\n    check = lambda: None\n    check()\n    check = lambda: None\n    added = 1\n"
_LAMBDA_REBIND_NEW_LINE = next(i for i, s in enumerate(_LAMBDA_REBIND_NEW.splitlines()) if s.startswith("def test_lambda_rebind_between_calls")) + 1
_LAMBDA_REBIND_BASE = "def test_modified():\n    def verify():\n        assert 1 == 1\n    check = lambda: verify()\n    check()\n    check = lambda: None\n"
_LAMBDA_REBIND_APP = _LAMBDA_REBIND_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check = lambda: None\n", "    check = lambda: None\n    added = 1\n")
_ANNASSIGN_BASE = "def test_modified():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    check = noop\n    check: object = verify\n    check()\n"
_ANNASSIGN_APP = _ANNASSIGN_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check()\n", "    check()\n    added = 1\n")
_ANNASSIGN_NEW = "def test_new_annassign_overwrite():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    check = verify\n    check: object = noop\n    check()\n"
_ANNASSIGN_NEW_LINE = next(i for i, s in enumerate(_ANNASSIGN_NEW.splitlines()) if s.startswith("def test_new_annassign_overwrite")) + 1
_SELF_METHOD_BASE = "import unittest\n\nclass TestGroup(unittest.TestCase):\n    def check_result(self):\n        self.assertEqual(1 + 1, 2)\n\n    def noop_result(self):\n        pass\n\n    def test_alpha(self):\n        self.check_result()\n\n    def test_beta(self):\n        self.check_result()\n"
_SELF_METHOD_APP = _SELF_METHOD_BASE.replace("def test_alpha(self):\n", "def test_alpha(self):  # header re-added\n").replace("def test_beta(self):\n", "def test_beta(self):  # header re-added\n").replace("        self.check_result()\n\n    def test_beta", "        self.check_result()\n        added = 1\n\n    def test_beta").replace("        self.check_result()\n", "        self.check_result()\n        added = 1\n")
_SELF_METHOD_NEW = "import unittest\n\nclass TestGroup(unittest.TestCase):\n    def check_result(self):\n        self.assertEqual(1 + 1, 2)\n\n    def noop_result(self):\n        pass\n\n    def test_new_noop(self):\n        self.noop_result()\n"
_SELF_METHOD_NEW_LINE = next(i for i, s in enumerate(_SELF_METHOD_NEW.splitlines()) if s.strip().startswith("def test_new_noop")) + 1
_TRACKED_SELF_RHS_BASE = (
    "import unittest\n\n"
    "class TestGroup(unittest.TestCase):\n"
    "    def check_result(self):\n"
    "        self.assertEqual(1, 1)\n\n"
    "    def test_existing(self):\n"
    "        result = self.check_result()\n"
)
_TRACKED_SELF_RHS_APP = _TRACKED_SELF_RHS_BASE.replace(
    "    def test_existing(self):\n", "    def test_existing(self, value=1):\n"
) + (
    "\n    def test_uninvoked_lambda(self):\n"
    "        def verify():\n"
    "            self.assertEqual(1, 1)\n"
    "        callback = lambda: verify()\n"
)
_TRACKED_SELF_RHS_NEW_LINE = next(
    i
    for i, line in enumerate(_TRACKED_SELF_RHS_APP.splitlines(), 1)
    if line.strip().startswith("def test_uninvoked_lambda")
)
_ARBITRARY_OBJ_NEW = "class Holder:\n    def verify(self):\n        assert True\n\ndef test_x():\n    holder = Holder()\n    holder.verify()\n    added = 1\n"
_ARBITRARY_OBJ_NEW_LINE = next(i for i, s in enumerate(_ARBITRARY_OBJ_NEW.splitlines()) if s.startswith("def test_x")) + 1
_BARE_LOCAL_SELF_BASE = "import unittest\n\nclass TestGroup(unittest.TestCase):\n    def check_result(self):\n        self.assertEqual(1 + 1, 2)\n\n    def test_alpha(self):\n        check_result = None\n        self.check_result()\n"
_BARE_LOCAL_SELF_APP = _BARE_LOCAL_SELF_BASE.replace("def test_alpha(self):\n", "def test_alpha(self):  # header re-added\n").replace("        self.check_result()\n", "        self.check_result()\n        added = 1\n")
_WORKER_CREDIT_NEW = "import unittest\n\nclass Worker:\n    def check_result(self):\n        pass\n\nclass TestGroup(unittest.TestCase):\n    def check_result(self):\n        self.assertEqual(1 + 1, 2)\n\n    def test_new_worker(self):\n        worker = Worker()\n        worker.check_result()\n"
_WORKER_CREDIT_NEW_LINE = next(i for i, s in enumerate(_WORKER_CREDIT_NEW.splitlines()) if s.strip().startswith("def test_new_worker")) + 1
_CLOSURE_BASE = "def test_modified():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    helper = verify\n    check = lambda: helper()\n    check()\n    helper = noop\n"
_CLOSURE_APP = _CLOSURE_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    helper = noop\n", "    helper = noop\n    added = 1\n")
_CLOSURE_REVERSE_NEW = "def test_new_lambda_reverse():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    helper = noop\n    check = lambda: helper()\n    check()\n    helper = verify\n"
_CLOSURE_REVERSE_NEW_LINE = next(i for i, s in enumerate(_CLOSURE_REVERSE_NEW.splitlines()) if s.startswith("def test_new_lambda_reverse")) + 1
_ASSIGNED_LAMBDA_BASE = "def test_modified():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    helper = verify\n    check = lambda: helper()\n    result = check()\n    helper = noop\n"
_ASSIGNED_LAMBDA_APP = _ASSIGNED_LAMBDA_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    helper = noop\n", "    helper = noop\n    added = 1\n")
_ASSIGNED_LAMBDA_NEW = "def test_lambda_assigned_call_flags():\n    def verify():\n        assert 1 == 1\n    def noop():\n        pass\n    helper = noop\n    check = lambda: helper()\n    result = check()\n    helper = verify\n"
_ASSIGNED_LAMBDA_NEW_LINE = next(i for i, s in enumerate(_ASSIGNED_LAMBDA_NEW.splitlines()) if s.startswith("def test_lambda_assigned_call_flags")) + 1
_PROBE_BASE = (
    "class Spy:\n"
    "    def assert_called_once(self):\n"
    "        assert True\n\n"
    "def test_modified():\n"
    "    spy = Spy()\n"
    "    check = lambda: spy.assert_called_once()\n"
    "    check()\n"
)
_PROBE_APP = _PROBE_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check()\n", "    check()\n    added = 1\n")
_PROBE_NEW = (
    "class Spy:\n"
    "    def assert_called_once(self):\n"
    "        assert True\n\n"
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def noop():\n"
    "    pass\n\n"
    "def test_new_assigned_lambda():\n"
    "    helper = noop\n"
    "    check = lambda: helper()\n"
    "    result = check()\n"
    "    helper = verify\n"
)
_PROBE_NEW_LINE = next(i for i, s in enumerate(_PROBE_NEW.splitlines()) if s.startswith("def test_new_assigned_lambda")) + 1
_MODLAMBDA_BASE = (
    "class Spy:\n"
    "    def assert_called_once(self):\n"
    "        assert True\n\n"
    "def make_spy():\n"
    "    return Spy()\n\n"
    "verify_spy = lambda spy: spy.assert_called_once()\n\n"
    "def test_modified():\n"
    "    spy = make_spy()\n"
    "    verify_spy(spy)\n"
)
_MODLAMBDA_APP = _MODLAMBDA_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    verify_spy(spy)\n", "    verify_spy(spy)\n    added = 1\n")
_UNPACK_NEW = (
    "def test_unpacking_overwrite_flags():\n"
    "    def verify():\n"
    "        assert 1 == 1\n"
    "    def noop():\n"
    "        pass\n"
    "    check = verify\n"
    "    check, label = noop, 'unused'\n"
    "    check()\n"
    "    added = 1\n"
)
_UNPACK_NEW_LINE = next(i for i, s in enumerate(_UNPACK_NEW.splitlines()) if s.startswith("def test_unpacking_overwrite_flags")) + 1
_STARRED_NEW = (
    "def test_starred_unpack_flags():\n"
    "    def verify():\n"
    "        assert 1 == 1\n"
    "    def noop():\n"
    "        pass\n"
    "    check = verify\n"
    "    *check, = [noop]\n"
    "    check()\n"
    "    added = 1\n"
)
_STARRED_NEW_LINE = next(i for i, s in enumerate(_STARRED_NEW.splitlines()) if s.startswith("def test_starred_unpack_flags")) + 1
_SWAP_NEW = (
    "def test_swap_unpack_flags():\n"
    "    def verify():\n"
    "        assert 1 == 1\n"
    "    def noop():\n"
    "        pass\n"
    "    check = verify\n"
    "    shadow = noop\n"
    "    check, shadow = shadow, check\n"
    "    shadow()\n"
    "    added = 1\n"
)
_ASSERTCOUNT_NEW = (
    "def test_assertion_count_flags():\n"
    "    def assertion_count():\n"
    "        return 0\n"
    "    assertion_count()\n"
    "    added = 1\n"
)
_ASSERTCOUNT_NEW_LINE = next(i for i, s in enumerate(_ASSERTCOUNT_NEW.splitlines()) if s.startswith("def test_assertion_count_flags")) + 1
_SWAPPAIR_BASE = (
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def noop():\n"
    "    pass\n\n"
    "def test_swapped_calls_verify():\n"
    "    left, right = verify, noop\n"
    "    left, right = right, left\n"
    "    right()\n"
)
_SWAPPAIR_APP = _SWAPPAIR_BASE.replace("def test_swapped_calls_verify():\n", "def test_swapped_calls_verify():  # header re-added\n").replace("    right()\n", "    right()\n    added = 1\n")
_SWAPPAIR_NEW = (
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def noop():\n"
    "    pass\n\n"
    "def test_swapped_calls_noop():\n"
    "    left, right = verify, noop\n"
    "    left, right = right, left\n"
    "    left()\n"
)
_SWAPPAIR_NEW_LINE = next(i for i, s in enumerate(_SWAPPAIR_NEW.splitlines()) if s.startswith("def test_swapped_calls_noop")) + 1
_NESTEDRHS_BASE = (
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def test_modified():\n"
    "    check = verify\n"
    "    check = bool(check())\n"
)
_NESTEDRHS_APP = _NESTEDRHS_BASE.replace("def test_modified():\n", "def test_modified():  # header re-added\n").replace("    check = bool(check())\n", "    check = bool(check())\n    added = 1\n")
_NESTEDRHS_NEW = (
    "def verify():\n"
    "    assert 1 == 1\n\n"
    "def noop():\n"
    "    pass\n\n"
    "def test_new_nested_rhs():\n"
    "    check = noop\n"
    "    check, result = verify, bool(check())\n"
)
_NESTEDRHS_NEW_LINE = next(i for i, s in enumerate(_NESTEDRHS_NEW.splitlines()) if s.startswith("def test_new_nested_rhs")) + 1
_LAMBDADEF_NEW = (
    "def test_lambda_def_not_called():\n"
    "    def verify():\n"
    "        assert 1 == 1\n"
    "    check = lambda: verify()\n"
    "    added = 1\n"
)
_LAMBDADEF_NEW_LINE = next(i for i, s in enumerate(_LAMBDADEF_NEW.splitlines()) if s.startswith("def test_lambda_def_not_called")) + 1
_IIFE_NEW = (
    "def test_iife_lambda_executes():\n"
    "    def verify():\n"
    "        assert 1 == 1\n"
    "    result = (lambda: verify())()\n"
    "    added = 1\n"
)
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
    "local-rebind-after-call": (_LOCAL_REBIND_TASK, []),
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
    "calls-check-before-rebind-keeps-evidence": (_BEFORE_BIND_BASE, _BEFORE_BIND_APP, None, []),
    "calls-check-before-def-is-unbound": (None, None, _BEFORE_BIND_NEW, [("tests/test_new.py", _BEFORE_BIND_NEW_LINE)]),
    "lambda-rhs-call-carries-evidence": (_LAMBDA_BASE, _LAMBDA_APP, None, []),
    "lambda-rhs-overwrite-kills-evidence": (None, None, _LAMBDA_NEW, [("tests/test_new.py", _LAMBDA_NEW_LINE)]),
    "lambda-rebind-between-calls-stays-registered": (None, None, _LAMBDA_REBIND_NEW, [("tests/test_new.py", _LAMBDA_REBIND_NEW_LINE)]),
    "lambda-evidence-survives-later-overwrite": (_LAMBDA_REBIND_BASE, _LAMBDA_REBIND_APP, None, []),
    "annassign-updates-binding": (_ANNASSIGN_BASE, _ANNASSIGN_APP, None, []),
    "annassign-overwrite-discards-evidence": (None, None, _ANNASSIGN_NEW, [("tests/test_new.py", _ANNASSIGN_NEW_LINE)]),
    "self-attribute-helper-evidence": (_SELF_METHOD_BASE, _SELF_METHOD_APP, None, []),
    "assignment-rhs-baseline-and-uninvoked-lambda": (
        _TRACKED_SELF_RHS_BASE,
        _TRACKED_SELF_RHS_APP,
        None,
        [("tests/test_app.py", _TRACKED_SELF_RHS_NEW_LINE)],
    ),
    "self-attribute-noop-new-flagged": (None, None, _SELF_METHOD_NEW, [("tests/test_new.py", _SELF_METHOD_NEW_LINE)]),
    "attribute-arbitrary-object-uncredited": (None, None, _ARBITRARY_OBJ_NEW, [("tests/test_new.py", _ARBITRARY_OBJ_NEW_LINE)]),
    "bare-local-does-not-shadow-self-attr": (_BARE_LOCAL_SELF_BASE, _BARE_LOCAL_SELF_APP, None, []),
    "arbitrary-receiver-no-class-credit": (None, None, _WORKER_CREDIT_NEW, [("tests/test_new.py", _WORKER_CREDIT_NEW_LINE)]),
    "lambda-closure-reads-at-call": (_CLOSURE_BASE, _CLOSURE_APP, None, []),
    "lambda-closure-reverse-flagged": (None, None, _CLOSURE_REVERSE_NEW, [("tests/test_new.py", _CLOSURE_REVERSE_NEW_LINE)]),
    "assigned-lambda-call-keeps-call-site": (_ASSIGNED_LAMBDA_BASE, _ASSIGNED_LAMBDA_APP, None, []),
    "assigned-lambda-new-test-flagged": (None, None, _ASSIGNED_LAMBDA_NEW, [("tests/test_new.py", _ASSIGNED_LAMBDA_NEW_LINE)]),
    "asserting-lambda-call-is-evidence": (_PROBE_BASE, _PROBE_APP, None, []),
    "assigned-call-rebound-capture-flagged": (None, None, _PROBE_NEW, [("tests/test_new.py", _PROBE_NEW_LINE)]),
    "module-lambda-assertion-is-evidence": (_MODLAMBDA_BASE, _MODLAMBDA_APP, None, []),
    "unpacking-overwrite-kills-stale-evidence": (None, None, _UNPACK_NEW, [("tests/test_new.py", _UNPACK_NEW_LINE)]),
    "starred-unpack-invalidates-binding": (None, None, _STARRED_NEW, [("tests/test_new.py", _STARRED_NEW_LINE)]),
    "unpack-swap-is-simultaneous": (None, None, _SWAP_NEW, []),
    "assertion-count-prefix-not-credited": (None, None, _ASSERTCOUNT_NEW, [("tests/test_new.py", _ASSERTCOUNT_NEW_LINE)]),
    "swap-pair-existing-keeps-evidence": (_SWAPPAIR_BASE, _SWAPPAIR_APP, None, []),
    "swap-pair-new-noop-flagged": (None, None, _SWAPPAIR_NEW, [("tests/test_new.py", _SWAPPAIR_NEW_LINE)]),
    "nested-rhs-call-pre-write-evidence": (_NESTEDRHS_BASE, _NESTEDRHS_APP, None, []),
    "nested-rhs-unpack-new-flagged": (None, None, _NESTEDRHS_NEW, [("tests/test_new.py", _NESTEDRHS_NEW_LINE)]),
    "lambda-def-no-invocation-flagged": (None, None, _LAMBDADEF_NEW, [("tests/test_new.py", _LAMBDADEF_NEW_LINE)]),
    "iife-lambda-executes-eagerly": (None, None, _IIFE_NEW, []),
    "def-rebind-beats-original": (_REBIND_BASE, _REBIND_BASE.replace("def test_existing():\n    exercise()\n", "def test_existing():  # header re-added\n    exercise()\n    added = 1\n"), None, []),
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


def test_lambda_call_resolution_growth(monkeypatch):
    """Lambda resolution must not rescan the body per call site.

    The reviewer's instrumentation grows the callable body and the call-site
    count together: a per-call AST rescan is quadratic there, and appending
    every resolved edge instance per call makes the callers walk quadratic
    too. Growing both 4x must grow traversal and edge appends ~4x, not ~16x.
    """
    import ast as ast_mod

    counts = {"n": 0}
    original = ast_mod.iter_child_nodes

    def counting_iter(node):
        counts["n"] += 1
        return original(node)

    monkeypatch.setattr(ast_mod, "iter_child_nodes", counting_iter)

    def source(n):
        defs = "".join(f"def f{i}():\n    assert True\n\n" for i in range(n))
        inner = ", ".join(f"f{i}()" for i in range(n))
        calls = "\n".join("    check()" for _ in range(n))
        return (
            defs
            + "def test_scaled():\n"
            + f"    check = lambda: ({inner})\n"
            + f"{calls}\n"
            + "    added = 1\n"
        )

    small_stats = {}
    _python_test_statuses(source(25), small_stats)
    small = counts["n"]
    counts["n"] = 0
    big_stats = {}
    big_source = source(100)
    test_line = next(
        i
        for i, s in enumerate(big_source.splitlines(), 1)
        if s.startswith("def test_scaled")
    )
    statuses = _python_test_statuses(big_source, big_stats)
    big = counts["n"]

    assert statuses[test_line] is True
    assert small_stats["lambda_body_visits"] <= 4 * 25 + 40
    assert big_stats["lambda_body_visits"] <= 4 * 100 + 40
    assert small_stats["edge_attempts"] <= 4 * 25 + 40
    assert big_stats["edge_attempts"] <= 4 * 100 + 40
    assert big <= 5 * small + 500, (
        f"lambda resolution must stay ~linear: 25 calls={small}, 100 calls={big}"
    )


def test_lambda_interleaved_writes_stay_bounded(monkeypatch):
    """Unrelated local writes between lambda calls must not re-merge edges.

    Each interleaved assignment bumps the write watermark, forcing one
    validation of the lambda's dependency vector; the vector is unchanged,
    so edge-insertion attempts stay flat across writes while dependency
    compares grow only linearly with body size x write count.
    """
    import ast as ast_mod

    counts = {"n": 0}
    original = ast_mod.iter_child_nodes

    def counting_iter(node):
        counts["n"] += 1
        return original(node)

    monkeypatch.setattr(ast_mod, "iter_child_nodes", counting_iter)

    def source(n):
        defs = "".join(f"def f{i}():\n    assert True\n\n" for i in range(n))
        inner = ", ".join(f"f{i}()" for i in range(n))
        pattern = "".join(f"    check()\n    pad{i} = {i}\n" for i in range(n))
        return (
            defs
            + "def test_scaled():\n"
            + f"    check = lambda: ({inner})\n"
            + pattern
            + "    added = 1\n"
        )

    small_stats = {}
    _python_test_statuses(source(25), small_stats)
    small = counts["n"]
    counts["n"] = 0
    big_stats = {}
    big_source = source(100)
    test_line = next(
        i
        for i, s in enumerate(big_source.splitlines(), 1)
        if s.startswith("def test_scaled")
    )
    statuses = _python_test_statuses(big_source, big_stats)
    big = counts["n"]

    assert statuses[test_line] is True
    assert small_stats["edge_attempts"] <= 4 * 25 + 40
    assert big_stats["edge_attempts"] <= 4 * 100 + 40
    # The pad writes are unwatched names: the dependency index must not
    # invalidate the lambda for any of them.
    assert small_stats.get("lambda_invalidations", 0) == 0
    assert big_stats.get("lambda_invalidations", 0) == 0
    assert big <= 5 * small + 500, (
        f"interleaved writes must stay ~linear: 25={small}, 100={big}"
    )


def test_lambda_equivalent_watched_writes_stay_bounded():
    def source(n):
        writes_and_calls = "".join("    check()\n    f = noop\n" for _ in range(n))
        return (
            "def noop():\n"
            "    pass\n\n"
            "def test_scaled():\n"
            "    f = noop\n"
            "    check = lambda: f()\n" + writes_and_calls
        )

    small_stats = {}
    _python_test_statuses(source(10), small_stats)
    big_stats = {}
    _python_test_statuses(source(100), big_stats)

    assert small_stats["edge_attempts"] == big_stats["edge_attempts"] == 1
    assert (
        small_stats.get("lambda_invalidations", 0)
        == big_stats.get("lambda_invalidations", 0)
        == 0
    )
    assert big_stats["lambda_cache_hits"] == 99
    assert big_stats["lambda_body_visits"] == small_stats["lambda_body_visits"]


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


def test_slop_gate_untested_production_diff(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    # Docs-only change (>20 lines) does NOT trigger untested_production_diff
    (repo / "README.md").write_text(
        "\n".join(f"Doc line {i}" for i in range(30)) + "\n"
    )
    passed_docs, _, _ = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed_docs is True

    # >20 net lines of production Python code with 0 test lines triggers untested_production_diff
    (repo / "service.py").write_text(
        "\n".join(f"def fn_{i}(): return {i}" for i in range(25)) + "\n"
    )
    passed_prod, msg_prod, _ = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed_prod is False
    assert "[untested_production_diff]" in msg_prod

    # Explicit task metadata skip_untested_check=True bypasses the check
    passed_skip, _, _ = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True
    )
    assert passed_skip is True

    # Adding a test with an assertion satisfies the check
    (repo / "tests" / "test_service.py").write_text(
        "from service import fn_0\n\ndef test_fn_0():\n    assert fn_0() == 0\n"
    )
    passed_tested, _, _ = run_deterministic_slop_gate(repo, target_branch="main")
    assert passed_tested is True


def test_scorecard_surfaces_warnings_and_truncation(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text(
        "def greet():\n"
        "    try:\n"
        "        return 'hi'  # noqa\n"
        "    except ValueError:\n"
        "        pass\n"
    )
    (repo / "package.json").write_text('{"name": "demo"}\n')
    # Delete >10 lines of existing tests
    (repo / "tests" / "test_app.py").write_text("def test_greet():\n    assert True\n")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: noisy change"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )
    assert "package.json" in report.dependency_files_touched
    warning_rules = {w.rule for w in report.warnings}
    assert "suppressor_added" in warning_rules
    assert "empty_except" in warning_rules
    assert "net_test_deletion" in warning_rules

    scorecard = build_diff_hygiene_scorecard(
        repo, target_branch="main", is_diff_truncated=True
    )
    assert "Diff Hygiene Scorecard" in scorecard
    assert "Dependency Manifests Modified" in scorecard
    assert "`package.json`" in scorecard
    assert "Truncated Preview" in scorecard
    assert "suppressor_added" in scorecard
    assert "empty_except" in scorecard
    assert "net_test_deletion" in scorecard

    # Verify digest_reviewer_git_context integrates the scorecard
    ctx = digest_reviewer_git_context(repo, target_branch="main")
    assert "Diff Hygiene Scorecard" in ctx
    assert "Dependency Manifests Modified" in ctx


def test_record_rejection_memory_and_reject_task_loop(initialized_db: Path):
    """Human spec rejection automatically records a deduplicated rejected_path memory."""
    import time

    from dashboard.models import TaskRejectRequest
    from dashboard.plugin_api import get_db_conn, record_rejection_memory, reject_task

    now = int(time.time())
    task_id = "zf-reject-mem-1"
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at) VALUES ('slop-board', 'Slop Board', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, priority, created_at, updated_at) "
            "VALUES (?, 'slop-board', 'Add caching layer', 'triage', 'human', 'P1', ?, ?)",
            (task_id, now, now),
        )
        conn.commit()

    # Plain natural-language rejection feedback should auto-record as rejected_path
    reject_task(
        task_id,
        TaskRejectRequest(
            feedback="Do not add a custom Redis wrapper; reuse the existing SQLite cache.",
            actor="alice",
        ),
    )

    with get_db_conn() as conn:
        rows = conn.execute(
            "SELECT category, content, tags, author FROM board_memories WHERE board_slug = 'slop-board'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["category"] == "rejected_path"
        assert "Add caching layer" in rows[0]["content"]
        assert "reuse the existing SQLite cache" in rows[0]["content"]
        assert "human-rejection" in rows[0]["tags"]
        assert rows[0]["author"] == "alice"

        # Duplicate feedback is deduplicated
        dup = record_rejection_memory(
            conn,
            board_slug="slop-board",
            feedback="Do not add a custom Redis wrapper; reuse the existing SQLite cache.",
            task_id=task_id,
            task_title="Add caching layer",
            author="alice",
        )
        assert dup == []

        # Trivial short feedback (<10 chars) is ignored
        trivial = record_rejection_memory(
            conn,
            board_slug="slop-board",
            feedback="no",
            task_id=task_id,
            task_title="Add caching layer",
            author="alice",
        )
        assert trivial == []
