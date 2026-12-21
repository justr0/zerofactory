"""Exercise scheduled intake with a disposable board, queue, and Git seed."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from dispatcher import native_intake_consumer, native_intake_queue, native_lane
from tests.unit.test_native_pipeline import _git

_PROFILE = "native-packaging-canary"
_URL = "https://example.invalid/code.git"
_UNIT = "zerofactory-native-intake-canary.service"


class IntakeConsumer:
    def __init__(self, tmp_path, db, seed, capsys, monkeypatch):
        self.db = db
        self.seed = seed
        self.capsys = capsys
        self.queue = tmp_path / "queue"
        self.queue.mkdir(mode=0o700)
        self.attempts = tmp_path / "attempts"
        self.attempts.mkdir(mode=0o700)
        self.profiles = tmp_path / "profiles.json"
        self.profiles.touch(mode=0o600)
        self.marker = tmp_path / "recipe-ran"
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(self.marker),
        ]
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": "main",
            "base_sha": _git(seed, "rev-parse", "HEAD"),
            "builder_argv": [*command, "builder-only-argument"],
            "check_argv": [*command, "check-only-argument"],
        }
        _git(seed, "remote", "add", "origin", _URL)
        self.write_profile()
        self.sql(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
        )
        self.sql(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('test', 'code', ?, 1, 1)",
            _URL,
        )
        self.create_hold("unrequested")
        self.calls = []
        self.admitted = []
        self.before_guard = None
        self.failure = None
        monkeypatch.setattr(native_intake_consumer, "_intake", self.intake)

    @property
    def digest(self):
        content = json.dumps(self.recipe, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(content.encode("ascii")).hexdigest()

    def write_profile(self):
        self.profiles.write_text(json.dumps({_PROFILE: self.recipe}), encoding="utf-8")

    def sql(self, statement, *params):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(statement, params)

    def snapshot(self):
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as conn:
            return tuple(conn.iterdump())

    def create_hold(self, task):
        self.sql(
            "INSERT INTO tasks "
            "(id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', 'blocked', 'human', 1, 1)",
            task,
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in blocked', 1)",
            task,
        )

    def replace_task(self, task):
        self.sql("DELETE FROM task_activity WHERE task_id = ?", task)
        self.sql("DELETE FROM tasks WHERE id = ?", task)
        self.create_hold(task)

    def submit(self, task):
        self.create_hold(task)
        status = native_intake_queue.main(
            [*self.queue_args(), "submit", "--task", task, "--profile", _PROFILE]
        )
        output = self.capsys.readouterr()
        assert status == 0, output.err

    def queue_args(self):
        return [
            "--db",
            str(self.db),
            "--queue",
            str(self.queue),
            "--profiles",
            str(self.profiles),
        ]

    def run(self, *, profile=_PROFILE, digest=None):
        status = native_intake_consumer.main(
            [
                *self.queue_args(),
                "--profile",
                profile,
                "--profile-digest",
                self.digest if digest is None else digest,
                "--seed",
                str(self.seed),
                "--attempts",
                str(self.attempts),
            ]
        )
        return status, self.capsys.readouterr()

    def intake(self, args, *, queue_guard, expected_base):
        self.calls.append((args, expected_base))
        if self.before_guard is not None:
            self.before_guard(args)
        with closing(native_lane._connect(args.db)) as conn, native_lane._write(conn):
            info = args.db.stat()
            queue_guard(conn, [str(args.db), info.st_dev, info.st_ino])
        self.admitted.append(args.task)
        if self.failure is not None:
            raise self.failure
        return {"task_id": args.task, "phase": "enrolled", "unit": _UNIT}


@pytest.fixture
def intake_consumer(tmp_path, initialized_db, git_repo, capsys, monkeypatch):
    return IntakeConsumer(tmp_path, initialized_db, git_repo, capsys, monkeypatch)


def _assert_idle(result):
    status, output = result
    assert status == 0, output.err
    assert json.loads(output.out)["status"] == "idle"


@pytest.mark.parametrize(
    "queue_case", ["empty", "stale", "policy", "repository", "base_sha", "profile"]
)
def test_no_eligible_saved_request_reserves_no_attempt(intake_consumer, queue_case):
    pilot = intake_consumer
    if queue_case != "empty":
        pilot.submit("selected")
    if queue_case == "stale":
        pilot.replace_task("selected")
    elif queue_case == "policy":
        pilot.sql("UPDATE boards SET automerge = 1 WHERE slug = 'test'")
    elif queue_case == "repository":
        pilot.sql("UPDATE board_repositories SET target_branch = 'other'")
    elif queue_case in {"base_sha", "profile"}:
        path = pilot.queue / "selected.json"
        request = json.loads(path.read_text(encoding="utf-8"))
        request[queue_case] = "a" * 40 if queue_case == "base_sha" else "other"
        path.write_text(json.dumps(request), encoding="utf-8")
    before = pilot.snapshot()

    _assert_idle(pilot.run())

    assert not pilot.calls
    assert not list(pilot.attempts.iterdir())
    assert pilot.snapshot() == before
    assert not pilot.marker.exists()


@pytest.mark.parametrize("wrong_pin", ["profile", "digest"])
def test_configured_profile_must_match_operator_pin(intake_consumer, wrong_pin):
    pilot = intake_consumer
    pilot.submit("selected")
    before = pilot.snapshot()
    overrides = {"profile": "other"} if wrong_pin == "profile" else {"digest": "f" * 64}

    status, _ = pilot.run(**overrides)

    assert status != 0
    assert not pilot.calls
    assert not list(pilot.attempts.iterdir())
    assert pilot.snapshot() == before


def test_seed_missing_pinned_base_never_reaches_enrollment(intake_consumer):
    pilot = intake_consumer
    pilot.recipe["base_sha"] = "a" * 40
    pilot.write_profile()
    pilot.submit("selected")
    before = pilot.snapshot()

    status, _ = pilot.run()

    assert status != 0
    assert not pilot.calls
    assert list(pilot.attempts.iterdir()) == [pilot.attempts / "selected"]
    assert pilot.snapshot() == before
    assert not pilot.marker.exists()


@pytest.mark.parametrize("second_request", [False, True], ids=["once", "at-most-one"])
def test_admits_explicit_request_at_pinned_base(intake_consumer, second_request):
    pilot = intake_consumer
    pilot.submit("selected")
    if second_request:
        pilot.submit("waiting")
    # The exact pinned commit is still available when the seed has moved ahead.
    _git(pilot.seed, "commit", "--allow-empty", "-m", "advance the seed")
    before = pilot.snapshot()

    status, output = pilot.run()

    assert status == 0, output.err
    result = json.loads(output.out)
    assert result["status"] == "enrolled"
    eligible = {"selected", "waiting"} if second_request else {"selected"}
    assert result["task_id"] in eligible
    assert pilot.admitted == [result["task_id"]]
    [(args, expected_base)] = pilot.calls
    assert expected_base == pilot.recipe["base_sha"]
    assert _git(args.workspace, "rev-parse", "HEAD") == expected_base
    assert args.builder_argv == pilot.recipe["builder_argv"]
    assert args.check_argv == pilot.recipe["check_argv"]
    assert {path.name for path in pilot.attempts.iterdir()} == {result["task_id"]}
    if not second_request:
        _assert_idle(pilot.run())
        assert pilot.admitted == ["selected"]
        assert len(pilot.calls) == 1
    assert pilot.snapshot() == before
    assert not pilot.marker.exists()


def test_ambiguous_failure_keeps_attempt_and_is_not_retried(intake_consumer):
    pilot = intake_consumer
    pilot.submit("selected")
    pilot.failure = subprocess.CalledProcessError(1, pilot.recipe["builder_argv"])
    before = pilot.snapshot()

    status, output = pilot.run()

    assert status != 0
    assert "builder-only-argument" not in output.out + output.err
    assert pilot.admitted == ["selected"]
    attempt = pilot.attempts / "selected"
    assert list(pilot.attempts.iterdir()) == [attempt]
    identity = attempt.stat()

    pilot.failure = None
    _assert_idle(pilot.run())

    assert len(pilot.calls) == 1
    assert list(pilot.attempts.iterdir()) == [attempt]
    assert (attempt.stat().st_dev, attempt.stat().st_ino) == (
        identity.st_dev,
        identity.st_ino,
    )
    assert pilot.snapshot() == before
    assert not pilot.marker.exists()


def test_enrollment_guard_rejects_creation_replaced_after_clone(intake_consumer):
    pilot = intake_consumer
    pilot.submit("selected")
    after_replacement = []

    def replace_after_clone(args):
        assert _git(args.workspace, "rev-parse", "HEAD") == pilot.recipe["base_sha"]
        pilot.replace_task(args.task)
        after_replacement.append(pilot.snapshot())

    pilot.before_guard = replace_after_clone

    status, _ = pilot.run()

    assert status != 0
    assert len(pilot.calls) == 1
    assert not pilot.admitted
    assert pilot.snapshot() == after_replacement[0]
    _assert_idle(pilot.run())
    assert len(pilot.calls) == 1
    assert not pilot.marker.exists()
