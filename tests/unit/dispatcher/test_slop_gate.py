"""Unit tests for dispatcher/slop_gate.py: deterministic anti-slop gate and Diff Hygiene Scorecard."""

import subprocess
from pathlib import Path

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


def _init_repo(
    tmp_path: Path,
    base_test_source: str | None = None,
    base_js_source: str | None = None,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=str(repo), check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True
    )
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        base_test_source
        if base_test_source is not None
        else "def test_greet():\n"
        + "".join(f"    assert {i} == {i}\n" for i in range(12))
    )
    if base_js_source is not None:
        (repo / "tests" / "ui.test.js").write_text(base_js_source)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "task/slop-test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    return repo


def _commit_changes(repo: Path, message: str) -> None:
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def assert_test_findings_in_both_modes(
    repo: Path, expected: list[tuple[str, int]], message: str
) -> None:
    for include_working_tree in (True, False):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=include_working_tree
        )
        assert [
            (finding.file, finding.line)
            for finding in report.errors
            if finding.rule == "assertion_free_test"
        ] == expected
        if include_working_tree:
            _commit_changes(repo, message)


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


def test_modified_existing_test_with_unchanged_assertions_is_not_assertion_free(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text().replace(
            "def test_greet():\n",
            "def test_greet(value=1):\n    result = value\n",
            1,
        )
    )

    assert_test_findings_in_both_modes(repo, [], "modify existing test")


def test_modified_existing_test_with_multiline_signature_is_not_assertion_free(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text().replace(
            "def test_greet():\n",
            "def test_greet(\nvalue: int = 1,\n):\n    result = value\n",
            1,
        )
    )

    assert_test_findings_in_both_modes(repo, [], "modify test with multiline signature")


def test_new_test_without_assertions_is_assertion_free(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_no_assert():\n    result = 1 + 1\n"
    )

    assert_test_findings_in_both_modes(
        repo, [("tests/test_new.py", 1)], "add assertion-free test"
    )


def test_new_test_with_assertions_is_not_assertion_free(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_with_assert():\n    assert 1 + 1 == 2\n"
    )

    assert_test_findings_in_both_modes(repo, [], "add test with assertion")


def test_assertion_in_unused_nested_helper_does_not_satisfy_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_helper_is_never_called():\n"
        "    def unused_helper():\n"
        "        assert False\n"
        "    len(())\n\n"
        "def test_directly_called_helper():\n"
        "    def check_result():\n"
        "        assert True\n"
        "    check_result()\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 1)],
        "do not count assertions in an unused nested helper",
    )


def test_called_noop_does_not_credit_unused_assertion_helper(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def test_greet():\n"
            "    def exercise():\n"
            "        pass\n"
            "    def verify():\n"
            "        assert False\n"
            "    exercise()\n"
        ),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(value=1):\n"
        "    result = value\n"
        "    def exercise():\n"
        "        pass\n"
        "    def verify():\n"
        "        assert False\n"
        "    exercise()\n"
    )
    (repo / "tests" / "test_new.py").write_text(
        "def test_new_called_noop_with_unused_assertion():\n"
        "    def exercise():\n"
        "        pass\n"
        "    def verify():\n"
        "        assert False\n"
        "    exercise()\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_app.py", 1), ("tests/test_new.py", 1)],
        "do not credit an unused assertion helper for a called no-op",
    )


def test_assert_in_print_string_is_not_assertion_evidence(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=("def test_greet():\n    print('assert')\n"),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(value=1):\n    result = value\n    print('assert')\n"
    )

    assert_test_findings_in_both_modes(
        repo, [("tests/test_app.py", 1)], "ignore assert text in call arguments"
    )


def test_modified_test_unrelated_call_does_not_reach_unused_helper(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def test_greet():\n"
            "    def unused_helper():\n"
            "        assert False\n"
            "    value = 1\n"
        ),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(value=1):\n"
        "    def unused_helper():\n"
        "        assert False\n"
        "    len(())\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_app.py", 1)],
        "do not count unrelated calls in a modified test",
    )


def test_directly_called_local_assertion_helper_satisfies_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_calls_helper():\n"
        "    def check_result(value):\n"
        "        assert value == 2\n"
        "    check_result(1 + 1)\n\n"
        "def test_unused_helper():\n"
        "    def unused_helper():\n"
        "        assert False\n"
        "    value = 1\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 6)],
        "count only a directly called local assertion helper",
    )


