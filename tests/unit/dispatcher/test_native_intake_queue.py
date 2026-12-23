"""Exercise native intake against a real, disposable board database."""

import errno
import hashlib
import json
import os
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

    def create_task(self, task, *, status="blocked"):
        self.sql(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', ?, ?, 1, 1)",
            task,
            status,
            "zf-builder" if status == "todo" else "human",
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', ?, 1)",
            task,
            f"Task created in {status}",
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

    def profile_digest(self):
        profile = json.loads(self.profiles.read_text(encoding="utf-8"))[_PROFILE]
        recipe = json.dumps(profile, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(recipe.encode("ascii")).hexdigest()

    def submit_todo(self, task, *, digest=None):
        return self.run(
            "submit-todo",
            "--task",
            task,
            "--profile",
            _PROFILE,
            "--profile-digest",
            self.profile_digest() if digest is None else digest,
        )

    def preflight(self, task, *, digest=None, db=None):
        return self.run(
            "preflight",
            "--task",
            task,
            "--profile",
            _PROFILE,
            "--profile-digest",
            self.profile_digest() if digest is None else digest,
            db=db,
        )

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


def test_preflight_accepts_pristine_dashboard_hold_without_writing(intake_queue):
    queue = intake_queue
    queue.create_task("selected")
    queue.sql("UPDATE tasks SET branch_name = 'task/selected' WHERE id = 'selected'")
    queue.sql(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES ('selected', 'human', 'blocked', 'No reason provided', 1)"
    )
    before = queue.snapshot()

    status, output = queue.preflight("selected")

    assert status == 0, output.err
    assert json.loads(output.out) == {
        "task_id": "selected",
        "profile": _PROFILE,
        "base_sha": _BASE,
        "status": "eligible",
    }
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())
    assert not queue.recipe_marker.exists()


def test_preflight_reports_unsupported_metadata_names_without_values(intake_queue):
    queue = intake_queue
    queue.create_task("selected")
    private_value = "private-deduplication-value"
    private_repo = "private-repository-value"
    queue.sql(
        "UPDATE tasks SET metadata = ? WHERE id = 'selected'",
        json.dumps(
            {
                "target_repos": [private_repo],
                "dedup_key": private_value,
                "category": "bug-fix",
            }
        ),
    )
    before = queue.snapshot()

    status, output = queue.preflight("selected")

    assert status == 1
    assert private_value not in output.out + output.err
    assert private_repo not in output.out + output.err
    reason = "task has legacy identity, metadata, or workspace state"
    result = json.loads(output.out)
    _rejected(result, "selected", reason)
    assert result["unsupported_metadata_keys"] == ["dedup_key", "target_repos"]
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())

    assert queue.submit("selected")[0] == 0
    (entry,) = queue.report()
    _rejected(entry, "selected", reason)
    assert "unsupported_metadata_keys" not in entry


def test_preflight_rejects_wrong_profile_digest_without_writing(intake_queue):
    queue = intake_queue
    queue.create_task("selected")
    before = queue.snapshot()

    status, output = queue.preflight("selected", digest="0" * 64)

    assert status == 1
    _rejected(json.loads(output.out), "selected", "digest does not match")
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


def test_preflight_rejects_submit_todo_hold_without_changing_request(intake_queue):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    assert queue.submit_todo("selected")[0] == 0
    (request,) = queue.directory.iterdir()
    original = request.read_bytes()
    before = queue.snapshot()

    status, output = queue.preflight("selected")

    assert status == 1
    _rejected(json.loads(output.out), "selected", "ordinary human-held")
    assert queue.snapshot() == before
    assert list(queue.directory.iterdir()) == [request]
    assert request.read_bytes() == original


def test_preflight_rejects_request_for_previous_task_creation(intake_queue):
    queue = intake_queue
    queue.create_task("selected")
    assert queue.submit("selected")[0] == 0
    (request,) = queue.directory.iterdir()
    original = request.read_bytes()
    queue.sql("DELETE FROM task_activity WHERE task_id = 'selected'")
    queue.sql(
        "INSERT INTO task_activity (id, task_id, actor, action, details, created_at) "
        "VALUES (1234, 'selected', 'human', 'create', 'Task created in blocked', 1)"
    )
    before = queue.snapshot()

    status, output = queue.preflight("selected")

    assert status == 1
    _rejected(json.loads(output.out), "selected", "saved request")
    assert queue.snapshot() == before
    assert list(queue.directory.iterdir()) == [request]
    assert request.read_bytes() == original


