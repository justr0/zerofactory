from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_chat_link_destinations_across_hosts():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH; cannot verify chat link helper")

    result = subprocess.run(
        [
            node,
            "--test",
            str(Path(__file__).with_name("chat_link.test.mjs")),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
