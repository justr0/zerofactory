"""The git_repo fixture's steps must ignore an inherited git environment.

A leaked builder-shell export (``GIT_DIR``/``GIT_WORK_TREE``) once redirected
``git init``/``git config`` calls made with ``cwd=<temporary repo>`` into the
real base repository: ``cwd`` does not confine git while ``GIT_DIR`` is set
(zf-jz-4b5f53fd). The autouse ``_hermetic_git_env`` fixture strips the three
variables that make git ignore ``cwd``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def leaked_git_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Export ``GIT_DIR``/``GIT_WORK_TREE`` the way a leaked builder shell did.

    Module scope so this is instantiated before the function-scoped autouse
    ``_hermetic_git_env`` fixture: the export lands in the environment first,
    and the per-test strip is what protects the git steps in the test below.
    Being higher-scoped, this fixture cannot lean on that per-test guard (it
    does not exist yet), so its own ``git init`` passes an explicit ``env=``
    with the leaked keys scrubbed.
    """
    target = tmp_path_factory.mktemp("leak_target_repo")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    }
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(target),
        check=True,
        capture_output=True,
        env=env,
    )
    checkout = tmp_path_factory.mktemp("leak_checkout")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GIT_DIR", str(target / ".git"))
        mp.setenv("GIT_WORK_TREE", str(checkout))
        yield target


def test_git_repo_fixture_steps_ignore_leaked_git_dir(
    leaked_git_environment: Path, tmp_path: Path
) -> None:
    """git init/config from a third directory must not reach GIT_DIR's repo."""
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    # Exactly the shared git_repo fixture's init/config steps (tests/conftest.py).
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=str(unrelated),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(unrelated),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(unrelated),
        check=True,
        capture_output=True,
    )
    leaked = [
        line
        for line in subprocess.run(
            ["git", "-C", str(leaked_git_environment), "config", "--list", "--local"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        if line.startswith(("core.worktree=", "user.name=", "user.email="))
    ]
    assert leaked == []
