"""Wait for the native scheduler acceptance test's local package."""

import time


# The runner launches two sandboxes, creates a Git bundle, and drains the cgroup.
_PACKAGE_TIMEOUT = 30
_POLL_INTERVAL = 0.02


def wait_for_package(
    observe, read_receipt, *, monotonic=time.monotonic, sleep=time.sleep
):
    deadline = monotonic() + _PACKAGE_TIMEOUT
    while True:
        phases = observe()
        phase = phases.get("native")
        if phase == "packaged":
            return phases
        if phase not in ("starting", "running"):
            reason = f"native package wait stopped at unexpected phase {phase!r}"
            break
        remaining = deadline - monotonic()
        if remaining <= 0:
            reason = f"native package wait timed out after {_PACKAGE_TIMEOUT}s"
            break
        sleep(min(_POLL_INTERVAL, remaining))

    try:
        receipt = read_receipt().strip()
    except FileNotFoundError:
        receipt = "absent"
    except OSError as error:
        receipt = f"unavailable ({error})"
    raise AssertionError(
        f"{reason}; last board snapshot: {phases!r}; broker receipt: {receipt}"
    )
