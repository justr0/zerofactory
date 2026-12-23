"""Exercise one advisory approval against a disposable board and offline Git seed."""

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from shutil import copytree

import pytest

if sys.platform != "linux" or os.geteuid() == 0:
    pytest.skip("native intake requires unprivileged Linux", allow_module_level=True)

from dispatcher import native_intake_approval_shadow as shadow  # noqa: E402
from tests.unit.test_native_pipeline import _git  # noqa: E402

_TASK = "nominated"
_PROFILE = "native-canary"
_URL = "https://github.com/example/intake.git"
_EVENT_TYPE = "zerofactory.native-intake.approved.v1"


def _private_json(path, data):
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(path):
    return {
        item.relative_to(path): (
            item.stat().st_mode,
            item.stat().st_mtime_ns,
            item.read_bytes() if item.is_file() else None,
        )
        for item in (path, *path.rglob("*"))
    }


class _Approval:
    def __init__(self, root, db, seed):
        self.db = db
        self.seed = seed
        self.base = _git(seed, "rev-parse", "HEAD")
        self.inputs = root / "operator inputs"
        self.inputs.mkdir(mode=0o700)
        self.event = self.inputs / "event.json"
        self.approval = self.inputs / "envelope.json"
        self.nomination = self.inputs / "nomination.json"
        self.profiles = self.inputs / "profiles.json"
        self.state = root / "unused state"
        self.state.mkdir(mode=0o700)
        self.recipe = {
            "board_slug": "test",
            "repo_alias": "code",
            "git_url": _URL,
            "target_branch": "main",
            "base_sha": self.base,
            "builder_argv": ["/nonexistent/private-builder"],
            "check_argv": ["/nonexistent/private-check"],
        }
        self.write_profile()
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
        [(event_id,)] = self.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in todo', 1) RETURNING id",
            _TASK,
        )
        _private_json(
            self.nomination,
            {
                "task_id": _TASK,
                "profile": _PROFILE,
                "profile_digest": self.profile_digest,
                "base_sha": self.base,
                "task_creation": {"created_at": 1, "event_id": event_id},
            },
        )
        self.envelope = {
            "db": str(self.db),
            "profiles": str(self.profiles),
            "seed": str(self.seed),
            "nomination": str(self.nomination),
            "state_root": str(self.state),
            "approval_sha256": _digest(self.nomination),
        }
        self.record()

    def make_slot(self, *, approved, children=()):
        slot = self.state / _TASK
        slot.mkdir(mode=0o700)
        if approved:
            pin = slot / "approval.json"
            pin.touch(mode=0o600)
            pin.write_bytes(self.nomination.read_bytes())
        state = slot / "state"
        if children:
            state.mkdir(mode=0o700)
            for name in children:
                (state / name).mkdir(mode=0o700)
        return slot

    def write_profile(self):
        self.profile_digest = hashlib.sha256(
            json.dumps(self.recipe, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        _private_json(self.profiles, {_PROFILE: self.recipe})

    def record(self, *, content=None):
        _private_json(self.approval, self.envelope)
        if content is not None:
            self.approval.write_text(content, encoding="utf-8")
        self.approval_digest = _digest(self.approval)
        _private_json(
            self.event,
            {
                "type": _EVENT_TYPE,
                "approval": str(self.approval),
                "approval_sha256": self.approval_digest,
            },
        )

    def sql(self, statement, *parameters):
        with closing(sqlite3.connect(self.db, timeout=0)) as conn, conn:
            return conn.execute(statement, parameters).fetchall()

    def board_snapshot(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return tuple(conn.iterdump())

    def run(self, capsys, **pins):
        options = {
            "event": self.event,
            "approval_sha256": self.approval_digest,
            "db": self.db,
            "profile": _PROFILE,
            "profile_digest": self.profile_digest,
            **pins,
        }
        status = shadow.main(
            [
                value
                for name, pin in options.items()
                for value in (f"--{name.replace('_', '-')}", str(pin))
            ]
        )
        output = capsys.readouterr()
        assert not output.err
        return status, json.loads(output.out)


@pytest.fixture
def approval(tmp_path, initialized_db, git_repo, monkeypatch):
    seed = tmp_path / "offline seed"
    _git(tmp_path, "clone", "--quiet", "--no-local", str(git_repo), str(seed))
    record = _Approval(tmp_path, initialized_db, seed)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(shadow.seed_check, "_SCRATCH_ROOT", scratch)

    def lookup(url, target):
        assert (url, target) == (_URL, "main")
        return record.base

    monkeypatch.setattr(shadow, "target_head", lookup)
    yield record
    assert not list(scratch.iterdir())


def _refused(approval, capsys, reason, **pins):
    status, result = approval.run(capsys, **pins)
    assert status != 0
    assert set(result) == {"status", "reason"}
    assert result["status"] == "refused"
    assert reason in result["reason"]


def _unexpected_probe(*args, **kwargs):
    pytest.fail("a refused approval must not reach this probe")


@pytest.mark.parametrize("layout", ["absent", "approved", "empty", "interrupted"])
def test_reports_exact_approval_without_mutating_inputs_or_board(
    approval, capsys, monkeypatch, layout
):
    if layout == "approved":
        slot = approval.make_slot(approved=True, children=("queue", "attempts"))
        (slot / "evidence").mkdir(mode=0o700)
    elif layout != "absent":
        approval.make_slot(
            approved=False, children=("queue",) if layout == "interrupted" else ()
        )
    roots = approval.inputs, approval.seed, approval.state
    files = tuple(map(_snapshot, roots))
    board = approval.board_snapshot()
    monkeypatch.setenv("TMPDIR", str(approval.state))

    assert approval.run(capsys) == (
        0,
        {
            "status": "would-submit",
            "task_id": _TASK,
            "profile": _PROFILE,
            "base_sha": approval.base,
            "approval_sha256": approval.approval_digest,
        },
    )
    assert tuple(map(_snapshot, roots)) == files
    assert approval.board_snapshot() == board


@pytest.mark.parametrize(
    ("layout", "reason"),
    [
        ("conflict", "different approved nomination"),
        ("missing-state", "approved slot is missing runner state"),
        ("missing-attempts", "approved slot is missing runner state"),
        ("public-state", "operator-owned with mode 0700"),
        ("public-pin", "private, single-link regular file"),
        ("approved-foreign", "approved slot contains unexpected files"),
        ("unapproved-foreign", "unapproved slot already contains unexpected files"),
        ("intent", "runner state or foreign files"),
        ("foreign-state", "runner state or foreign files"),
        ("request", "runner request or attempt"),
        ("attempt", "runner request or attempt"),
    ],
)
def test_refuses_ineligible_slot_without_mutating_it(
    approval, capsys, monkeypatch, layout, reason
):
    children = ("queue", "attempts")
    if layout == "missing-state":
        children = ()
    elif layout == "missing-attempts":
        children = ("queue",)
    slot = approval.make_slot(
        approved=layout != "unapproved-foreign", children=children
    )
    if layout == "conflict":
        # Equivalent parsed JSON is not an exact byte match.
        (slot / "approval.json").write_bytes(approval.nomination.read_bytes() + b"\n")
    elif layout == "public-state":
        (slot / "state").chmod(0o755)
    elif layout == "public-pin":
        (slot / "approval.json").chmod(0o644)
    elif layout.endswith("-foreign"):
        (slot / "stray").touch(mode=0o600)
    elif layout in {"intent", "foreign-state", "request", "attempt"}:
        relative = {
            "intent": "intent.json",
            "foreign-state": "stray",
            "request": f"queue/{_TASK}.json",
            "attempt": f"attempts/{_TASK}",
        }[layout]
        (slot / "state" / relative).touch(mode=0o600)
    roots = approval.inputs, approval.seed, approval.state
    files = tuple(map(_snapshot, roots))
    board = approval.board_snapshot()
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)

    _refused(approval, capsys, reason)

    assert tuple(map(_snapshot, roots)) == files
    assert approval.board_snapshot() == board


@pytest.mark.parametrize("entry", ["slot", "state", "queue", "approval.json"])
def test_refuses_links_in_slot(approval, capsys, monkeypatch, entry):
    slot = approval.make_slot(approved=True, children=("queue", "attempts"))
    path = {
        "slot": slot,
        "state": slot / "state",
        "queue": slot / "state" / "queue",
        "approval.json": slot / "approval.json",
    }[entry]
    moved = approval.state.with_name("link target")
    path.rename(moved)
    path.symlink_to(moved)

    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    _refused(approval, capsys, "cannot verify pinned approval inputs")
    assert path.is_symlink()


@pytest.mark.parametrize(
    ("relative", "label"),
    [(".", "task slot"), ("state", "runner state"), ("state/queue", "runner queue")],
)
def test_refuses_busy_slot_without_waiting(
    approval, capsys, monkeypatch, relative, label
):
    import fcntl

    slot = approval.make_slot(approved=True, children=("queue", "attempts"))
    directory = os.open(slot / relative, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
        _refused(approval, capsys, f"another handoff is running for this {label}")
    finally:
        os.close(directory)


@pytest.mark.parametrize("change", ["new-slot", "replace-state", "pin", "queue-aba"])
def test_refuses_slot_changes_during_probes(approval, capsys, monkeypatch, change):
    if change == "new-slot":

        def lookup(*args):
            approval.make_slot(approved=False)
            return approval.base

        monkeypatch.setattr(shadow, "target_head", lookup)
        monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    else:
        slot = approval.make_slot(approved=True, children=("queue", "attempts"))
        state = slot / "state"
        pending = state / "queue" / f"{_TASK}.json"
        if change == "queue-aba":
            # Ensure the mutation changes the timestamp even on coarse filesystems.
            os.utime(pending.parent, ns=(0, 0))

        def probe(*args, **kwargs):
            if change == "replace-state":
                state.rename(approval.state.with_name("old runner state"))
                state.mkdir(mode=0o700)
                for name in ("queue", "attempts"):
                    (state / name).mkdir(mode=0o700)
            elif change == "pin":
                pin = slot / "approval.json"
                pin.write_bytes(approval.nomination.read_bytes() + b"\n")
            else:
                pending.touch(mode=0o600)
                pending.unlink()

        monkeypatch.setattr(shadow.seed_check, "_probe", probe)

    _refused(approval, capsys, "changed")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("independent-digest", "event digest does not match"),
        ("envelope-bytes", "envelope bytes do not match"),
        ("nomination-bytes", "nomination bytes do not match"),
        ("event-json", "event contains invalid JSON"),
        ("nonapproval", "unsupported approval event type"),
        ("envelope-schema", "exactly the six string fields"),
        ("nomination-schema", "invalid exact Todo nomination"),
        ("open-event", "approval event must be operator-owned"),
        ("open-envelope", "approval envelope must be operator-owned"),
        ("db", "approval database does not match"),
        ("profile", "does not match the explicit profile pin"),
        ("profile-digest", "does not match the explicit profile pin"),
        ("recipe", "nominated profile or base does not match its pin"),
        ("base", "nominated profile or base does not match its pin"),
        ("repo", "does not match the profile"),
    ],
)
def test_rejects_unbound_or_malformed_input(
    approval, capsys, monkeypatch, case, reason
):
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    pins = {}
    if case == "independent-digest":
        pins["approval_sha256"] = "f" * 64
    elif case in {"envelope-bytes", "nomination-bytes"}:
        path = approval.approval if case == "envelope-bytes" else approval.nomination
        path.write_bytes(path.read_bytes() + b"\n")
    elif case == "event-json":
        approval.event.write_text('{"type": 1, "type": 2}', encoding="utf-8")
    elif case == "nonapproval":
        event = json.loads(approval.event.read_bytes())
        event["type"] = "zerofactory.native-intake.pending.v1"
        _private_json(approval.event, event)
    elif case == "envelope-schema":
        approval.record(content='{"task_id": "nominated"}')
    elif case in {"nomination-schema", "base"}:
        nominee = json.loads(approval.nomination.read_bytes())
        if case == "nomination-schema":
            nominee.pop("task_creation")
        else:
            nominee["base_sha"] = "f" * 40
        _private_json(approval.nomination, nominee)
        approval.envelope["approval_sha256"] = _digest(approval.nomination)
        approval.record()
    elif case in {"open-event", "open-envelope"}:
        (approval.event if case == "open-event" else approval.approval).chmod(0o644)
    elif case == "db":
        another_db = approval.db.with_name("another.db")
        another_db.touch()
        pins["db"] = another_db
    elif case == "profile":
        pins["profile"] = "different-profile"
    elif case == "profile-digest":
        pins["profile_digest"] = "f" * 64
    elif case == "recipe":
        approval.recipe["check_argv"] = ["/nonexistent/different-check"]
        _private_json(approval.profiles, {_PROFILE: approval.recipe})
    elif case == "repo":
        approval.sql("UPDATE board_repositories SET target_branch = 'other'")
    _refused(approval, capsys, reason, **pins)


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("file", "cannot verify pinned approval inputs"),
        ("public-directory", "state root must be operator-owned with mode 0700"),
    ],
)
def test_refuses_nonprivate_state_root(approval, capsys, monkeypatch, kind, reason):
    if kind == "file":
        approval.state.rmdir()
        approval.state.touch(mode=0o700)
    else:
        approval.state.chmod(0o755)
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, reason)