def test_module_level_alias_call_satisfies_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def verify():\n"
        "    assert True\n\n"
        "alias = verify\n\n"
        "def test_x():\n"
        "    alias()\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [],
        "not flag a test calling a module-level alias to an asserting helper",
    )


def test_tracked_alias_reassignment_preserves_base_assertion(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def verify():\n"
            "    assert 1 == 1\n\n"
            "def noop():\n"
            "    pass\n\n"
            "def test_modified():\n"
            "    run_check = verify\n"
            "    run_check()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "def verify():\n"
        "    assert 1 == 1\n\n"
        "def noop():\n"
        "    pass\n\n"
        "def test_modified():\n"
        "    run_check = verify\n"
        "    run_check()\n"
        "    run_check = noop\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [],
        "not flag a tracked test whose call precedes a no-op alias reassignment",
    )


def test_bare_assert_helper_satisfies_new_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def assert_equal(a, b):\n"
        "    assert a == b\n\n"
        "def test_new():\n"
        "    assert_equal(1 + 1, 2)\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [],
        "not flag a new test exercising a bare assert_* helper",
    )


def test_repeated_helper_visits_stay_bounded(tmp_path: Path):
    lines = ["def h0():", "    pass"]
    for i in range(1, 41):
        lines.append(f"def h{i}():")
        lines.append(f"    h{i - 1}()")
        lines.append(f"    h{i - 1}()")
    lines.append("")
    lines.append("def test_deep():")
    lines.append("    h40()")
    source = "\n".join(lines) + "\n"
    test_line = source.splitlines().index("def test_deep():") + 1

    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(source)

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", test_line)],
        "flag an assertion-free test reached through a repeated helper chain",
    )

    stats: dict[str, int] = {}
    statuses = _python_test_statuses(source, stats)
    assert statuses[test_line] is False
    assert stats["scope_evaluations"] <= 43, "helper walk must evaluate each scope once"


def test_negative_cycle_stays_linear(tmp_path: Path):
    lines = ["def h0():", "    h0()"]
    for i in range(1, 31):
        lines.append(f"def h{i}():")
        lines.append(f"    h{i - 1}()")
        lines.append(f"    h{i - 1}()")
    lines.append("")
    lines.append("def test_deep():")
    lines.append("    h30()")
    source = "\n".join(lines) + "\n"
    test_line = source.splitlines().index("def test_deep():") + 1

    stats: dict[str, int] = {}
    statuses = _python_test_statuses(source, stats)
    assert statuses[test_line] is False
    assert stats["scope_evaluations"] <= 35, "negative cycles must not re-expand"


def test_recursive_cycle_negative_not_reused(tmp_path: Path):
    source = (
        "def a():\n"
        "    b()\n"
        "    assert 1 == 1\n\n"
        "def b():\n"
        "    a()\n\n"
        "def test_first():\n"
        "    a()\n\n"
        "def test_second():\n"
        "    b()\n"
    )

    stats: dict[str, int] = {}
    statuses = _python_test_statuses(source, stats)
    assert statuses[8] is True
    assert statuses[11] is True, "cycle-suppressed negative must not leak across tests"
    assert stats["scope_evaluations"] <= 10


def test_multiline_mock_assertion_is_recognized_from_call_expression(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "from unittest.mock import Mock\n\n"
        "def test_multiline_mock_assertion():\n"
        "    spy = Mock()\n"
        "    spy()\n"
        "    (\n"
        "        spy\n"
        "    ).assert_called_once()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "recognize assertion APIs spanning multiple lines"
    )


def test_helper_assertion_uses_its_definition_scope(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_scoped_helper():\n"
        "    def verify():\n"
        "        assert True\n"
        "    def exercise():\n"
        "        verify()\n"
        "    def wrapper():\n"
        "        def verify():\n"
        "            pass\n"
        "        exercise()\n"
        "    wrapper()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "resolve a called helper in its lexical definition scope"
    )


def test_new_test_with_aliased_assertion_helper_satisfies_gate(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_calls_alias():\n"
        "    def verify(value):\n"
        "        assert value == 2\n"
        "    run_check = verify\n"
        "    run_check(1 + 1)\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "accept an assertion helper called through an alias"
    )


