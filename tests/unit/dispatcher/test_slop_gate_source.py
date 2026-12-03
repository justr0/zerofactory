"""Source decoding and diagnostic transport regressions for the slop gate."""

import json
import os
import platform
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from dispatcher.slop_gate import (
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



@pytest.mark.parametrize(
    ("encoding", "codec", "failure"),
    [
        ("CP1252", "cp1252", False),
        ("UTF-16LE", "utf-16-le", False),
        ("US-ASCII", "cp1252", True),  # Non-ASCII bytes cannot be transcoded.
        ("UTF-16LE", "utf-16", True),  # UTF-16LE explicitly forbids a BOM.
    ],
)
def test_untracked_python_uses_git_worktree_encoding(tmp_path, encoding, codec, failure):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    # Working-tree attributes override the indexed copy. The normalized blob
    # must not go through the clean filter or inherit the text/EOL conversion.
    attrs = repo / ".gitattributes"
    attrs.write_text(f"{path} working-tree-encoding=UTF-8\n")
    _git(repo, "add", "--", ".gitattributes")
    attrs.write_text(
        f"{path} working-tree-encoding={encoding} filter=untracked text eol=lf\n"
    )
    _git(repo, "config", "filter.untracked.clean", "exit 1")
    _git(repo, "config", "filter.untracked.required", "true")
    source = (
        "# café\rdef test_asserted():\r\n    assert 'é'\n"
        "def test_unasserted():\r    value = 'é'"
    )
    raw = source.encode(codec)
    (repo / path).write_bytes(raw)
    index = (repo / ".git/index").read_bytes()
    objects = set((repo / ".git/objects").rglob("*"))

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert (repo / path).read_bytes() == raw
    assert (repo / ".git/index").read_bytes() == index
    assert set((repo / ".git/objects").rglob("*")) == objects
    assert report.test_files_changed == [path]
    assert [(e.rule, e.file, e.line) for e in report.errors] == (
        [("diff_inspection_failed", path, 0)]
        if failure
        else [("assertion_free_test", path, 4)]
    )
    if failure:
        assert encoding in report.errors[0].message
    else:
        assert report.test_lines_added == 5


def test_untracked_python_diagnostics_use_git_worktree_encoding(tmp_path):
    repo = _init_repo(tmp_path)
    path = "other.py"
    (repo / ".gitattributes").write_text(f"{path} working-tree-encoding=CP1252\n")
    (repo / path).write_bytes(b"# comment\r\n# TODO caf\xe9\n")

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line, e.snippet) for e in report.errors] == [
        ("placeholder_todo", path, 2, "# TODO café")
    ]


_GLIBC_ICONV = pytest.mark.skipif(
    platform.libc_ver()[0] != "glibc", reason="uses glibc iconv aliases"
)


@pytest.mark.parametrize(
    ("encoding", "codec", "indexed_encoding", "crlf"),
    [
        ("CP1252", "cp1252", None, False),
        ("CP1252", "cp1252", "UTF-8", False),
        ("CP1252", "cp1252", None, True),
        pytest.param("MS-ANSI", "cp1252", None, False, marks=_GLIBC_ICONV),
        pytest.param("LATIN-9", "iso-8859-15", None, False, marks=_GLIBC_ICONV),
    ],
)
def test_matching_python_cookie_survives_git_transcoding(
    tmp_path, encoding, codec, indexed_encoding, crlf
):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    attrs = repo / ".gitattributes"
    if indexed_encoding is not None:
        attrs.write_text(f"{path} working-tree-encoding={indexed_encoding}\n")
        _git(repo, "add", "--", ".gitattributes")
    attr_line = f"{path} working-tree-encoding={encoding}"
    attrs.write_text(attr_line + (" text eol=crlf\n" if crlf else "\n"))
    source = (
        f"#!/usr/bin/env python\n# coding: {codec}\n"
        "def test_Á():\n    assert chr(193) == 'Á' and chr(8364) == '€'\n"
    )
    worktree_text = source.replace("\n", "\r\n") if crlf else source
    (repo / path).write_bytes(worktree_text.encode(codec))

    def assert_clean(*, working_tree):
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert report.test_files_changed == [path]
        assert report.test_lines_added == 4
        assert report.errors == []

    assert_clean(working_tree=True)
    _git(repo, "add", "--intent-to-add", "--", path)
    assert_clean(working_tree=True)
    # Git uses the checkout's new attribute even though only the test is staged.
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    assert subprocess.check_output(["git", "show", f":{path}"], cwd=repo) == source.encode()
    if crlf:
        # The checkout proof must reproduce EOL normalization, without
        # invoking any configured clean command on the already staged bytes.
        attrs.write_text(attr_line + " text eol=crlf filter=unused\n")
        _git(repo, "config", "filter.unused.clean", "exit 1")
        _git(repo, "config", "filter.unused.required", "true")
    assert_clean(working_tree=True)
    if crlf:
        # The intentionally failing filter is only for the read-only probe.
        attrs.write_text(attr_line + " text eol=crlf\n")
    _git(repo, "add", "--", ".gitattributes")

    # Make the current checkout's declarations conflict with the matching
    # cookie in the staged and subsequently committed postimage.
    attrs.write_text(f"{path} working-tree-encoding=UTF-8\n")
    assert_clean(working_tree=True)
    _git(repo, "commit", "-m", "record normalized Python source")
    assert_clean(working_tree=False)