def test_refuses_scratch_under_state_root(approval, capsys, monkeypatch):
    scratch = approval.state / "scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(shadow.seed_check, "_SCRATCH_ROOT", scratch)
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, "seed scratch directory must be outside the state root")


@pytest.mark.parametrize("change", ["replace", "chmod"])
def test_rechecks_state_root_after_target_lookup(approval, capsys, monkeypatch, change):
    def lookup(*args):
        if change == "replace":
            approval.state.rename(approval.state.with_suffix(".old"))
            approval.state.mkdir(mode=0o700)
        else:
            approval.state.chmod(0o755)
        return approval.base

    monkeypatch.setattr(shadow, "target_head", lookup)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, "state root ownership, mode, or identity changed")


@pytest.mark.parametrize(
    ("head", "reason"),
    [(None, "target head is unknown"), ("f" * 40, "base is stale")],
)
def test_unknown_or_stale_public_head(approval, capsys, monkeypatch, head, reason):
    monkeypatch.setattr(shadow, "target_head", lambda *_: head)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, reason)


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("UPDATE tasks SET status = 'blocked'", "existing Todo task"),
        ("UPDATE tasks SET updated_at = 2", "pristine Todo task"),
        (
            "UPDATE task_activity SET id = id + 1",
            "approved creation",
        ),
    ],
)
def test_requires_exact_pristine_creation(
    approval, capsys, monkeypatch, statement, reason
):
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    approval.sql(statement)
    _refused(approval, capsys, reason)