def test_modified_test_with_aliased_unchanged_helper_assertion_is_accepted(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def test_greet():\n"
            "    def verify(value):\n"
            "        assert value == 'hi'\n"
            "    run_check = verify\n"
            "    run_check('hi')\n"
        ),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(value='hi'):\n"
        "    result = value\n"
        "    def verify(value):\n"
        "        assert value == 'hi'\n"
        "    run_check = verify\n"
        "    run_check(value)\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "preserve an unchanged assertion reached through an alias"
    )


def test_assertion_in_unreachable_helper_chain_does_not_satisfy_test(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_unreachable_check():\n"
        "    def verify():\n"
        "        assert False\n"
        "    def unused_helper():\n"
        "        verify()\n"
        "    result = 1\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 1)],
        "do not count assertion helpers unreachable from the test",
    )


def test_test_signature_in_string_sample_is_not_an_ast_test(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=('SOURCE = """def test_sample():\n    value = 1\n"""\n'),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text().replace(
            "def test_sample():", "def test_sample(value=1):", 1
        )
    )

    assert_test_findings_in_both_modes(
        repo, [], "ignore test-looking source embedded in a string"
    )


def test_called_nested_local_assertion_helper_satisfies_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_nested_helper():\n"
        "    def exercise():\n"
        "        def verify():\n"
        "            assert 1 + 1 == 2\n"
        "        verify()\n"
        "    exercise()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "count assertion in a called nested local helper"
    )


def test_called_nested_helper_chain_satisfies_new_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_nested_helper():\n"
        "    def exercise():\n"
        "        def run_check():\n"
        "            def verify():\n"
        "                assert 1 + 1 == 2\n"
        "            verify()\n"
        "        run_check()\n"
        "    exercise()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "count assertion through called helpers nested in a helper"
    )


def test_two_hop_called_local_assertion_helper_satisfies_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_calls_exercise_case():\n"
        "    def exercise_case():\n"
        "        check_result()\n"
        "    def check_result():\n"
        "        assert 1 + 1 == 2\n"
        "    exercise_case()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "count assertion in a directly called two-hop local helper"
    )


def test_three_hop_called_local_assertion_helper_satisfies_new_test(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_calls_exercise_case():\n"
        "    def arrange():\n"
        "        exercise_case()\n"
        "    def exercise_case():\n"
        "        check_result()\n"
        "    def check_result():\n"
        "        assert 1 + 1 == 2\n"
        "    arrange()\n\n"
        "def test_unused_helper_does_not_count():\n"
        "    def unused_helper():\n"
        "        assert False\n"
        "    value = 1\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 10)],
        "follow only locally called helper chains of a new test",
    )


def test_modified_test_can_keep_assertion_in_called_local_helper(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def test_greet():\n"
            "    def check_result(value):\n"
            "        assert value == 'hi'\n"
            "    check_result('hi')\n"
        ),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(\n"
        "    value: str = 'hi',\n"
        "):\n"
        "    def check_result(value):\n"
        "        assert value == 'hi'\n"
        "    check_result(value)\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "modify test signature and call but retain helper assertion"
    )


def test_modified_test_with_unchanged_nested_helper_assertion(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=(
            "def test_greet():\n"
            "    def exercise():\n"
            "        def run_check():\n"
            "            def verify():\n"
            "                assert True\n"
            "            verify()\n"
            "        run_check()\n"
            "    exercise()\n"
        ),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_greet(\n"
        "    value: str = 'hi',\n"
        "):\n"
        "    result = value\n"
        "    def exercise():\n"
        "        def run_check():\n"
        "            def verify():\n"
        "                assert True\n"
        "            verify()\n"
        "        run_check()\n"
        "    exercise()\n"
    )

    assert_test_findings_in_both_modes(
        repo, [], "changed test signature with unchanged nested helper assertion"
    )


def test_new_same_name_test_in_another_class_is_detected(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text()
        + "\nclass TestAdded:\n"
        + "    def test_greet(self):\n"
        + "        result = 'no assertion'\n"
    )
    expected_line = len(test_file.read_text().splitlines()) - 1

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_app.py", expected_line)],
        "add same-name test in another class",
    )


