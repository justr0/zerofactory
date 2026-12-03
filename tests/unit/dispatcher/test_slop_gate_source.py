"""Source decoding and diagnostic transport regressions for the slop gate."""

import json
import os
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