def test_refuses_incompatible_board_schema_before_probes(approval, capsys, monkeypatch):
    # The eligibility query uses SELECT *, so SQLite can return a row whose
    # named column lookup raises IndexError rather than sqlite3.Error.
    approval.sql("ALTER TABLE tasks RENAME COLUMN metadata TO legacy_metadata")
    monkeypatch.setattr(shadow, "target_head", _unexpected_probe)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, "board schema is incompatible with native intake")


def test_rechecks_board_after_network_without_holding_read_transaction(
    approval, capsys, monkeypatch
):
    assert approval.sql("PRAGMA journal_mode=DELETE") == [("delete",)]

    def lookup(*args):
        # A rollback-mode writer cannot commit while a read snapshot is held.
        approval.sql("UPDATE tasks SET status = 'blocked'")
        return approval.base

    monkeypatch.setattr(shadow, "target_head", lookup)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, "existing Todo task")
    assert approval.sql("SELECT status FROM tasks") == [("blocked",)]


def test_rechecks_approval_inputs_after_seed_probe(approval, capsys, monkeypatch):
    probe = shadow.seed_check._probe

    def check_then_replace(seed, profile, **kwargs):
        probe(seed, profile, **kwargs)
        replaced = approval.profiles.with_suffix(".new")
        _private_json(replaced, {_PROFILE: approval.recipe})
        replaced.replace(approval.profiles)

    monkeypatch.setattr(shadow.seed_check, "_probe", check_then_replace)
    _refused(approval, capsys, "profile file changed")


