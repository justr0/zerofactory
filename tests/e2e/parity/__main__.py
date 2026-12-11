"""``python -m tests.e2e.parity`` — the documented single-command entry."""

from __future__ import annotations

import sys

# No bytecode writes outside the temp dir: set before the first project import.
sys.dont_write_bytecode = True

from tests.e2e.parity.runner import main

if __name__ == "__main__":
    sys.exit(main())