@pytest.mark.parametrize("index_crlf", [False, True])
def test_staged_encoding_with_text_auto_honors_indexed_crlf(tmp_path, index_crlf):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    file = repo / path
    attrs = repo / ".gitattributes"
    _git(repo, "checkout", "main")
    attrs.write_text(f"{path} working-tree-encoding=UTF-8 -text\n")
    before = "# coding: utf-8\ndef test_case():\n    assert True\n"
    file.write_bytes((before.replace("\n", "\r\n") if index_crlf else before).encode())
    _git(repo, "add", "--", ".gitattributes", path)
    _git(repo, "commit", "-m", "record original test line endings")
    _git(repo, "checkout", "-B", "task/slop-test")

    attrs.write_text(f"{path} working-tree-encoding=CP1252 text=auto\n")
    after = "# coding: cp1252\ndef test_Á():\n    assert chr(193) == 'Á'\n"
    physical = after.replace("\n", "\r\n")
    file.write_bytes(physical.encode("cp1252"))
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    assert subprocess.check_output(["git", "show", f":{path}"], cwd=repo) == (
        physical if index_crlf else after
    ).encode()

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_files_changed == [path]
    assert report.test_lines_added == 3
    assert report.errors == []


@pytest.mark.parametrize("crlf", [False, True])
def test_staged_test_uses_unstaged_removal_of_worktree_encoding(tmp_path, crlf):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    attrs = repo / ".gitattributes"
    attrs.write_text(f"{path} working-tree-encoding=CP1252\n")
    _git(repo, "add", "--", ".gitattributes")
    attrs.write_text(f"{path} !working-tree-encoding text eol=crlf\n" if crlf else "")
    source = "# coding: utf-8\ndef test_Á():\n    assert chr(193) == 'Á'\n"
    (repo / path).write_bytes((source.replace("\n", "\r\n") if crlf else source).encode())
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    assert subprocess.check_output(["git", "show", f":{path}"], cwd=repo) == source.encode()

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_files_changed == [path]
    assert report.test_lines_added == 3
    assert report.errors == []


