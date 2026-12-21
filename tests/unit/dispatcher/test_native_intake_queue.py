"""Exercise report-only intake against a real, disposable board database."""

import json
import sqlite3
import stat
import sys
from contextlib import closing

import pytest

from dispatcher import native_intake_queue


_PROFILE = "local-check"
_BASE = "a" * 40
_URL = "https://example.invalid/code.git"
_BUILDER_TOKEN = "private-builder-argument"
_CHECK_TOKEN = "private-check-argument"


class IntakeQueue:
    def __init__(self, tmp_path, db, capsys):
        self.db = db
        self.capsys = capsys
        self.directory = tmp_path / "queue"
        self.directory.mkdir(mode=0o700)
        self.profiles = tmp_path / "profiles.json"
        self.profiles.touch(mode=0o600)
        self.recipe_marker = tmp_path / "recipe-was-run"
        marker_command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(self.recipe_marker),
        ]
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": "main",
            "base_sha": _BASE,
            "builder_argv": [*marker_command, _BUILDER_TOKEN],
            "check_argv": [*marker_command, _CHECK_TOKEN],
        }
        self.write_profiles()
        self.sql(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
        )
        self.sql(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('test', 'code', ?, 1, 1)",
            _URL,
        )

    def write_profiles(self, **changes):
        self.profiles.write_text(
            json.dumps({_PROFILE: self.recipe | changes}), encoding="utf-8"
        )

    def sql(self, statement, *params):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, params).fetchall()

    def snapshot(self):
        with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as conn:
            return tuple(conn.iterdump())

    def create_task(self, task):
        self.sql(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', 'blocked', 'human', 1, 1)",
            task,
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in blocked', 1)",
            task,
        )

    def run(self, *command, db=None, queue=None, profiles=None):
        status = native_intake_queue.main(
            [
                "--db",
                str(db or self.db),
                "--queue",
                str(queue or self.directory),
                "--profiles",
                str(profiles or self.profiles),
                *command,
            ]
        )
        return status, self.capsys.readouterr()

    def submit(self, task, profile=_PROFILE):
        return self.run("submit", "--task", task, "--profile", profile)

    def report(self):
        status, output = self.run("report")
        assert status == 0, output.err
        return json.loads(output.out)


@pytest.fixture
def intake_queue(tmp_path, initialized_db, capsys):
    return IntakeQueue(tmp_path, initialized_db, capsys)


def _rejected(entry, task, reason):
    assert entry["task_id"] == task
    assert entry["profile"] == _PROFILE
    assert entry["base_sha"] == _BASE
    assert entry["status"] == "rejected"
    assert reason in entry["reason"].lower()


def test_only_explicit_submissions_are_reported_and_board_is_unchanged(intake_queue):
    queue = intake_queue
    for task in ("selected", "not-a-hold", "legacy-hold", "approved"):
        queue.create_task(task)
    queue.sql("UPDATE tasks SET status = 'todo' WHERE id = 'not-a-hold'")
    queue.sql("UPDATE tasks SET branch_name = 'task/selected' WHERE id = 'selected'")
    queue.sql(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES ('selected', 'human', 'blocked', 'No reason provided', 1)"
    )
    queue.sql(
        "UPDATE tasks SET pr_url = 'https://github.com/example/code/pull/7', "
        "blocked_reason = 'Reviewer approved; awaiting human merge' WHERE id = 'approved'"
    )
    queue.sql(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES ('approved', 'reviewer', 'blocked', 'Reviewer approved; awaiting human merge', 2)"
    )
    # A second trusted recipe for the same repo must not replace the named one,
    # even when the task description suggests it.
    other_profile = {"other": queue.recipe | {"base_sha": "b" * 40}}
    queue.profiles.write_text(
        json.dumps(other_profile | {_PROFILE: queue.recipe}), encoding="utf-8"
    )
    queue.sql(
        "UPDATE tasks SET description = ? WHERE id IN ('legacy-hold', 'selected')",
        json.dumps(other_profile),
    )
    before = queue.snapshot()
    assert queue.report() == []
    assert queue.submit("selected")[0] == 0
    assert queue.submit("not-a-hold")[0] == 0

    rejected, eligible = queue.report()
    _rejected(rejected, "not-a-hold", "blocked/human")
    assert eligible["task_id"] == "selected"
    assert eligible["profile"] == _PROFILE
    assert eligible["base_sha"] == _BASE
    assert eligible["status"] == "eligible"
    assert queue.snapshot() == before


def test_identical_submit_keeps_one_private_request_without_raw_argv(intake_queue):
    queue = intake_queue
    queue.create_task("selected")
    status, first = queue.submit("selected")
    assert status == 0, first.err
    (request,) = queue.directory.iterdir()
    original = request.stat()
    assert stat.S_IMODE(original.st_mode) == 0o600
    record = request.read_bytes()

    status, second = queue.submit("selected")
    assert status == 0, second.err
    assert list(queue.directory.iterdir()) == [request]
    assert request.stat().st_ino == original.st_ino
    assert request.stat().st_mtime_ns == original.st_mtime_ns
    assert request.read_bytes() == record
    status, report = queue.run("report")
    assert status == 0, report.err
    assert [entry["task_id"] for entry in json.loads(report.out)] == ["selected"]
    assert not queue.recipe_marker.exists()
    for token in (_BUILDER_TOKEN, _CHECK_TOKEN, str(queue.recipe_marker)):
        assert token.encode() not in record
        assert all(
            token not in text for output in (first, second, report) for text in output
        )


@pytest.mark.parametrize(
    ("task", "profile"), [("missing", _PROFILE), ("selected", "missing")]
)
def test_submit_rejects_unknown_task_or_profile(intake_queue, task, profile):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit(task, profile)[0] != 0
    assert queue.report() == []


