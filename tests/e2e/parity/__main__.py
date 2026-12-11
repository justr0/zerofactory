"""``python -m tests.e2e.parity`` — the documented single-command entry."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before the first project import

from tests.e2e.parity.runner import main

if __name__ == "__main__":
    sys.exit(main())