def test_unstaged_encoding_removal_requires_matching_checkout_bytes(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    attrs = repo / ".gitattributes"
    attrs.write_text(f"{path} working-tree-encoding=CP1252\n")
    source = "# coding: utf-8\ndef test_Á():\n    assert chr(193) == 'Á'\n"
    (repo / path).write_bytes(source.encode("cp1252"))
    _git(repo, "add", "--", ".gitattributes", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    attrs.write_text("")
    (repo / path).write_bytes(source.replace("Á", "é").encode())

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("diff_inspection_failed", path, 0)
    ]
    assert "conflicts with Git working-tree-encoding" in report.errors[0].message


def test_utf8_git_worktree_encoding_preserves_bom_cookie(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    (repo / ".gitattributes").write_text(f"{path} working-tree-encoding=UTF-8\n")
    (repo / path).write_bytes(
        "# coding: utf-8\ndef test_Á():\n    assert chr(193) == 'Á'\n".encode("utf-8-sig")
    )

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_lines_added == 3
    assert report.errors == []


@pytest.mark.parametrize("remove_assertion", [False, True])
@pytest.mark.parametrize("old_git", [False, True])
def test_python_preimage_uses_historical_git_worktree_encoding(
    tmp_path, monkeypatch, remove_assertion, old_git
):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    file = repo / path
    attrs = repo / ".gitattributes"
    _git(repo, "checkout", "main")
    attrs.write_text(f"{path} working-tree-encoding=CP1252\n")
    body = "assert chr(193) == 'Á'" if remove_assertion else "result = 'Á'"
    file.write_bytes(f"# coding: cp1252\ndef test_Á():\n    {body}\n".encode("cp1252"))
    _git(repo, "add", "--", ".gitattributes", path)
    _git(repo, "commit", "-m", "record the transcoded Python preimage")
    _git(repo, "checkout", "-B", "task/slop-test")
    base = subprocess.check_output(
        ["git", "rev-parse", "main"], cwd=repo, text=True
    ).strip()
    private_tree_reads = []
    if old_git:
        real_run = subprocess.run

        def before_git_240(command, *args, **kwargs):
            if command[:3] == ["git", "check-attr", "--source"]:
                return subprocess.CompletedProcess(
                    command, 129, b"", b"error: unknown option `source'\n"
                )
            if command[0] == "git" and "read-tree" in command:
                scratch_index = Path(kwargs["env"]["GIT_INDEX_FILE"])
                assert scratch_index != repo / ".git/index"
                private_tree_reads.append(command[-1])
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", before_git_240)

    attrs.write_text("")
    file.write_bytes("# coding: utf-8\ndef test_Á(value=1):\n    result = 'Á'\n".encode())
    expected = [("assertion_free_test", path, 2)] if remove_assertion else []
    for action, working_tree in ((None, True), ("add", True), ("commit", False)):
        if action == "add":
            _git(repo, "add", "--", ".gitattributes", path)
        elif action == "commit":
            _git(repo, "commit", "-m", "change test and drop working-tree-encoding")
        index_before = (repo / ".git/index").read_bytes()
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert (repo / ".git/index").read_bytes() == index_before
        assert report.test_files_changed == [path]
        assert report.test_lines_added == (3 if remove_assertion else 2)
        assert [(e.rule, e.file, e.line) for e in report.errors] == expected
    if old_git:
        assert private_tree_reads == [base, base, "HEAD", base]


def test_old_git_reads_historical_attributes_outside_sparse_checkout(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    (repo / "tests/.gitattributes").write_text(
        "test_encoded.py working-tree-encoding=CP1252\n"
    )
    (repo / path).write_bytes(
        "# coding: cp1252\ndef test_Á():\n    assert chr(193) == 'Á'\n".encode("cp1252")
    )
    kept = repo / "kept"
    kept.mkdir()
    (kept / "file").touch()
    _git(repo, "add", "--", "tests/.gitattributes", path, "kept/file")
    _git(repo, "commit", "-m", "store an encoded test outside the sparse cone")
    _git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "kept")
    assert not (repo / "tests/.gitattributes").exists()
    assert not (repo / path).exists()
    index_before = (repo / ".git/index").read_bytes()
    real_run = subprocess.run
    private_commands = []

    def before_git_240(command, *args, **kwargs):
        if command[:3] == ["git", "check-attr", "--source"]:
            return subprocess.CompletedProcess(
                command, 129, b"", b"error: unknown option `source'\n"
            )
        if (kwargs.get("env") or {}).get("GIT_INDEX_FILE"):
            assert "core.sparseCheckout=false" in command
            private_commands.append(command)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", before_git_240)

    report = analyze_workspace_diff(repo, target_branch="main")

    assert len(private_commands) == 2
    assert (repo / ".git/index").read_bytes() == index_before
    assert report.files_changed == ["kept/file", "tests/.gitattributes", path]
    assert report.test_files_changed == ["tests/.gitattributes", path]
    assert report.test_lines_added == 4
    assert report.errors == []


def test_failed_historical_attribute_lookup_does_not_fall_back(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    path = "tests/test_new.py"
    (repo / path).write_bytes(b"def test_new():\n    assert True\n")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", "record an ordinary Python test")
    real_run = subprocess.run

    def fail_attribute_lookup(command, *args, **kwargs):
        if command[:3] == ["git", "check-attr", "--source"]:
            return subprocess.CompletedProcess(
                command, 128, b"", b"fatal: invalid object name 'HEAD'\n"
            )
        assert not (command[0] == "git" and "read-tree" in command)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_attribute_lookup)

    report = analyze_workspace_diff(repo, target_branch="main")

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("diff_inspection_failed", path, 0)
    ]


@pytest.mark.parametrize(
    ("encoding", "cookie"),
    [
        ("CP1252", "latin-1"),
        ("CP1252", "nonexistent_codec"),
        pytest.param("MS-ANSI", "latin-1", marks=_GLIBC_ICONV),
        pytest.param("LATIN-9", "latin-1", marks=_GLIBC_ICONV),
    ],
)
def test_git_transcoding_does_not_bypass_invalid_python_cookie(tmp_path, encoding, cookie):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    (repo / ".gitattributes").write_text(f"{path} working-tree-encoding={encoding}\n")
    (repo / path).write_bytes(
        f"# coding: {cookie}\ndef test_encoded():\n    assert chr(193) == 'Á'\n".encode(
            "cp1252"
        )
    )

    for action, working_tree in ((None, True), ("add", True), ("commit", False)):
        if action == "add":
            _git(repo, "add", "--", path)
            _git(repo, "update-index", "--assume-unchanged", "--", path)
        elif action == "commit":
            _git(repo, "add", "--", ".gitattributes")
            _git(repo, "commit", "-m", "record normalized Python with a bad cookie")
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert [(e.rule, e.file, e.line) for e in report.errors] == [
            ("diff_inspection_failed", path, 0)
        ]
        assert (
            "conflicts with Git working-tree-encoding"
            if cookie == "latin-1"
            else cookie
        ) in report.errors[0].message


def test_malformed_normalized_blob_does_not_fall_back_to_python_cookie(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    # Stage a legacy blob before setting the UTF-8 normalization attribute.
    (repo / path).write_bytes(b"# coding: cp1252\ndef test_encoded():\n    assert '\xc1'\n")
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    (repo / ".gitattributes").write_text(f"{path} working-tree-encoding=CP1252\n")
    _git(repo, "add", "--", ".gitattributes")

    for working_tree in (True, False):
        if not working_tree:
            _git(repo, "commit", "-m", "record a malformed normalized blob")
        report = analyze_workspace_diff(
            repo, target_branch="main", include_working_tree=working_tree
        )
        assert [(e.rule, e.file, e.line) for e in report.errors] == [
            ("diff_inspection_failed", path, 0)
        ]
        assert "utf-8" in report.errors[0].message


@pytest.mark.parametrize(
    ("encoding", "valid_codec", "dirty_codec", "diagnostic"),
    [
        ("CP1252", "cp1252", "utf-8", "failed to encode"),
        ("UTF-16LE", "utf-16-le", "utf-16", "BOM is prohibited"),
        ("UTF-16", "utf-16", "utf-16-le", "BOM is required"),
    ],
)
def test_dirty_git_diff_reports_conversion_errors_even_on_exit_zero(
    tmp_path, encoding, valid_codec, dirty_codec, diagnostic
):
    repo = _init_repo(tmp_path)
    path = "tests/test_encoded.py"
    _git(repo, "checkout", "main")
    (repo / ".gitattributes").write_text(f"{path} working-tree-encoding={encoding}\n")
    file = repo / path
    cookie = "# coding: cp1252\n" if encoding == "CP1252" else ""
    source = cookie + "def test_Á():\n    assert chr(193) == 'Á'\n"
    file.write_bytes(source.encode(valid_codec))
    _git(repo, "add", "--", ".gitattributes", path)
    _git(repo, "commit", "-m", "record a correctly encoded test preimage")
    _git(repo, "checkout", "-B", "task/slop-test")
    file.write_bytes((source + "# changed in the editor\n").encode(dirty_codec))
    result = subprocess.run(
        ["git", "diff", "main", "--"],
        cwd=repo,
        env=dict(os.environ, LC_ALL="C"),
        capture_output=True,
    )
    assert result.returncode == 0
    assert result.stdout
    assert f"error: {diagnostic}".encode() in result.stderr

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("diff_inspection_failed", "(diff)", 0)
    ]
    assert diagnostic in report.errors[0].message
    assert path in report.errors[0].message


def test_successful_git_diff_with_line_ending_warning_remains_inspectable(
    tmp_path, monkeypatch
):
    repo = _init_repo(tmp_path)
    path = "tests/test_new.py"
    (repo / path).write_bytes(b"def test_new():\n    assert True\n")
    _git(repo, "add", "--", path)
    real_run = subprocess.run

    def add_warning(command, *args, **kwargs):
        result = real_run(command, *args, **kwargs)
        if command[0] == "git" and "diff" in command:
            result.stderr += (
                b"warning: in the working copy of 'tests/test_new.py', "
                b"LF will be replaced by CRLF the next time Git touches it\n"
            )
        return result

    monkeypatch.setattr(subprocess, "run", add_warning)

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_files_changed == [path]
    assert report.test_lines_added == 2
    assert report.errors == []


@pytest.mark.parametrize("staged", [True, False])
def test_cr_only_tracked_source_keeps_physical_test_positions(tmp_path, staged):
    repo = _init_repo(tmp_path)
    path = "tests/test_cr.py"
    (repo / path).write_bytes(
        b"#!/usr/bin/env python\r# coding: latin-1\r"
        b"def test_asserted():\r    assert '\xe9'\r"
        b"def test_unasserted():\r    case = '\xe9'\r"
    )
    if staged:
        _git(repo, "add", "--", path)
    else:
        _git(repo, "add", "--intent-to-add", "--", path)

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


def test_stat_clean_postimage_uses_staged_blob_not_physical_file(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    file = repo / path
    previous = file.read_bytes()
    file.write_bytes(previous + b"\n\ndef test_staged():\n    value = 1\n")
    _git(repo, "add", "--", path)
    _git(repo, "update-index", "--assume-unchanged", "--", path)
    file.write_bytes(b"def test_physical(:\n")
    (repo / ".git/info/attributes").write_text(f"{path} filter=exact\n")
    _git(repo, "config", "filter.exact.clean", "exit 1")
    _git(repo, "config", "filter.exact.required", "true")

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("assertion_free_test", path, previous.count(b"\n") + 3)
    ]


def test_missing_non_skip_worktree_path_is_a_deletion(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    file = repo / path
    previous = file.read_bytes()
    file.write_bytes(previous + b"\n\ndef test_staged():\n    value = 1\n")
    _git(repo, "add", "--", path)
    file.unlink()

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_lines_added == 0
    assert report.test_lines_deleted == previous.count(b"\n")
    assert report.errors == []


@pytest.mark.skipif(os.name != "posix", reason="uses file symlinks")
def test_worktree_symlink_replacement_is_not_python_source(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    file = repo / path
    previous = file.read_bytes()
    external = tmp_path / "test_external.py"
    external.write_bytes(b"def test_external(:\n")
    file.unlink()
    file.symlink_to(external)

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.files_changed == [path]
    assert report.test_lines_added == 0
    assert report.test_lines_deleted == previous.count(b"\n")
    assert report.errors == []


@pytest.mark.skipif(os.name != "posix", reason="clean driver uses POSIX shell quoting")
@pytest.mark.parametrize("staged", [False, True])
def test_gate_analyzes_clean_filtered_test_content(tmp_path, staged):
    repo = _init_repo(tmp_path)
    path = "tests/test_app.py"
    file = repo / path
    previous = file.read_bytes()
    driver = (
        "import sys; "
        "sys.stdout.buffer.write(b'# license\\n# copyright\\n' + sys.stdin.buffer.read())"
    )
    (repo / ".git/info/attributes").write_text(f"{path} filter=license\n")
    _git(repo, "config", "filter.license.clean", shlex.join([sys.executable, "-c", driver]))
    _git(repo, "config", "filter.license.required", "true")
    _git(repo, "checkout", "main")
    _git(repo, "add", "--renormalize", "--", path)
    _git(repo, "commit", "-m", "store the clean-filtered test")
    _git(repo, "checkout", "-B", "task/slop-test")

    file.write_bytes(
        previous.replace(b"assert 0 == 0", b"assert 0 < 1")
        + b"\n\ndef test_filtered():\n    result = 1"
    )
    if staged:
        _git(repo, "add", "--", path)

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert (report.test_lines_added, report.test_lines_deleted) == (5, 1)
    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("assertion_free_test", path, previous.count(b"\n") + 5)
    ]


def _assert_unstored_destination(repo: Path, source: bytes, status: bytes) -> None:
    oid = subprocess.check_output(
        ["git", "hash-object", "--stdin"], input=source, cwd=repo
    ).strip()
    raw = subprocess.check_output(
        ["git", "diff", "--raw", "--no-abbrev", "--find-renames=50%", "main", "--"],
        cwd=repo,
    )
    records = [line.split(None, 5) for line in raw.splitlines()]
    assert any(fields[3] == oid and fields[4].startswith(status) for fields in records)
    probe = subprocess.run(
        ["git", "cat-file", "-e", oid.decode("ascii")],
        cwd=repo,
        env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
        capture_output=True,
    )
    assert probe.returncode != 0


@pytest.mark.parametrize("asserted", [True, False])
@pytest.mark.parametrize(
    "mode",
    [
        "ordinary",
        "partial",
        pytest.param(
            "filtered",
            marks=pytest.mark.skipif(
                os.name != "posix", reason="clean driver uses POSIX shell quoting"
            ),
        ),
    ],
)
def test_dirty_git_mv_uses_the_patch_preimage(tmp_path, monkeypatch, asserted, mode):
    repo = _init_repo(tmp_path)
    old = "tests/test_app.py"
    new = "tests/test_after.py"
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "checkout", "main")
    base = (
        b"# coding: latin-1\r\n"
        + b"".join(f"# unchanged context {i}\r\n".encode() for i in range(20))
        + b"def test_legacy():\r\n    result = '\xe9'\r\n"
    )
    (repo / old).write_bytes(base)
    _git(repo, "commit", "-am", "record CRLF preimage")
    if mode == "partial":
        _git(repo, "config", "uploadpack.allowFilter", "true")
        _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
        clone = tmp_path / "partial"
        _git(
            tmp_path,
            "-c",
            "protocol.file.allow=always",
            "clone",
            "--no-local",
            "--filter=blob:none",
            "--single-branch",
            "--branch",
            "main",
            str(repo),
            str(clone),
        )
        repo = clone
        _git(repo, "config", "core.autocrlf", "false")
        assert list((repo / ".git/objects/pack").glob("*.promisor"))
    _git(repo, "checkout", "-B", "task/slop-test")
    staged = base.replace(b"context 1\r\n", b"staged context 1\r\n")
    (repo / old).write_bytes(staged)
    _git(repo, "add", "--", old)
    _git(repo, "mv", "--", old, new)
    dirty = base.replace(b"test_legacy():", b"test_legacy(value=1):")
    dirty += b"\r\ndef test_new():\r\n    " + (
        b"assert '\xe9'" if asserted else b"result = '\xe9'"
    )
    physical = dirty
    if mode == "filtered":
        prefix = b"not a Python file!\r\n"
        driver = (
            "import sys; "
            f"sys.stdout.buffer.write(sys.stdin.buffer.read().removeprefix({prefix!r}))"
        )
        (repo / ".git/info/attributes").write_text(f"{new} filter=prefix\n")
        _git(repo, "config", "filter.prefix.clean", shlex.join([sys.executable, "-c", driver]))
        _git(repo, "config", "filter.prefix.required", "true")
        physical = prefix + dirty
    (repo / new).write_bytes(physical)
    _assert_unstored_destination(repo, dirty, b"R")
    trace = tmp_path / "trace.json"
    if mode == "partial":
        # There must be no fetch attempt at all for the synthetic hash.
        monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))

    diffs = []
    real_run = subprocess.run

    def record_diffs(command, *args, **kwargs):
        if command[0] == "git" and "diff" in command:
            diffs.append(command)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record_diffs)
    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert len(diffs) == 1  # Pairing must not rerun the diff/clean conversion.
    if mode == "partial":
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        assert not any(
            event["event"] == "child_start" and "fetch" in event["argv"] for event in events
        )
    assert report.test_files_changed == [new]
    assert [(e.rule, e.file, e.line) for e in report.errors] == (
        [] if asserted else [("assertion_free_test", new, 25)]
    )


