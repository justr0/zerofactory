import json
from contextlib import closing

from dispatcher import native_lane as lane
from tests.unit.native_test_support import _git

_TASK = "nominated"
_URL = "https://github.com/example/intake.git"
_INCARNATION = "c" * 32


def _write_private(path, content):
    path.touch(mode=0o600, exist_ok=True)
    path.write_bytes(content)


def _private_json(path, record):
    _write_private(path, json.dumps(record).encode("utf-8"))


def _enroll_job(args, *, attempt, base, queue_guard, expected_base):
    assert args.job_dir == attempt / "job"
    assert _git(args.workspace, "rev-parse", "HEAD") == expected_base == base
    state = args.job_dir / "state"
    state.mkdir(mode=0o700)
    with closing(lane._connect(args.db)) as conn, lane._write(conn):
        info = args.db.stat()
        queue_guard(conn, [str(args.db), info.st_dev, info.st_ino])
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, created_at) "
            "VALUES (?, 'test', ?, ?, ?, ?, 1, ?, ?, 'queued', 2)",
            (
                args.task,
                str(args.workspace),
                str(state),
                str(attempt / "cgroup"),
                _INCARNATION if args.task == _TASK else "b" * len(_INCARNATION),
                json.dumps(args.builder_argv),
                json.dumps(args.check_argv),
            ),
        )
    return {"phase": "queued", "unit": "disposable-native-intake.service"}
