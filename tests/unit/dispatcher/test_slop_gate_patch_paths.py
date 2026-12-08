"""Patch framing and exact Git path identities at the slop gate boundary."""

import os
import subprocess
from pathlib import Path

import pytest

from dispatcher.slop_gate import analyze_workspace_diff
from tests.unit.dispatcher.test_slop_gate import _init_repo


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize("working_tree", [True, False])
def test_header_lookalikes_are_test_payload(tmp_path, working_tree):
    repo = _init_repo(
        tmp_path,
        'def test_existing():\n    text = """\n'
        '-- a/tests/test_shadow_old.py\n++ b/tests/test_missing_old.py\n'
        '"""\n    assert text\n',
    )
    (repo / "tests/test_app.py").write_text(
        'def test_existing(value=1):\n    text = """\n'
        '-- a/tests/test_shadow_new.py\n++ b/tests/test_missing_new.py\n'
        '"""\n    assert text and value\n'
    )
    if not working_tree:
        _git(repo, "commit", "-am", "change header-like Python strings")

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=working_tree
    )

    assert report.errors == []
    assert report.files_changed == report.test_files_changed == ["tests/test_app.py"]
    assert (report.test_lines_added, report.test_lines_deleted) == (4, 4)


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_renamed_test_keeps_exact_preimage_path(tmp_path, quote_path):
    repo = _init_repo(tmp_path)
    old = "tests/test_ é.py"
    new = "tests/test_ clean.py"
    _git(repo, "checkout", "main")
    _git(repo, "mv", "tests/test_app.py", old)
    _git(repo, "commit", "-m", "use quoted source path")
    _git(repo, "checkout", "-B", "task/slop-test")
    _git(repo, "config", "core.quotePath", quote_path)
    _git(repo, "config", "diff.noprefix", "true")
    _git(repo, "mv", old, new)
    path = repo / new
    path.write_text(path.read_text().replace("test_greet()", "test_greet(value=0)"))
    _git(repo, "commit", "-am", "rename and update signature")

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )

    assert report.errors == []
    assert report.test_files_changed == [new]
    assert (report.test_lines_added, report.test_lines_deleted) == (1, 1)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX filenames")
@pytest.mark.parametrize("staged", [True, False])
def test_path_names_preserve_spaces_and_control_bytes(tmp_path, staged):
    repo = _init_repo(tmp_path)
    path = 'tests/ leading " é\t\n\r.py'
    trailing = " leading and trailing.py "
    literal_backslashes = r"dashboard\dist\ordinary.py"
    (repo / path).write_text("def test_new():\n    result = 1\n")
    (repo / trailing).write_text("value = 1\n")
    (repo / literal_backslashes).write_text("value = 2\n")
    if staged:
        _git(repo, "add", "--", path, trailing, literal_backslashes)

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.files_changed == sorted([path, trailing, literal_backslashes])
    assert report.test_files_changed == [path]
    assert [(finding.rule, finding.line) for finding in report.errors] == [
        ("assertion_free_test", 1),
    ]
    assert report.added_lines == 4


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX filenames")
def test_do_not_touch_uses_exact_excluded_and_untracked_paths(tmp_path):
    repo = _init_repo(tmp_path)
    tracked = "dashboard/dist/ é\n file.js "
    untracked = ".protected/ é\t file.py "
    (repo / "dashboard/dist").mkdir(parents=True)
    (repo / tracked).write_text("let value = 1;\n")
    _git(repo, "add", "--", tracked)
    _git(repo, "commit", "-m", "add excluded file")
    (repo / ".protected").mkdir()
    (repo / untracked).write_text("value = 1\n")
    (repo / "protected").mkdir()
    (repo / "protected/unprotected.py").write_text("value = 1\n")

    report = analyze_workspace_diff(
        repo,
        target_branch="main",
        include_working_tree=True,
        spec_text="## Do Not Touch\n- `dashboard/dist/*` and `.protected/*`\n",
    )

    assert tracked not in report.files_changed
    assert untracked in report.files_changed
    findings = [
        finding for finding in report.errors if finding.rule == "do_not_touch_violation"
    ]
    assert [finding.snippet for finding in findings] == [
        ".protected/*",
        "dashboard/dist/*",
    ]
    assert findings[0].file.endswith(" file.py ")
    assert findings[1].file.endswith(" file.js ")