def test_dirty_intent_to_add_may_have_an_unstored_nonzero_hash(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "rm", "--", "app.py")
    path = "tests/test_new.py"
    source = b"def test_new():\n    result = 1"
    (repo / path).write_bytes(source)
    _git(repo, "add", "--intent-to-add", "--", path)
    _assert_unstored_destination(repo, source, b"A")

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("assertion_free_test", path, 1)
    ]


@pytest.mark.parametrize("working_tree", [True, False])
def test_missing_staged_or_committed_blob_is_an_inspection_error(
    tmp_path, monkeypatch, working_tree
):
    repo = _init_repo(tmp_path)
    path = "tests/test_missing.py"
    (repo / path).write_bytes(b"def test_missing():\n    result = 1\n")
    _git(repo, "add", "--", path)
    if not working_tree:
        _git(repo, "commit", "-m", "store the test postimage")
    oid = subprocess.check_output(
        ["git", "rev-parse", f":{path}"], cwd=repo, text=True
    ).strip()
    blob = repo / ".git" / "objects" / oid[:2] / oid[2:]
    real_run = subprocess.run

    def remove_before_read(command, *args, **kwargs):
        if command == ["git", "cat-file", "blob", oid] and blob.exists():
            # Let Git generate the complete patch, then lose the stored blob.
            blob.unlink()
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", remove_before_read)
    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=working_tree
    )

    assert [(e.rule, e.file, e.line) for e in report.errors] == [
        ("diff_inspection_failed", path, 0)
    ]