def test_preflight_reports_missing_db_without_creating_it(intake_queue):
    queue = intake_queue
    missing = queue.db.with_name("missing.db")

    status, output = queue.preflight("selected", db=missing)

    assert status == 1
    result = json.loads(output.out)
    assert result["status"] == "rejected"
    assert "database" in result["reason"].lower()
    assert not missing.exists()
    assert not list(queue.directory.iterdir())


def test_preflight_rejects_malformed_digest_as_usage_error(intake_queue):
    queue = intake_queue
    with pytest.raises(SystemExit) as error:
        queue.preflight("selected", digest="invalid")
    assert error.value.code == 2
    output = queue.capsys.readouterr()
    assert not output.out
    assert "--profile-digest must be 64 lowercase hexadecimal digits" in output.err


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


@pytest.mark.parametrize("todo", [False, True], ids=["submit", "submit-todo"])
@pytest.mark.parametrize("suffix", [".json", ".json.tmp"], ids=["final", "temporary"])
@pytest.mark.parametrize("input_name", ["profiles", "db"])
def test_submission_refuses_to_use_a_configured_input_as_a_request(
    intake_queue, todo, suffix, input_name
):
    queue = intake_queue
    queue.create_task("selected", status="todo" if todo else "blocked")
    collision = queue.directory / f"selected{suffix}"
    getattr(queue, input_name).rename(collision)
    setattr(queue, input_name, collision)
    board = queue.snapshot()
    entries = sorted(queue.directory.iterdir())
    original = collision.read_bytes()
    inode = collision.stat().st_ino

    submit = queue.submit_todo if todo else queue.submit
    status, output = submit("selected")

    assert (status, output.out) == (1, "")
    assert "conflicts with a configured input" in output.err
    assert sorted(queue.directory.iterdir()) == entries
    assert collision.read_bytes() == original
    assert collision.stat().st_ino == inode
    assert queue.snapshot() == board


def test_submit_todo_refuses_profiles_through_queue_directory_alias(
    intake_queue, monkeypatch
):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    alias = queue.directory.with_name("queue-alias")
    alias.mkdir(mode=0o700)
    queue.profiles = queue.profiles.rename(alias / "selected.json.tmp")
    assert alias.resolve() == alias
    board = queue.snapshot()
    profiles = queue.profiles.read_bytes()
    queue_identity = queue.directory.stat()
    path_type = type(alias)
    stat_path = path_type.stat

    def stat_with_alias(path, *args, **kwargs):
        # Model the shared directory identity of a bind mount without CAP_SYS_ADMIN.
        return queue_identity if path == alias else stat_path(path, *args, **kwargs)

    monkeypatch.setattr(path_type, "stat", stat_with_alias)

    status, output = queue.submit_todo("selected")

    assert (status, output.out) == (1, "")
    assert "conflicts with a configured input" in output.err
    assert queue.snapshot() == board
    assert not list(queue.directory.iterdir())
    assert queue.profiles.read_bytes() == profiles


@pytest.mark.parametrize("name", ["selected.json", "selected.json.tmp"])
def test_submit_todo_refuses_profiles_through_casefolded_name(
    intake_queue, monkeypatch, name
):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    queue.profiles = queue.profiles.rename(queue.directory / name.upper())
    board = queue.snapshot()
    profiles = queue.profiles.read_bytes()
    directory = queue.directory.stat()
    stat_path = os.stat

    def stat_with_casefold(path, *, dir_fd=None, follow_symlinks=True):
        if (
            path == name
            and dir_fd is not None
            and os.path.samestat(os.fstat(dir_fd), directory)
        ):
            path = queue.profiles.name
        return stat_path(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "stat", stat_with_casefold)

    status, output = queue.submit_todo("selected")

    assert (status, output.out) == (1, "")
    assert "conflicts with a configured input" in output.err
    assert queue.snapshot() == board
    assert list(queue.directory.iterdir()) == [queue.profiles]
    assert queue.profiles.read_bytes() == profiles


