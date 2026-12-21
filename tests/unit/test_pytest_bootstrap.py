"""Keep package initialization away from the operator's board during tests."""

import os
import site
import subprocess
import sys
from pathlib import Path

from tests.conftest import fake_home_env


def test_repeated_pytest_sessions_leave_fallback_database_untouched(tmp_path):
    env = {**os.environ, **fake_home_env(tmp_path)}
    if site.ENABLE_USER_SITE and site.USER_BASE:
        env.setdefault("PYTHONUSERBASE", site.USER_BASE)
    for key in ("HERMES_HOME", "HERMES_PROFILE", "ZEROFACTORY_DB"):
        env.pop(key, None)
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import pytest

for path in ('tests/unit/test_migrations.py', 'tests/e2e/test_cli_lifecycle.py'):
    result = pytest.main(['-qq', '--collect-only', '-p', 'no:cacheprovider', path])
    if result:
        raise SystemExit(result)
""",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / ".hermes" / "zerofactory.db").exists()
