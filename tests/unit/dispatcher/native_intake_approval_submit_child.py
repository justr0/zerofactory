import os
import sqlite3
import sys
from contextlib import closing
from functools import partial
from pathlib import Path

from dispatcher import native_intake_approval_launcher as launcher
from dispatcher import native_intake_approval_record as approval_record
from dispatcher import native_intake_approval_submit as submit
from dispatcher import native_intake_consumer as consumer
from dispatcher import native_intake_runner as runner
from native_pipeline import PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.native_intake_fixture_support import (
    _URL,
    _enroll_job,
    _private_json,
    _write_private,
)
from tests.unit.native_test_support import _git


def _package_at_broker_boundary(args, *, queue_guard, expected_base, base, pause):
    if pause:
        print(os.getpid(), flush=True)
        assert sys.stdin.readline() == "continue\n"
    result = _enroll_job(
        args,
        attempt=args.job_dir.parent,
        base=base,
        queue_guard=queue_guard,
        expected_base=expected_base,
    )
    workspace = args.workspace
    _git(workspace, "config", "user.name", "Packager")
    _git(workspace, "config", "user.email", "packager@example.invalid")
    (workspace / "README.md").write_text(f"Package for {args.task}\n", encoding="utf-8")
    _git(workspace, "commit", "-am", f"Package {args.task}")
    bundle = workspace / ".git" / PACKAGE_BUNDLE_NAME
    _git(workspace, "bundle", "create", str(bundle), "HEAD^..HEAD")
    with closing(sqlite3.connect(args.db)) as conn, conn:
        [(incarnation,)] = conn.execute(
            "UPDATE native_jobs SET phase = 'packaged', drained = 1 "
            "WHERE task_id = ? RETURNING incarnation",
            (args.task,),
        ).fetchall()
        _private_json(
            args.job_dir / "state" / "pipeline.json",
            {"incarnation": incarnation, "number": 3, "phase": "package_ok"},
        )
    return result


def _displaced_lane(path):
    return path.with_name("displaced lane")


def _swap_lane(path, digest):
    path.rename(_displaced_lane(path))
    for directory in (path, path / "approvals", path / "inbox", path / "receipts"):
        directory.mkdir(mode=0o700)
    (path / "approvals" / digest).mkdir(mode=0o700)
    _write_private(path / "armed", b"")


def _child_submit(lane, digest, *, base, fault):
    if base is not None:
        # Replace only the remote lookup and keeper boundary, not the verifier.
        def target_head(url, branch, *, timeout=None):
            assert (url, branch) == (_URL, "main")
            return base

        runner.target_head = target_head
        consumer._intake = partial(
            _package_at_broker_boundary, base=base, pause=fault == "pause"
        )

    if fault == "swap-before-record":
        real_record = approval_record._record_and_deliver

        def swap_then_record(*args, **kwargs):
            _swap_lane(Path(lane), digest)
            return real_record(*args, **kwargs)

        approval_record._record_and_deliver = swap_then_record
    elif fault in {"swap-before-launch", "interrupt", "lose-completion", "no-launch"}:
        real_launch = launcher._launch

        def inject_at_launch(*args, **kwargs):
            if fault == "no-launch":
                print("unexpected launcher invocation", flush=True)
                raise AssertionError("refused submission must not launch")
            if fault == "interrupt":
                raise KeyboardInterrupt("before staging")
            if fault == "swap-before-launch":
                _swap_lane(Path(lane), digest)
            result = real_launch(*args, **kwargs)
            if fault == "lose-completion":
                assert result["status"] == "packaged"
                raise KeyboardInterrupt("after retirement")
            return result

        launcher._launch = inject_at_launch

    return submit.main()


if __name__ == "__main__":
    raise SystemExit(submit.main())
