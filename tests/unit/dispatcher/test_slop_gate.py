"""Unit tests for dispatcher/slop_gate.py: deterministic anti-slop gate and Diff Hygiene Scorecard."""

import ast
import sqlite3
import subprocess
from pathlib import Path

import pytest

from dispatcher.context_builder import digest_reviewer_git_context
from dispatcher.slop_gate import (
    DEFAULT_MAX_DIFF_LINES,
    _paired_python_test_lines,
    _python_function_has_assertion,
    _python_test_definitions,
    analyze_workspace_diff,
    build_diff_hygiene_scorecard,
    extract_do_not_touch_patterns,
    is_dependency_file,
    is_test_file,
    resolve_max_diff_lines,
    run_deterministic_slop_gate,
)


def _settings_db(tmp_path: Path, value: str | None) -> str:
    """Create a minimal kanban DB whose settings table holds one diff-budget row."""
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE settings ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL)"
        )
        if value is not None:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES"
                " ('max_diff_lines', ?, 0)",
                (value,),
            )
        conn.commit()
    finally:
        conn.close()
    return str(db)


def _commit_all(repo: Path) -> None:
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feature"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _init_repo(
    tmp_path: Path,
    test_source: str | None = None,
    *,
    source_path: str = "tests/test_app.py",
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
    (repo / source_path).write_text(
        test_source
        if test_source is not None
        else "def test_greet():\n"
        + "".join(f"    assert {i} == {i}\n" for i in range(12))
    )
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
        if "diff" in command and "-U0" in command:
            return subprocess.CompletedProcess(command, 1, b"", b"forced diff failure")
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
        repo,
        target_branch="main",
        skip_untested_check=True,
        db_path=str(tmp_path / "absent_settings.db"),
    )
    assert passed_default is False
    assert "[diff_budget_exceeded]" in msg_default


def test_diff_budget_setting_cap_respected(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ZEROFACTORY_MAX_DIFF_LINES", raising=False)
    repo = _init_repo(tmp_path)
    db = _settings_db(tmp_path, "2000")
    assert resolve_max_diff_lines(db) == (2000, "settings")
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(1200)) + "\n")
    _commit_all(repo)

    passed, _, code = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True, db_path=db
    )
    assert passed is True
    assert code == 0

    scorecard = build_diff_hygiene_scorecard(
        repo, target_branch="main", skip_untested_check=True, db_path=db
    )
    assert "2000" in scorecard
    assert "source: settings" in scorecard


def test_diff_budget_setting_exceeded_names_cap_and_source(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ZEROFACTORY_MAX_DIFF_LINES", raising=False)
    repo = _init_repo(tmp_path)
    db = _settings_db(tmp_path, "500")
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(600)) + "\n")

    passed, msg, code = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True, db_path=db
    )
    assert passed is False
    assert code == 1
    assert "[diff_budget_exceeded]" in msg
    assert "cap 500" in msg
    assert "source: settings" in msg


def test_diff_budget_env_var_overrides_setting(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path)
    db = _settings_db(tmp_path, "500")
    monkeypatch.setenv("ZEROFACTORY_MAX_DIFF_LINES", "30")
    assert resolve_max_diff_lines(db) == (30, "environment")
    (repo / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(40)) + "\n")
    _commit_all(repo)

    passed, msg, code = run_deterministic_slop_gate(
        repo, target_branch="main", skip_untested_check=True, db_path=db
    )
    assert passed is False
    assert code == 1
    assert "[diff_budget_exceeded]" in msg
    assert "cap 30" in msg
    assert "source: environment" in msg

    scorecard = build_diff_hygiene_scorecard(
        repo, target_branch="main", skip_untested_check=True, db_path=db
    )
    assert "net cap `30`" in scorecard
    assert "source: environment" in scorecard


