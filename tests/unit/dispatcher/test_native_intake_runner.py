"""Exercise native intake recovery against disposable SQLite, Git and filesystem state."""

import errno
import hashlib
import json
import os
import sqlite3
from contextlib import closing

import pytest

from dispatcher import native_intake_consumer as consumer
from dispatcher import native_intake_queue as queue
from dispatcher import native_intake_runner as runner
from dispatcher import native_lane as lane
from native_pipeline import PACKAGE_BUNDLE_NAME
from tests.unit.test_native_pipeline import _git

_TASK = "nominated"
_PROFILE = "native-canary"
_URL = "https://github.com/example/intake.git"
_INCARNATION = "c" * 32


def _private_json(path, record):
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


class _Pilot:
    def __init__(self, tmp_path, db, seed, capsys, monkeypatch):
        self.db = db
        self.seed = seed
        self.capsys = capsys
        self.state = tmp_path / "state"
        self.queue = self.state / "queue"
        self.attempts = self.state / "attempts"
        self.attempt = self.attempts / _TASK
        self.saved = self.queue / f"{_TASK}.json"
        self.intent = self.state / "intent.json"
        self.profiles = tmp_path / "profiles.json"
        self.nomination = tmp_path / "nomination.json"
        for directory in (self.state, self.queue, self.attempts):
            directory.mkdir(mode=0o700)

        self.base = _git(seed, "rev-parse", "HEAD")
        self.public_base = self.base
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": "main",
            "base_sha": self.base,
            "builder_argv": ["/usr/bin/false", "builder-must-not-run"],
            "check_argv": ["/usr/bin/false", "check-must-not-run"],
        }
        _git(seed, "remote", "add", "origin", _URL)
        self.sql(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
        )
        self.sql(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, "
            "target_branch, created_at, updated_at) VALUES ('test', 'code', ?, 'main', 1, 1)",
            _URL,
        )
        self.sql(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, "
            "branch_name, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', 'todo', 'zf-builder', ?, 1, 1)",
            _TASK,
            f"task/{_TASK}",
        )
        self.creation_id = self.replace_creation_event()
        self.write_nomination()

        self.enrolls = []
        self.enrollment_failure = None
        real_enroll = consumer._enroll

        def enroll(args, attempts, task, *rest, **kwargs):
            self.enrolls.append(task)
            if self.enrollment_failure is not None:
                raise self.enrollment_failure
            return real_enroll(args, attempts, task, *rest, **kwargs)

        monkeypatch.setattr(runner, "target_head", self.target_head)
        monkeypatch.setattr(consumer, "_enroll", enroll)
        monkeypatch.setattr(consumer, "_intake", self.enroll_job)

    def sql(self, statement, *values):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, values).fetchall()

    def replace_creation_event(self):
        self.sql(
            "DELETE FROM task_activity WHERE task_id = ? AND action = 'create'", _TASK
        )
        [(event_id,)] = self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in todo', 1) RETURNING id",
            _TASK,
        )
        return event_id

    def write_nomination(self, *, base=None):
        if base is not None:
            self.recipe["base_sha"] = base
        _private_json(self.profiles, {_PROFILE: self.recipe})
        recipe = json.dumps(self.recipe, sort_keys=True, separators=(",", ":"))
        self.digest = hashlib.sha256(recipe.encode("ascii")).hexdigest()
        _private_json(
            self.nomination,
            {
                "task_id": _TASK,
                "profile": _PROFILE,
                "profile_digest": self.digest,
                "base_sha": self.recipe["base_sha"],
                "task_creation": {"created_at": 1, "event_id": self.creation_id},
            },
        )

    def snapshot(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return tuple(conn.iterdump())

    def target_head(self, git_url, target_branch, *, timeout=None):
        assert (git_url, target_branch) == (_URL, "main")
        return self.public_base

    def enroll_job(self, args, *, queue_guard, expected_base):
        assert args.job_dir == self.attempt / "job"
        assert _git(args.workspace, "rev-parse", "HEAD") == expected_base == self.base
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
                    str(self.attempt / "cgroup"),
                    _INCARNATION if args.task == _TASK else "b" * len(_INCARNATION),
                    json.dumps(args.builder_argv),
                    json.dumps(args.check_argv),
                ),
            )
        return {"phase": "queued", "unit": "disposable-native-intake.service"}

    def run(self):
        status = runner.main(
            [
                value
                for name in ("db", "profiles", "seed", "nomination", "state")
                for value in (f"--{name}", str(getattr(self, name)))
            ]
        )
        return status, self.capsys.readouterr()

    def success(self, expected_status):
        status, output = self.run()
        assert status == 0, output.err
        result = json.loads(output.out)
        assert (result["task_id"], result["status"]) == (_TASK, expected_status)
        return result

    def refusal(self):
        status, output = self.run()
        assert (status, output.out) == (1, "")
        assert output.err.strip()

    def assert_no_attempt(self):
        assert not list(self.attempts.iterdir())
        assert self.sql("SELECT task_id FROM native_jobs") == []
        assert self.enrolls == []


