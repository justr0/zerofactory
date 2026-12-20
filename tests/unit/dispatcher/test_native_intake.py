"""Intake recovery with real Git, SQLite and private records, without systemd."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from argparse import Namespace
from contextlib import closing
from types import SimpleNamespace

import pytest

from dispatcher import native_intake as intake
from dispatcher import native_lane as lane
from tests.unit.test_native_pipeline import _git


@pytest.fixture
def host(tmp_path, initialized_db, git_repo, monkeypatch):
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("native intake requires unprivileged Linux")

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
    sql(
        "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, created_at, updated_at) "
        "VALUES (?, 'Intake', 'test', 'code', 'blocked', 'human', 1, 1)",
        task,
    )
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
        boot="first-boot",
        keeper=None,
        keeper_calls=[],
        broker_calls=[],
        fail_init=None,
        fail_keeper=False,
        before_enroll_status=None,
        receipt=("a" * 32, 1, "ready"),
    )
    monkeypatch.setattr(intake.systemd, "boot_id", lambda: fixture.boot)

    def provision(unit, *, start=True):
        fixture.keeper_calls.append((unit, start))
        if start:
            fixture.keeper = {"unit": unit, "cgroup": str(cgroup)}
        if fixture.keeper is None:
            raise lane.LaneRefused("keeper no longer exists")
        if fixture.fail_keeper:
            raise subprocess.CalledProcessError(1, "systemd-run")
        return fixture.keeper

    def verify(unit, expected):
        if fixture.keeper != expected or expected["unit"] != unit:
            raise lane.LaneRefused("keeper identity changed")

    def ticket(workspace, state, delegated, action, *, lock=None, intake_lock=None):
        fixture.broker_calls.append(action)
        fd = intake_lock if intake_lock is not None else lock
        assert lane._pins._identity(os.fstat(fd)) == lane._pins._identity(
            (job_dir / lane._LOCK).stat()
        )
        ready = state / "ready"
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
            with lane._pins._registry(create=True) as registry_fd:
                lane._pins._check_owner(
                    registry_fd,
                    {
                        "mode": "pipeline",
                        "locations": [path[0] for path in identity.values()],
                        **identity,
                    },
                    reserve=True,
                    name=f"broker-{lane._pins._workspace_key(workspace)}",
                )
            ready.touch()
            if fixture.fail_init == "complete":
                raise subprocess.CalledProcessError(1, "native_pipeline")
        elif not ready.is_file():
            raise subprocess.CalledProcessError(1, "native_pipeline")
        if lock is not None and fixture.before_enroll_status is not None:
            fixture.before_enroll_status()
        return fixture.receipt

    monkeypatch.setattr(intake.systemd, "provision", provision)
    monkeypatch.setattr(intake.systemd, "verify", verify)
    monkeypatch.setattr(lane, "_ticket", ticket)
    return fixture


def _run(host, **changes):
    return intake._intake(Namespace(**(host.args | changes)))


def test_enrolled_retry_reports_current_phase_without_resetting_task(host, capsys):
    cli = []
    for key, value in host.args.items():
        cli.extend(
            (
                f"--{key.replace('_', '-')}",
                json.dumps(value) if isinstance(value, list) else str(value),
            )
        )
    assert intake.main(cli) == 0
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
    assert host.keeper_calls == [(first["unit"], True)]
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
        lane.LaneRefused, match="identity changed|boot changed|empty job directory"
    ):
        _run(host, **changes)
    assert host.keeper_calls == [(first["unit"], True)]
    assert host.broker_calls == ["init", "status"]
    assert host.sql("SELECT phase FROM native_jobs") == [("queued",)]


@pytest.mark.parametrize("interruption", ("empty", "partial", "replaced"))
def test_ambiguous_init_is_never_run_again(host, interruption):
    host.fail_init = "empty" if interruption == "replaced" else interruption
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    if interruption == "replaced":
        state = host.args["job_dir"] / "state"
        state.rename(state.with_name("old-state"))
        state.mkdir(mode=0o700)
    host.fail_init = None
    with pytest.raises(
        lane.LaneRefused,
        match="could not authenticate|state directory identity changed",
    ):
        _run(host)
    assert host.keeper_calls == [(host.keeper["unit"], True)]
    assert host.broker_calls == (
        ["init"] if interruption == "replaced" else ["init", "status"]
    )
    assert host.sql("SELECT phase FROM native_jobs") == []


def test_recover_completed_init_after_receipt_is_lost(host):
    host.fail_init = "complete"
    with pytest.raises(lane.LaneRefused, match="initialization did not complete"):
        _run(host)
    assert host.sql("SELECT phase FROM native_jobs") == []
    host.fail_init = None
    assert _run(host)["phase"] == "queued"
    assert host.keeper_calls == [(host.keeper["unit"], True)]
    assert host.broker_calls == ["init", "status", "status"]


@pytest.mark.parametrize("lost", (False, True))
def test_interrupted_keeper_provision_does_not_start_again(host, lost):
    host.fail_keeper = True
    with pytest.raises(subprocess.CalledProcessError):
        _run(host)
    unit = host.keeper["unit"]
    host.fail_keeper = False
    if lost:
        host.keeper = None
        with pytest.raises(lane.LaneRefused, match="no longer exists"):
            _run(host)
        assert host.broker_calls == []
    else:
        assert _run(host)["unit"] == unit
    assert host.keeper_calls == [(unit, True), (unit, False)]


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
