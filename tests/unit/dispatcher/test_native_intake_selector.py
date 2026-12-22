"""Exercise the advisory selector against a disposable board, queue, and seed."""

import hashlib
import json
import sqlite3
import sys
from contextlib import closing

import pytest

from dispatcher import native_intake_queue, native_intake_selector
from tests.unit.dispatcher.test_native_intake_status import _files_at
from tests.unit.test_native_pipeline import _git

_PROFILE = "local-check"
_URL = "https://github.com/example/code.git"
_BRANCH = "main"
_OTHER_BASE = "f" * 40
_PRIVATE_ARG = "private-recipe-argument"
_PRIVATE_DESCRIPTION = "private-task-description"


class IntakeSelector:
    def __init__(self, tmp_path, db, seed, capsys, monkeypatch):
        self.db = db
        self.seed = seed
        self.capsys = capsys
        self.queue = tmp_path / "queue"
        self.queue.mkdir(mode=0o700)
        self.profiles = tmp_path / "profiles.json"
        self.profiles.touch(mode=0o600)
        self.nominations = tmp_path / "nominations.json"
        self.nominations.touch(mode=0o600)
        self.marker = tmp_path / "recipe-ran"
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(self.marker),
            _PRIVATE_ARG,
        ]
        self.base = _git(seed, "rev-parse", "HEAD")
        self.head = self.base

        def target_head(url, branch):
            assert (url, branch) == (_URL, _BRANCH)
            return self.head

        monkeypatch.setattr(native_intake_selector, "target_head", target_head)
        monkeypatch.setenv("TMPDIR", str(self.seed))
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": _BRANCH,
            "base_sha": self.base,
            "builder_argv": command,
            "check_argv": command,
        }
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

    def sql(self, statement, *args):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(statement, args)

    def task(self, task, *, status="todo"):
        self.sql(
            "INSERT INTO tasks "
            "(id, title, description, board_slug, repo_alias, status, assignee, "
            "created_at, updated_at) VALUES (?, 'Intake', ?, 'test', 'code', ?, ?, 1, 1)",
            task,
            _PRIVATE_DESCRIPTION,
            status,
            "zf-builder" if status == "todo" else "human",
        )
        self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', ?, 1)",
            task,
            f"Task created in {status}",
        )

    def nominate(self, task, **changes):
        canonical = json.dumps(self.recipe, sort_keys=True, separators=(",", ":"))
        return {
            "task_id": task,
            "profile": _PROFILE,
            "profile_digest": hashlib.sha256(canonical.encode("ascii")).hexdigest(),
            "base_sha": self.recipe["base_sha"],
            **changes,
        }

    def queue_args(self):
        return [
            "--db",
            str(self.db),
            "--queue",
            str(self.queue),
            "--profiles",
            str(self.profiles),
        ]

    def write_profiles(self):
        self.profiles.write_text(json.dumps({_PROFILE: self.recipe}), encoding="utf-8")

    def report(self, *nominations):
        self.write_profiles()
        self.nominations.write_text(json.dumps(nominations), encoding="utf-8")

        def board_snapshot():
            with closing(
                sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)
            ) as conn:
                return hashlib.sha256("\n".join(conn.iterdump()).encode()).digest()

        before = board_snapshot()
        inputs = (self.db, self.queue, self.seed, self.profiles, self.nominations)
        files_before = {path: _files_at(path) for path in inputs}
        code = native_intake_selector.main(
            [
                *self.queue_args(),
                "--seed",
                str(self.seed),
                "--nominations",
                str(self.nominations),
            ]
        )
        output = self.capsys.readouterr()
        assert code == 0, output.err
        assert board_snapshot() == before
        for path, previous in files_before.items():
            assert _files_at(path) == previous, path
        assert not self.marker.exists()
        for private in (_PRIVATE_ARG, _PRIVATE_DESCRIPTION, str(self.seed)):
            assert private not in output.out + output.err
        report = json.loads(output.out)
        assert report.keys() == {"nominations"}
        return report["nominations"]


@pytest.fixture
def selector(tmp_path, initialized_db, git_repo, capsys, monkeypatch):
    return IntakeSelector(tmp_path, initialized_db, git_repo, capsys, monkeypatch)


def _assert_report(rows, expected):
    assert len(rows) == len(expected)
    for row, (nomination, status) in zip(rows, expected, strict=True):
        identity = {key: nomination[key] for key in ("task_id", "profile", "base_sha")}
        actual = dict(row)
        if status == "rejected":
            reason = actual.pop("reason")
            assert isinstance(reason, str) and reason.strip()
        assert actual == {**identity, "status": status}


def test_only_explicit_pristine_todo_is_selected_without_mutating_inputs(selector):
    for task in (
        "eligible",
        "linked",
        "unlisted",
        "duplicate",
        "stale",
        "wrong-digest",
    ):
        selector.task(task)
    selector.task("existing-hold", status="blocked")
    selector.sql(
        "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
        "VALUES ('existing-hold', 'linked', 'blocks', 1)"
    )
    expected = [
        (selector.nominate("existing-hold"), "rejected"),
        (selector.nominate("duplicate"), "rejected"),
        (selector.nominate("stale", base_sha=_OTHER_BASE), "rejected"),
        (selector.nominate("eligible"), "eligible"),
        (selector.nominate("linked"), "rejected"),
        (selector.nominate("wrong-digest", profile_digest="f" * 64), "rejected"),
        (selector.nominate("duplicate"), "rejected"),
    ]
    _assert_report(
        selector.report(*(nomination for nomination, _ in expected)), expected
    )


@pytest.mark.parametrize("head", [None, _OTHER_BASE], ids=["unknown", "advanced"])
def test_report_rejects_exact_nomination_without_matching_current_head(selector, head):
    selector.task("todo")
    selector.head = head
    nomination = selector.nominate("todo")

    _assert_report(selector.report(nomination), [(nomination, "rejected")])


def test_report_rejects_current_pin_unavailable_in_seed(selector):
    selector.task("todo")
    selector.recipe["base_sha"] = selector.head = _OTHER_BASE
    nomination = selector.nominate("todo")

    _assert_report(selector.report(nomination), [(nomination, "rejected")])


def test_saved_request_fences_a_task_restored_to_todo(selector):
    selector.task("replayed", status="blocked")
    selector.write_profiles()
    code = native_intake_queue.main(
        [*selector.queue_args(), "submit", "--task", "replayed", "--profile", _PROFILE]
    )
    output = selector.capsys.readouterr()
    assert code == 0, output.err
    # Restore a pristine Todo in the board without deleting the saved request.
    selector.sql(
        "UPDATE tasks SET status = 'todo', assignee = 'zf-builder' WHERE id = 'replayed'"
    )
    selector.sql(
        "UPDATE task_activity SET details = 'Task created in todo' WHERE task_id = 'replayed'"
    )
    nomination = selector.nominate("replayed")

    _assert_report(selector.report(nomination), [(nomination, "rejected")])