def test_diff_budget_invalid_or_missing_setting_falls_back_to_default(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("ZEROFACTORY_MAX_DIFF_LINES", raising=False)
    big = "\n".join(f"x_{i} = {i}" for i in range(805)) + "\n"
    for subdir, value in (("missing", None), ("invalid", "abc")):
        base = tmp_path / subdir
        base.mkdir()
        repo = _init_repo(base)
        db = _settings_db(base, value)
        assert resolve_max_diff_lines(db) == (DEFAULT_MAX_DIFF_LINES, "default")
        (repo / "big.py").write_text(big)

        passed, msg, code = run_deterministic_slop_gate(
            repo, target_branch="main", skip_untested_check=True, db_path=db
        )
        assert passed is False, f"value={value!r}"
        assert code == 1, f"value={value!r}"
        assert "[diff_budget_exceeded]" in msg, f"value={value!r}"
        assert "cap 800" in msg, f"value={value!r}"
        assert "source: default" in msg, f"value={value!r}"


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


def _findings_both_modes(repo: Path) -> list[list[tuple[str, int]]]:
    results = []
    for working_tree in (True, False):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        findings = [
            (finding.file, finding.line)
            for finding in report.errors
            if finding.rule == "assertion_free_test"
        ]
        results.append(findings)
        if working_tree:
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(
                ["git", "commit", "-m", "exercise slop gate"],
                cwd=str(repo),
                check=True,
                capture_output=True,
            )
    return results


def test_modified_test_keeps_unchanged_assertions(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text().replace(
            "def test_greet():\n", "def test_greet(value=1):\n    result = value\n", 1
        )
    )
    assert _findings_both_modes(repo) == [[], []]


def test_guarded_modified_test_pairs_after_new_sibling_statement(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "FLAG = True\nif FLAG:\n    def test_case():\n        old_call()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "FLAG = True\n"
        "if FLAG:\n"
        "    setup()\n"
        "    def test_case(value=1):\n"
        "        new_call(value)\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_modified_test_pairs_with_backslash_continued_signature(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=("def test_case  \\\n    (value=0):\n    assert value >= 0\n"),
    )
    (repo / "tests" / "test_app.py").write_text(
        "def test_case \\\n    (value=0):\n    result = value\n    assert value >= 0\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_continued_test_header_is_dispatched_from_added_continuation(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source=("def \\\n    helper():\n    old_call()\n"),
    )
    (repo / "tests" / "test_app.py").write_text(
        "def \\\n    test_new():\n    result = value\n"
    )
    expected = [("tests/test_app.py", 1)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_modified_test_pairing_is_stable_with_suppressed_blank_context(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "\n\nclass TestGroup:\n    def test_case():\n        old_call()\n"
        ),
    )
    subprocess.run(
        ["git", "config", "diff.suppressBlankEmpty", "true"],
        cwd=str(repo),
        check=True,
    )
    (repo / "tests" / "test_app.py").write_text(
        "\n\nclass TestGroup:\n    def test_case(value=1):\n        result = value\n"
    )
    assert _findings_both_modes(repo) == [[], []]


@pytest.mark.parametrize("working_tree", [True, False])
def test_blank_context_settings_preserve_legacy_test_mapping(
    tmp_path: Path, working_tree
):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "class TestGroup:\n    def test_case(value=0):\n\n        result = value\n"
        ),
    )
    subprocess.run(
        ["git", "config", "diff.suppressBlankEmpty", "true"],
        cwd=str(repo),
        check=True,
    )
    subprocess.run(
        ["git", "config", "diff.interHunkContext", "1"],
        cwd=str(repo),
        check=True,
    )
    (repo / "tests" / "test_app.py").write_text(
        "class TestGroup:\n"
        "    def test_case(value=1):\n"
        "\n"
        "        other = value\n"
        "        result = value\n"
    )
    if not working_tree:
        subprocess.run(
            ["git", "commit", "-am", "edit a legacy test"], cwd=repo, check=True
        )

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=working_tree
    )

    assert (report.test_lines_added, report.test_lines_deleted) == (2, 1)
    assert report.errors == []


def test_replacement_mapping_uses_literal_filename_pathspec(tmp_path: Path):
    repo = _init_repo(tmp_path)
    subprocess.run(
        ["git", "checkout", "main"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / "tests" / "test_[x].py").write_text(
        "class TestBracket:\n    def test_case():\n        old_call()\n"
    )
    (repo / "tests" / "test_x.py").write_text(
        "class TestOther:\n    def test_existing():\n        assert True\n"
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "add filename fixtures"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "task/slop-test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "merge", "--ff-only", "main"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    (repo / "tests" / "test_[x].py").write_text(
        "class TestBracket:\n    def test_case(value=1):\n        result = value\n"
    )
    (repo / "tests" / "test_x.py").write_text(
        "# added prefix shifts this file's anchors\n"
        "class TestOther:\n"
        "    def test_existing():\n"
        "        assert True\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_test_replacement_in_try_does_not_pair_with_except_suite(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "try:\n"
            "    def test_case():\n"
            "        old_body()\n"
            "except ValueError:\n"
            "    old_handler()\n"
        ),
    )
    post = (
        "try:\n"
        "    new_try_body()\n"
        "except TypeError:\n"
        "    def test_case(value=1):\n"
        "        new_body(value)\n"
    )
    (repo / "tests" / "test_app.py").write_text(post)
    expected = [("tests/test_app.py", 4)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_identical_conditional_suites_pair_by_unchanged_headers(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "FLAG = True\n"
            "if FLAG:\n"
            "    def test_case():\n"
            "        old_first()\n"
            "if FLAG:\n"
            "    def test_case():\n"
            "        old_second()\n"
        ),
    )
    post = (
        "FLAG = True\n"
        "if FLAG:\n"
        "    def test_case():\n"
        "        old_first()\n"
        "if FLAG:\n"
        "    def test_case(value=2):\n"
        "        new_second(value)\n"
    )
    (repo / "tests" / "test_app.py").write_text(post)
    assert _findings_both_modes(repo) == [[], []]


