"""Source decoding and diagnostic transport regressions for the slop gate."""

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from dispatcher.slop_gate import (
    _read_post_image_source,
    analyze_workspace_diff,
    build_diff_hygiene_scorecard,
    run_deterministic_slop_gate,
)
from tests.unit.dispatcher.test_slop_gate import _init_repo


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_cr_only_untracked_python_accepts_second_line_cookie(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "tests" / "test_cr.py").write_bytes(
        b"#!/usr/bin/env python\r# coding: latin-1\r"
        b"def test_case():\r    assert '\xe9'\r"
    )

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_lines_added == 4
    assert report.errors == []


def test_cr_only_tracked_source_keeps_physical_test_positions(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_cr.py"
    (repo / path).write_bytes(
        b"#!/usr/bin/env python\r# coding: latin-1\r"
        b"def test_asserted():\r    assert '\xe9'\r"
        b"def test_unasserted():\r    case = '\xe9'\r"
    )
    _git(repo, "add", "--", path)

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_lines_added == 1  # Git lines, not Python lines.
    assert [(e.rule, e.line) for e in report.errors] == [("assertion_free_test", 5)]


@pytest.mark.parametrize("codec", [b"base64_codec", b"nonexistent_codec", b"undefined"])
@pytest.mark.parametrize("path", ["bad.py", "tests/test_bad.py"])
def test_invalid_python_codec_becomes_one_inspection_finding(tmp_path, codec, path):
    repo = _init_repo(tmp_path)
    (repo / path).write_bytes(b"# coding: " + codec + b"\ndef test_bad():\n    x = '\xff'\n")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", "invalid codec")

    for working_tree in (True, False):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert [(e.rule, e.file, e.line) for e in report.errors] == [
            ("diff_inspection_failed", path, 0)
        ]
        assert codec.decode("ascii") in report.errors[0].message


def test_gate_and_scorecard_diagnostics_are_safe_for_terminal_and_sqlite(tmp_path):
    repo = _init_repo(tmp_path)
    path = "app.py"
    (repo / path).write_bytes(b"# coding: latin-1\n# TODO caf\xe9 \x1b[2J \x9b31m\n")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", "encoded diagnostic")

    passed, message, code = run_deterministic_slop_gate(repo, target_branch="main")
    scorecard = build_diff_hygiene_scorecard(repo, target_branch="main")
    assert (passed, code) == (False, 1)
    assert "café \\x1b[2J \\x9b31m" in message
    assert "placeholder_todo" in scorecard
    with sqlite3.connect(":memory:") as conn:
        for text in (message, scorecard):
            text.encode("utf-8", errors="strict")
            assert all(char == "\n" or char.isprintable() for char in text)
            assert conn.execute("SELECT ?", (text,)).fetchone() == (text,)


@pytest.mark.skipif(os.name != "posix", reason="uses a byte-valued Git path")
def test_unsafe_diagnostic_paths_are_matched_raw_and_rendered_safely(tmp_path):
    repo = _init_repo(tmp_path)
    path = os.fsdecode(b"protected\x1b\xff/app.py")
    file = repo / path
    file.parent.mkdir()
    file.write_bytes(b"# TODO test\n")
    _git(repo, "add", "--", path)
    spec = f"## Do Not Touch\n- `{path}`\n"

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=True, spec_text=spec
    )
    assert report.files_changed == [path]
    boundary = next(e for e in report.errors if e.rule == "do_not_touch_violation")
    expected_path = r"protected\x1b\xff/app.py"
    assert boundary.file == expected_path
    assert boundary.snippet == expected_path
    assert expected_path in boundary.message
    assert all(value.isprintable() for value in (boundary.file, boundary.snippet, boundary.message))


def test_absent_skip_worktree_postimage_uses_staged_blob_not_head(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    test_file = repo / path
    previous = test_file.read_bytes()
    added = b"\n\ndef test_staged_without_assertions():\n    value = 1\n"
    test_file.write_bytes(previous + added)
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--skip-worktree", "--", path)
    test_file.unlink()

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("assertion_free_test", path, previous.count(b"\n") + 3)
    ]


def test_missing_non_skip_worktree_postimage_does_not_use_index(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    (repo / path).unlink()

    with pytest.raises(FileNotFoundError):
        _read_post_image_source(repo, path, working_tree=True)


@pytest.mark.skipif(os.name != "posix", reason="uses directory and file symlinks")
@pytest.mark.parametrize("ancestor", [False, True])
def test_skip_worktree_postimage_rejects_physical_symlinks(tmp_path, ancestor):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    _git(repo, "update-index", "--skip-worktree", "--", path)
    external = tmp_path / "external"
    external.mkdir()
    (external / "test_app.py").write_bytes(b"def test_external():\n    assert True\n")
    file = repo / path
    file.unlink()
    if ancestor:
        file.parent.rmdir()
        file.parent.symlink_to(external, target_is_directory=True)
    else:
        file.symlink_to(external / file.name)

    with pytest.raises(OSError):
        _read_post_image_source(repo, path, working_tree=True)
