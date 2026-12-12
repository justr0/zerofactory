from __future__ import annotations

import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_chat_link_destinations_across_hosts():
    result = subprocess.run(
        [
            "node",
            "--test",
            str(Path(__file__).with_name("chat_link.test.mjs")),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