def test_sibling_try_suites_have_distinct_anchors(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "try:\n"
            "    def test_case():\n"
            "        old_first()\n"
            "except ValueError:\n"
            "    pass\n"
            "try:\n"
            "    def test_case():\n"
            "        old_second()\n"
            "except ValueError:\n"
            "    pass\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "try:\n"
        "    def test_case(value=1):\n"
        "        new_first(value)\n"
        "except ValueError:\n"
        "    pass\n"
        "try:\n"
        "    def test_case(value=2):\n"
        "        new_second(value)\n"
        "except ValueError:\n"
        "    pass\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_loop_and_match_branches_have_distinct_anchors(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "for item in ():\n"
            "    def test_loop():\n"
            "        old_body()\n"
            "else:\n"
            "    def test_loop():\n"
            "        old_else()\n"
            "match 0:\n"
            "    case 0:\n"
            "        def test_match():\n"
            "            old_first()\n"
            "    case _:\n"
            "        def test_match():\n"
            "            old_second()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "for item in ():\n"
        "    def test_loop(value=1):\n"
        "        new_body(value)\n"
        "else:\n"
        "    def test_loop(value=2):\n"
        "        new_else(value)\n"
        "match 0:\n"
        "    case 0:\n"
        "        def test_match(value=3):\n"
        "            new_first(value)\n"
        "    case _:\n"
        "        def test_match(value=4):\n"
        "            new_second(value)\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_changed_multiline_if_header_does_not_pair_replaced_test(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=("if (\n    FLAG\n):\n    def test_case():\n        old_call()\n"),
    )
    (repo / "tests" / "test_app.py").write_text(
        "if (\n    OTHER\n):\n    def test_case(value=1):\n        new_call(value)\n"
    )
    expected = [("tests/test_app.py", 4)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_inserted_if_cannot_reuse_unchanged_else_branch(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "if FIRST:\n"
            "    old_body()\n"
            "else:\n"
            "    def test_case():\n"
            "        old_call()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "if FIRST:\n"
        "    old_body()\n"
        "if SECOND:\n"
        "    setup()\n"
        "else:\n"
        "    def test_case(value=1):\n"
        "        new_call(value)\n"
    )
    expected = [("tests/test_app.py", 6)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_multiline_case_header_pairs_replaced_test(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "match value:\n"
            "    case [\n"
            "        1,\n"
            "        2,\n"
            "    ]:\n"
            "        def test_case():\n"
            "            old_call()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "match value:\n"
        "    case [\n"
        "        1,\n"
        "        2,\n"
        "    ]:\n"
        "        def test_case(value=1):\n"
        "            new_call(value)\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_unicode_line_separator_in_inserted_comment_keeps_guard_mapping(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source=("if FLAG:\n    def test_case():\n        old_call()\n"),
    )
    (repo / "tests" / "test_app.py").write_text(
        "# added comment\u2028 remains one physical line\n"
        "if FLAG:\n"
        "    def test_case(value=1):\n"
        "        new_call(value)\n"
    )
    assert _findings_both_modes(repo) == [[], []]


def test_multiline_assertion_counts_only_when_assertion_name_is_added(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "def test_old():\n    (\n        self\n        .assertEqual(1, 1)\n    )\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "def test_new():\n"
        "    (\n"
        "        self  # changed receiver line\n"
        "        .assertEqual(1, 1)\n"
        "    )\n"
    )
    expected = [("tests/test_app.py", 1)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_parenthesized_nested_decorator_marker_starts_test_body():
    source = (
        "def test_outer():\n"
        "    @(\n"
        "        decorate(\n"
        "            value\n"
        "        )\n"
        "    )\n"
        "    def helper():\n"
        "        pass\n"
    )
    definitions = _python_test_definitions(source, {2})
    assert definitions[1][2] is False


def test_hash_line_inside_triple_quoted_body_is_not_a_comment():
    source = 'def test_new():\n    value = """\n# string content\n"""\n    pass\n'
    definitions = _python_test_definitions(source, {3})
    assert definitions[1][2] is False


def test_nested_decorator_assertion_counts_as_test_body_assertion():
    source = (
        "def test_outer():\n"
        "    @decorate(assert_result())\n"
        "    def helper():\n"
        "        pass\n"
    )
    definitions = _python_test_definitions(source, {2})
    assert definitions[1][2] is True


def test_python_test_scope_handles_deep_predicate_without_recursion():
    predicate = " + ".join("FLAG" for _ in range(1200))
    definitions = _python_test_definitions(
        f"if {predicate}:\n    def test_deep():\n        pass\n"
    )
    assert list(definitions) == [2]


def test_python_test_scope_indexes_many_definition_headers():
    source = "".join(f"def test_case_{index}():\n    pass\n" for index in range(2000))
    assert len(_python_test_definitions(source)) == 2000


def test_python_added_body_lines_are_indexed_once_for_many_tests():
    class CountingSet(set):
        def __init__(self, values):
            super().__init__(values)
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    source = "".join(f"def test_case_{index}():\n    pass\n" for index in range(300))
    added_lines = CountingSet(range(1, len(source.splitlines()) + 1))

    definitions = _python_test_definitions(source, added_lines)

    assert len(definitions) == 300
    assert added_lines.iterations == 1


def test_renamed_test_requires_assertion_on_added_body_line(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "def test_old():\n    def helper():\n        assert True\n    old_call()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "def test_new():\n    def helper():\n        assert True\n    new_call()\n"
    )
    expected = [("tests/test_app.py", 1)]
    assert _findings_both_modes(repo) == [expected, expected]


@pytest.mark.parametrize(
    "nested_definition",
    [
        "    def helper():\n        pass\n",
        "    class Helper:\n        pass\n",
    ],
)
def test_added_nested_decorator_counts_as_test_body_line(nested_definition: str):
    source = "def test_outer():\n    @decorate\n" + nested_definition
    definitions = _python_test_definitions(source, {2})
    assert definitions[1][2] is False


def test_added_test_decorator_is_not_a_body_line():
    source = "@decorate\ndef test_outer():\n    pass\n"
    definitions = _python_test_definitions(source, {1})
    assert definitions[2][2] is None


def test_test_renamed_from_helper_without_added_body_is_not_flagged(
    tmp_path: Path,
):
    repo = _init_repo(
        tmp_path,
        test_source="def helper():\n    assert True\n",
    )
    (repo / "tests" / "test_app.py").write_text("def test_case():\n    assert True\n")
    assert _findings_both_modes(repo) == [[], []]


def test_python_assertion_search_handles_deep_ast_iteratively():
    function = ast.parse("def test_deep():\n    pass\n").body[0]
    expression: ast.expr = ast.Constant(value=0)
    for _ in range(2000):
        expression = ast.BinOp(
            left=expression,
            op=ast.Add(),
            right=ast.Constant(value=1),
        )
    function.body = [
        ast.Expr(value=expression),
        ast.Assert(test=ast.Constant(value=True), lineno=1),
    ]
    assert _python_function_has_assertion(function, {1})


def test_python_test_scope_handles_deep_elif_chain_iteratively():
    source = "if FLAG:\n    pass\n"
    source += "elif FLAG:\n    pass\n" * 1100
    source += "elif FLAG:\n    def test_deep():\n        pass\n"
    expected_line = source.split("\n").index("    def test_deep():") + 1
    definitions = _python_test_definitions(source)
    assert list(definitions) == [expected_line]
    assert len(definitions[expected_line][1]) > 1000


def test_test_scope_paths_are_materialized_only_for_pairing_candidates():
    source = "if FLAG:\n"
    indent = "    "
    for _ in range(80):
        source += f"{indent}if FLAG:\n"
        indent += "    "
    lines = []
    for index in range(30):
        lines.append(source.count("\n") + 1)
        source += f"{indent}def test_case_{index}():\n{indent}    pass\n"

    target_line = lines[-1]
    definitions = _python_test_definitions(
        source,
        {line for line in range(1, len(source.splitlines()) + 1)},
        scope_lines={target_line},
    )
    assert len(definitions[target_line][1]) == 81
    assert all(
        definition[1] == ()
        for line, definition in definitions.items()
        if line != target_line
    )


def test_old_test_cannot_pair_to_new_tests_in_separate_hunks():
    base_source = "def test_case(value=0):\n    old_call()\n"
    post_source = (
        "def test_case(value=1):\n"
        "    first_call()\n"
        "def test_case(value=2):\n"
        "    second_call()\n"
    )
    post_definitions = _python_test_definitions(post_source)

    paired = _paired_python_test_lines(
        base_source,
        post_definitions,
        deleted_defs=[(1, 1), (2, 1)],
        added_defs=[(1, 1), (2, 3)],
        unchanged_line_mapping={},
    )

    assert paired == {}


def test_added_assertion_call_inside_unchanged_assert_is_found():
    function = ast.parse(
        "def test_nested():\n    assert (\n        assert_result()\n    )\n"
    ).body[0]
    assert _python_function_has_assertion(function, {3})


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "def test_new():\n    result = 1\n",
            [("tests/test_new.py", 1)],
        ),
        ("def test_new():\n    assert 1 + 1 == 2\n", []),
        (
            "from helpers import assert_result\n\n"
            "def test_new():\n    assert_result(1)\n",
            [],
        ),
        (
            "def test_new(self):\n    self.assertEqual(1, 1)\n",
            [],
        ),
        (
            "def test_new(page):\n    expect(page).to_be_visible()\n",
            [],
        ),
        (
            "def test_new(page):\n    expect(page).not_to_be_visible()\n",
            [],
        ),
        (
            "def test_new(page):\n    expect(page)\n",
            [("tests/test_new.py", 1)],
        ),
        (
            "def test_new():\n    pytest.raises(ValueError, run).match('bad')\n",
            [],
        ),
        (
            "def test_new():\n    value.assertion_count()\n    result = 1\n",
            [("tests/test_new.py", 1)],
        ),
        (
            "@assert_result()\n"
            "def test_new(value=assert_result()):\n"
            "    # assert True\n"
            "    text = 'assert True'\n"
            "    result = 1\n",
            [("tests/test_new.py", 2)],
        ),
        (
            "def test_new():\n    def verify():\n        assert True\n    result = 1\n",
            [],
        ),
    ],
    ids=[
        "new-without-assertion",
        "direct-assert",
        "explicit-assertion-import",
        "unittest-assertion",
        "playwright-expect",
        "playwright-not-to-expect",
        "bare-expect-is-not-an-assertion",
        "nested-pytest-raises-match",
        "assertion-like-method-name",
        "signature-decorator-comment-and-string-do-not-count",
        "lexical-nested-helper",
    ],
)
def test_new_python_test_assertion_status_both_modes(
    tmp_path: Path, source: str, expected: list[tuple[str, int]]
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(source)
    assert _findings_both_modes(repo) == [expected, expected]


@pytest.mark.parametrize(
    ("path", "source", "expected_errors"),
    [
        (
            "tests/test_button.py",
            b"from playwright import sync_api\n\n"
            b"def test_button(button):\n"
            b"    sync_api.expect(button).to_be_disabled()\n",
            [],
        ),
        (
            "tests/test_button.py",
            b"from playwright import sync_api\n\n"
            b"def test_button(button):\n"
            b"    sync_api.expect(button)\n",
            [("assertion_free_test", 3)],
        ),
        (
            "tests/test_nested.py",
            b"def test_outer():\n"
            b"    def test_inner():\n"
            b"        assert False\n"
            b"    test_inner()\n",
            [("assertion_free_test", 1)],
        ),
        (
            "tests/test_nested.py",
            b"def test_outer():\n"
            b"    def test_inner():\n"
            b"        result = 1\n"
            b"    assert True\n",
            [("assertion_free_test", 2)],
        ),
        (
            "tests/test_mixed_endings.py",
            b"def test_case():\r    x = 1\n    assert x == 1\n",
            [],
        ),
        (
            "tests/test_mixed_endings.py",
            b"def test_case():\r    x = 1\n    result = x\n",
            [("assertion_free_test", 1)],
        ),
        ("tests/fixtures/invalid.py", b"return = 1\n", []),
        (
            "tests/test_invalid.py",
            b"def test_broken():\n    return = 1\n",
            [("diff_inspection_failed", 0)],
        ),
        (
            "tests/fixtures/test_invalid.py",
            b"def test_broken():\n    return = 1\n",
            [("diff_inspection_failed", 0)],
        ),
    ],
    ids=[
        "qualified-expect-matcher",
        "qualified-bare-expect",
        "nested-test-cannot-credit-outer",
        "nested-test-is-checked",
        "mixed-cr-lf-with-assertion",
        "mixed-cr-lf-without-assertion",
        "invalid-fixture",
        "invalid-test",
        "invalid-test-under-fixtures",
    ],
)
def test_python_test_gate_regressions(
    tmp_path: Path,
    path: str,
    source: bytes,
    expected_errors: list[tuple[str, int]],
):
    repo = _init_repo(tmp_path)
    test_file = repo / path
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_bytes(source)

    def assert_gate_errors(include_working_tree: bool):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=include_working_tree
        )
        assert report.files_changed == [path]
        assert [
            (finding.rule, finding.file, finding.line) for finding in report.errors
        ] == [(rule, path, line) for rule, line in expected_errors]

    assert_gate_errors(include_working_tree=True)  # untracked
    subprocess.run(["git", "add", "--", path], cwd=str(repo), check=True)
    assert_gate_errors(include_working_tree=True)  # staged
    subprocess.run(
        ["git", "commit", "-m", "exercise slop gate"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    assert_gate_errors(include_working_tree=False)


@pytest.mark.parametrize(
    ("base", "post", "line"),
    [
        (
            "class TestOld:\n    def test_case(self):\n        self.check_result()\n",
            "class TestNew:\n"
            "    def test_case(self, value=1):\n"
            "        result = value\n",
            2,
        ),
        (
            "FLAG = True\nif FLAG:\n    def test_case():\n        run()\n",
            "FLAG = True\n"
            "if OTHER:\n"
            "    def test_case(value=1):\n"
            "        result = value\n",
            3,
        ),
    ],
    ids=["different-class", "different-conditional-scope"],
)
def test_same_named_test_in_different_scope_is_new(
    tmp_path: Path, base: str, post: str, line: int
):
    repo = _init_repo(tmp_path, test_source=base)
    (repo / "tests" / "test_app.py").write_text(post)
    expected = [("tests/test_app.py", line)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_ambiguous_duplicate_replacements_fail_closed(tmp_path: Path):
    base = "def test_case(value=0):\n    pass\ndef test_case(value=1):\n    pass\n"
    repo = _init_repo(tmp_path, test_source=base)
    (repo / "tests" / "test_app.py").write_text(
        "def test_case(value=2):\n    result = value\n"
    )
    expected = [("tests/test_app.py", 1)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_assertion_free_finding_uses_post_image_line_with_context(
    tmp_path: Path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text() + "\ndef test_no_assert():\n    result = 1\n"
    )
    expected = test_file.read_text().splitlines().index("def test_no_assert():") + 1
    real_run = subprocess.run

    def run_with_context(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if "-U0" in command:
            command = ["-U2" if part == "-U0" else part for part in command]
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_with_context)
    findings = [("tests/test_app.py", expected)]
    assert _findings_both_modes(repo) == [findings, findings]


def test_untracked_unicode_separator_preserves_physical_line_numbers(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_unicode.py").write_text(
        "# comment\u2028 still one physical line\n\n"
        "def test_no_assert():\n"
        "    result = 1\n"
    )
    expected = [("tests/test_unicode.py", 3)]
    assert _findings_both_modes(repo) == [expected, expected]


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
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ?",
            (
                '{"awaiting_approval": true, "specification": "Add a caching layer."}',
                task_id,
            ),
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


def test_renamed_test_signature_uses_original_preimage_path(tmp_path: Path):
    base = (
        "class BaseCases:\n"
        "    def check_result(self):\n"
        "        assert True\n\n"
        "class TestCases(BaseCases):\n"
        "    def test_inherited(self):\n"
        "        self.check_result()\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    old_path = repo / "tests" / "test_app.py"
    new_path = repo / "tests" / "test_after.py"
    old_path.rename(new_path)
    new_path.write_text(
        base.replace(
            "    def test_inherited(self):\n",
            "    def test_inherited(self, value=1):\n        result = value\n",
        )
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)

    assert _findings_both_modes(repo) == [[], []]


def test_renamed_enclosing_class_preserves_existing_test(tmp_path: Path):
    base = (
        "class BaseCases:\n"
        "    def check_result(self):\n"
        "        assert True\n\n"
        "class TestOriginal(BaseCases):\n"
        "    def test_inherited(self):\n"
        "        self.check_result()\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        base.replace("class TestOriginal", "class TestRenamed").replace(
            "    def test_inherited(self):\n",
            "    def test_inherited(self, value=1):\n        result = value\n",
        )
    )

    assert _findings_both_modes(repo) == [[], []]


@pytest.mark.parametrize("destination", ["TestNew", "TestOld"])
def test_moved_test_is_not_paired_across_classes(tmp_path: Path, destination: str):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "class TestOld:\n"
            "    greeting = 'old'\n"
            "    def test_case(self):\n"
            "        setup()\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "class TestOld:\n"
        "    greeting = 'old'\n"
        "\n"
        f"class {destination}:\n"
        "    def test_case(self, mode=1):\n"
        "        setup()\n"
        "        run(mode)\n"
    )
    expected = [("tests/test_app.py", 5)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_unchanged_definition_line_does_not_justify_class_move(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=(
            "class TestOld:\n"
            "    greeting = 'old'\n"
            "    def test_case(\n"
            "        self,\n"
            "    ):\n"
            "        setup()\n"
            "        assert True\n"
        ),
    )
    (repo / "tests" / "test_app.py").write_text(
        "class TestOld:\n"
        "    greeting = 'old'\n"
        "\n"
        "class TestNew:\n"
        "    def test_case(\n"
        "        self,\n"
        "        mode=1,\n"
        "    ):\n"
        "        setup()\n"
        "        run(mode)\n"
        "        assert True\n"
    )
    expected = [("tests/test_app.py", 5)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_duplicate_class_name_does_not_hide_an_anchored_edit(tmp_path: Path):
    base = (
        "class TestGroup:\n"
        "    def test_case(self):\n"
        "        run_first()\n"
        "\n"
        "class TestGroup:\n"
        "    def test_case(self):\n"
        "        run_second()\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    (repo / "tests" / "test_app.py").write_text(
        base.replace(
            "def test_case(self):\n        run_second()",
            "def test_case(self, mode=1):\n        run_second(mode)",
        )
    )
    assert _findings_both_modes(repo) == [[], []]


def test_rewritten_class_declaration_pairs_with_unchanged_test_body(tmp_path: Path):
    base = (
        "class TestGroup(OldBase):\n"
        "    def test_case(self):\n"
        "        self.check_result()\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    (repo / "tests" / "test_app.py").write_text(
        base.replace("OldBase", "NewBase").replace(
            "def test_case(self):",
            "def test_case(self, mode=1):\n        prepare(mode)",
        )
    )
    assert _findings_both_modes(repo) == [[], []]


@pytest.mark.parametrize("copy", [False, True], ids=["rename", "copy"])
def test_new_test_file_cannot_borrow_cross_file_exemption(tmp_path: Path, copy: bool):
    old_rel = "tests/test_app.py" if copy else "tools.py"
    base = "".join(f"# unchanged context {index}\n" for index in range(20))
    base += "def test_connection():\n    run()\n"
    repo = _init_repo(tmp_path, test_source=base, source_path=old_rel)
    old_path = repo / old_rel
    new_path = repo / "tests/test_tools.py"
    if not copy:
        old_path.rename(new_path)
    new_path.write_text(
        base.replace(
            "test_connection():\n    run()", "test_connection(t=1):\n    run(t)"
        )
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    expected = [("tests/test_tools.py", 21)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_large_test_file_mapping_scans_source_linearly(tmp_path: Path, monkeypatch):
    from dispatcher import slop_gate

    prefix = "".join(f"VALUE_{index} = {index}\n" for index in range(2_000))
    base = prefix + "def test_case():\n    assert True\n"
    repo = _init_repo(tmp_path, test_source=base)
    post = prefix + "def test_case(value=1):\n    result = value\n    assert True\n"
    (repo / "tests" / "test_app.py").write_text(post)

    scanned_characters = 0
    original = slop_gate._python_git_changed_lines

    def count_scans(source, changed_lines_by_hunk):
        nonlocal scanned_characters
        scanned_characters += len(source)
        return original(source, changed_lines_by_hunk)

    monkeypatch.setattr(slop_gate, "_python_git_changed_lines", count_scans)
    assert _findings_both_modes(repo) == [[], []]
    assert scanned_characters <= 12 * (len(base) + len(post))


def test_replacing_a_test_cannot_hide_removed_assertions(tmp_path: Path):
    repo = _init_repo(tmp_path, test_source="def test_case():\n    assert True\n")
    (repo / "tests" / "test_app.py").write_text(
        "def test_case(value=1):\n    result = value\n"
    )

    expected = [("tests/test_app.py", 1)]
    assert _findings_both_modes(repo) == [expected, expected]


def test_new_same_named_test_does_not_borrow_baseline_exemption(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source="def test_duplicate():\n    assert True\n",
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text() + "\ndef test_duplicate():\n    result = 1\n"
    )

    assert _findings_both_modes(repo) == [
        [("tests/test_app.py", 4)],
        [("tests/test_app.py", 4)],
    ]


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_preimage_read_failure_reports_only_inspection_error_both_modes(
    tmp_path: Path, monkeypatch, failure: str
):
    repo = _init_repo(
        tmp_path,
        test_source="def test_greet():\n    result = 1\n",
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text("def test_greet(value=1):\n    result = 1\n")
    merge_base = subprocess.check_output(
        ["git", "rev-parse", "main"], cwd=repo, text=True
    ).strip()
    preimage_command = ["git", "cat-file", "blob", f"{merge_base}:tests/test_app.py"]
    real_run = subprocess.run
    failed_reads = []

    def fail_preimage(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if command == preimage_command:
            assert kwargs.get("timeout") == 5
            failed_reads.append(command[3])
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 128, b"", b"missing blob")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_preimage)
    for working_tree in (True, False):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert [
            (finding.rule, finding.file, finding.line) for finding in report.errors
        ] == [("diff_inspection_failed", "tests/test_app.py", 0)]
        if working_tree:
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(
                ["git", "commit", "-m", "exercise baseline read failure"],
                cwd=str(repo),
                check=True,
                capture_output=True,
            )
    assert len(failed_reads) == 2


def test_committed_postimage_read_is_bounded_and_failure_suppresses_assertion(
    tmp_path: Path, monkeypatch
):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_new.py"
    test_file.write_text("def test_no_assert():\n    result = 1\n")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "add test for postimage inspection"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    postimage_oid = subprocess.check_output(
        ["git", "rev-parse", "HEAD:tests/test_new.py"], cwd=repo, text=True
    ).strip()
    postimage_command = ["git", "cat-file", "blob", postimage_oid]
    real_run = subprocess.run

    def fail_postimage(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if command == postimage_command:
            assert kwargs.get("timeout") == 5
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_postimage)
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )
    assert [
        (finding.rule, finding.file, finding.line) for finding in report.errors
    ] == [("diff_inspection_failed", "tests/test_new.py", 0)]


def test_additive_multiline_signature_preserves_existing_test(tmp_path: Path):
    repo = _init_repo(
        tmp_path,
        test_source=("def test_case(\n    value=0,\n):\n    assert value >= 0\n"),
    )
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        "def test_case(\n"
        "    value=0,\n"
        "    extra=1,\n"
        "):\n"
        "    result = extra\n"
        "    assert value >= 0\n"
    )

    assert _findings_both_modes(repo) == [[], []]


@pytest.mark.parametrize(
    ("old_body", "new_body", "expect_error"),
    [
        ("        self.check_result()\n", "        prepare(extra)\n", False),
        ("        assert True\n        self.check_result()\n", "", True),
    ],
    ids=["keep-existing-helper", "remove-existing-assertion"],
)
def test_additive_method_signature_checks_preimage(
    tmp_path: Path, old_body: str, new_body: str, expect_error: bool
):
    header = "class TestGroup:\n    def test_case(\n        self,\n    ):\n"
    repo = _init_repo(tmp_path, test_source=header + old_body)
    (repo / "tests" / "test_app.py").write_text(
        header.replace("    ):\n", "        extra=1,\n    ):\n")
        + new_body
        + "        self.check_result()\n"
    )
    expected = [("tests/test_app.py", 2)] if expect_error else []
    assert _findings_both_modes(repo) == [expected, expected]


def test_trailing_comment_after_multiline_string_is_added_body_line():
    source = (
        "def test_no_assert():\n"
        '    """\n'
        '# string content """ # trailing comment\n'
        "    result = 1\n"
    )

    assert _python_test_definitions(source, {3})[1][2] is False


def test_untracked_cr_only_test_uses_physical_source_lines(tmp_path: Path):
    from dispatcher import slop_gate

    repo = _init_repo(tmp_path)
    source = "VALUE = 1\rdef test_no_assert():\r    result = 1"
    (repo / "tests" / "test_cr.py").write_bytes(source.encode())

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True
    )
    assert [
        (finding.file, finding.line)
        for finding in report.errors
        if finding.rule == "assertion_free_test"
    ] == [("tests/test_cr.py", 2)]
    assert slop_gate._python_test_definition_hunks(source, [(0, 1)]) == [(0, 2)]


def test_new_tracked_file_does_not_materialize_unpairable_scopes(
    tmp_path: Path, monkeypatch
):
    from dispatcher import slop_gate

    repo = _init_repo(tmp_path)
    source = "".join(
        ("if FLAG:\n" if index == 0 else "elif FLAG:\n")
        + f"    def test_case_{index}():\n"
        + "        pass\n"
        for index in range(40)
    )
    (repo / "tests" / "test_many.py").write_text(source)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "add tests without a preimage"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    observed_scope_lines = []
    original = slop_gate._python_test_definitions

    def observe_scopes(source, added_lines=None, scope_lines=None):
        if added_lines is not None:
            observed_scope_lines.append(scope_lines)
        return original(source, added_lines, scope_lines)

    monkeypatch.setattr(slop_gate, "_python_test_definitions", observe_scopes)
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )

    assert observed_scope_lines == [set()]
    assert sum(finding.rule == "assertion_free_test" for finding in report.errors) == 40