@pytest.mark.parametrize(
    "change",
    [
        {"builder_argv": ["/bin/false", "changed-builder"]},
        {"check_argv": ["/bin/false", "changed-check"]},
        {"base_sha": "b" * 40},
    ],
    ids=["builder-argv", "check-argv", "base"],
)
def test_changed_profile_does_not_replace_saved_recipe(intake_queue, change):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit("selected")[0] == 0
    (request,) = queue.directory.iterdir()
    original = request.read_bytes()

    queue.write_profiles(**change)
    assert queue.submit("selected")[0] != 0
    (entry,) = queue.report()
    _rejected(entry, "selected", "profile")
    assert request.read_bytes() == original

    queue.write_profiles()
    assert queue.report()[0]["status"] == "eligible"


@pytest.mark.parametrize(
    "replace_creation_event", [False, True], ids=["timestamp", "event"]
)
def test_changed_task_binding_rejected_independently_of_valid_neighbor(
    intake_queue, replace_creation_event
):
    queue = intake_queue
    for task in ("rebound", "valid"):
        queue.create_task(task)
        assert queue.submit(task)[0] == 0

    if replace_creation_event:
        original = queue.sql("SELECT * FROM tasks WHERE id = 'rebound'")
        queue.sql("DELETE FROM task_activity WHERE task_id = 'rebound'")
        queue.sql("DELETE FROM tasks WHERE id = 'rebound'")
        queue.create_task("rebound")
        assert queue.sql("SELECT * FROM tasks WHERE id = 'rebound'") == original
    else:
        queue.sql("UPDATE tasks SET created_at = 2 WHERE id = 'rebound'")

    assert queue.submit("rebound")[0] != 0
    rejected, eligible = queue.report()
    _rejected(rejected, "rebound", "creation")
    assert eligible["task_id"] == "valid"
    assert eligible["status"] == "eligible"


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ('UPDATE tasks SET metadata = \'{"category": "tests"}\'', "metadata"),
        (
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES ('selected', 'worker', 'status_change', 'running -> blocked', 2)",
            "activity",
        ),
        ("UPDATE boards SET automerge = 1", "auto-merge"),
        (
            "UPDATE board_repositories SET git_url = 'https://example.invalid/other.git'",
            "repo",
        ),
        ("UPDATE board_repositories SET target_branch = 'release'", "repo"),
    ],
    ids=["metadata", "activity", "auto-merge", "git-url", "target-branch"],
)
def test_report_rechecks_current_pristineness_and_repository_policy(
    intake_queue, statement, reason
):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit("selected")[0] == 0
    queue.sql(statement)

    (entry,) = queue.report()
    _rejected(entry, "selected", reason)


@pytest.mark.parametrize("retired", [False, True], ids=["enrolled", "retired"])
def test_report_rejects_existing_native_lifecycle(intake_queue, tmp_path, retired):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit("selected")[0] == 0
    queue.sql(
        "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, incarnation, "
        "generation, builder_argv, check_argv, phase, drained, created_at) "
        "VALUES ('selected', 'test', ?, ?, ?, ?, 1, ?, ?, ?, ?, 1)",
        str(tmp_path / "workspace"),
        str(tmp_path / "state"),
        str(tmp_path / "cgroup"),
        "c" * 32,
        json.dumps(queue.recipe["builder_argv"]),
        json.dumps(queue.recipe["check_argv"]),
        "packaged" if retired else "queued",
        int(retired),
    )
    if retired:
        queue.sql(
            "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, state, "
            "cgroup, incarnation, generation, builder_argv, check_argv, phase, "
            "cancel_requested, drained, reason, created_at, runner_start_deadline_ns, "
            "runner_start_lock, runner_admission_version, broker_number, broker_phase, retired_at) "
            "SELECT native_jobs.*, 3, 'packaged', 2 FROM native_jobs WHERE task_id = 'selected'"
        )
        queue.sql("DELETE FROM native_jobs WHERE task_id = 'selected'")

    (entry,) = queue.report()
    _rejected(entry, "selected", "retir" if retired else "enroll")


def test_database_replacement_rejects_request_even_with_identical_rows(
    intake_queue, tmp_path
):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit("selected")[0] == 0
    replacement = tmp_path / "replacement.db"
    with (
        closing(sqlite3.connect(queue.db)) as original,
        closing(sqlite3.connect(replacement)) as copy,
    ):
        original.backup(copy)
    replacement.replace(queue.db)

    assert queue.submit("selected")[0] != 0
    (entry,) = queue.report()
    _rejected(entry, "selected", "database")


@pytest.mark.parametrize("command", ["submit", "report"])
def test_missing_database_is_never_created(intake_queue, tmp_path, command):
    missing = tmp_path / "missing.db"
    args = ["--task", "selected", "--profile", _PROFILE] if command == "submit" else []
    assert intake_queue.run(command, *args, db=missing)[0] != 0
    assert not missing.exists()
    assert not list(intake_queue.directory.iterdir())


@pytest.mark.parametrize("option", ["queue", "profiles"])
@pytest.mark.parametrize("unsafe", ["symlink", "permissions"])
def test_submit_refuses_untrusted_queue_or_profile_path(
    intake_queue, tmp_path, option, unsafe
):
    queue = intake_queue
    queue.create_task("selected")
    path = queue.directory if option == "queue" else queue.profiles
    if unsafe == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(path, target_is_directory=option == "queue")
        path = alias
    else:
        path.chmod(0o755 if option == "queue" else 0o644)

    status, _ = queue.run(
        "submit", "--task", "selected", "--profile", _PROFILE, **{option: path}
    )
    assert status != 0
    assert not list(queue.directory.iterdir())