def test_untracked_test_does_not_run_configured_clean_filter(tmp_path):
    repo = _init_repo(tmp_path)
    path = "tests/test_untracked.py"
    (repo / ".git/info/attributes").write_text(f"{path} filter=untracked\n")
    _git(repo, "config", "filter.untracked.clean", "exit 1")
    _git(repo, "config", "filter.untracked.required", "true")
    (repo / path).write_bytes(b"def test_untracked():\n    assert True\n")

    report = analyze_workspace_diff(repo, target_branch="main", include_working_tree=True)

    assert report.test_files_changed == [path]
    assert report.errors == []


@pytest.mark.parametrize("working_tree", [True, False])
@pytest.mark.parametrize("asserted", [True, False])
def test_replacing_historical_syntax_fixture_only_pairs_unverified_tests(
    tmp_path, working_tree, asserted
):
    repo = _init_repo(tmp_path)
    path = "tests/fixtures/input.py"
    file = repo / path
    _git(repo, "checkout", "main")
    file.parent.mkdir()
    file.write_bytes(b"return = 1\n")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", "record malformed syntax fixture")
    _git(repo, "checkout", "-B", "task/slop-test")
    body = b"assert True\n" if asserted else b"value = 0\n"
    file.write_bytes(b"def test_replacement():\n    " + body)
    if not working_tree:
        _git(repo, "commit", "-am", "replace syntax fixture")

    report = analyze_workspace_diff(
        repo, target_branch="main", include_working_tree=working_tree
    )

    assert report.test_files_changed == [path]
    assert [(e.rule, e.file, e.line) for e in report.errors] == (
        [] if asserted else [("diff_inspection_failed", path, 0)]
    )
