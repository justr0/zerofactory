"""Intake recovery with real Git, SQLite and private records, without systemd."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from argparse import Namespace
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from dispatcher import native_intake as intake
from dispatcher import native_intake_queue as queue
from dispatcher import native_lane as lane
from dispatcher.worktree import _checkout_file_lock, _task_checkout_lock_path
from tests.unit.test_native_pipeline import _git


@pytest.fixture
def host(tmp_path, initialized_db, git_repo, monkeypatch):
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("native intake requires unprivileged Linux")
    import fcntl

    task = "native-intake"
    job_dir = tmp_path / "job"
    job_dir.mkdir(mode=0o700)
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    registry = home.joinpath(*lane._pins._REGISTRY_PARTS)
    monkeypatch.setattr(lane._pins, "_registry_path", lambda: registry)

    def sql(statement, *params):
        with closing(sqlite3.connect(initialized_db)) as conn, conn:
            return conn.execute(statement, params).fetchall()

    sql("INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)")
    sql(
        "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
        "VALUES ('test', 'code', 'https://example.invalid/code.git', 1, 1)"
    )
    _git(git_repo, "remote", "add", "origin", "https://example.invalid/code.git")

    def create_task(task):
        sql(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
            "VALUES (?, 'Intake', 'test', 'code', 'blocked', 'human', 1, 1)",
            task,
        )
        sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'human', 'create', 'Task created in blocked', 1)",
            task,
        )

    def delete_task():
        sql("DELETE FROM task_activity WHERE task_id = ?", task)
        sql("DELETE FROM tasks WHERE id = ?", task)

    def recreate_task():
        delete_task()
        create_task(task)

    create_task(task)
    fixture = SimpleNamespace(
        args={
            "db": initialized_db,
            "task": task,
            "workspace": git_repo,
            "job_dir": job_dir,
            "builder_argv": ["/bin/true"],
            "check_argv": ["/bin/true"],
        },
        sql=sql,
        create_task=create_task,
        delete_task=delete_task,
        recreate_task=recreate_task,
        boot="first-boot",
        keeper=None,
        keeper_calls=[],
        release_calls=[],
        broker_calls=[],
        registry=registry,
        fail_init=None,
        fail_keeper=False,
        before_enroll_status=None,
        receipt=("a" * 32, 1, "ready"),
    )
    monkeypatch.setattr(intake.systemd, "boot_id", lambda: fixture.boot)
    monkeypatch.setattr(intake.systemd, "require_provision_support", lambda: None)
    runner_lock = lane._runner_lock

    def provision(unit, job_dir, *, job_fd):
        fixture.keeper_calls.append(unit)
        assert fixture.keeper is None
        assert (job_dir / intake._REQUEST).is_file()
        assert os.path.samestat(os.fstat(job_fd), job_dir.stat())
        with lane._pins._registry(create=False) as registry_fd:
            with runner_lock(registry_fd) as contender:
                assert contender is None
        intake._save(job_fd, intake.systemd.LAUNCH_RECEIPT, {"unit": unit})
        path, *identity = intake._location(job_dir, intake.stat.S_ISDIR)
        fixture.keeper = {
            "unit": unit,
            "cgroup": str(cgroup),
            "job_dir": path,
            "job_dir_inode": identity,
        }
        if fixture.fail_keeper:
            raise subprocess.CalledProcessError(1, "systemd-run")
        return fixture.keeper

    def verify(unit, expected):
        if fixture.keeper != expected or expected["unit"] != unit:
            raise lane.LaneRefused("keeper identity changed")

    def release(unit, expected):
        verify(unit, expected)
        with lane._pins._registry(create=False) as registry_fd:
            with runner_lock(registry_fd) as contender:
                assert contender is None
        fixture.release_calls.append(unit)
        fixture.keeper = None

    def ticket(
        workspace,
        state,
        delegated,
        action,
        ticket=(),
        _argv=(),
        *,
        lock=None,
        intake_lock=None,
        checkout_lock=None,
        state_lock=None,
        registry_lock=None,
        intake_id=None,
    ):
        fixture.broker_calls.append(action)
        protected_init = intake_lock is not None and action == "init"
        assert (registry_lock is not None) == protected_init
        assert (intake_id is not None) == protected_init
        state = Path(state)
        if intake_lock is not None:
            assert os.path.samestat(os.fstat(intake_lock), state.parent.stat())
            assert os.path.samestat(os.fstat(state_lock), state.stat())
            with closing(lane._connect(initialized_db)) as conn:
                path = _task_checkout_lock_path(conn, initialized_db, task)
            assert os.path.samestat(os.fstat(checkout_lock), path.stat())
            with _checkout_file_lock(path) as contender:
                assert contender is None
        if action == "finalize":
            assert ticket == fixture.receipt[:2]
        ready = state / "ready"
        key = f"broker-{lane._pins._workspace_key(workspace)}"
        if action == "init":
            if fixture.fail_init == "partial":
                (state / "partial").touch()
            if fixture.fail_init in ("empty", "partial"):
                raise subprocess.CalledProcessError(1, "native_pipeline")
            identity = {
                key: intake._location(path, intake.stat.S_ISDIR)
                for key, path in zip(
                    ("workspace", "state", "cgroup"), (workspace, state, delegated)
                )
            }
            binding = {} if intake_id is None else {"intake_id": intake_id}
            if protected_init:
                request = json.loads((state.parent / intake._REQUEST).read_text())
                assert intake_id == request["intake_id"]
                assert request["unit"] == (
                    f"zerofactory-native-intake-{intake_id}.service"
                )
            with lane._pins._registry(create=registry_lock is None) as registry_fd:
                if registry_lock is None:
                    held = runner_lock(registry_fd)
                else:
                    assert os.path.samestat(
                        os.fstat(registry_lock),
                        os.stat(lane._LOCK, dir_fd=registry_fd, follow_symlinks=False),
                    )
                    with runner_lock(registry_fd) as contender:
                        assert contender is None
                    # The broker can use the same open file description even
                    # though a separate open of the registry lock is busy.
                    fcntl.flock(registry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = nullcontext(registry_lock)
                with held as registry_lock:
                    assert registry_lock is not None
                    lane._pins._check_owner(
                        registry_fd,
                        {
                            "mode": "pipeline",
                            "locations": [path[0] for path in identity.values()],
                            **identity,
                            **binding,
                        },
                        reserve=True,
                        name=key,
                    )
            ready.write_text(json.dumps(binding), encoding="utf-8")
            if fixture.fail_init == "complete":
                raise subprocess.CalledProcessError(1, "native_pipeline")
        else:
            if not ready.is_file():
                raise subprocess.CalledProcessError(1, "native_pipeline")
            bound_id = json.loads(ready.read_text()).get("intake_id")
            with lane._pins._registry(create=False) as registry_fd:
                lane._verify_broker_pin(
                    registry_fd, key, (workspace, state, delegated), intake_id=bound_id
                )
        if lock is not None and fixture.before_enroll_status is not None:
            fixture.before_enroll_status()
        return fixture.receipt

    monkeypatch.setattr(intake.systemd, "provision", provision)
    monkeypatch.setattr(intake.systemd, "verify", verify)
    monkeypatch.setattr(intake.systemd, "release", release)
    monkeypatch.setattr(lane, "_ticket", ticket)
    return fixture


def _run(host, **changes):
    return intake._intake(Namespace(**(host.args | changes)))


@pytest.fixture
def queued(host):
    args = Namespace(**host.args)
    base = _git(args.workspace, "rev-parse", "HEAD")
    with closing(lane._connect(args.db)) as conn:
        task, _ = lane._enrollment_task(conn, args.task, intake=True)
        repo = lane._intake_repo(conn, task)
        creation = intake._task_creation(conn, task)
    profile = {
        **{field: repo[field] for field in queue._REPO_FIELDS},
        "builder_argv": args.builder_argv,
        "check_argv": args.check_argv,
        "base_sha": base,
    }
    profiles = {"canary": profile}
    _, digest = queue._profile(profiles, "canary")
    request = {
        "version": 1,
        "task_id": args.task,
        "profile": "canary",
        "base_sha": base,
        "db": intake._location(args.db, intake.stat.S_ISREG),
        "task_creation": creation,
        "profile_digest": digest,
    }

    def guard(conn, db_identity):
        assert conn.in_transaction
        queue._preflight(conn, db_identity, profiles, args.task, request)

    return SimpleNamespace(args=args, guard=guard, base=base, profile=profile)


def _run_queued(queued):
    return intake._intake(
        queued.args, queue_guard=queued.guard, expected_base=queued.base
    )


def _cli(args):
    cli = []
    for key, value in args.items():
        cli.extend(
            (
                f"--{key.replace('_', '-')}",
                json.dumps(value) if isinstance(value, list) else str(value),
            )
        )
    return cli


def test_enrolled_retry_reports_current_phase_without_resetting_task(host, capsys):
    assert intake.main(_cli(host.args)) == 0
    first = json.loads(capsys.readouterr().out)
    assert first == {
        "task_id": host.args["task"],
        "phase": "queued",
        "unit": host.keeper["unit"],
    }
    host.sql("UPDATE native_jobs SET phase = 'packaged', drained = 1")
    host.receipt = (host.receipt[0], 3, "packaged")
    assert _run(host) == {**first, "phase": "packaged"}
    assert host.sql("SELECT status, assignee FROM tasks") == [("blocked", "human")]
    assert host.sql("SELECT automerge FROM boards") == [(0,)]
    assert host.keeper_calls == [first["unit"]]
    assert host.broker_calls == ["init", "status", "status"]

    host.receipt = ("b" * 32, 3, "packaged")
    with pytest.raises(lane.LaneRefused, match="broker incarnation changed"):
        _run(host)


@pytest.mark.parametrize(
    "change", ("argv", "boot", "workspace inode", "keeper", "missing request")
)
def test_retry_refuses_different_binding_without_replacing_it(host, change):
    first = _run(host)
    changes = {}
    if change == "argv":
        changes["check_argv"] = ["/bin/false"]
    elif change == "boot":
        host.boot = "second-boot"
    elif change == "workspace inode":
        workspace = host.args["workspace"]
        workspace.rename(workspace.with_name("original"))
        workspace.mkdir()
    elif change == "keeper":
        host.keeper = None
    else:
        (host.args["job_dir"] / intake._REQUEST).unlink()
    with pytest.raises(
        lane.LaneRefused,
        match="identity changed|boot changed|incomplete intake request",
    ):
        _run(host, **changes)
    assert host.keeper_calls == [first["unit"]]
    assert host.broker_calls == ["init", "status"]
    assert host.sql("SELECT phase FROM native_jobs") == [("queued",)]


@pytest.mark.parametrize("interruption", ("empty", "partial", "replaced"))
def test_ambiguous_init_is_never_run_again(host, interruption):
    host.fail_init = "empty" if interruption == "replaced" else interruption
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    if interruption == "replaced":
        state = host.args["job_dir"] / "state"
        state.rename(state.parent.with_name("old-state"))
        state.mkdir(mode=0o700)
    host.fail_init = None
    with pytest.raises(
        lane.LaneRefused,
        match="could not authenticate|state directory identity changed",
    ):
        _run(host)
    assert host.keeper_calls == [host.keeper["unit"]]
    assert host.broker_calls == (
        ["init"] if interruption == "replaced" else ["init", "status"]
    )
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_registry_contention_after_request_can_retry_before_init(host, monkeypatch):
    job = host.args["job_dir"]
    runner_lock = lane._runner_lock

    @contextmanager
    def contend_after_first_request_unlock(directory):
        with runner_lock(directory) as lock:
            yield lock
        if (
            lock is not None
            and os.path.samestat(os.fstat(directory), host.registry.stat())
            and (job / intake._REQUEST).is_file()
        ):
            competing_lock = contender.enter_context(runner_lock(directory))
            assert competing_lock is not None

    with ExitStack() as contender, monkeypatch.context() as patch:
        patch.setattr(lane, "_runner_lock", contend_after_first_request_unlock)
        with pytest.raises(lane.LaneRefused, match="another native reservation"):
            _run(host)

        keeper = (job / intake._KEEPER).read_bytes()
        unit = host.keeper["unit"]
        assert not (job / intake._INIT).exists()
        assert not (job / intake._STATE).exists()
        assert host.broker_calls == []
        assert host.sql("SELECT phase FROM native_jobs") == []

    assert _run(host) == {"task_id": host.args["task"], "phase": "queued", "unit": unit}
    assert host.keeper_calls == [unit]
    assert (job / intake._KEEPER).read_bytes() == keeper
    assert host.broker_calls == ["init", "status"]


def test_recover_completed_init_after_receipt_is_lost(host):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    assert host.sql("SELECT phase FROM native_jobs") == []
    host.fail_init = None
    assert _run(host)["phase"] == "queued"
    assert host.keeper_calls == [host.keeper["unit"]]
    assert host.broker_calls == ["init", "status", "status"]


def test_retry_refuses_recreated_task_with_same_timestamps(host):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    board_rows = host.sql("SELECT * FROM native_jobs")
    calls = host.broker_calls[:]
    original_task = host.sql("SELECT * FROM tasks")
    host.recreate_task()
    assert host.sql("SELECT * FROM tasks") == original_task

    with pytest.raises(lane.LaneRefused, match="task creation identity changed"):
        _run(host)
    assert host.sql("SELECT * FROM native_jobs") == board_rows
    assert host.broker_calls == calls


def test_retry_refuses_changed_timestamp_with_same_creation_event(host):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    host.sql("UPDATE tasks SET created_at = created_at + 1")
    with pytest.raises(lane.LaneRefused, match="task creation identity changed"):
        _run(host)


def test_competing_task_cannot_manually_enroll_after_lost_init_response(host, capsys):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    host.create_task("other")
    workspace = host.args["workspace"]
    state = host.args["job_dir"] / intake._STATE
    cgroup = Path(host.keeper["cgroup"])
    manual_args = host.args | {"task": "other", "state": state, "cgroup": cgroup}
    assert _manual_enroll(manual_args) == 1
    assert "broker pin does not match the intake reservation" in capsys.readouterr().err

    assert host.sql("SELECT * FROM native_jobs") == []
    assert not (host.registry / lane._pins._workspace_key(workspace)).exists()
    assert not (state / lane._pins._OWNER).exists()
    host.fail_init = None
    assert _run(host)["phase"] == "queued"
    assert host.sql("SELECT task_id FROM native_jobs") == [(host.args["task"],)]


@pytest.mark.parametrize("lost", (False, True))
def test_interrupted_keeper_provision_does_not_start_again(host, lost):
    host.fail_keeper = True
    with pytest.raises(subprocess.CalledProcessError):
        _run(host)
    unit = host.keeper["unit"]
    assert (host.args["job_dir"] / intake.systemd.LAUNCH_RECEIPT).is_file()
    assert not (host.args["job_dir"] / intake._KEEPER).exists()
    host.fail_keeper = False
    if lost:
        host.keeper = None
    with pytest.raises(lane.LaneRefused, match="no recorded keeper binding"):
        _run(host)
    with pytest.raises(lane.LaneRefused, match="no recorded keeper binding"):
        _run(host, release=True)
    assert host.broker_calls == []
    assert host.release_calls == []
    assert host.keeper_calls == [unit]


@pytest.mark.parametrize("field", ("job_dir", "job_dir_inode"))
def test_keeper_binding_must_match_reserved_job_directory(host, monkeypatch, field):
    provision = intake.systemd.provision

    def wrong_binding(unit, job_dir, *, job_fd):
        keeper = provision(unit, job_dir, job_fd=job_fd)
        keeper[field] = None
        return keeper

    monkeypatch.setattr(intake.systemd, "provision", wrong_binding)
    with pytest.raises(lane.LaneRefused, match="keeper job directory identity changed"):
        _run(host)
    assert not (host.args["job_dir"] / intake._KEEPER).exists()
    assert host.broker_calls == []


def test_unbound_launch_receipt_does_not_authorize_new_request(host):
    launch = host.args["job_dir"] / intake.systemd.LAUNCH_RECEIPT
    launch.touch(mode=0o600)
    with pytest.raises(lane.LaneRefused, match="requires an empty job directory"):
        _run(host)
    assert list(launch.parent.iterdir()) == [launch]
    assert host.keeper_calls == []
    assert host.broker_calls == []


@pytest.mark.parametrize(
    ("invalid", "error"),
    (
        ("dirty", "clean Git checkout"),
        ("hidden dirty", "hidden or unmerged"),
        ("managed", "managed workspaces"),
        ("workspace symlink", "without symlinks"),
        ("legacy metadata", "legacy identity"),
        ("legacy ref", "legacy Git ref"),
        ("automerge", "auto-merge must be off"),
        ("unbound repo", "explicit repository"),
    ),
)
def test_unfit_checkout_or_task_refuses_before_provisioning(
    host, monkeypatch, invalid, error
):
    workspace, task = host.args["workspace"], host.args["task"]
    if invalid == "dirty":
        (workspace / "README.md").write_text("dirty\n", encoding="utf-8")
    elif invalid == "hidden dirty":
        _git(workspace, "update-index", "--assume-unchanged", "README.md")
        (workspace / "README.md").write_text("dirty\n", encoding="utf-8")
    elif invalid == "managed":
        monkeypatch.setattr(lane, "_managed_root", lambda: workspace)
    elif invalid == "workspace symlink":
        alias = workspace.with_name("workspace-alias")
        alias.symlink_to(workspace, target_is_directory=True)
        host.args["workspace"] = alias
    elif invalid == "legacy metadata":
        host.sql(
            "UPDATE tasks SET metadata = ?", json.dumps({"target_repos": ["code"]})
        )
    elif invalid == "legacy ref":
        _git(workspace, "branch", f"task/{task}")
    elif invalid == "automerge":
        host.sql("UPDATE boards SET automerge = 1")
    else:
        host.sql("UPDATE tasks SET repo_alias = ''")
    with pytest.raises(lane.LaneRefused, match=error):
        _run(host)
    assert host.keeper_calls == []
    assert host.broker_calls == []


@pytest.mark.parametrize("missing", ("native_jobs", "native_retired_jobs"))
def test_missing_lifecycle_table_refuses_before_reserving(host, missing):
    host.sql(f"ALTER TABLE {missing} RENAME TO unavailable_{missing}")
    with pytest.raises(lane.LaneRefused, match="requires migrations 0003 and 0004"):
        _run(host)
    db = host.args["db"]
    assert not db.with_name(f".{db.name}.checkout-locks").exists()
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []
    assert host.broker_calls == []


@pytest.mark.parametrize("events", (0, 2))
def test_missing_or_ambiguous_creation_event_refuses_new_request(host, events):
    if events == 0:
        host.sql("DELETE FROM task_activity")
    else:
        host.sql(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "SELECT task_id, actor, action, details, created_at FROM task_activity"
        )
    with pytest.raises(lane.LaneRefused, match="requires a unique task creation event"):
        _run(host)
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []


def test_unsupported_systemd_does_not_reserve_request(host, monkeypatch):
    def unsupported():
        raise lane.LaneRefused("unsupported systemd-run")

    db, task = host.args["db"], host.args["task"]
    with closing(lane._connect(db)) as conn:
        pin = lane._intake_pin_path(_task_checkout_lock_path(conn, db, task))

    with monkeypatch.context() as patch:
        patch.setattr(intake.systemd, "require_provision_support", unsupported)
        with pytest.raises(lane.LaneRefused, match="unsupported systemd-run"):
            _run(host)
    assert not pin.exists()
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []
    assert _run(host)["phase"] == "queued"


def test_readonly_checkout_can_be_corrected_without_an_init_intent(host):
    workspace = host.args["workspace"]
    mode = workspace.stat().st_mode & 0o777
    workspace.chmod(mode & ~0o222)
    try:
        with pytest.raises(lane.LaneRefused, match="readable and writable"):
            _run(host)
        assert list(host.args["job_dir"].iterdir()) == []
        assert host.keeper_calls == []
        assert host.broker_calls == []
    finally:
        workspace.chmod(mode)
    assert _run(host)["phase"] == "queued"


def test_clean_checkout_probe_does_not_execute_git_filter(host):
    workspace = host.args["workspace"]
    marker = workspace.parent / "filter-ran"
    git_config = workspace.parent / "included-config"
    git_config.write_text(
        f'[filter "test"]\n\tclean = touch {shlex.quote(str(marker))} && cat\n',
        encoding="utf-8",
    )
    _git(workspace, "config", "include.path", str(git_config))
    (workspace / ".gitattributes").write_text(
        "README.md filter=test\n", encoding="utf-8"
    )
    (workspace / "README.md").write_text("dirty\n", encoding="utf-8")

    with pytest.raises(lane.LaneRefused, match="executable Git filters"):
        _run(host)
    assert not marker.exists()


@pytest.mark.parametrize("declaration", ("included", "extension", "pack", "filter"))
def test_promisor_checkout_refuses_without_running_transport(host, declaration):
    workspace = host.args["workspace"]
    marker = workspace.parent / "transport-ran"
    transport = workspace.parent / "transport"
    transport.write_text(
        f"#!/bin/sh\n: > {shlex.quote(str(marker))}\n",
        encoding="utf-8",
        newline="\n",
    )
    transport.chmod(0o700)
    url = f"ext::{transport}"
    host.sql("UPDATE board_repositories SET git_url = ?", url)
    _git(workspace, "remote", "set-url", "origin", url)
    _git(workspace, "config", "protocol.ext.allow", "always")
    objects = workspace / ".git" / "objects"
    head = _git(workspace, "rev-parse", "HEAD")
    if declaration == "included":
        git_config = workspace.parent / "included-config"
        git_config.write_text(
            '[remote "origin"]\n\tpromisor = true\n', encoding="utf-8"
        )
        _git(workspace, "config", "include.path", str(git_config))
    elif declaration == "extension":
        _git(workspace, "config", "core.repositoryformatversion", "1")
        _git(workspace, "config", "extensions.partialClone", "origin")
    elif declaration == "filter":
        _git(workspace, "config", "remote.origin.partialclonefilter", "blob:none")
    else:
        (objects / "pack" / "pack-abandoned.promisor").touch()

    if declaration != "filter":
        (objects / head[:2] / head[2:]).unlink()

    with pytest.raises(lane.LaneRefused, match="does not allow promisor"):
        _run(host)
    assert not marker.exists()
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []


def test_checkout_accepts_ordinary_clone(host):
    original = host.args["workspace"]
    workspace = original.with_name("ordinary-clone")
    origin = _git(original, "remote", "get-url", "origin")
    _git(
        original.parent, "clone", "--quiet", "--no-local", str(original), str(workspace)
    )
    _git(workspace, "remote", "set-url", "origin", origin)
    assert _run(host, workspace=workspace)["phase"] == "queued"


@pytest.mark.parametrize("stale", ("creation", "automerge"))
def test_queued_intake_stale_before_first_write(host, queued, stale):
    if stale == "creation":
        host.recreate_task()
        error = "task creation identity changed"
    else:
        host.sql("UPDATE boards SET automerge = 1")
        error = "auto-merge must be off"
    with pytest.raises(lane.LaneRefused, match=error):
        _run_queued(queued)

    db = host.args["db"]
    assert not db.with_name(f".{db.name}.checkout-locks").exists()
    assert not host.registry.exists()
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == host.broker_calls == []
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_queued_intake_rechecks_profile_before_broker_init(host, queued, monkeypatch):
    load_request = intake._Intake.load_request

    def change_profile(operation, *args):
        locations = load_request(operation, *args)
        queued.profile["check_argv"] = ["/bin/false"]
        return locations

    monkeypatch.setattr(intake._Intake, "load_request", change_profile)
    with pytest.raises(lane.LaneRefused, match="saved request profile binding changed"):
        _run_queued(queued)

    assert len(host.keeper_calls) == 1
    assert host.broker_calls == []
    assert not (host.args["job_dir"] / intake._INIT).exists()
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_queued_intake_refuses_existing_saved_request(host, queued):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    host.fail_init = None

    with pytest.raises(lane.LaneRefused, match="cannot resume an existing request"):
        _run_queued(queued)

    assert host.broker_calls == ["init"]
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_queued_intake_refuses_wrong_head_before_provisioning(host, queued):
    _git(queued.args.workspace, "commit", "--allow-empty", "-m", "Different base")
    with pytest.raises(
        lane.LaneRefused, match="HEAD does not match the requested base"
    ):
        _run_queued(queued)

    assert host.keeper_calls == host.broker_calls == []
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.sql("SELECT phase FROM native_jobs") == []


@pytest.mark.parametrize(
    ("change", "error"),
    (
        ("creation", "task creation identity changed"),
        ("profile", "saved request profile binding changed"),
        ("head", "HEAD does not match the requested base"),
        ("dirty", "requires a clean Git checkout"),
    ),
)
def test_queued_intake_rechecks_authority_after_broker_status(
    host, queued, change, error
):
    def mutate():
        if change == "creation":
            host.recreate_task()
        elif change == "profile":
            queued.profile["check_argv"] = ["/bin/false"]
        elif change == "head":
            _git(
                queued.args.workspace, "commit", "--allow-empty", "-m", "Different base"
            )
        else:
            (queued.args.workspace / "unexpected").touch()

    host.before_enroll_status = mutate
    with pytest.raises(lane.LaneRefused, match=error):
        _run_queued(queued)

    assert host.broker_calls == ["init", "status"]
    assert host.sql("SELECT phase FROM native_jobs") == []
    board_pin = host.registry / lane._pins._workspace_key(host.args["workspace"])
    assert not board_pin.exists()
    assert not (host.args["job_dir"] / intake._STATE / lane._pins._OWNER).exists()


def test_enrollment_refuses_task_recreated_after_broker_status(host):
    # Every tasks column is copied; only the creation event can detect the swap.
    host.before_enroll_status = host.recreate_task
    with pytest.raises(lane.LaneRefused, match="task creation identity changed"):
        _run(host)
    assert host.broker_calls == ["init", "status"]
    assert host.sql("SELECT phase FROM native_jobs") == []
    board_pin = host.registry / lane._pins._workspace_key(host.args["workspace"])
    assert not board_pin.exists()
    assert not (host.args["job_dir"] / intake._STATE / lane._pins._OWNER).exists()


@pytest.mark.parametrize(
    ("statement", "error"),
    (
        ("UPDATE boards SET automerge = 1", "task or board changed"),
        (
            "UPDATE board_repositories SET target_branch = 'develop'",
            "repository link changed",
        ),
    ),
)
def test_enrollment_rechecks_link_and_board_after_broker_status(host, statement, error):
    host.before_enroll_status = lambda: host.sql(statement)
    with pytest.raises(lane.LaneRefused, match=error):
        _run(host)
    assert host.sql("SELECT phase FROM native_jobs") == []
    assert host.sql("SELECT status, assignee FROM tasks") == [("blocked", "human")]


@pytest.mark.parametrize("overlap", ("broker-only", "legacy", "database"))
def test_conflicting_job_directory_gets_no_files(host, overlap):
    job = host.args["job_dir"]
    parent = job.parent / "other-checkout"
    parent.mkdir()
    if overlap == "broker-only":
        for name in ("state", "delegation"):
            (job.parent / name).mkdir()
        identity = {
            key: intake._location(path, intake.stat.S_ISDIR)
            for key, path in (
                ("workspace", parent),
                ("state", job.parent / "state"),
                ("cgroup", job.parent / "delegation"),
            )
        }
        with lane._pins._registry(create=True) as registry:
            lane._pins._check_owner(
                registry,
                {
                    "mode": "standalone",
                    "locations": [path[0] for path in identity.values()],
                    **identity,
                },
                reserve=True,
                name=lane._pins._workspace_key(parent, broker=True),
            )
    elif overlap == "legacy":
        _git(parent, "init")
        host.sql(
            "INSERT INTO board_repositories (board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('test', 'legacy', ?, 1, 1)",
            str(parent),
        )
    else:
        host.sql(
            "INSERT INTO tasks (id, title, board_slug, status, assignee, created_at, updated_at) "
            "VALUES ('other', 'Other', 'test', 'blocked', 'human', 1, 1)"
        )
        host.sql(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, incarnation, "
            "generation, builder_argv, check_argv, phase, created_at) "
            "VALUES ('other', 'test', ?, ?, ?, ?, 1, '[]', '[]', 'queued', 1)",
            str(parent),
            str(job.parent / "state"),
            str(job.parent / "delegation"),
            "b" * 32,
        )
    nested_job = parent / "intake"
    nested_job.mkdir(mode=0o700)
    with pytest.raises(lane.LaneRefused, match="overlaps"):
        _run(host, job_dir=nested_job)
    assert list(nested_job.iterdir()) == []
    assert host.keeper_calls == []
    assert host.broker_calls == []


@pytest.mark.parametrize("origin", ("absent", "wrong", "multiple", "rewrite", "push"))
def test_checkout_requires_one_exact_effective_origin(host, origin):
    workspace = host.args["workspace"]
    wrong = "ssh://git@elsewhere.invalid/owner/code.git"
    if origin == "absent":
        _git(workspace, "remote", "remove", "origin")
    elif origin == "wrong":
        _git(workspace, "remote", "set-url", "origin", wrong)
    elif origin == "multiple":
        _git(workspace, "remote", "set-url", "--add", "origin", wrong)
    elif origin == "push":
        _git(workspace, "remote", "set-url", "--push", "origin", wrong)
    else:
        _git(
            workspace,
            "config",
            f"url.{wrong}.insteadOf",
            "https://example.invalid/code.git",
        )
    with pytest.raises(lane.LaneRefused, match="origin"):
        _run(host)
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []


def test_checkout_accepts_exact_non_github_origin(host):
    url = "git@gitlab.example.invalid:group/code.git"
    _git(host.args["workspace"], "remote", "set-url", "origin", url)
    host.sql("UPDATE board_repositories SET git_url = ?", url)
    assert _run(host)["phase"] == "queued"


@pytest.mark.parametrize("after_reserving", (False, True))
def test_db_swap_does_not_enroll_or_reserve_for_replacement(
    host, monkeypatch, after_reserving
):
    db = host.args["db"]
    original = db.with_name("original.db")
    replacement = db.with_name("replacement.db")
    identity = db.stat()
    with (
        closing(sqlite3.connect(db)) as source,
        closing(sqlite3.connect(replacement)) as dest,
    ):
        source.backup(dest)
    check_registry = lane._check_registry

    def swap(owner, locations, **kwargs):
        if after_reserving:
            check_registry(owner, locations, **kwargs)
        db.rename(original)
        replacement.rename(db)
        if not after_reserving:
            check_registry(owner, locations, **kwargs)

    monkeypatch.setattr(lane, "_check_registry", swap)
    with pytest.raises(lane.LaneRefused, match="database identity changed"):
        _run(host)
    board_pin = host.registry / lane._pins._workspace_key(host.args["workspace"])
    if after_reserving:
        owner = json.loads(board_pin.read_text())
        assert (owner["device"], owner["inode"]) == (identity.st_dev, identity.st_ino)
    else:
        assert not board_pin.exists()
    assert not (host.args["job_dir"] / "state" / lane._pins._OWNER).exists()
    for path in (original, db):
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT phase FROM native_jobs").fetchall() == []


def test_db_replacement_during_sqlite_connect_refuses_after_path_restored(
    host, monkeypatch
):
    db = host.args["db"]
    original = db.with_name("original.db")
    replacement = db.with_name("replacement.db")
    with (
        closing(sqlite3.connect(db)) as source,
        closing(sqlite3.connect(replacement)) as dest,
    ):
        source.backup(dest)
    connect = lane._connect

    def swapped_connect(path):
        db.rename(original)
        replacement.rename(db)
        try:
            return connect(path)
        finally:
            db.rename(replacement)
            original.rename(db)

    monkeypatch.setattr(lane, "_connect", swapped_connect)
    with pytest.raises(lane.LaneRefused, match="database identity changed"):
        _run(host)
    assert not db.with_name(f".{db.name}.checkout-locks").exists()
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []
    assert host.broker_calls == []


def test_ambiguous_sqlite_descriptors_refuse_before_reserving(host, monkeypatch):
    connect = lane._connect
    extra_fd = None

    def ambiguous_connect(path):
        nonlocal extra_fd
        conn = connect(path)
        extra_fd = os.open(path, os.O_RDONLY)
        return conn

    monkeypatch.setattr(lane, "_connect", ambiguous_connect)
    try:
        with pytest.raises(lane.LaneRefused, match="could not identify.*descriptor"):
            _run(host)
    finally:
        if extra_fd is not None:
            os.close(extra_fd)
    assert list(host.args["job_dir"].iterdir()) == []
    assert host.keeper_calls == []
    assert host.broker_calls == []


def test_db_hardlink_cannot_split_task_checkout_lock(host):
    db = host.args["db"]
    alias = db.with_name("alias.db")
    alias.hardlink_to(db)
    with pytest.raises(lane.LaneRefused, match="singly linked"):
        _run(host, db=alias)
    assert host.keeper_calls == []
    assert list(host.args["job_dir"].iterdir()) == []


def test_competing_job_dir_cannot_replace_ambiguous_task_request(host, monkeypatch):
    second = host.args["job_dir"].with_name("second")
    second.mkdir(mode=0o700)
    load_request = intake._Intake.load_request

    def compete(self, *args, **kwargs):
        try:
            return load_request(self, *args, **kwargs)
        except subprocess.CalledProcessError:
            with pytest.raises(
                lane.LaneRefused, match="task checkout is already in use"
            ):
                _run(host, job_dir=second)
            raise

    monkeypatch.setattr(intake._Intake, "load_request", compete)
    host.fail_keeper = True
    with pytest.raises(subprocess.CalledProcessError):
        _run(host)
    with pytest.raises(
        lane.LaneRefused, match="different or incomplete intake request"
    ):
        _run(host, job_dir=second)
    assert list(second.iterdir()) == []
    assert host.keeper_calls == [host.keeper["unit"]]


@pytest.mark.parametrize("pin_kind", ("interrupted", "directory", "dangling symlink"))
def test_manual_enroll_refuses_exact_intake_pin(host, capsys, pin_kind):
    db, task = host.args["db"], host.args["task"]
    workspace = host.args["workspace"]
    state = workspace.with_name("manual-state")
    cgroup = workspace.with_name("manual-cgroup")
    state.mkdir(mode=0o700)
    cgroup.mkdir()
    with closing(lane._connect(db)) as conn:
        lock = _task_checkout_lock_path(conn, db, task)
        pin = lane._intake_pin_path(lock)
        if pin_kind == "interrupted":
            host.fail_keeper = True
            with pytest.raises(subprocess.CalledProcessError):
                _run(host)
            assert pin.is_file()
        else:
            pin.parent.mkdir(mode=0o700)
            if pin_kind == "directory":
                pin.mkdir()
            else:
                pin.symlink_to(pin.with_name("missing"))

    args = host.args | {"state": state, "cgroup": cgroup}
    assert _manual_enroll(args) == 1
    assert "durable native intake reservation" in capsys.readouterr().err
    assert list(state.iterdir()) == []
    assert host.sql("SELECT phase FROM native_jobs") == []
    assert host.broker_calls == []


def _manual_enroll(args):
    return lane.main(
        ["enroll", *_cli({k: v for k, v in args.items() if k != "job_dir"})]
    )


@pytest.mark.parametrize("when", ("before enrollment", "before reserve"))
def test_manual_enroll_refuses_hard_linked_database(host, monkeypatch, capsys, when):
    db = host.args["db"]
    alias = db.with_name("alias.db")
    workspace = host.args["workspace"]
    state = workspace.with_name("manual-state")
    cgroup = workspace.with_name("manual-cgroup")
    state.mkdir(mode=0o700)
    cgroup.mkdir()
    args = host.args | {"state": state, "cgroup": cgroup}
    if when == "before enrollment":
        host.fail_keeper = True
        with pytest.raises(subprocess.CalledProcessError):
            _run(host)
    lane._ticket(workspace, state, cgroup, "init")
    if when == "before enrollment":
        alias.hardlink_to(db)
        assert _manual_enroll(args | {"db": alias}) == 1
        assert "singly linked" in capsys.readouterr().err
        assert not alias.with_name(f".{alias.name}.checkout-locks").exists()
    else:
        check_registry = lane._check_registry

        def link_before_reserve(owner, locations, **kwargs):
            alias.hardlink_to(db)
            check_registry(owner, locations, **kwargs)

        monkeypatch.setattr(lane, "_check_registry", link_before_reserve)
        assert _manual_enroll(args) == 1
        assert "database identity changed" in capsys.readouterr().err
        assert not (host.registry / lane._pins._workspace_key(workspace)).exists()
    assert not (state / lane._pins._OWNER).exists()
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_prior_unreleased_request_schema_fails_closed(host):
    path = host.args["job_dir"] / intake._REQUEST
    path.touch(mode=0o600)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "unit": f"zerofactory-native-intake-{'a' * 32}.service",
                "repo": {"board_slug": "test"},
            }
        )
    )
    with pytest.raises(
        lane.LaneRefused, match="request, path identities, or boot changed"
    ):
        _run(host)
    assert host.keeper_calls == []
    assert [p.name for p in path.parent.iterdir()] == [intake._REQUEST]


@pytest.mark.parametrize("deleted", (False, True))
def test_release_preserves_archive_and_review_checkout(
    host, monkeypatch, capsys, deleted
):
    first = _run(host)
    host.sql("UPDATE native_jobs SET phase = 'packaged', drained = 1")
    host.receipt = (host.receipt[0], 3, "packaged")
    with pytest.raises(lane.LaneRefused, match="active native job"):
        _run(host, release=True)
    with closing(lane._connect(host.args["db"])) as conn:
        lane._retire(conn, host.args["db"], host.args["task"])
    # Publishing can later create a separate managed review checkout for the task.
    managed = host.args["job_dir"].with_name("managed")
    checkout = managed / "test" / "worktrees" / host.args["task"]
    checkout.mkdir(parents=True)
    monkeypatch.setattr(lane, "_managed_root", lambda: managed)
    host.sql("UPDATE tasks SET workspace_path = ?", str(checkout))
    if deleted:
        host.sql("DELETE FROM tasks")
        checkout.rmdir()
        checkout.symlink_to(host.args["workspace"], target_is_directory=True)
        with pytest.raises(
            lane.LaneRefused, match="overlaps a configured legacy checkout"
        ):
            _run(host, release=True)
        assert host.release_calls == []
        checkout.unlink()
        checkout.mkdir()
    archived = host.sql("SELECT * FROM native_retired_jobs")
    tasks = host.sql("SELECT * FROM tasks")
    pins = {p.name: p.read_bytes() for p in host.registry.glob("*.json")}
    receipt = host.receipt
    host.receipt = ("b" * 32, 3, "packaged")
    with pytest.raises(lane.LaneRefused, match="broker receipt changed"):
        _run(host, release=True)
    assert host.release_calls == []
    assert not (host.args["job_dir"] / intake._RELEASE).exists()

    host.receipt = receipt
    assert intake.main([*_cli(host.args), "--release"]) == 0
    assert json.loads(capsys.readouterr().out) == {**first, "phase": "released"}
    assert host.broker_calls[-2:] == ["status", "finalize"]
    assert host.release_calls == [first["unit"]]
    assert host.sql("SELECT * FROM native_retired_jobs") == archived
    assert host.sql("SELECT * FROM tasks") == tasks
    assert {p.name: p.read_bytes() for p in host.registry.glob("*.json")} == pins
    reason = "requires an existing task" if deleted else "release was requested"
    with pytest.raises(lane.LaneRefused, match=reason):
        _run(host)
    assert host.keeper_calls == [first["unit"]]


@pytest.mark.parametrize(
    "case", ("live task", "deleted task", "rebound task", "unexplained")
)
def test_release_recorded_keeper_before_any_init(host, monkeypatch, case):
    save = intake._save

    def interrupted(directory, name, record):
        if name == intake._INIT:
            raise OSError("interrupted before initialization")
        return save(directory, name, record)

    monkeypatch.setattr(intake, "_save", interrupted)
    with pytest.raises(OSError, match="interrupted before initialization"):
        _run(host)
    unit = host.keeper["unit"]
    if case == "deleted task":
        host.delete_task()
        with (
            lane._pins._registry(create=False) as registry_fd,
            lane._runner_lock(registry_fd) as contender,
        ):
            assert contender is not None
            with pytest.raises(lane.LaneRefused, match="another native reservation"):
                _run(host, release=True)
        assert host.release_calls == []
        assert not (host.args["job_dir"] / intake._RELEASE).exists()
    elif case == "rebound task":
        managed = host.args["job_dir"].with_name("managed")
        checkout = managed / "replacement" / "worktrees" / host.args["task"]
        checkout.parent.mkdir(parents=True)
        checkout.symlink_to(host.args["workspace"], target_is_directory=True)
        monkeypatch.setattr(lane, "_managed_root", lambda: managed)
        host.sql(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('replacement', 1, 1)"
        )
        host.sql("UPDATE tasks SET board_slug = 'replacement'")
        with pytest.raises(
            lane.LaneRefused, match="overlaps a configured legacy checkout"
        ):
            _run(host, release=True)
        assert host.release_calls == []
        assert not (host.args["job_dir"] / intake._RELEASE).exists()
        checkout.unlink()
    if case == "unexplained":
        (host.args["job_dir"] / intake._STATE / "partial").touch()
        with pytest.raises(lane.LaneRefused, match="unexplained state"):
            _run(host, release=True)
        assert host.release_calls == []
    else:
        result = _run(host, release=True)
        assert result == {
            "task_id": host.args["task"],
            "phase": "released",
            "unit": unit,
        }
        assert host.release_calls == [unit]
        error = (
            "requires an existing task"
            if case == "deleted task"
            else "release was requested"
        )
        with pytest.raises(lane.LaneRefused, match=error):
            _run(host)
    assert host.keeper_calls == [unit]
    assert host.broker_calls == []
    assert host.sql("SELECT * FROM native_jobs") == []
    assert host.sql("SELECT * FROM native_retired_jobs") == []


def test_release_missing_task_and_request_creates_no_lock(host):
    host.delete_task()
    with pytest.raises(lane.LaneRefused, match="requires an exact recorded request"):
        _run(host, release=True)
    db = host.args["db"]
    assert not db.with_name(f".{db.name}.checkout-locks").exists()
    assert not host.registry.exists()
    assert host.release_calls == []


def test_failed_keeper_stop_leaves_release_intent_and_never_reenrolls(
    host, monkeypatch
):
    save = intake._save

    def before_init(directory, name, record):
        if name == intake._INIT:
            raise OSError("stopped before initialization")
        return save(directory, name, record)

    monkeypatch.setattr(intake, "_save", before_init)
    with pytest.raises(OSError, match="stopped before initialization"):
        _run(host)
    unit = host.keeper["unit"]

    def stop_failed(_unit, _keeper):
        assert (host.args["job_dir"] / intake._RELEASE).is_file()
        raise lane.LaneRefused("exact keeper exit not confirmed")

    with monkeypatch.context() as patch:
        patch.setattr(intake.systemd, "release", stop_failed)
        with pytest.raises(lane.LaneRefused, match="exit not confirmed"):
            _run(host, release=True)
    with pytest.raises(lane.LaneRefused, match="release was requested"):
        _run(host)
    assert _run(host, release=True)["phase"] == "released"
    assert host.keeper_calls == [unit]
    assert host.release_calls == [unit]
    assert host.broker_calls == []