@pytest.fixture
def pilot(tmp_path, initialized_db, git_repo, capsys, monkeypatch):
    return _Pilot(tmp_path, initialized_db, git_repo, capsys, monkeypatch)


def _unexpected_target(*args):
    pytest.fail("inspecting a recorded enrollment must not consult the public target")


def test_duplicate_invocations_inspect_one_enrollment(pilot, monkeypatch):
    pilot.success("enrolled")
    saved = pilot.saved.read_bytes()
    attempt_inode = pilot.attempt.stat().st_ino
    monkeypatch.setattr(runner, "target_head", _unexpected_target)

    board = pilot.snapshot()
    pilot.success("enrolled")
    assert pilot.snapshot() == board
    for phase, admission in (("starting", 0), ("running", 1)):
        pilot.sql(
            "UPDATE native_jobs SET phase = ?, runner_admission_version = ?",
            phase,
            admission,
        )
        board = pilot.snapshot()
        pilot.success(phase)
        assert pilot.snapshot() == board

    assert pilot.enrolls == [_TASK]
    assert pilot.saved.read_bytes() == saved
    assert pilot.attempt.stat().st_ino == attempt_inode
    assert pilot.sql("SELECT task_id FROM native_jobs") == [(_TASK,)]
    assert pilot.sql("SELECT status, assignee, branch_name, pr_url FROM tasks") == [
        ("blocked", "human", None, None)
    ]


@pytest.mark.parametrize("change", ["timestamp", "audit-event", "at-submit"])
def test_nominated_creation_must_match_before_holding(pilot, monkeypatch, change):
    if change == "timestamp":
        pilot.sql("UPDATE tasks SET created_at = 2, updated_at = 2")
    elif change == "audit-event":
        assert pilot.replace_creation_event() != pilot.creation_id
    else:
        submit_todo = queue._submit_todo

        def replace_then_submit(*args, **kwargs):
            assert pilot.replace_creation_event() != pilot.creation_id
            return submit_todo(*args, **kwargs)

        monkeypatch.setattr(queue, "_submit_todo", replace_then_submit)

    pilot.refusal()
    actions = pilot.sql("SELECT id, action FROM task_activity")
    assert len(actions) == 1 and actions[0][1] == "create"
    if change == "at-submit":
        assert actions[0][0] != pilot.creation_id
    assert pilot.sql(
        "SELECT status, assignee, branch_name, blocked_reason FROM tasks"
    ) == [("todo", "zf-builder", f"task/{_TASK}", None)]
    assert not list(pilot.queue.iterdir())
    pilot.assert_no_attempt()