@pytest.mark.parametrize("replaced", ["seed", "git"])
def test_refuses_temporarily_substituted_seed(approval, capsys, monkeypatch, replaced):
    probe = shadow.seed_check._probe
    path = approval.seed if replaced == "seed" else approval.seed / ".git"
    held = path.with_name(f"{path.name}.held")
    substitute = path.with_name(f"{path.name}.substitute")
    copytree(path, substitute)

    def substitute_during_probe(seed, profile, **kwargs):
        path.rename(held)
        substitute.rename(path)
        try:
            probe(seed, profile, **kwargs)
        finally:
            path.rename(substitute)
            held.rename(path)

    monkeypatch.setattr(shadow.seed_check, "_probe", substitute_during_probe)
    monkeypatch.setattr(shadow.consumer, "_git", _unexpected_probe)
    _refused(
        approval, capsys, "seed check failed: seed or .git directory identity changed"
    )


def test_refuses_database_path_aba(approval, capsys, monkeypatch):
    def lookup(*args):
        moved = approval.db.with_suffix(".moved")
        approval.db.rename(moved)
        moved.rename(approval.db)
        return approval.base

    monkeypatch.setattr(shadow, "target_head", lookup)
    monkeypatch.setattr(shadow.seed_check, "_probe", _unexpected_probe)
    _refused(approval, capsys, "database")


def test_refuses_seed_missing_exact_commit(approval, capsys):
    approval.base = "f" * 40
    approval.recipe["base_sha"] = approval.base
    approval.write_profile()
    nominee = json.loads(approval.nomination.read_bytes())
    nominee.update(base_sha=approval.base, profile_digest=approval.profile_digest)
    _private_json(approval.nomination, nominee)
    approval.envelope["approval_sha256"] = _digest(approval.nomination)
    approval.record()
    board = approval.board_snapshot()
    seed = _snapshot(approval.seed)

    _refused(
        approval, capsys, "seed check failed: offline Git could not inspect pinned base"
    )
    assert approval.board_snapshot() == board
    assert _snapshot(approval.seed) == seed
