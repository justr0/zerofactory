"""Exercise the operator report against an isolated board and saved requests."""

import io
import json
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from dispatcher import (
    native_intake_monitor,
    native_intake_queue,
    native_intake_status,
    native_intake_target,
)

_PROFILE = "local-check"
_BASE = "a" * 40
_OTHER_BASE = "b" * 40
_URL = "https://github.com/example/code.git"
_BRANCH = "main"
_PRIVATE_ARG = "private-recipe-argument"
_PRIVATE_TASK_TEXT = "private-task-description"


def _files_at(path):
    paths = [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]
    entries = []
    for entry in paths:
        info = entry.stat()
        data = entry.read_bytes() if entry.is_file() else None
        entries.append((entry, info.st_ino, info.st_mode, info.st_mtime_ns, data))
    return entries


class IntakeStatus:
    def __init__(self, tmp_path, db, capsys):
        self.db = db
        self.capsys = capsys
        self.queue = tmp_path / "queue"
        self.queue.mkdir(mode=0o700)
        self.attempts = tmp_path / "attempts"
        self.attempts.mkdir(mode=0o700)
        self.profiles = tmp_path / "profiles.json"
        self.profiles.touch(mode=0o600)
        self.recipe_marker = tmp_path / "recipe-ran"
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(self.recipe_marker),
            _PRIVATE_ARG,
        ]
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": _BRANCH,
            "base_sha": _BASE,
            "builder_argv": command,
            "check_argv": command,
        }
        self.write_profiles({_PROFILE: self.recipe})
        self.sql(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
        )
        self.sql(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, target_branch, created_at, updated_at) "
            "VALUES ('test', 'code', ?, ?, 1, 1)",
            _URL,
            _BRANCH,
        )

    def write_profiles(self, profiles):
        self.profiles.write_text(json.dumps(profiles), encoding="utf-8")

    def sql(self, statement, *args):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(statement, args)

    def create_hold(self, task):
        self.sql(
            "INSERT INTO tasks "
            "(id, title, description, board_slug, repo_alias, status, assignee, "
            "created_at, updated_at) "
            "VALUES (?, 'Intake', ?, 'test', 'code', 'blocked', 'human', 1, 1)",
            task,
            _PRIVATE_TASK_TEXT,
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in blocked', 1)",
            task,
        )

    def save(self, task):
        self.create_hold(task)
        result = native_intake_queue.main(
            [*self.queue_args(), "submit", "--task", task, "--profile", _PROFILE]
        )
        output = self.capsys.readouterr()
        assert result == 0, output.err

    def reserve(self, task):
        marker = self.attempts / task
        marker.mkdir(mode=0o700)
        return marker

    def insert_native(
        self, task, attempt, phase, *, state=None, reason=None, drained=False
    ):
        self.sql(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, drained, "
            "reason, created_at) VALUES (?, 'test', ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 2)",
            task,
            str(attempt / "checkout"),
            str(state or attempt / "job" / "state"),
            str(attempt / "cgroup"),
            "c" * 32,
            json.dumps(self.recipe["builder_argv"]),
            json.dumps(self.recipe["check_argv"]),
            phase,
            int(drained),
            reason,
        )

    def retire(self, task, broker_phase):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, state, "
                "cgroup, incarnation, generation, builder_argv, check_argv, phase, "
                "cancel_requested, drained, reason, created_at, runner_start_deadline_ns, "
                "runner_start_lock, runner_admission_version, broker_number, broker_phase, "
                "retired_at) SELECT native_jobs.*, 3, ?, 3 "
                "FROM native_jobs WHERE task_id = ?",
                (broker_phase, task),
            )
            conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (task,))

    def queue_args(self):
        return [
            "--db",
            str(self.db),
            "--queue",
            str(self.queue),
            "--profiles",
            str(self.profiles),
        ]

    def snapshot(self):
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as conn:
            database = tuple(conn.iterdump())
        inputs = self.db, self.queue, self.profiles, self.attempts
        return database, [_files_at(path) for path in inputs]

    def report(self, *flags):
        before = self.snapshot()
        code = native_intake_status.main(
            [*self.queue_args(), "--attempts", str(self.attempts), *flags]
        )
        output = self.capsys.readouterr()
        assert code == 0, output.err
        assert self.snapshot() == before
        assert not self.recipe_marker.exists()
        for token in (_PRIVATE_ARG, _PRIVATE_TASK_TEXT, str(self.recipe_marker)):
            assert token not in output.out + output.err
        return json.loads(output.out)


@pytest.fixture
def intake_status(tmp_path, initialized_db, capsys):
    return IntakeStatus(tmp_path, initialized_db, capsys)