@pytest.mark.parametrize("base_case", ["stale", "unknown-target", "missing-from-seed"])
def test_unverified_base_never_holds_task_or_reserves_attempt(pilot, base_case):
    other = "b" * 40
    if base_case == "missing-from-seed":
        pilot.write_nomination(base=other)
    pilot.public_base = None if base_case == "unknown-target" else other
    board = pilot.snapshot()

    pilot.refusal()

    assert pilot.snapshot() == board
    assert not pilot.intent.exists()
    assert not list(pilot.queue.iterdir())
    pilot.assert_no_attempt()


@pytest.mark.parametrize("crash", ["before-hold-commit", "before-queue", "after-queue"])
def test_crash_at_submit_boundary_recovers_exact_intent(pilot, monkeypatch, crash):
    name = "_hold_todo" if crash == "before-hold-commit" else "_submit"
    original = getattr(queue, name)

    def interrupted(*args, **kwargs):
        if crash != "before-queue":
            original(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted submission")

    with monkeypatch.context() as fault:
        fault.setattr(queue, name, interrupted)
        pilot.refusal()

    pilot.assert_no_attempt()
    intent = pilot.intent.read_bytes()
    saved_inode = pilot.saved.stat().st_ino if pilot.saved.exists() else None
    assert (saved_inode is not None) == (crash == "after-queue")
    assert pilot.sql("SELECT status FROM tasks") == [
        ("todo" if crash == "before-hold-commit" else "blocked",)
    ]

    pilot.success("enrolled")

    assert pilot.intent.read_bytes() == intent
    if saved_inode is not None:
        assert pilot.saved.stat().st_ino == saved_inode
    assert pilot.enrolls == [_TASK]
    assert pilot.sql("SELECT action, details FROM task_activity ORDER BY id") == [
        ("create", "Task created in todo"),
        ("status_change", "todo -> blocked"),
    ]
    assert pilot.sql("SELECT task_id FROM native_jobs") == [(_TASK,)]


def test_resuming_runner_preserves_nomination_at_queue_reservation_name(
    pilot, monkeypatch
):
    def interrupt_request(*args, **kwargs):
        raise OSError(errno.ENOSPC, "request could not be written")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt_request)
        pilot.refusal()
    assert pilot.sql("SELECT status, assignee FROM tasks") == [("blocked", "human")]
    pilot.nomination = pilot.nomination.rename(pilot.saved.with_suffix(".json.tmp"))
    nomination = pilot.nomination.read_bytes()
    intent = pilot.intent.read_bytes()
    board = pilot.snapshot()

    status, output = pilot.run()

    assert (status, output.out) == (1, "")
    assert "conflicts with a configured input" in output.err
    assert pilot.snapshot() == board
    assert list(pilot.queue.iterdir()) == [pilot.nomination]
    assert pilot.nomination.read_bytes() == nomination
    assert pilot.intent.read_bytes() == intent
    pilot.assert_no_attempt()


def test_recovered_request_requires_queue_sync_before_reservation(pilot, monkeypatch):
    queue_identity = pilot.queue.stat()
    fsync = os.fsync

    def fail_queue_sync(fd):
        if os.path.samestat(os.fstat(fd), queue_identity):
            raise OSError(errno.EIO, "pending queue sync failed")
        fsync(fd)

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", fail_queue_sync)
        # The first failed sync leaves the final request name visible, like an
        # interruption between linking the request and syncing the directory.
        status, output = pilot.run()
        assert (status, output.out) == (1, "")
        assert "pending queue sync failed" in output.err
        pilot.assert_no_attempt()
        assert pilot.sql("SELECT status, assignee FROM tasks") == [
            ("blocked", "human"),
        ]
        board = pilot.snapshot()
        saved = pilot.saved.read_bytes()
        saved_inode = pilot.saved.stat().st_ino
        intent = pilot.intent.read_bytes()

        status, output = pilot.run()
        assert (status, output.out) == (1, "")
        assert "pending queue sync failed" in output.err
        pilot.assert_no_attempt()
        assert pilot.snapshot() == board
        assert pilot.saved.read_bytes() == saved
        assert pilot.saved.stat().st_ino == saved_inode
        assert pilot.intent.read_bytes() == intent

    pilot.success("enrolled")
    assert pilot.enrolls == [_TASK]
    assert pilot.saved.stat().st_ino == saved_inode