@pytest.mark.parametrize("todo", [False, True], ids=["submit", "submit-todo"])
def test_submission_allows_profiles_inside_queue(intake_queue, todo):
    queue = intake_queue
    queue.create_task("selected", status="todo" if todo else "blocked")
    queue.profiles = queue.profiles.rename(queue.directory / "profiles.json")
    profiles = queue.profiles.read_bytes()

    submit = queue.submit_todo if todo else queue.submit
    status, output = submit("selected")

    assert status == 0, output.err
    assert queue.profiles.read_bytes() == profiles
    assert [(entry["task_id"], entry["status"]) for entry in queue.report()] == [
        ("selected", "eligible")
    ]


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


def test_submit_todo_creates_eligible_request_without_starting_work(intake_queue):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    queue.sql("UPDATE tasks SET branch_name = 'task/selected' WHERE id = 'selected'")

    status, output = queue.submit_todo("selected")
    assert status == 0, output.err
    queued = {
        "task_id": "selected",
        "profile": _PROFILE,
        "base_sha": _BASE,
        "status": "queued",
    }
    assert json.loads(output.out) == queued
    assert queue.sql(
        "SELECT status, assignee, branch_name FROM tasks WHERE id = 'selected'"
    ) == [("blocked", "human", None)]
    assert queue.sql(
        "SELECT actor, action, details FROM task_activity "
        "WHERE task_id = 'selected' ORDER BY id"
    ) == [
        ("human", "create", "Task created in todo"),
        ("user", "status_change", "todo -> blocked"),
    ]
    assert queue.report() == [queued | {"status": "eligible"}]
    assert queue.sql("SELECT task_id FROM native_jobs") == []
    assert not queue.recipe_marker.exists()

    after = queue.snapshot()
    (request,) = queue.directory.iterdir()
    original = request.stat()
    record = request.read_bytes()

    status, output = queue.submit_todo("selected")
    assert status == 0, output.err
    assert json.loads(output.out) == queued
    assert queue.snapshot() == after
    assert list(queue.directory.iterdir()) == [request]
    assert request.stat().st_ino == original.st_ino
    assert request.stat().st_mtime_ns == original.st_mtime_ns
    assert request.read_bytes() == record
    assert not queue.recipe_marker.exists()


def test_submit_todo_refuses_unrelated_human_hold(intake_queue):
    queue = intake_queue
    queue.create_task("existing-hold")
    before = queue.snapshot()

    assert queue.submit_todo("existing-hold")[0] != 0
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


@pytest.mark.parametrize(
    ("parent", "child"),
    [("selected", "other"), ("other", "selected")],
    ids=["outgoing-link", "incoming-link"],
)
def test_submit_todo_refuses_linked_tasks(intake_queue, parent, child):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    queue.create_task("other")
    queue.sql(
        "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
        "VALUES (?, ?, 'blocks', 1)",
        parent,
        child,
    )
    before = queue.snapshot()

    assert queue.submit_todo("selected")[0] != 0
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


@pytest.mark.parametrize(
    "activity_or_work",
    [
        "UPDATE task_activity SET actor = 'zf-orchestrator' WHERE task_id = 'selected'",
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES ('selected', 'user', 'status_change', 'running -> todo', 2)",
        "UPDATE tasks SET branch_name = 'existing-work' WHERE id = 'selected'",
        "UPDATE tasks SET metadata = '{\"category\": \"tests\"}' WHERE id = 'selected'",
    ],
    ids=["automation-created", "previous-activity", "existing-branch", "metadata"],
)
def test_submit_todo_refuses_nonpristine_task(intake_queue, activity_or_work):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    queue.sql(activity_or_work)
    before = queue.snapshot()

    assert queue.submit_todo("selected")[0] != 0
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


