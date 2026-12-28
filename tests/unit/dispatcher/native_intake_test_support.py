"""Test helpers for exercising native intake locks."""

import pytest


def require_fcntl():
    try:
        import fcntl
    except ImportError:
        pytest.skip("requires native POSIX flock")
    return fcntl
