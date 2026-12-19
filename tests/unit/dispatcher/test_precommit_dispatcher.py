"""Unit tests for deterministic precommit runner and failure handling in dispatcher."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from dashboard.plugin_api import get_db_conn
from dispatcher.worktree import (
    _handle_precommit_failure,
    run_deterministic_precommit,
)


def _bash_invocation(script: Path, *args: str) -> list[str]:
    """Build the ``bash <script> <args>`` command the dispatcher itself uses.

    On Windows a bare ``bash`` resolves to the WSL launcher (System32\\bash.exe)
    before anything on PATH, and WSL cannot read ``/c/...`` paths, so prefer Git
    for Windows' bash and hand it a POSIX-style path, as
    ``run_deterministic_precommit`` does.
    """
    script_arg = str(script)
    bash_exe = "bash"
    if os.name == "nt":
        normalized = script_arg.replace("\\", "/")
        drive, _, rest = normalized.partition("/")
        script_arg = f"/{drive[:1].lower()}/{rest}"
        git = shutil.which("git")
        if git:
            for gdir in Path(git).resolve().parents[:3]:
                cand = gdir / "bin" / "bash.exe"
                if not cand.exists():
                    cand = gdir / "usr" / "bin" / "bash.exe"
                if cand.exists():
                    bash_exe = str(cand)
    return [bash_exe, script_arg, *args]


def test_precommit_script_rejects_unsupported_phase():
    """An invalid phase prints usage and exits before running any checks."""
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / ".zerofactory" / "precommit.sh"

    result = subprocess.run(
        _bash_invocation(script, "formatty"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "Usage:" in result.stderr
    assert "▶ Zero Factory precommit:" not in result.stdout


def test_precommit_script_rejects_extra_arguments():
    """An extra argument prints usage and exits before running any checks."""
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / ".zerofactory" / "precommit.sh"

    result = subprocess.run(
        _bash_invocation(script, "format", "typo"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "Usage:" in result.stderr
    assert "▶ Zero Factory precommit:" not in result.stdout


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        timeout=5,
    )


@pytest.fixture
def format_gate(monkeypatch):
    def install(repo: Path, *, ruff_must_not_run: bool = False) -> Path:
        zf_dir = repo / ".zerofactory"
        zf_dir.mkdir()
        source = Path(__file__).resolve().parents[3] / ".zerofactory" / "precommit.sh"
        format_script = zf_dir / "format-script.sh"
        shutil.copyfile(source, format_script)
        wrapper = "#!/usr/bin/env bash\n"
        if ruff_must_not_run:
            wrapper += "ruff() { touch -- ruff-ran; return 1; }\nexport -f ruff\n"
        # Use the real format phase without launching build and tests.
        wrapper += 'exec "$BASH" "$(dirname "$0")/format-script.sh" format\n'
        (zf_dir / "precommit.sh").write_text(wrapper, encoding="utf-8", newline="\n")
        monkeypatch.delenv("ZEROFACTORY_SKIP_PRECOMMIT", raising=False)
        return format_script

    return install


@pytest.mark.skipif(shutil.which("ruff") is None, reason="requires Ruff on PATH")
@pytest.mark.parametrize(
    ("target_branch", "target_ref"),
    [
        ("release", "refs/remotes/origin/release"),
        ("release", "refs/heads/release"),
        ("release-alias", "refs/remotes/origin/release"),
        (None, "refs/remotes/origin/release"),
    ],
    ids=["remote", "local", "remote-alias", "default-branch"],
)
def test_packaging_precommit_formats_only_task_python(
    git_repo: Path, monkeypatch, format_gate, target_branch: str | None, target_ref: str
):
    def git(*args: str):
        _git(git_repo, *args)

    git("branch", "-m", "task/format")
    git("config", "core.autocrlf", "false")
    baseline = git_repo / "baseline.py"
    dirty = git_repo / "dirty.py"
    staged = git_repo / "nested" / "staged.pyi"
    drifted = git_repo / "touched_drift.py"
    baseline.write_bytes(b"value=  0\n")
    drifted.write_bytes(b"value=  0\n")
    dirty.write_bytes(b"value = 0\n")
    staged.parent.mkdir()
    (staged.parent / "ruff.toml").write_bytes(b'[format]\nquote-style = "single"\n')
    staged.write_bytes(b"value: str = 'before'\n")
    (git_repo / "ruff.toml").touch()
    git("add", ".")
    git("commit", "-m", "Release baseline")
    git("update-ref", target_ref, "HEAD")
    if target_branch is None:
        git("symbolic-ref", "refs/remotes/origin/HEAD", target_ref)
    elif target_branch == "release-alias":
        git("symbolic-ref", "refs/remotes/origin/release-alias", target_ref)

    filename = "-task file\nname.py" if os.name == "posix" else "-task file.py"
    committed = git_repo / filename
    committed.write_bytes(b"value=  1\n")
    git("add", "--", filename)
    git("commit", "-m", "Task Python change")
    # Using HEAD~1 for a valid target would miss the committed Python file.
    git("commit", "--allow-empty", "-m", "Later task commit")
    dirty.write_bytes(b"value=  1\n")
    drifted.write_bytes(b"value=  1\n")
    staged.write_bytes(b'value: str=  "after"\n')
    git("add", "nested/staged.pyi")
    untracked = git_repo / "untracked file.py"
    untracked.write_bytes(b"value=  1\n")

    format_script = format_gate(git_repo)

    passed, out, code = run_deterministic_precommit(
        git_repo, target_branch=target_branch
    )

    assert passed and code == 0, out
    for path in (committed, dirty, untracked):
        assert path.read_bytes() == b"value = 1\n", path
    assert staged.read_bytes() == b"value: str = 'after'\n"
    assert drifted.read_bytes() == b"value=  1\n"
    assert drifted.name in out
    assert baseline.read_bytes() == b"value=  0\n"

    monkeypatch.delenv("ZEROFACTORY_PRECOMMIT", raising=False)
    monkeypatch.delenv("ZEROFACTORY_PRECOMMIT_BASE", raising=False)
    subprocess.run(_bash_invocation(format_script, "format"), check=True, timeout=10)
    assert baseline.read_text(encoding="utf-8") == "value = 0\n"
    assert drifted.read_bytes() == b"value = 1\n"


@pytest.mark.skipif(shutil.which("ruff") is None, reason="requires Ruff on PATH")
@pytest.mark.parametrize("staged", [True, False], ids=["git-mv", "plain-mv"])
def test_packaging_precommit_preserves_drifted_rename(
    git_repo: Path, format_gate, staged: bool
):
    old = "old name\n.py" if os.name == "posix" else "old name.py"
    new = "-new name\n.py" if os.name == "posix" else "-new name.py"
    contents = b"value=  0\n"
    (git_repo / old).write_bytes(contents)
    (git_repo / "ruff.toml").touch()
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-m", "Release baseline")
    _git(git_repo, "branch", "release")
    if staged:
        _git(git_repo, "mv", "--", old, new)
    else:
        (git_repo / old).rename(git_repo / new)
    diff_args = ("diff", "--find-renames", "--binary", "release")
    before = _git(git_repo, *diff_args).stdout
    assert ("similarity index 100%" in before) == staged
    index_path = _git(git_repo, "rev-parse", "--git-path", "index").stdout.rstrip("\n")
    index = git_repo / index_path
    index_before = index.read_bytes()
    format_gate(git_repo)

    passed, out, code = run_deterministic_precommit(git_repo, target_branch="release")

    assert passed and code == 0, out
    assert (git_repo / new).read_bytes() == contents
    assert index.read_bytes() == index_before
    assert _git(git_repo, *diff_args).stdout == before
    if not staged:
        _git(git_repo, "add", "-A", "--", old, new)
    staged_diff = ("diff", "--cached", "--find-renames", "--name-status", "-z", "release")
    assert _git(git_repo, *staged_diff).stdout == f"R100\0{old}\0{new}\0"


@pytest.mark.skipif(shutil.which("ruff") is None, reason="requires Ruff on PATH")
def test_packaging_precommit_reports_fixable_lint_in_drifted_file(
    git_repo: Path, format_gate
):
    task = git_repo / "task.py"
    task.write_bytes(b"value=  0\n")
    (git_repo / "ruff.toml").write_bytes(b"fix = true\nfix-only = true\n")
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-m", "Release baseline")
    _git(git_repo, "branch", "release")
    supplied = b"import os\n\nvalue=  1\n"
    task.write_bytes(supplied)
    format_gate(git_repo)

    passed, out, code = run_deterministic_precommit(git_repo, target_branch="release")

    assert not passed and code != 0, out
    assert "F401" in out and task.name in out
    assert task.read_bytes() == supplied


@pytest.mark.skipif(shutil.which("ruff") is None, reason="requires Ruff on PATH")
def test_packaging_precommit_propagates_base_formatter_error(git_repo: Path, format_gate):
    task = git_repo / "task.py"
    task.write_bytes(b"value = (\n")
    (git_repo / "ruff.toml").touch()
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-m", "Release baseline")
    _git(git_repo, "branch", "release")
    supplied = b"value=  1\n"
    task.write_bytes(supplied)
    format_gate(git_repo)

    passed, out, code = run_deterministic_precommit(git_repo, target_branch="release")

    assert not passed and code != 0, out
    assert task.name in out
    assert task.read_bytes() == supplied


@pytest.fixture
def resolved_packaging_merge(git_repo: Path) -> Path:
    _git(git_repo, "config", "core.autocrlf", "false")
    shared = git_repo / "shared.py"
    shared.write_bytes(b"value = 0\n")
    (git_repo / "ruff.toml").touch()
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-m", "Shared baseline")

    checkout = git_repo.parent / "task_checkout"
    _git(git_repo, "worktree", "add", "-b", "task/format", str(checkout))
    _git(git_repo, "switch", "-c", "release")
    shared.write_bytes(b"value = 1\n")
    (git_repo / "target_only.py").write_bytes(b"value=  1\n")
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-m", "Incoming target changes")
    _git(git_repo, "update-ref", "refs/remotes/origin/release", "HEAD")

    (checkout / "shared.py").write_bytes(b"value = 2\n")
    (checkout / "task_only.py").write_bytes(b"value=  2\n")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-m", "Task changes")
    merge = _git(checkout, "merge", "refs/remotes/origin/release", check=False)
    assert merge.returncode == 1, merge.stdout + merge.stderr
    assert _git(checkout, "ls-files", "--unmerged").stdout
    (checkout / "shared.py").write_bytes(b"value=  3\n")
    _git(checkout, "add", "shared.py")
    assert not _git(checkout, "ls-files", "--unmerged").stdout
    return checkout


@pytest.mark.skipif(shutil.which("ruff") is None, reason="requires Ruff on PATH")
def test_packaging_precommit_uses_resolved_merge_target(
    resolved_packaging_merge: Path, format_gate
):
    checkout = resolved_packaging_merge
    head = _git(checkout, "rev-parse", "HEAD").stdout
    target = _git(checkout, "rev-parse", "refs/remotes/origin/release").stdout
    assert _git(checkout, "rev-parse", "MERGE_HEAD").stdout == target != head
    format_gate(checkout)

    passed, out, code = run_deterministic_precommit(checkout, target_branch="release")

    assert passed and code == 0, out
    assert (checkout / "target_only.py").read_bytes() == b"value=  1\n"
    assert (checkout / "task_only.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (checkout / "shared.py").read_text(encoding="utf-8") == "value = 3\n"
    assert _git(checkout, "rev-parse", "HEAD", "MERGE_HEAD").stdout == head + target


@pytest.mark.parametrize("state", ["ambiguous", "invalid", "mismatched"])
def test_packaging_precommit_rejects_unverified_merge_head(
    resolved_packaging_merge: Path, format_gate, state: str
):
    checkout = resolved_packaging_merge
    marker = Path(
        _git(
            checkout, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"
        ).stdout.strip()
    )
    head = _git(checkout, "rev-parse", "HEAD").stdout.encode("ascii")
    if state == "ambiguous":
        marker.write_bytes(marker.read_bytes() + head)
    elif state == "invalid":
        marker.write_bytes(b"not-an-object-id\n")
    else:
        marker.write_bytes(head)
    format_gate(checkout, ruff_must_not_run=True)

    passed, out, code = run_deterministic_precommit(checkout, target_branch="release")

    assert not passed and code == 1, out
    assert "MERGE_HEAD does not identify a single merge" in out
    assert not (checkout / "ruff-ran").exists()
    assert (checkout / "target_only.py").read_bytes() == b"value=  1\n"
    assert (checkout / "task_only.py").read_bytes() == b"value=  2\n"
    assert (checkout / "shared.py").read_bytes() == b"value=  3\n"


@pytest.mark.parametrize(
    ("state", "error"),
    [
        ("missing", "Missing precommit target branch: release"),
        ("unrelated", "has no common ancestor with HEAD"),
        ("broken-remote", "git show-ref"),
        ("dangling-remote", "git show-ref"),
        ("dangling-default", "git show-ref"),
        ("malformed-remote", "git for-each-ref"),
    ],
)
def test_packaging_precommit_rejects_unverified_target(
    git_repo: Path, format_gate, monkeypatch, state: str, error: str
):
    task = git_repo / "task.py"
    task.write_bytes(b"value=  2\n")
    _git(git_repo, "add", "task.py")
    _git(git_repo, "commit", "-m", "Task change")
    if state == "unrelated":
        target = _git(
            git_repo, "commit-tree", "HEAD^{tree}", "-m", "Unrelated history"
        ).stdout.strip()
        _git(git_repo, "update-ref", "refs/remotes/origin/release", target)
    elif state == "dangling-remote":
        _git(git_repo, "branch", "release", "HEAD~1")
        _git(
            git_repo,
            "symbolic-ref",
            "refs/remotes/origin/release",
            "refs/remotes/origin/missing",
        )
    elif state == "dangling-default":
        _git(git_repo, "branch", "-m", "task/format")
        _git(git_repo, "branch", "main", "HEAD~1")
        _git(
            git_repo,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        )
    elif state in ("broken-remote", "malformed-remote"):
        _git(git_repo, "branch", "release", "HEAD~1")
        ref = git_repo / ".git" / "refs" / "remotes" / "origin" / "release"
        ref.parent.mkdir(parents=True)
        oid = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
        ref.write_bytes(
            b"1" * len(oid) + b"\n" if state == "broken-remote" else b"not a ref\n"
        )
    format_gate(git_repo, ruff_must_not_run=True)
    monkeypatch.setenv("ZEROFACTORY_PRECOMMIT_BASE", "HEAD~1")

    target_branch = None if state == "dangling-default" else "release"
    passed, out, code = run_deterministic_precommit(git_repo, target_branch=target_branch)

    assert not passed and code == 1, out
    assert error in out
    assert not (git_repo / "ruff-ran").exists()
    assert task.read_bytes() == b"value=  2\n"


def test_run_precommit_missing_script(tmp_path: Path):
    """When .zerofactory/precommit.sh does not exist, precommit passes silently."""
    passed, msg, code = run_deterministic_precommit(tmp_path)
    assert passed is True
    assert code == 0
    assert "No .zerofactory/precommit.sh found" in msg


def test_run_precommit_skip_env(tmp_path: Path, monkeypatch):
    """When ZEROFACTORY_SKIP_PRECOMMIT=1, precommit skips execution."""
    monkeypatch.setenv("ZEROFACTORY_SKIP_PRECOMMIT", "1")
    zf_dir = tmp_path / ".zerofactory"
    zf_dir.mkdir()
    (zf_dir / "precommit.sh").write_text("#!/usr/bin/env bash\nexit 1\n")
    passed, msg, code = run_deterministic_precommit(tmp_path)
    assert passed is True
    assert code == 0


def test_run_precommit_success_and_format(tmp_path: Path):
    """Verify clean execution and that formatting modifications in workspace are kept."""
    zf_dir = tmp_path / ".zerofactory"
    zf_dir.mkdir()
    script = zf_dir / "precommit.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "set -e\n"
        "echo 'formatted code' > formatted.txt\n"
        "echo 'All checks passed'\n",
        encoding="utf-8",
        newline="\n",
    )

    passed, out, code = run_deterministic_precommit(tmp_path)
    assert passed is True
    assert code == 0
    assert "All checks passed" in out
    assert (tmp_path / "formatted.txt").read_text().strip() == "formatted code"


def test_run_precommit_failure(tmp_path: Path):
    """Verify failing precommit captures error output and non-zero exit code."""
    zf_dir = tmp_path / ".zerofactory"
    zf_dir.mkdir()
    script = zf_dir / "precommit.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Running tests...'\n"
        "echo 'Test failed: assert 1 == 2' >&2\n"
        "exit 1\n",
        encoding="utf-8",
        newline="\n",
    )

    passed, out, code = run_deterministic_precommit(tmp_path)
    assert passed is False
    assert code == 1
    assert "Test failed: assert 1 == 2" in out


def test_handle_precommit_failure_retries(initialized_db: Path, tmp_path: Path):
    """Verify retrying up to max_retries routes back to zf-builder, then marks blocked."""
    now = int(time.time())
    task_id = "zf-test-precommit"
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at) VALUES ('test-board', 'Test Board', ?, ?)",
            (now, now),
        )
        cursor.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, priority, created_at, updated_at) VALUES (?, 'test-board', ?, 'running', 'zf-builder', 'P1', ?, ?)",
            (task_id, "feat: my task", now, now),
        )
        conn.commit()

        # Attempt 1: Should keep task in running and record attempt 1/3
        _handle_precommit_failure(
            cursor,
            task_id,
            str(tmp_path),
            "Syntax error on line 5",
            now,
        )
        conn.commit()

        cursor.execute("SELECT status, metadata FROM tasks WHERE id = ?", (task_id,))
        row = cursor.fetchone()
        # Retry routes back to a claimable 'todo' (builder respawned on claim)
        assert row["status"] == "todo"
        meta = json.loads(row["metadata"])
        assert meta["precommit_retries"] == 1
        assert "Syntax error on line 5" in meta["last_precommit_error"]

        # Attempt 2
        _handle_precommit_failure(cursor, task_id, str(tmp_path), "Syntax error 2", now)
        conn.commit()
        cursor.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
        meta = json.loads(cursor.fetchone()["metadata"])
        assert meta["precommit_retries"] == 2

        # Attempt 3
        _handle_precommit_failure(cursor, task_id, str(tmp_path), "Syntax error 3", now)
        conn.commit()
        cursor.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,))
        meta = json.loads(cursor.fetchone()["metadata"])
        assert meta["precommit_retries"] == 3

        # Attempt 4 (exceeding default 3 retries, recovery_count == 0): Should route to todo (recovery) for zf-orchestrator
        _handle_precommit_failure(cursor, task_id, str(tmp_path), "Syntax error 4", now)
        conn.commit()
        cursor.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        )
        row = cursor.fetchone()
        assert row["status"] == "todo"
        assert row["assignee"] == "zf-orchestrator"
        meta = json.loads(row["metadata"])
        assert meta["triage_phase"] == "recovery"
        assert meta["precommit_retries"] == 4

        # Simulate post-recovery retry exhaustion (orchestrator_recovery_count == 1): Should move task to blocked (human)
        meta["orchestrator_recovery_count"] = 1
        meta["precommit_retries"] = 3
        meta.pop("triage_phase", None)
        cursor.execute(
            "UPDATE tasks SET status = 'running', assignee = 'zf-builder', metadata = ? WHERE id = ?",
            (json.dumps(meta), task_id),
        )
        conn.commit()
        _handle_precommit_failure(cursor, task_id, str(tmp_path), "Syntax error 5", now)
        conn.commit()
        cursor.execute(
            "SELECT status, assignee, metadata FROM tasks WHERE id = ?", (task_id,)
        )
        row = cursor.fetchone()
        assert row["status"] == "blocked"
        assert row["assignee"] == "human"
        meta = json.loads(row["metadata"])
        assert meta["blocked_reason_type"] == "stuck"
        assert meta["precommit_retries"] == 4

        # Verify comment was logged
        cursor.execute(
            "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        )
        cmt = cursor.fetchone()["body"]
        assert "Deterministic Precommit Failed" in cmt
        assert "Syntax error 5" in cmt


def test_precommit_timeout_retry_clears_build(initialized_db: Path, tmp_path: Path):
    """A pure precommit timeout (code -1) on a retry clears any stale build/
    output so the next re-run does not trip over a half-written artifact (the
    astro renderers.mjs stale-dir error). Regression for GitHub #84. A
    genuine non-zero exit does NOT clear build/."""
    now = int(time.time())
    task_id = "zf-test-precommit-timeout"
    workspace = tmp_path / "workspace"
    build_dir = workspace / "build"
    build_dir.mkdir(parents=True)
    (build_dir / "stale.js").write_text("garbage\n")

    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO boards (slug, description, created_at, updated_at) VALUES ('test-board', 'Test Board', ?, ?)",
            (now, now),
        )
        cursor.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, priority, created_at, updated_at) VALUES (?, 'test-board', ?, 'running', 'zf-builder', 'P1', ?, ?)",
            (task_id, "feat: timeout task", now, now),
        )
        conn.commit()

        # code=-1 => timeout on retry (retries < max) should clear stale build/
        _handle_precommit_failure(
            cursor,
            task_id,
            str(workspace),
            "Precommit script timed out after 300s.",
            now,
            code=-1,
        )
        conn.commit()

    assert not build_dir.exists(), "stale build/ must be cleared on timeout retry"

    # A genuine test/lint failure (non-zero, non-timeout) must NOT touch build/.
    task_id2 = "zf-test-precommit-notimeout"
    build2 = tmp_path / "ws2" / "build"
    build2.mkdir(parents=True)
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO tasks (id, board_slug, title, status, assignee, priority, created_at, updated_at) VALUES (?, 'test-board', ?, 'running', 'zf-builder', 'P1', ?, ?)",
            (task_id2, "feat: nonzero task", now, now),
        )
        conn.commit()
        _handle_precommit_failure(
            cursor,
            task_id2,
            str(tmp_path / "ws2"),
            "AssertionError: x != y",
            now,
            code=1,
        )
        conn.commit()

    assert build2.exists(), "build/ must be preserved on a genuine non-timeout failure"


def test_run_deterministic_precommit_honors_timeout_env(tmp_path: Path, monkeypatch):
    """ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS is honored (regression guard); the
    message reflects the configured value."""
    zf_dir = tmp_path / ".zerofactory"
    zf_dir.mkdir()
    (zf_dir / "precommit.sh").write_text(
        "#!/usr/bin/env bash\nsleep 2\n", encoding="utf-8", newline="\n"
    )
    monkeypatch.setenv("ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS", "1")
    passed, out, code = run_deterministic_precommit(tmp_path)
    assert passed is False
    assert code == -1
    assert "timed out after 1s" in out