def test_new_same_name_test_does_not_inherit_unchanged_definition(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_test_source=("if False:\n    def test_case():\n        assert True\n"),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "if True:\n    def test_case():\n        result = 1\n\n" + test_file.read_text()
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_app.py", 2)],
        "add same-name test before unchanged definition in same scope",
    )


def test_multiline_javascript_template_title_is_detected(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "ui.test.js"
    test_file.write_text('test("existing test", () => { expect(true).toBe(true); });\n')
    _commit_changes(repo, "add existing javascript test")

    test_file.write_text(
        test_file.read_text()
        + "test(`a multiline\n"
        + "   template title`,\n"
        + "  () => {\n"
        + "    const element = document.createElement('div');\n"
        + "  },\n"
        + ");\n"
    )
    expected_line = 2

    assert_test_findings_in_both_modes(
        repo, [("tests/ui.test.js", expected_line)], "add test with multiline title"
    )


def test_committed_analysis_reads_test_source_from_head(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_text("def test_no_assert():\n    result = 1 + 1\n")
    _commit_changes(repo, "add assertion-free test")

    test_file.write_text(test_file.read_text() + "    assert result == 2\n")
    dirty_report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    assert not [
        finding
        for finding in dirty_report.errors
        if finding.rule == "assertion_free_test"
    ]

    committed_report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )
    assert [
        (finding.file, finding.line)
        for finding in committed_report.errors
        if finding.rule == "assertion_free_test"
    ] == [("tests/test_new.py", 1)]


def test_untracked_test_with_invalid_utf8_fails_inspection(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_invalid.py").write_bytes(
        b'def test_invalid():\n    value = "bad" \xff\n'
    )
    (repo / "tests" / "test_latin.py").write_bytes(
        b"# coding: latin-1\n# caf\xe9\n\ndef test_latin_source():\n"
        b"    assert 'caf\xe9' == 'caf\xe9'\n"
    )
    (repo / "notes.txt").write_bytes(b"unrelated non-UTF-8 note: \xff")
    (repo / "legacy.py").write_bytes(b"# coding: latin-1\n# caf\xe9\nbreakpoint()\n")
    (repo / "bom.py").write_bytes(
        b"\xef\xbb\xbf# coding: utf-8\n# valid BOM source\nbreakpoint()\n"
    )

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    assert [
        (finding.rule, finding.file)
        for finding in report.errors
        if finding.rule == "diff_inspection_failed"
    ] == [("diff_inspection_failed", "tests/test_invalid.py")]
    assert [
        (finding.rule, finding.file, finding.line)
        for finding in report.errors
        if finding.rule == "debug_leftover"
    ] == [
        ("debug_leftover", "bom.py", 3),
        ("debug_leftover", "legacy.py", 3),
    ]
    assert report.prod_code_lines_added == 6


def test_tracked_body_only_invalid_test_source_fails_in_both_modes(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        base_js_source=('test("baseline", () => {\n  expect(true).toBe(true);\n});\n'),
    )
    python_test = repo / "tests" / "test_app.py"
    python_test.write_bytes(python_test.read_bytes() + b"    # malformed \xff\n")
    javascript_test = repo / "tests" / "ui.test.js"
    javascript_test.write_bytes(
        javascript_test.read_bytes().replace(b"});\n", b"  // malformed \xff\n});\n")
    )

    for include_working_tree in (True, False):
        report = analyze_workspace_diff(
            repo,
            target_branch="main",
            include_working_tree=include_working_tree,
        )
        assert sorted(
            finding.file
            for finding in report.errors
            if finding.rule == "diff_inspection_failed"
        ) == ["tests/test_app.py", "tests/ui.test.js"]
        if include_working_tree:
            _commit_changes(repo, "add malformed bytes to existing test bodies")


def test_python_test_body_edit_does_not_parse_full_post_image(
    tmp_path: Path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(test_file.read_text() + "    result = 'updated'\n")

    def unexpected_parse(_lines):
        raise AssertionError("test body-only edit should not trigger AST parsing")

    monkeypatch.setattr(slop_gate, "_python_test_statuses", unexpected_parse)
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    assert not [
        finding
        for finding in report.errors
        if finding.rule in {"assertion_free_test", "diff_inspection_failed"}
    ]


def test_untracked_python_test_source_is_reused_for_assertion_inspection(
    tmp_path: Path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_text("def test_new():\n    assert True\n")
    original_read_bytes = Path.read_bytes
    reads: list[Path] = []

    def count_reads(path: Path) -> bytes:
        if path == test_file:
            reads.append(path)
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", count_reads)
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )

    assert reads == [test_file]
    assert not [
        finding
        for finding in report.errors
        if finding.rule in {"assertion_free_test", "diff_inspection_failed"}
    ]


def test_tracked_invalid_production_source_fails_in_both_modes(tmp_path: Path):
    repo = _init_repo(tmp_path)
    app_file = repo / "app.py"
    app_file.write_bytes(app_file.read_bytes() + b"# malformed \xff\n")

    for include_working_tree in (True, False):
        report = analyze_workspace_diff(
            repo,
            target_branch="main",
            include_working_tree=include_working_tree,
        )
        assert [
            (finding.rule, finding.file)
            for finding in report.errors
            if finding.rule == "diff_inspection_failed"
        ] == [("diff_inspection_failed", "app.py")]
        if include_working_tree:
            _commit_changes(repo, "add invalid byte to production source")


def test_new_test_with_invalid_syntax_fails_inspection_in_both_modes(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_invalid.py").write_text(
        "def test_no_assert():\n    result = 1\ndef unfinished(:\n"
    )

    for include_working_tree in (True, False):
        report = analyze_workspace_diff(
            repo,
            target_branch="main",
            include_working_tree=include_working_tree,
        )
        assert [
            (finding.rule, finding.file)
            for finding in report.errors
            if finding.rule == "diff_inspection_failed"
        ] == [("diff_inspection_failed", "tests/test_invalid.py")]
        if include_working_tree:
            _commit_changes(repo, "add syntactically invalid test source")


def test_latin1_test_source_is_supported_when_untracked_and_committed(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_latin.py"
    test_file.write_bytes(
        b"# coding: latin-1\n# caf\xe9\n\ndef test_latin_source():\n"
        b"    assert 'caf\xe9' == 'caf\xe9'\n"
    )

    working_report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    assert not [
        finding
        for finding in working_report.errors
        if finding.rule in {"diff_inspection_failed", "assertion_free_test"}
    ]

    _commit_changes(repo, "add Latin-1 test source")
    committed_report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )
    assert not [
        finding
        for finding in committed_report.errors
        if finding.file == "tests/test_latin.py"
    ]


def test_python_bom_and_assert_string_do_not_hide_assertion_free_tests(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_bytes(
        (
            "\ufeffdef test_bom_without_assert():\n"
            "    value = 1\n\n"
            "def test_label_assert(label='assert'):\n"
            "    value = 1\n\n"
            "def test_playwright_expect(page):\n"
            "    expect(page.get_by_text('Ready')).to_be_visible()\n"
        ).encode("utf-8")
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 1), ("tests/test_new.py", 4)],
        "add bom test with assertion-like label",
    )


def test_python_serialization_call_is_not_an_assertion_but_playwright_expect_is(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(
        "def test_serialization_only(value):\n"
        "    value.to_json()\n"
        "    value.assertion_count()\n\n"
        "def test_predicate_only():\n"
        "    should()\n\n"
        "def test_playwright_expect(page):\n"
        "    expect(page.get_by_text('Ready')).to_be_visible()\n"
    )

    assert_test_findings_in_both_modes(
        repo,
        [("tests/test_new.py", 1), ("tests/test_new.py", 5)],
        "distinguish serialization calls from Playwright expectations",
    )


def test_unicode_separator_does_not_change_git_line_numbers(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text()
        + "# U+2028 is not a Git line break: \u2028 keep this on one line\n"
        + "def test_no_assert():\n"
        + "    result = 1 + 1\n"
    )
    expected_line = test_file.read_text().split("\n").index("def test_no_assert():") + 1

    assert_test_findings_in_both_modes(
        repo, [("tests/test_app.py", expected_line)], "add test after unicode separator"
    )


def test_assertion_free_finding_uses_post_image_line_with_context(
    tmp_path: Path, monkeypatch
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
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    findings = [
        finding for finding in report.errors if finding.rule == "assertion_free_test"
    ]
    assert [(finding.file, finding.line) for finding in findings] == [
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