def test_submit_todo_refuses_stale_profile_digest(intake_queue):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    approved = queue.profile_digest()
    queue.write_profiles(base_sha="b" * 40)
    before = queue.snapshot()

    assert queue.submit_todo("selected", digest=approved)[0] != 0
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


def test_submit_todo_refuses_conflicting_immutable_request_before_holding(intake_queue):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    status, output = queue.submit("selected")
    assert status == 0, output.err
    (request,) = queue.directory.iterdir()
    original = request.read_bytes()
    queue.write_profiles(base_sha="b" * 40)
    before = queue.snapshot()

    assert queue.submit_todo("selected")[0] != 0
    assert queue.snapshot() == before
    assert list(queue.directory.iterdir()) == [request]
    assert request.read_bytes() == original


def test_submit_todo_rolls_back_if_audit_write_fails(intake_queue):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    queue.sql(
        "CREATE TRIGGER refuse_audit BEFORE INSERT ON task_activity "
        "WHEN NEW.task_id = 'selected' AND NEW.action = 'status_change' "
        "BEGIN SELECT RAISE(ABORT, 'injected audit write failure'); END"
    )
    before = queue.snapshot()

    status, output = queue.submit_todo("selected")
    assert status != 0
    assert "injected audit write failure" in output.err
    assert queue.snapshot() == before
    assert not list(queue.directory.iterdir())


def test_submit_todo_resumes_only_exact_hold_after_queue_write_failure(
    intake_queue, monkeypatch
):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    digest = queue.profile_digest()

    def fail_to_save(*args, **kwargs):
        # A separate connection must already see the committed hold before a
        # request can become visible on disk.
        assert queue.sql(
            "SELECT status, assignee FROM tasks WHERE id = 'selected'"
        ) == [("blocked", "human")]
        raise OSError(errno.ENOSPC, "injected queue write failure")

    with monkeypatch.context() as failing_queue:
        failing_queue.setattr(native_intake_queue, "_submit", fail_to_save)
        status, output = queue.submit_todo("selected", digest=digest)
    assert status != 0
    assert "injected queue write failure" in output.err
    assert queue.report() == []
    held = queue.snapshot()

    queue.write_profiles(base_sha="b" * 40)
    assert queue.submit_todo("selected")[0] != 0
    assert queue.snapshot() == held
    assert queue.report() == []
    queue.write_profiles()

    # Even a private replacement at the same path is not the original queue.
    original = queue.directory.with_name("original-queue")
    queue.directory.rename(original)
    queue.directory.mkdir(mode=0o700)
    assert queue.submit_todo("selected", digest=digest)[0] != 0
    assert queue.snapshot() == held
    assert queue.report() == []
    queue.directory.rmdir()
    original.rename(queue.directory)

    status, output = queue.submit_todo("selected", digest=digest)
    assert status == 0, output.err
    assert queue.snapshot() == held
    assert queue.report() == [
        {
            "task_id": "selected",
            "profile": _PROFILE,
            "base_sha": _BASE,
            "status": "eligible",
        }
    ]


def test_submit_todo_recovers_an_interrupted_request_link(intake_queue, monkeypatch):
    queue = intake_queue
    queue.create_task("selected", status="todo")
    request = queue.directory / "selected.json"
    temporary_link = queue.directory / "selected.json.tmp"
    unlink = os.unlink

    def interrupt_after_link(name, *args, **kwargs):
        if name == temporary_link.name and request.exists():
            raise OSError(errno.EIO, "injected request link cleanup failure")
        return unlink(name, *args, **kwargs)

    with monkeypatch.context() as interrupted_queue:
        interrupted_queue.setattr(os, "unlink", interrupt_after_link)
        status, output = queue.submit_todo("selected")
    assert status != 0
    assert "injected request link cleanup failure" in output.err
    original = request.stat()
    assert temporary_link.samefile(request)
    held = queue.snapshot()

    status, output = queue.submit_todo("selected")
    assert status == 0, output.err
    assert list(queue.directory.iterdir()) == [request]
    assert request.stat().st_ino == original.st_ino
    assert queue.snapshot() == held
    assert queue.report()[0]["status"] == "eligible"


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