def test_monitor_recovery_drill_observes_attempt_then_hold_then_drain(
    intake_status, tmp_path, monkeypatch
):
    status = intake_status
    task = "ambiguous-attempt"
    status.save(task)
    attempt = status.reserve(task)
    state = tmp_path / "monitor"
    state.mkdir(mode=0o700)

    def healthy(
        _,
        *,
        consumer_alarm_active=False,
        consumer_completed=False,
        consumer_failure_reason=None,
        consumer_exit_usec=0,
    ):
        return {}, False, None, 0

    now = 1_000
    monkeypatch.setattr(native_intake_status, "target_head", lambda *_: _BASE)
    monkeypatch.setattr(native_intake_monitor, "_health", healthy)
    monkeypatch.setattr(
        native_intake_monitor, "boot_id", lambda: "11111111-1111-1111-1111-111111111111"
    )
    monkeypatch.setattr(
        native_intake_monitor, "time", SimpleNamespace(time=lambda: now)
    )

    def observe():
        before = status.snapshot()
        result = native_intake_monitor.main(
            [
                *status.queue_args(),
                "--attempts",
                str(status.attempts),
                "--state",
                str(state),
            ]
        )
        output = status.capsys.readouterr()
        assert result == 0 and output.err == ""
        assert status.snapshot() == before
        assert not status.recipe_marker.exists()
        events = [json.loads(line) for line in output.out.splitlines()]
        assert all(event["subject"] == task for event in events)
        return {(event["event"], event["kind"]): event["reason"] for event in events}

    assert observe() == {}
    now += 601
    assert set(observe()) == {("alert", "attempted")}

    status.insert_native(task, attempt, "held", reason="runner_start_unconfirmed")
    held = observe()
    assert set(held) == {("resolved", "attempted"), ("alert", "held")}
    assert held["alert", "held"] == "runner_start_unconfirmed"
    assert observe() == {}

    status.sql(
        "UPDATE native_jobs SET phase = 'packaged', drained = 1, reason = NULL WHERE task_id = ?",
        task,
    )
    assert set(observe()) == {("resolved", "held")}
    assert observe() == {}


def _request(task, status, **fields):
    return {
        "task_id": task,
        "profile": _PROFILE,
        "base_sha": _BASE,
        "status": status,
        **fields,
    }


def _profile(name, base, target, status, *, branch=_BRANCH):
    return {
        "profile": name,
        "target_branch": branch,
        "base_sha": base,
        "target_sha": target,
        "base_status": status,
    }


def test_default_status_is_offline_and_only_reports_saved_requests(
    intake_status, monkeypatch
):
    def forbidden_lookup(*_):
        pytest.fail("default intake status attempted a target lookup")

    monkeypatch.setattr(native_intake_status, "target_head", forbidden_lookup)
    status = intake_status
    status.create_hold("unrequested")
    for task in ("z-queued", "m-rejected", "b-partial-attempt", "a-attempted"):
        status.save(task)
    status.reserve("a-attempted")
    (status.reserve("b-partial-attempt") / "checkout").mkdir(mode=0o700)
    status.sql(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES ('m-rejected', 'worker', 'start', 'Prior work', 2)"
    )

    report = status.report()

    assert report["profiles"] == [_profile(_PROFILE, _BASE, None, "unchecked")]
    attempted, partial, rejected, queued = report["requests"]
    for entry, task in ((attempted, "a-attempted"), (partial, "b-partial-attempt")):
        entry.pop("reason", None)
        assert entry == _request(task, "attempted")
    assert rejected.pop("reason")
    assert rejected == _request("m-rejected", "rejected")
    assert queued == _request("z-queued", "queued")


@pytest.mark.parametrize(
    ("phase", "expected", "drained", "reason"),
    [
        ("queued", "enrolled", False, None),
        ("starting", "starting", False, None),
        ("running", "running", False, None),
        ("held", "held", False, "build_failed"),
        ("packaged", "packaged", True, None),
        ("cancelled", "cancelled", True, None),
        ("held", "retired", True, "incomplete"),
        ("packaged", "retired", True, None),
        ("cancelled", "retired", True, None),
    ],
)
def test_reports_exact_owned_native_lifecycle(
    intake_status, phase, expected, drained, reason
):
    status = intake_status
    status.save("owned")
    status.insert_native(
        "owned", status.reserve("owned"), phase, reason=reason, drained=drained
    )
    if expected == "retired":
        status.retire("owned", "incomplete" if phase == "held" else phase)
    if expected in {"running", "retired"}:
        status.write_profiles({})

    (entry,) = status.report()["requests"]

    fields = {"drained": drained}
    if reason:
        fields["reason"] = reason
    if expected == "retired":
        fields["retired_phase"] = phase
    assert entry["drained"] is drained
    assert entry == _request("owned", expected, **fields)


@pytest.mark.parametrize("mismatch", ["no-marker", "wrong-workspace", "wrong-state"])
def test_saved_request_never_claims_manual_native_row(intake_status, mismatch):
    status = intake_status
    status.save("manual")
    attempt = status.attempts / "manual"
    if mismatch != "no-marker":
        status.reserve("manual")
    workspace_parent = attempt / "other" if mismatch == "wrong-workspace" else attempt
    state = attempt / "job" / "state"
    if mismatch == "wrong-state":
        state = attempt / "other-state"
    status.insert_native("manual", workspace_parent, "running", state=state)

    (entry,) = status.report()["requests"]

    assert entry.pop("reason")
    assert entry == _request("manual", "rejected")


