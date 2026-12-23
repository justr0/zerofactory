"""Verify the consumer's offline clone and checkout of a pinned intake base."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from . import native_intake_consumer as consumer
from . import native_intake_queue as queue
from . import native_lane as lane

# Do not let TMPDIR redirect scratch writes into the seed or operational state.
_SCRATCH_ROOT = Path("/tmp")


def _require_unprivileged_linux() -> None:
    if sys.platform != "linux" or os.geteuid() == 0:
        raise lane.LaneRefused("seed check requires an unprivileged Linux user")


def _probe(
    seed: Path,
    profile: dict,
    *,
    remaining=None,
    _seed_fds: tuple[int, int] | None = None,
) -> None:
    scratch_root = _SCRATCH_ROOT.resolve(strict=True)
    if scratch_root.is_relative_to(seed.resolve(strict=True)):
        raise lane.LaneRefused("scratch directory must be outside the seed")
    with tempfile.TemporaryDirectory(
        prefix="zerofactory-native-intake-seed-", dir=scratch_root
    ) as scratch:
        with consumer._directory(Path(scratch), private=True) as scratch_fd:
            if _seed_fds is None:
                consumer._clone(seed, scratch_fd, profile, remaining=remaining)
            else:
                consumer._clone(
                    seed, scratch_fd, profile, remaining=remaining, _seed_fds=_seed_fds
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profiles", required=True, type=Path)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--profile-digest", required=True)
    parser.add_argument("--seed", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.profiles.is_absolute() or not args.seed.is_absolute():
        parser.error("all path arguments must be absolute")
    if not queue._DIGEST.fullmatch(args.profile_digest):
        parser.error("--profile-digest must be 64 lowercase hexadecimal digits")

    try:
        _require_unprivileged_linux()
        profiles = queue._profiles(args.profiles)
        if set(profiles) != {args.profile}:
            raise lane.LaneRefused("configure exactly the selected profile")
        profile, digest = queue._profile(profiles, args.profile)
        if digest != args.profile_digest:
            raise lane.LaneRefused("configured profile digest does not match its pin")

        _probe(args.seed, profile)
    except lane.LaneRefused as error:
        print(f"native_intake_seed_check: {error}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError):
        print("native_intake_seed_check: cannot verify pinned seed", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "profile": args.profile,
                "base_sha": profile["base_sha"],
                "status": "verified",
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
