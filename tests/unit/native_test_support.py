import os
import subprocess


def _git(workspace, *args):
    return subprocess.check_output(
        ["/usr/bin/git", *args],
        cwd=workspace,
        env={
            "PATH": os.defpath,
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        text=True,
        timeout=8,
    ).strip()