@pytest.mark.skipif(os.name != "posix", reason="requires literal POSIX backslashes")
def test_do_not_touch_distinguishes_literal_backslash_from_slash(tmp_path):
    repo = _init_repo(tmp_path)
    literal = r"ops\settings.py"
    nested = "ops/settings.py"
    (repo / "ops").mkdir()
    for path in (literal, nested):
        (repo / path).write_text("value = 1\n")
    _git(repo, "add", "--", literal, nested)

    report = analyze_workspace_diff(
        repo,
        target_branch="main",
        include_working_tree=True,
        spec_text=f"## Do Not Touch\n- `{literal}`\n",
    )

    assert report.files_changed == sorted([literal, nested])
    assert [(e.rule, e.file, e.snippet) for e in report.errors] == [
        ("do_not_touch_violation", literal, literal)
    ]


@pytest.mark.skipif(os.name != "nt", reason="requires Windows path separators")
def test_do_not_touch_normalizes_windows_path_separators(tmp_path):
    repo = _init_repo(tmp_path)
    path = "ops/settings.py"
    (repo / "ops").mkdir()
    (repo / path).write_text("value = 1\n")
    _git(repo, "add", "--", path)

    report = analyze_workspace_diff(
        repo,
        target_branch="main",
        include_working_tree=True,
        spec_text="## Do Not Touch\n- `ops\\settings.py`\n",
    )

    assert [(e.rule, e.file) for e in report.errors] == [
        ("do_not_touch_violation", path)
    ]


def test_do_not_touch_counts_rename_origin(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "mv", "app.py", "moved.py")

    report = analyze_workspace_diff(
        repo,
        target_branch="main",
        include_working_tree=True,
        spec_text="## Do Not Touch\n- `app.py`\n",
    )

    assert report.files_changed == ["moved.py"]
    assert [(finding.rule, finding.file) for finding in report.errors] == [
        ("do_not_touch_violation", "app.py"),
    ]


@pytest.mark.skipif(os.name != "posix", reason="requires Git symlink support")
def test_nonregular_git_changes_are_not_python_source(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "main")
    becomes_regular = repo / "tests/test_becomes_regular.py"
    becomes_regular.symlink_to("../app.py")
    _git(repo, "add", "--", "tests/test_becomes_regular.py")
    _git(repo, "commit", "-m", "add initial symlink")
    _git(repo, "checkout", "-B", "task/slop-test")
    becomes_regular.unlink()
    becomes_regular.write_text("def test_new():\n    assert True\n")
    (repo / "tests/test_app.py").unlink()
    (repo / "tests/test_app.py").symlink_to("../app.py")
    (repo / "tests/test_link.py").symlink_to("../app.py")
    _git(repo, "add", "--", "tests")
    head = _git(repo, "rev-parse", "HEAD")
    _git(
        repo, "update-index", "--add", "--cacheinfo", f"160000,{head},tests/test_gitlink.py"
    )
    _git(repo, "commit", "-m", "add nonregular paths and change file types")

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=False
    )

    assert report.errors == []
    assert report.files_changed == [
        "tests/test_app.py",
        "tests/test_becomes_regular.py",
        "tests/test_gitlink.py",
        "tests/test_link.py",
    ]
    assert report.test_files_changed == ["tests/test_becomes_regular.py"]
    assert report.added_lines == report.test_lines_added == 2
    assert report.deleted_lines == report.test_lines_deleted == 13


@pytest.mark.parametrize("driver", ["external", "textconv"])
def test_git_diff_drivers_cannot_replace_patch_wire_format(tmp_path, monkeypatch, driver):
    repo = _init_repo(tmp_path)
    path = repo / "tests/test_app.py"
    if driver == "external":
        monkeypatch.setenv("GIT_EXTERNAL_DIFF", "false")
    else:
        (repo / ".gitattributes").write_text("*.py diff=custom\n")
        _git(repo, "config", "diff.custom.textconv", "false")
    path.write_text(path.read_text().replace("test_greet()", "test_greet(value=0)"))

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.errors == []
    assert report.test_files_changed == ["tests/test_app.py"]
    assert (report.test_lines_added, report.test_lines_deleted) == (1, 1)