def test_runner_rejects_unrelated_queue_file_after_submit(pilot, monkeypatch):
    submit_todo = queue._submit_todo
    unrelated = pilot.queue / "unrelated.json"

    def submit_then_add_unrelated_request(*args, **kwargs):
        result = submit_todo(*args, **kwargs)
        _private_json(unrelated, {})
        return result

    def unexpected_consume(*args, **kwargs):
        pytest.fail("runner must refuse extra queue entries before calling consumer")

    monkeypatch.setattr(queue, "_submit_todo", submit_then_add_unrelated_request)
    monkeypatch.setattr(consumer, "_consume", unexpected_consume)

    status, output = pilot.run()

    assert (status, output.out) == (1, "")
    assert "runner state contains another request, attempt, or file" in output.err
    assert pilot.saved.is_file()
    assert unrelated.read_text(encoding="utf-8") == "{}"
    pilot.assert_no_attempt()


def test_runner_rejects_unrelated_attempt_after_enrollment(pilot, monkeypatch):
    consume = consumer._consume
    unrelated = pilot.attempts / "unrelated"

    def consume_then_add_unrelated_attempt(*args, **kwargs):
        enrolled = consume(*args, **kwargs)
        unrelated.mkdir(mode=0o700)
        return enrolled

    monkeypatch.setattr(consumer, "_consume", consume_then_add_unrelated_attempt)

    status, output = pilot.run()

    assert (status, output.out) == (1, "")
    assert "runner state contains another request, attempt, or file" in output.err
    assert unrelated.is_dir()
    assert pilot.enrolls == [_TASK]
    assert pilot.sql("SELECT task_id FROM native_jobs") == [(_TASK,)]


@pytest.mark.parametrize("changed", ["public-head", "ambiguous-request"])
def test_retry_revalidates_head_and_saved_request_before_reservation(
    pilot, monkeypatch, changed
):
    submit = queue._submit

    def publish_then_interrupt(*args, **kwargs):
        submit(*args, **kwargs)
        raise OSError(errno.EIO, "interrupted after queue publication")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", publish_then_interrupt)
        pilot.refusal()
    board = pilot.snapshot()
    saved = pilot.saved.read_bytes()

    if changed == "public-head":
        pilot.public_base = "b" * 40
        observed = saved
    else:
        observed = saved.replace(b'"version": 1', b'"version": 2, "version": 1', 1)
        assert observed != saved
        pilot.saved.write_bytes(observed)

    pilot.refusal()

    assert pilot.snapshot() == board
    assert pilot.saved.read_bytes() == observed
    pilot.assert_no_attempt()

    pilot.public_base = pilot.base
    if changed == "ambiguous-request":
        pilot.saved.write_bytes(saved)
    pilot.success("enrolled")
    assert pilot.enrolls == [_TASK]


def test_durable_reservation_without_native_job_is_never_retried(pilot):
    pilot.enrollment_failure = OSError(errno.EIO, "lost enrollment outcome")
    pilot.refusal()
    assert pilot.enrolls == [_TASK]
    assert list(pilot.attempt.iterdir()) == []
    assert pilot.sql("SELECT task_id FROM native_jobs") == []
    board = pilot.snapshot()
    request = pilot.saved.read_bytes()
    attempt_inode = pilot.attempt.stat().st_ino

    pilot.enrollment_failure = None
    pilot.refusal()

    assert pilot.enrolls == [_TASK]
    assert pilot.snapshot() == board
    assert pilot.saved.read_bytes() == request
    assert pilot.attempt.stat().st_ino == attempt_inode
    assert list(pilot.attempt.iterdir()) == []