def test_saved_request_is_reported_even_without_configured_profiles(intake_status):
    status = intake_status
    status.save("saved")
    status.write_profiles({})

    report = status.report()

    assert report["profiles"] == []
    (entry,) = report["requests"]
    assert entry.pop("reason")
    assert entry == _request("saved", "rejected")


def test_target_check_compares_individual_pins_and_deduplicates_repo_target(
    intake_status, monkeypatch
):
    def response_for(request):
        branch = request.full_url.rsplit("/", 1)[-1]
        sha = _OTHER_BASE if branch == _BRANCH else _BASE
        return _target_response(branch, sha=sha)

    opener = GitHubOpener(response_for)
    monkeypatch.setattr(native_intake_target, "_OPENER", opener)
    status = intake_status
    status.save("saved")
    status.write_profiles(
        {
            "z-other-target": status.recipe | {"target_branch": "release"},
            _PROFILE: status.recipe,
            "a-other-pin": status.recipe
            | {
                "base_sha": _OTHER_BASE,
                "git_url": "https://github.com/EXAMPLE/Code",
            },
        }
    )

    report = status.report("--check-base")

    endpoint = "https://api.github.com/repos/example/code/git/ref/heads"
    requests = sorted(
        (req.get_method(), req.full_url.lower()) for req in opener.requests
    )
    assert requests == [
        ("GET", f"{endpoint}/{_BRANCH}"),
        ("GET", f"{endpoint}/release"),
    ]
    assert report == {
        "profiles": [
            _profile("a-other-pin", _OTHER_BASE, _OTHER_BASE, "current"),
            _profile(_PROFILE, _BASE, _OTHER_BASE, "stale"),
            _profile("z-other-target", _BASE, _BASE, "current", branch="release"),
        ],
        "requests": [_request("saved", "queued")],
    }


def test_stale_profile_is_reported_with_empty_queue(intake_status, monkeypatch):
    monkeypatch.setattr(native_intake_status, "target_head", lambda *_: _OTHER_BASE)

    assert intake_status.report("--check-base") == {
        "profiles": [_profile(_PROFILE, _BASE, _OTHER_BASE, "stale")],
        "requests": [],
    }


def test_unavailable_target_is_unknown_and_does_not_change_queued_status(
    intake_status, monkeypatch
):
    monkeypatch.setattr(native_intake_status, "target_head", lambda *_: None)
    intake_status.save("saved")

    report = intake_status.report("--check-base")

    (profile,) = report["profiles"]
    profile.pop("reason", None)
    assert profile == _profile(_PROFILE, _BASE, None, "unknown")
    assert report["requests"] == [_request("saved", "queued")]


class GitHubOpener:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        response = self.response(request) if callable(self.response) else self.response
        return io.BytesIO(response)


def _target_response(branch, sha=_BASE, kind="commit"):
    return json.dumps(
        {"ref": f"refs/heads/{branch}", "object": {"type": kind, "sha": sha}}
    ).encode()


def test_github_target_verifier_reads_exact_escaped_public_ref(monkeypatch):
    branch = "release/topic#part"
    opener = GitHubOpener(_target_response(branch))
    monkeypatch.setattr(native_intake_target, "_OPENER", opener)

    assert native_intake_target.target_head(_URL, branch) == _BASE

    (request,) = opener.requests
    assert request.get_method() == "GET"
    assert request.full_url == (
        "https://api.github.com/repos/example/code/git/ref/heads/release/topic%23part"
    )
    assert not request.has_header("Authorization")
    assert not request.has_header("Cookie")
    assert request.data is None


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/example/code.git",
        "http://github.com/example/code.git",
        "https://user@github.com/example/code.git",
        "https://github.com/example/code.git?query=value",
        "git@github.com:example/code.git",
    ],
)
def test_github_target_verifier_does_not_contact_unsupported_urls(monkeypatch, url):
    opener = GitHubOpener(_target_response(_BRANCH))
    monkeypatch.setattr(native_intake_target, "_OPENER", opener)

    assert native_intake_target.target_head(url, _BRANCH) is None
    assert not opener.requests


@pytest.mark.parametrize(
    "response",
    [
        _target_response("other"),
        _target_response(_BRANCH, sha="not-a-sha"),
        _target_response(_BRANCH, kind="tag"),
        b"not JSON",
        HTTPError("https://api.github.com/", 404, "Not Found", None, None),
    ],
    ids=["wrong-ref", "invalid-sha", "non-commit", "invalid-json", "not-found"],
)
def test_github_target_verifier_requires_exact_commit_response(monkeypatch, response):
    opener = GitHubOpener(response)
    monkeypatch.setattr(native_intake_target, "_OPENER", opener)

    assert native_intake_target.target_head(_URL, _BRANCH) is None
