"""Exercise scheduled intake with a disposable board, queue, and Git seed."""

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from dispatcher import (
    native_intake_consumer,
    native_intake_queue,
    native_intake_status,
    native_lane,
)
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
        self.save_request(task, "submit")

    def submit_todo(self, task):
        self.sql(
            "INSERT INTO tasks "
            "(id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', 'todo', 'zf-builder', 1, 1)",
            task,
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in todo', 1)",
            task,
        )
        self.save_request(task, "submit-todo", "--profile-digest", self.digest)

    def save_request(self, task, action, *flags):
        status = native_intake_queue.main(
            [*self.queue_args(), action, "--task", task, "--profile", _PROFILE, *flags]
        )
        output = self.capsys.readouterr()
        assert status == 0, output.err

    def report_request(self):
        code = native_intake_queue.main([*self.queue_args(), "report"])
        output = self.capsys.readouterr()
        assert code == 0, output.err
        [entry] = json.loads(output.out)
        code = native_intake_status.main(
            [*self.queue_args(), "--attempts", str(self.attempts)]
        )
        output = self.capsys.readouterr()
        assert code == 0, output.err
        [status] = json.loads(output.out)["requests"]
        return entry, status

    def replace_hold_reason(self, task, reason):
        metadata = (
            {}
            if reason is None
            else {"blocked_reason": reason, "blocked_reason_type": "human-gate"}
        )
        self.sql(
            "UPDATE tasks SET blocked_reason = ?, metadata = ? WHERE id = ?",
            reason,
            json.dumps(metadata),
            task,
        )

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


@pytest.mark.parametrize("failure_type", [None, KeyboardInterrupt, RuntimeError])
def test_provisioning_failure_stops_helper_and_reaps_git(
    tmp_path, monkeypatch, failure_type
):
    open_process = subprocess.Popen
    process = None
    code = """
import os
import select
import sys

fd = int(sys.argv[1])
leader = os.pidfd_open(os.getpid())
if os.fork() != 0:
    os._exit(0)
poll = select.poll()
poll.register(leader, select.POLLIN)
if not poll.poll(2000):
    os._exit(1)
os.close(leader)
os.write(fd, os.getpgrp().to_bytes(8, "big"))
os.read(fd, 1)
"""
    observer, inherited = socket.socketpair()
    with observer, inherited:
        observer.settimeout(2)
        monkeypatch.setattr(
            native_intake_consumer,
            "_GIT",
            (sys.executable, "-c", code, str(inherited.fileno())),
        )

        def launch(*args, **kwargs):
            nonlocal process
            process = open_process(*args, **kwargs)
            inherited.close()
            assert observer.recv(8, socket.MSG_WAITALL) == process.pid.to_bytes(
                8, "big"
            )
            return process

        monkeypatch.setattr(native_intake_consumer.subprocess, "Popen", launch)
        if failure_type is not None:
            failure = failure_type("stdout interrupted")

            class InterruptingPoll(native_intake_consumer.PollSelector):
                def select(self, timeout=None):
                    raise failure

            monkeypatch.setattr(
                native_intake_consumer, "PollSelector", InterruptingPoll
            )

        expected = failure_type or native_intake_consumer._Refused
        try:
            with (
                native_intake_consumer._directory(tmp_path, private=False) as cwd,
                pytest.raises(expected) as caught,
            ):
                native_intake_consumer._git(
                    cwd,
                    "clone pinned seed",
                    inherited=(inherited.fileno(),),
                    remaining=lambda: 0.1 if failure_type is None else 30,
                )
            if failure_type is None:
                assert str(caught.value) == (
                    "offline Git timed out trying to clone pinned seed"
                )
            else:
                assert caught.value is failure

            # The readiness message identifies the disposable group and was
            # sent after its leader exited. Only the helper still held the socket.
            assert observer.recv(1) == b""
            with pytest.raises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)
        finally:
            observer.close()
            if process is not None:
                process.wait(timeout=2)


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


