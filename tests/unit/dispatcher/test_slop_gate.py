"""Unit tests for dispatcher/slop_gate.py: deterministic anti-slop gate and Diff Hygiene Scorecard."""

import subprocess
from pathlib import Path

import pytest

from dispatcher.context_builder import digest_reviewer_git_context
from dispatcher.slop_gate import (
    DEFAULT_MAX_DIFF_LINES,
    analyze_workspace_diff,
    build_diff_hygiene_scorecard,
    extract_do_not_touch_patterns,
    is_dependency_file,
    is_test_file,
    run_deterministic_slop_gate,
)


def _init_repo(tmp_path: Path, test_source: str | None = None) -> Path:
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


def test_changed_guard_does_not_make_replaced_test_new(tmp_path: Path):
    base = (
        "import sys\n"
        "def verify():\n"
        "    assert True\n\n"
        "if sys.version_info >= (3, 10):\n"
        "    def test_guarded():\n"
        "        verify()\n"
        "else:\n"
        "    def test_guarded():\n"
        "        assert True\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        base.replace("(3, 10)", "(3, 11)").replace(
            "    def test_guarded():\n        verify()",
            "    def test_guarded(value=1):\n        result = value\n        verify()",
        )
    )
    assert _findings_both_modes(repo) == [[], []]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def test_new():\n    result = 1 + 1\n", [("tests/test_new.py", 1)]),
        ("def test_new():\n    assert 1 + 1 == 2\n", []),
        (
            "def test_serialization():\n    value.to_json()\n    value.assertion_count()\n\n"
            "def test_playwright(page):\n    expect(page).to_be_visible()\n",
            [("tests/test_new.py", 1)],
        ),
        (
            "def test_lazy_assertion():\n    checks = (pytest.fail('bad') for _ in ())\n",
            [("tests/test_new.py", 1)],
        ),
    ],
    ids=[
        "new-without-assertion",
        "new-with-assertion",
        "assertion-api-classification",
        "unconsumed-generator",
    ],
)
def test_new_python_test_assertion_status_both_modes(
    tmp_path: Path, source: str, expected: list[tuple[str, int]]
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(source)
    assert _findings_both_modes(repo) == [expected, expected]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "def test_new():\n    def verify():\n        assert True\n    verify()\n",
            [],
        ),
        (
            "def test_new():\n    def verify():\n        assert True\n    result = 1\n",
            [("tests/test_new.py", 1)],
        ),
    ],
    ids=["called-local-helper", "unused-local-helper"],
)
def test_new_test_counts_only_called_nested_assertion_helper(
    tmp_path: Path, body: str, expected: list[tuple[str, int]]
):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_new.py").write_text(body)
    assert _findings_both_modes(repo) == [expected, expected]


def test_inherited_helper_signature_edit_is_not_a_new_test(tmp_path: Path):
    base = (
        "class BaseCases:\n"
        "    def check_result(self):\n"
        "        assert True\n\n"
        "class TestCases(BaseCases):\n"
        "    def test_inherited(self):\n"
        "        self.check_result()\n"
    )
    repo = _init_repo(tmp_path, test_source=base)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        base.replace(
            "    def test_inherited(self):\n",
            "    def test_inherited(self, value=1):\n        result = value\n",
        )
    )
    assert _findings_both_modes(repo) == [[], []]


def test_removing_assertion_from_replaced_test_is_reported(tmp_path: Path):
    repo = _init_repo(tmp_path)
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text("def test_greet(value=1):\n    result = value\n")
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


def test_new_test_helper_heuristic_and_exact_finding_lines_both_modes(
    tmp_path: Path,
):
    base_lines = [
        "def test_existing():",
        "    assert True",
    ]
    base_lines.extend("# baseline" for _ in range(52 - len(base_lines)))
    repo = _init_repo(tmp_path, test_source="\n".join(base_lines) + "\n")
    test_file = repo / "tests" / "test_app.py"
    test_file.write_text(
        test_file.read_text()
        + "def test_asserting_helper():\n"  # 53
        + "    def verify():\n"
        + "        assert True\n"
        + "    verify()\n"
        + "\n"
        + "def test_nested_helper_assertion():\n"  # 58
        + "    def verify():\n"
        + "        def nested():\n"
        + "            assert True\n"
        + "        nested()\n"
        + "    verify()\n"
        + "\n"
        + "\n"
        + "def test_rebound_noop():\n"  # 66
        + "    def verify():\n"
        + "        assert True\n"
        + "    verify = lambda: None\n"
        + "    verify()\n"
        + "\n"
        + "\n"
        + "def test_no_assertion():\n"  # 73
        + "    result = 1\n"
    )
    expected = [("tests/test_app.py", 66), ("tests/test_app.py", 73)]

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
    real_run = subprocess.run
    failed_reads = []

    def fail_preimage(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if (
            len(command) >= 3
            and command[:2] == ["git", "show"]
            and ":" in command[2]
            and not command[2].startswith("HEAD:")
        ):
            assert kwargs.get("timeout") == 5
            failed_reads.append(command[2])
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
    real_run = subprocess.run

    def fail_postimage(*args, **kwargs):
        command = args[0] if args else kwargs["args"]
        if (
            len(command) >= 3
            and command[:2] == ["git", "show"]
            and command[2].startswith("HEAD:")
        ):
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