def test_foreign_hold_with_exact_submit_todo_reason_is_not_adopted(pilot, monkeypatch):
    def interrupt_submit(*args, **kwargs):
        raise OSError(errno.EIO, "left an independently committed hold")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt_submit)
        status = queue.main(
            [
                "--db",
                str(pilot.db),
                "--queue",
                str(pilot.queue),
                "--profiles",
                str(pilot.profiles),
                "submit-todo",
                "--task",
                _TASK,
                "--profile",
                _PROFILE,
                "--profile-digest",
                pilot.digest,
            ]
        )
    output = pilot.capsys.readouterr()
    assert status == 1, output.err
    assert pilot.sql("SELECT status, assignee FROM tasks") == [("blocked", "human")]
    assert not pilot.intent.exists()
    board = pilot.snapshot()

    pilot.refusal()
    pilot.refusal()

    assert pilot.snapshot() == board
    assert not pilot.intent.exists()
    assert not list(pilot.queue.iterdir())
    pilot.assert_no_attempt()


@pytest.mark.parametrize("directory", ["queue", "attempts"])
def test_recovery_refuses_replaced_private_directory(pilot, monkeypatch, directory):
    def interrupt_submit(*args, **kwargs):
        raise OSError(errno.EIO, "interrupted before queue publication")

    with monkeypatch.context() as fault:
        fault.setattr(queue, "_submit", interrupt_submit)
        pilot.refusal()
    original = getattr(pilot, directory)
    moved = pilot.state.parent / f"moved-{directory}"
    original.rename(moved)
    original.mkdir(mode=0o700)
    board = pilot.snapshot()
    intent = pilot.intent.read_bytes()

    pilot.refusal()

    assert pilot.snapshot() == board
    assert pilot.intent.read_bytes() == intent
    assert not list(original.iterdir())
    assert not list(moved.iterdir())
    assert not list(pilot.queue.iterdir())
    pilot.assert_no_attempt()


@pytest.mark.parametrize(
    "artifact", ["exact", "wrong-base", "truncated", "missing-head"]
)
def test_packaged_reports_only_verified_real_bundle(pilot, monkeypatch, artifact):
    pilot.success("enrolled")
    workspace = pilot.attempt / "checkout"
    readme = workspace / "README.md"
    _git(workspace, "config", "user.name", "Packager")
    _git(workspace, "config", "user.email", "packager@example.invalid")
    if artifact == "wrong-base":
        readme.write_text("intervening change\n", encoding="utf-8")
        _git(workspace, "commit", "-am", "Different base")
    readme.write_text("packaged change\n", encoding="utf-8")
    _git(workspace, "commit", "-am", "Package build")
    head = _git(workspace, "rev-parse", "HEAD")
    bundle = workspace / ".git" / PACKAGE_BUNDLE_NAME
    _git(workspace, "bundle", "create", str(bundle), "HEAD^..HEAD")
    if artifact == "truncated":
        header, _, _ = bundle.read_bytes().partition(b"\n\n")
        bundle.write_bytes(header + b"\n\n")
    elif artifact == "missing-head":
        # Preserve the detached HEAD pointer and the intact bundle.
        (workspace / ".git" / "objects" / head[:2] / head[2:]).unlink()
    _private_json(
        pilot.attempt / "job" / "state" / "pipeline.json",
        {"incarnation": _INCARNATION, "number": 3, "phase": "package_ok"},
    )
    pilot.sql("UPDATE native_jobs SET phase = 'packaged', drained = 1")
    monkeypatch.setattr(runner, "target_head", _unexpected_target)
    board = pilot.snapshot()

    if artifact != "exact":
        pilot.refusal()
    else:
        result = pilot.success("packaged")
        assert (result["commit"], result["base_sha"], result["bundle"]) == (
            head,
            pilot.base,
            str(bundle),
        )

    assert pilot.enrolls == [_TASK]
    assert pilot.snapshot() == board