@pytest.mark.parametrize(
    "binding", ["matching", "other-path", "replacement-queue", "other-recipe"]
)
def test_todo_hold_requires_its_exact_queue_and_recipe(intake_consumer, binding):
    pilot = intake_consumer
    pilot.submit_todo("selected")
    if binding == "other-path":
        pilot.queue = pilot.queue.with_name("other")
        pilot.queue.mkdir(mode=0o700)
    elif binding == "replacement-queue":
        pilot.queue.rename(pilot.queue.with_name("previous-queue"))
        pilot.queue.mkdir(mode=0o700)
    elif binding == "other-recipe":
        (pilot.queue / "selected.json").unlink()
        pilot.recipe["builder_argv"].append("different-recipe")
        pilot.write_profile()
    if binding != "matching":
        pilot.save_request("selected", "submit")
    before = pilot.snapshot()

    report, status = pilot.report_request()
    result = pilot.run()

    if binding == "matching":
        assert (report["status"], status["status"]) == ("eligible", "queued")
        code, output = result
        assert code == 0, output.err
        assert json.loads(output.out)["status"] == "enrolled"
        assert pilot.admitted == ["selected"]
        assert list(pilot.attempts.iterdir()) == [pilot.attempts / "selected"]
    else:
        assert (report["status"], status["status"]) == ("rejected", "rejected")
        _assert_idle(result)
        assert not pilot.calls
        assert not list(pilot.attempts.iterdir())
    assert pilot.snapshot() == before


@pytest.mark.parametrize("damage", ["marker", "metadata", "history"])
def test_malformed_native_hold_never_reserves_an_attempt(intake_consumer, damage):
    pilot = intake_consumer
    pilot.submit_todo("selected")
    if damage == "marker":
        pilot.replace_hold_reason("selected", "Native intake queued:")
    elif damage == "metadata":
        pilot.sql("UPDATE tasks SET metadata = '{}' WHERE id = 'selected'")
    else:
        pilot.sql(
            "UPDATE task_activity SET actor = 'human' "
            "WHERE task_id = 'selected' AND action = 'status_change'"
        )
    before = pilot.snapshot()

    assert [entry["status"] for entry in pilot.report_request()] == ["rejected"] * 2
    _assert_idle(pilot.run())

    assert not pilot.calls
    assert not list(pilot.attempts.iterdir())
    assert pilot.snapshot() == before


@pytest.mark.parametrize("race", ["changed-hold", "ordinary-hold", "lost-request"])
def test_enrollment_guard_rechecks_saved_authority_after_clone(intake_consumer, race):
    pilot = intake_consumer
    if race == "lost-request":
        pilot.submit("selected")
    else:
        pilot.submit_todo("selected")

    def change_after_clone(args):
        if race == "lost-request":
            (pilot.queue / f"{args.task}.json").unlink()
        else:
            reason = (
                "Native intake queued: " + "f" * 64 if race == "changed-hold" else None
            )
            pilot.replace_hold_reason(args.task, reason)

    pilot.before_guard = change_after_clone

    code, output = pilot.run()

    assert code == 1
    assert "reservation retained" in output.err
    assert len(pilot.calls) == 1
    assert not pilot.admitted
    assert list(pilot.attempts.iterdir()) == [pilot.attempts / "selected"]
    _assert_idle(pilot.run())
    assert len(pilot.calls) == 1


@pytest.mark.parametrize(
    "key,duplicate",
    [
        ('"version": 1', r'"vers\u0069on": 2, "version": 1'),
        ('"task_creation": {', '"task_creation": {"created_at": 99, '),
    ],
    ids=["top-level", "nested"],
)
def test_ambiguous_saved_request_is_rejected_by_both_reports_and_consumer(
    intake_consumer, key, duplicate
):
    pilot = intake_consumer
    pilot.submit("selected")
    saved = pilot.queue / "selected.json"
    original = saved.read_text(encoding="utf-8")
    ambiguous = original.replace(key, duplicate, 1)
    assert ambiguous != original
    assert json.loads(ambiguous) == json.loads(original)
    saved.write_text(ambiguous, encoding="utf-8")
    before = pilot.snapshot()

    for entry in pilot.report_request():
        assert entry["status"] == "rejected"
        assert entry["reason"] == "saved request is not a valid private record"
    _assert_idle(pilot.run())

    assert not pilot.calls
    assert not list(pilot.attempts.iterdir())
    assert pilot.snapshot() == before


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
