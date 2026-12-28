"""Exercise native board ownership through the scheduler, broker and mounted API."""

import ctypes
import errno
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dispatcher import fcntl, native_intake, native_intake_systemd
from dispatcher import native_lane as lane
from dispatcher.native_db_identity import open_bound_db
from dispatcher.scheduler import (
    _review_checkout_fence,
    _review_poll_snapshot,
    run_dispatch_cycle,
)
from dispatcher.worktree import _checkout_file_lock, _task_checkout_lock_path
from migrations.runner import run_migrations
from native_broker_registry import _read_owner, _registry, _workspace_key
from native_pipeline import _RECEIPT, PACKAGE_BUNDLE_NAME
from tests.unit.dispatcher.native_lane_wait import wait_for_package
from tests.unit.native_test_support import _git
from tests.unit.test_migrations import _install_native_0006_draft
from tests.unit.test_native_pipeline import _call, _state, _ticket
from tests.unit.test_native_worker import _populated
from tests.unit.test_native_worker import disposable_cgroup as disposable_cgroup
from tests.unit.test_native_worker import native_broker_pins as native_broker_pins


_ROOT = Path(__file__).resolve().parents[3]
_TIMEOUT = 8
_TASKS = "/api/plugins/zerofactory/tasks"
_PAYLOAD = "native $value; not shell syntax"
_PREVIOUS_BOOT = "11111111-1111-1111-1111-111111111111"
_CURRENT_BOOT = "22222222-2222-2222-2222-222222222222"
_BUILDER = (
    "/usr/bin/sh",
    "-ec",
    "until test -f .git/release-builder; do /usr/bin/sleep 0.02; done; "
    'printf "%s\n" "$1" >> result',
    "native-builder",
    _PAYLOAD,
)
_CHECK = (
    "/usr/bin/sh",
    "-ec",
    'test "$(cat result)" = "$(printf \'baseline\n%s\' "$1")"',
    "native-check",
    _PAYLOAD,
)


def _run(*args, env=None):
    return subprocess.run(
        [sys.executable, *args],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
    )


def _json(result):
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.fixture
def native_reservations():
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("native dispatch requires an unprivileged Linux user")

    # This fixture tears down after disposable_cgroup. Never remove a
    # production pin or release a test pin while its sandbox may still run.
    expected = {}
    yield expected
    if not expected:
        return
    with suppress(FileNotFoundError), _registry(create=False) as registry:
        for name, records in expected.items():
            try:
                actual = _read_owner(registry, name)
            except FileNotFoundError:
                continue
            assert actual in records
            assert not Path(actual["locations"][2]).exists()
            os.unlink(name, dir_fd=registry)


@pytest.fixture
def provisioned(
    tmp_path, initialized_db, native_reservations, disposable_cgroup, native_broker_pins
):
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "--template=")
    (source / "result").write_text("baseline\n")
    _git(source, "add", "result")
    _git(
        source,
        "-c",
        "user.name=Native scheduler test",
        "-c",
        "user.email=native-test@example.invalid",
        "commit",
        "-qm",
        "Baseline",
    )
    workspace = tmp_path / "native-checkout"
    _git(tmp_path, "clone", "-q", "--no-local", str(source), str(workspace))
    state = tmp_path / "native-state"
    state.mkdir(mode=0o700)
    options = (
        "--workspace",
        str(workspace.resolve()),
        "--state",
        str(state.resolve()),
        "--cgroup",
        str(disposable_cgroup.resolve()),
    )
    pipeline = [sys.executable, str(_ROOT / "native_pipeline.py"), *options]
    native_broker_pins(workspace, state, disposable_cgroup, mode="pipeline")
    initial = _state(pipeline, "init")
    assert initial["phase"] == "ready"
    db = initialized_db.resolve()
    db_identity = db.stat()
    name = _workspace_key(workspace.resolve())

    def enroll(task_id):
        native_reservations.setdefault(name, []).append(
            {
                "db": str(db),
                "device": db_identity.st_dev,
                "inode": db_identity.st_ino,
                "task": task_id,
                "incarnation": initial["incarnation"],
                "locations": list(options[1::2]),
            }
        )
        return _enroll(db, task_id, options)

    return source, workspace, options, pipeline, enroll


def _insert_holds(conn, *task_ids):
    conn.execute(
        "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
    )
    conn.executemany(
        "INSERT INTO tasks (id, title, board_slug, status, assignee, created_at, updated_at) "
        "VALUES (?, ?, 'test', 'blocked', 'human', 1, 1)",
        ((task_id, task_id) for task_id in task_ids),
    )


def _enroll(db, task_id, options):
    return _run(
        "-m",
        "dispatcher.native_lane",
        "enroll",
        "--db",
        str(db),
        "--task",
        task_id,
        *options,
        "--builder-argv",
        json.dumps(_BUILDER),
        "--check-argv",
        json.dumps(_CHECK),
    )


def _native_admin(db, task_id, action):
    return _run(
        "-m", "dispatcher.native_lane", action, "--db", str(db), "--task", task_id
    )


def _phases(db, *task_ids):
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return {
            task: phase
            for task, (phase, _) in lane.native_facts(conn.cursor(), task_ids).items()
        }


def _cycle(db):
    result = run_dispatch_cycle(db)
    assert result["ok"] and not result.get("skipped"), result
    return result


def _cycle_process(db, lock):
    return _json(
        _run(
            "-c",
            "import json, sys; from pathlib import Path; "
            "from dispatcher.scheduler import run_dispatch_cycle; "
            "print(json.dumps(run_dispatch_cycle(Path(sys.argv[1]))))",
            str(db),
            env=dict(os.environ, ZEROFACTORY_LOCK_PATH=str(lock)),
        )
    )


def _read_json(response):
    assert response.status_code == 200, response.text
    return response.json()


def _wait_for_builder(db, cgroup):
    deadline = time.monotonic() + _TIMEOUT
    while not _populated(cgroup):
        assert time.monotonic() < deadline, _phases(db, "native")
        time.sleep(0.02)


@pytest.fixture
def restart_job(initialized_db, tmp_path, monkeypatch, request):
    """Use real private pins, SQLite, and locks without touching user services."""
    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("native dispatch requires an unprivileged Linux user")
    monkeypatch.setenv("ZEROFACTORY_NATIVE_DISPATCH", "1")
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(tmp_path / "legacy"))
    registry_path = tmp_path.joinpath(*lane._pins._REGISTRY_PARTS)
    monkeypatch.setattr(lane._pins, "_registry_path", lambda: registry_path)

    db = initialized_db.resolve()
    if schema := getattr(request, "param", None):
        db = tmp_path / "pre-admission.db"
        source = _ROOT / "migrations"
        older = tmp_path / "migrations"
        older.mkdir()
        for path in source.glob("*.sql"):
            if path.stem < lane._RUNNER_START_MIGRATION:
                (older / path.name).write_bytes(path.read_bytes())
        run_migrations(db, migrations_dir=older)
        if schema == "pending":
            # DDL is visible, but the framework did not record completion.
            migration = source / f"{lane._RUNNER_START_MIGRATION}.sql"
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript(migration.read_text(encoding="utf-8"))
        elif schema in ("live", "56ca20c"):
            with closing(sqlite3.connect(db)) as conn:
                _install_native_0006_draft(conn, historical_archive=schema == "56ca20c")

    database_targets = (str(db), f"{db} (deleted)")

    def database_fds():
        # In-process runner tests share pytest's descriptors. Inventory only
        # this fixture's database so unrelated threads closing fds cannot
        # invalidate the CLI's binding of the real pin and SQLite descriptors.
        fds = {}
        with os.scandir("/proc/self/fd") as entries:
            for entry in entries:
                try:
                    target = os.readlink(entry.path)
                except FileNotFoundError:
                    continue
                if target in database_targets:
                    fd = int(entry.name)
                    fds[fd] = os.fstat(fd)
        return fds

    monkeypatch.setattr(native_intake, "_regular_fds", database_fds)

    def create_locations(root):
        job_dir = root / "job"
        job_dir.mkdir(mode=0o700)
        locations = (
            root / "checkout",
            job_dir / native_intake._STATE,
            root / "cg",
        )
        for path in locations:
            path.mkdir(mode=0o700)
        return locations

    initial_locations = create_locations(tmp_path)
    task, incarnation = "native", "a" * 32

    def identity(path):
        info = path.stat()
        return [info.st_dev, info.st_ino]

    def enroll(phase, *, supervised=True, followup=False):
        if followup:
            root = tmp_path / "followup"
            root.mkdir(mode=0o700)
            locations = create_locations(root)
            job_task, job_incarnation, intake_id = "next", "c" * 32, "d" * 32
        else:
            locations = initial_locations
            job_task, job_incarnation, intake_id = task, incarnation, "b" * 32
        workspace, state, cgroup = locations
        job_dir = state.parent
        paths = list(map(str, locations))
        board_owner = lane._owner(db, job_task, job_incarnation)
        broker_owner = {
            "version": 1,
            "mode": "pipeline",
            "boot_id": native_intake_systemd.boot_id(),
            "locations": paths,
            **{
                label: [str(path), *identity(path)]
                for label, path in zip(("workspace", "state", "cgroup"), locations)
            },
        }
        if supervised:
            broker_owner["intake_id"] = intake_id
            with lane._state_dir(job_dir) as fd:
                native_intake._save(
                    fd,
                    native_intake._KEEPER,
                    {
                        "unit": f"zerofactory-native-intake-{intake_id}.service",
                        "boot_id": broker_owner["boot_id"],
                        "job_dir": str(job_dir),
                        "job_dir_inode": identity(job_dir),
                        "cgroup": str(cgroup),
                        "cgroup_inode": identity(cgroup),
                    },
                )
        with lane._state_dir(state) as fd, lane._runner_lock(fd) as lock:
            assert lock is not None
            lane._pins._check_owner(fd, board_owner, reserve=True)
        with lane._pins._registry(create=True) as fd:
            key = _workspace_key(workspace)
            lane._pins._check_owner(
                fd, {**board_owner, "locations": paths}, name=key, reserve=True
            )
            lane._pins._check_owner(
                fd, broker_owner, name=f"broker-{key}", reserve=True
            )
        with closing(sqlite3.connect(db)) as conn, conn:
            if followup:
                conn.execute(
                    "INSERT INTO tasks (id, title, board_slug, status, assignee, created_at, updated_at) "
                    "VALUES ('next', 'next', 'test', 'blocked', 'human', 1, 1)"
                )
            else:
                _insert_holds(conn, task, "legacy")
            conn.execute(
                "INSERT INTO native_jobs (task_id, board_slug, workspace, state, "
                "cgroup, incarnation, generation, builder_argv, check_argv, phase, created_at) "
                "VALUES (?, 'test', ?, ?, ?, ?, 1, ?, ?, ?, 1)",
                (
                    job_task,
                    *paths,
                    job_incarnation,
                    json.dumps(_BUILDER),
                    json.dumps(_CHECK),
                    phase,
                ),
            )

    return db, task, incarnation, initial_locations[1], enroll


def _tick_native(db):
    with open_bound_db(db, lambda: lane._connect(db)) as (conn, pin):
        return lane.tick_native_lane(conn, db, pin)


def _job_outcome(db, task):
    with closing(lane._connect(db)) as conn:
        job = lane._job(conn, task)
        return job["phase"], job["reason"], job["drained"], job["cancel_requested"]


def _run_scheduled_native(command):
    assert lane.main(command[command.index("_run") :]) == 0


def _launch_deadline(db, task):
    with closing(lane._connect(db)) as conn:
        return lane._job(conn, task)["runner_start_deadline_ns"]


def _fail_managed_resolve(monkeypatch, path, error):
    resolve = Path.resolve
    failures = []

    def resolve_or_fail(candidate, *, strict=False):
        if candidate == path and not strict:
            failures.append(candidate)
            raise error("managed path cannot be resolved")
        return resolve(candidate, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_or_fail)
    return failures


@pytest.mark.parametrize("supervised", [True, False], ids=["intake", "manual"])
def test_starting_runner_uses_the_authenticated_pin_and_rejects_stale_incarnation(
    restart_job, monkeypatch, supervised
):
    db, task, incarnation, _, enroll = restart_job
    enroll("starting", supervised=supervised)
    actions = []
    launches = []
    clock = 100

    def broker(workspace, state, cgroup, action, ticket, argv, *, lock):
        nonlocal clock
        actions.append(action)
        if action == "dispatch":
            with closing(lane._connect(db)) as conn:
                job = lane._job(conn, task)
                assert (job["phase"], job["runner_admission_version"]) == ("running", 1)
            # The start deadline must not revoke an admitted runner's package.
            clock += lane._RUNNER_START_GRACE_NS
        number, phase = {
            "dispatch": (1, "built"),
            "package": (3, "packaged"),
            "status": (3, "packaged"),
        }[action]
        return incarnation, number, phase

    def start_supervised(job_incarnation, command, **kwargs):
        assert supervised, "manual enrollment must remain detached"
        assert job_incarnation == incarnation
        launches.append(command)

    def start_detached(command, **kwargs):
        assert not supervised, "automatic intake must survive dispatcher teardown"
        launches.append(command)

    def verify_keeper(unit, binding):
        assert supervised, "manual enrollment has no keeper"
        assert binding["unit"] == unit

    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", verify_keeper)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", start_supervised)
    monkeypatch.setattr(lane.subprocess, "Popen", start_detached)
    monkeypatch.setattr(lane, "_ticket", broker)

    assert _tick_native(db) == 0
    (command,) = launches
    assert (_launch_deadline(db, task) is not None) == supervised
    assert (
        lane.main(["_run", "--db", str(db), "--task", task, "--incarnation", "f" * 32])
        == 0
    )
    if supervised:
        deadline = _launch_deadline(db, task)
        stale = [arg for arg in command if not arg.startswith("--start-deadline-ns=")]
        _run_scheduled_native(stale)
        _run_scheduled_native([*stale, f"--start-deadline-ns={deadline + 1}"])
    assert _job_outcome(db, task) == ("starting", None, 0, 0)
    assert actions == []

    _run_scheduled_native(command)
    assert _job_outcome(db, task) == ("packaged", None, 1, 0)
    assert actions == ["dispatch", "package", "status"]


@pytest.mark.parametrize(
    ("receipt", "outcome"),
    [
        (("a" * 32, 3, "packaged"), ("packaged", None, 1, 0)),
        (("f" * 32, 3, "packaged"), ("held", "interrupted", 0, 0)),
        (("a" * 32, 1, "ready"), ("held", "interrupted", 0, 0)),
        (("a" * 32, 1, "built"), ("held", "interrupted", 0, 0)),
        (None, ("held", "interrupted", 0, 0)),
    ],
)
def test_restarted_dispatcher_only_reconciles_after_inherited_runner_lock_is_released(
    restart_job, monkeypatch, receipt, outcome
):
    db, task, _, state, enroll = restart_job
    enroll("running")
    actions = []
    commands = []

    def broker(workspace, state, cgroup, action, ticket, argv, *, lock):
        assert action == "status", f"restart replayed native {action}"
        actions.append(action)
        if receipt is None:
            raise subprocess.TimeoutExpired("native_pipeline", 1)
        return receipt

    def schedule_poll(command, **kwargs):
        commands.append(command)

    def restarted_tick():
        _tick_native(db)
        if commands:
            (command,) = commands
            commands.clear()
            _run_scheduled_native(command)

    def no_supervised_start(*args, **kwargs):
        pytest.fail("a running job must not start a supervised builder again")

    monkeypatch.setattr(native_intake_systemd, "launch_runner", no_supervised_start)
    monkeypatch.setattr(lane.subprocess, "Popen", schedule_poll)
    monkeypatch.setattr(lane, "_ticket", broker)

    with lane._state_dir(state) as fd, lane._runner_lock(fd) as lock:
        assert lock is not None
        # As with a broker inheriting its runner's lock, closing the owner's
        # FD does not release the flock while another holder remains.
        inherited = os.dup(lock)
    try:
        restarted_tick()
        assert _job_outcome(db, task) == ("running", None, 0, 0)
        assert actions == []
    finally:
        os.close(inherited)

    restarted_tick()
    restarted_tick()
    assert _job_outcome(db, task) == outcome
    assert actions == ["status"]


def test_starting_refuses_automatic_intake_without_its_keeper(restart_job, monkeypatch):
    db, task, _, state, enroll = restart_job
    enroll("starting")
    (state.parent / native_intake._KEEPER).unlink()

    def no_runner(*args, **kwargs):
        pytest.fail("an automatic pin without its keeper cannot authorize any runner")

    monkeypatch.setattr(native_intake_systemd, "verify", no_runner)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", no_runner)
    monkeypatch.setattr(lane.subprocess, "Popen", no_runner)

    _tick_native(db)
    assert _job_outcome(db, task) == ("held", "scheduler_launch_failed", 0, 0)


@pytest.mark.parametrize(
    ("advance", "uncertain", "expected"),
    [
        (False, False, ("held", "scheduler_launch_failed")),
        (False, True, ("starting", None)),
        (True, False, ("running", None)),
        (True, True, ("running", None)),
    ],
)
def test_starting_launch_outcome_preserves_possible_admission(
    restart_job, monkeypatch, advance, uncertain, expected
):
    db, task, _, _, enroll = restart_job
    enroll("queued")

    def refuse_launch(*args, **kwargs):
        if advance:
            # The original runner can win before this caller sees a failure.
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
                    "WHERE task_id = ?",
                    (task,),
                )
        if uncertain:
            raise native_intake_systemd.RunnerLaunchUnconfirmed("ambiguous unit start")
        raise OSError("systemd client did not execute")

    def no_detached_fallback(*args, **kwargs):
        pytest.fail("intake launch refusal must not fall back to a detached builder")

    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, binding: None)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", refuse_launch)
    monkeypatch.setattr(lane.subprocess, "Popen", no_detached_fallback)

    assert _tick_native(db) == 1
    assert _job_outcome(db, task) == (*expected, 0, 0)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT id, status, assignee, worker_pid, pr_url FROM tasks ORDER BY id"
        ).fetchall() == [
            ("legacy", "blocked", "human", None, None),
            (task, "blocked", "human", None, None),
        ]


@pytest.mark.parametrize("outcome", ["accepted", "unconfirmed", "crash"])
def test_start_intent_is_committed_before_send_and_never_replayed(
    restart_job, monkeypatch, outcome
):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    clock = 100
    launches = []
    real_write = lane._write
    crashed = False

    @contextmanager
    def crash_after_intent_commit(conn):
        nonlocal crashed
        with real_write(conn):
            yield
        if not crashed and _launch_deadline(db, task) is not None:
            crashed = True
            raise KeyboardInterrupt

    def launch(incarnation, command, **kwargs):
        assert _launch_deadline(db, task) == 100 + lane._RUNNER_START_GRACE_NS
        launches.append(command)
        if outcome == "unconfirmed":
            raise native_intake_systemd.RunnerLaunchUnconfirmed("manager disconnected")

    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", launch)

    if outcome == "crash":
        monkeypatch.setattr(lane, "_write", crash_after_intent_commit)
        with pytest.raises(KeyboardInterrupt):
            _tick_native(db)
        assert launches == []
    else:
        assert _tick_native(db) == 1
    assert _job_outcome(db, task) == ("starting", None, 0, 0)
    assert _tick_native(db) == 0

    # A vanished manager/keeper cannot trigger a retry, early hold, or
    # contention with the original runner before expiry.
    (state.parent / native_intake._KEEPER).unlink()
    with monkeypatch.context() as observing:
        observing.setattr(
            lane,
            "_existing_runner_lock",
            lambda *a, **k: pytest.fail("observation took lock"),
        )
        assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("starting", None, 0, 0)
    clock += lane._RUNNER_START_GRACE_NS
    with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
        assert lock is not None
        assert _tick_native(db) == 0
        assert _job_outcome(db, task) == ("starting", None, 0, 0)

    assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("held", "runner_start_unconfirmed", 0, 0)
    assert _tick_native(db) == 0
    if outcome == "crash":
        assert launches == []
    else:
        (command,) = launches
        monkeypatch.setattr(
            lane, "_ticket", lambda *a, **k: pytest.fail("late broker call")
        )
        _run_scheduled_native(command)


def test_missing_initial_lock_parks_an_unissued_job(restart_job):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    (state / lane._LOCK).unlink()

    assert _tick_native(db) == 1
    assert _job_outcome(db, task) == ("held", "scheduler_launch_failed", 0, 0)
    assert _launch_deadline(db, task) is None


def test_occupied_runner_lock_does_not_consume_start_intent(restart_job, monkeypatch):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    launches = []
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda *a, **k: launches.append(a)
    )

    with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
        assert lock is not None
        assert _tick_native(db) == 1
        assert _tick_native(db) == 0
        assert _launch_deadline(db, task) is None
        assert not launches
    assert _tick_native(db) == 0
    assert _launch_deadline(db, task) is not None
    assert len(launches) == 1


def test_expiry_will_not_fence_under_a_replacement_lock(
    restart_job, monkeypatch, caplog
):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    clock = 100
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", lambda *a, **k: None)
    assert _tick_native(db) == 1

    lock = state / lane._LOCK
    original = lock.rename(state / "original-lock")
    lock.touch(mode=0o600)
    clock += lane._RUNNER_START_GRACE_NS
    assert _tick_native(db) == 0
    assert "no longer has its original lock" in caplog.text
    assert _job_outcome(db, task) == ("starting", None, 0, 0)

    original.replace(lock)
    assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("held", "runner_start_unconfirmed", 0, 0)


@pytest.mark.parametrize("content", ["missing", "different"])
def test_recycled_lock_inode_cannot_admit_or_expire_start_intent(
    restart_job, monkeypatch, content
):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    clock = 100
    launches = []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    monkeypatch.setattr(
        lane, "_ticket", lambda *a, **k: pytest.fail("replacement lock called broker")
    )
    assert _tick_native(db) == 1
    (command,) = launches

    lock_path = state / lane._LOCK
    marker = lock_path.read_bytes()
    assert marker
    with closing(lane._connect(db)) as conn:
        issued = lane._job(conn, task)
    for _ in range(2):
        with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
            assert lock is not None
        assert _tick_native(db) == 0
    assert lock_path.read_bytes() == marker

    original = lock_path.rename(state / "original-lock")
    lock_path.touch(mode=0o600)
    if content == "different":
        first = b"1" if marker.startswith(b"0") else b"0"
        lock_path.write_bytes(first + marker[1:])

    identity = lane._pins._identity
    original_identity = identity(original.stat())
    replacement_identity = identity(lock_path.stat())
    assert replacement_identity != original_identity

    def recycled_identity(info):
        observed = identity(info)
        return original_identity if observed == replacement_identity else observed

    # Both the opened descriptor and pathname still refer to the actual
    # replacement; only its observed identity for the durable intent matches.
    with monkeypatch.context() as recycled:
        recycled.setattr(lane._pins, "_identity", recycled_identity)
        assert lane.main(command[command.index("_run") :]) == 1
        with closing(lane._connect(db)) as conn:
            assert lane._job(conn, task) == issued
        clock = issued["runner_start_deadline_ns"]
        assert _tick_native(db) == 0
        with closing(lane._connect(db)) as conn:
            assert lane._job(conn, task) == issued
        assert launches == [command]

    original.replace(lock_path)
    assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("held", "runner_start_unconfirmed", 0, 0)
    assert launches == [command]


def test_pending_start_intent_migration_leaves_queue_untouched(
    restart_job, monkeypatch, caplog
):
    db, task, _, _, enroll = restart_job
    enroll("queued")
    # Simulate an interrupted framework migration: the DDL is visible but
    # there is no migration receipt authorizing use of the write-once fields.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "DELETE FROM schema_migrations WHERE version = '0006_native_runner_start_intent'"
        )
    monkeypatch.setattr(
        native_intake_systemd,
        "launch_runner",
        lambda *a, **k: pytest.fail("early send"),
    )
    assert _tick_native(db) == 0
    assert "requires database migration 0006" in caplog.text
    assert _job_outcome(db, task) == ("queued", None, 0, 0)
    assert _launch_deadline(db, task) is None


def test_cancellation_during_keeper_verification_defeats_launch_cas(
    restart_job, monkeypatch
):
    db, task, _, _, enroll = restart_job
    enroll("queued")

    def verify(unit, keeper):
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "UPDATE native_jobs SET phase = 'held', cancel_requested = 1, "
                "reason = 'cancel_pending' WHERE task_id = ?",
                (task,),
            )

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda *a, **k: pytest.fail("late send")
    )
    assert _tick_native(db) == 1
    assert _tick_native(db) == 0
    assert _launch_deadline(db, task) is None
    assert _job_outcome(db, task) == ("held", "cancel_pending", 0, 1)


def test_managed_overlap_is_held_without_a_starting_reservation(
    restart_job, monkeypatch
):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(state.parent))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(
            "CREATE TRIGGER forbid_overlap_start BEFORE UPDATE ON native_jobs "
            "WHEN NEW.phase = 'starting' BEGIN "
            "SELECT RAISE(ABORT, 'overlapping job entered starting'); END;"
        )

    assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("held", "managed_workspace_overlap", 0, 0)
    assert _launch_deadline(db, task) is None


@pytest.mark.parametrize("error", [RuntimeError, OSError])
@pytest.mark.parametrize("pending", [False, True], ids=["queued", "pending"])
@pytest.mark.parametrize("source", ["bound-path", "managed-root"])
def test_scheduler_holds_unresolvable_native_job_without_aborting_cycles(
    restart_job, monkeypatch, error, pending, source
):
    db, task, incarnation, state, enroll = restart_job
    enroll("queued")
    launches = []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: 100)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    if pending:
        assert _tick_native(db) == 1
    with closing(lane._connect(db)) as conn:
        selected = dict(lane._job(conn, task))
        legacy_tasks = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    assert (selected["runner_start_deadline_ns"] is not None) == pending
    assert (selected["runner_start_lock"] is not None) == pending

    if source == "bound-path":
        # Fail the overlap check, not the strict runner pin validation.
        failed_path = Path(selected["workspace"])
    else:
        # The scheduler path snapshot has already resolved its configured root.
        # Fail native-lane root acquisition inside that cycle.
        failed_path = state.parent / "unresolvable-root"
    failures = _fail_managed_resolve(monkeypatch, failed_path, error)
    if source == "managed-root":
        monkeypatch.setattr(lane, "_managed_root", failed_path.resolve)

    with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
        assert lock is not None
        # The refusal must happen even while the outstanding runner owns flock.
        assert _cycle(db).get("native_claimed", 0) == 0

    expected = {
        **selected,
        "phase": "held",
        "reason": "managed_workspace_resolution_failed",
    }
    with closing(lane._connect(db)) as conn:
        assert dict(lane._job(conn, task)) == expected
        assert (
            conn.execute("SELECT * FROM tasks ORDER BY id").fetchall() == legacy_tasks
        )
        if pending:
            monkeypatch.setattr(
                lane,
                "_ticket",
                lambda *a, **k: pytest.fail("refused runner called broker"),
            )
            lane._run(
                conn,
                db,
                task,
                incarnation=incarnation,
                start_deadline_ns=selected["runner_start_deadline_ns"],
            )
    assert _cycle(db).get("native_claimed", 0) == 0
    assert failures == [failed_path]
    assert len(launches) == int(pending)
    with closing(lane._connect(db)) as conn:
        assert dict(lane._job(conn, task)) == expected


@pytest.mark.parametrize("error", [RuntimeError, OSError])
def test_scheduler_rechecks_path_resolution_before_committing_launch_intent(
    restart_job, monkeypatch, error
):
    db, task, _, _, enroll = restart_job
    enroll("queued")
    managed = Path(os.environ["ZEROFACTORY_WORKSPACES_DIR"])

    def verify(unit, keeper):
        _fail_managed_resolve(monkeypatch, managed, error)

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    monkeypatch.setattr(
        native_intake_systemd,
        "launch_runner",
        lambda *a, **k: pytest.fail("unsafe send"),
    )

    assert _tick_native(db) == 1
    assert _job_outcome(db, task) == (
        "held",
        "managed_workspace_resolution_failed",
        0,
        0,
    )
    with closing(lane._connect(db)) as conn:
        job = lane._job(conn, task)
        assert job["runner_start_deadline_ns"] is None
        assert job["runner_start_lock"] is None
    assert _tick_native(db) == 0


@pytest.mark.parametrize("expired", [False, True], ids=["unexpired", "expired"])
def test_scheduler_parks_overlapping_pending_runner_while_it_holds_the_lock(
    restart_job, monkeypatch, expired
):
    db, task, incarnation, state, enroll = restart_job
    enroll("queued")
    clock = 100
    launches = []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    assert _tick_native(db) == 1
    (command,) = launches
    with closing(lane._connect(db)) as conn:
        issued = lane._job(conn, task)
        legacy_tasks = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    held = ("held", "managed_workspace_overlap", 0, 0)
    deadline = issued["runner_start_deadline_ns"]
    managed_root = Path(os.environ["ZEROFACTORY_WORKSPACES_DIR"])
    assert f"--start-deadline-ns={deadline}" in command
    assert f"--managed-root={managed_root}" in command
    assert f"--incarnation={incarnation}" in command

    def run_issued():
        with closing(lane._connect(db)) as conn:
            lane._run(
                conn,
                db,
                task,
                incarnation=incarnation,
                managed_root=managed_root,
                start_deadline_ns=deadline,
            )

    def verify(unit, keeper):
        nonlocal clock
        assert _job_outcome(db, task) == ("starting", None, 0, 0)
        # The runner is verifying its keeper, with its original flock held
        # and before opening the admission transaction.
        with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
            assert lock is None
        monkeypatch.setenv("ZEROFACTORY_WORKSPACES_DIR", str(state.parent))
        if expired:
            clock = deadline
        assert _tick_native(db) == 0
        # Read the scheduler's committed write while the original runner
        # still holds the lock, not after the runner unwinds.
        assert _job_outcome(db, task) == held

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    monkeypatch.setattr(
        lane, "_ticket", lambda *a, **k: pytest.fail("overlapping runner called broker")
    )
    run_issued()
    assert _tick_native(db) == 0
    run_issued()
    assert launches == [command]
    assert _job_outcome(db, task) == held
    with closing(lane._connect(db)) as conn:
        parked = lane._job(conn, task)
        assert {
            key: parked[key] for key in parked.keys() if key not in ("phase", "reason")
        } == {
            key: issued[key] for key in issued.keys() if key not in ("phase", "reason")
        }
        assert (
            conn.execute("SELECT * FROM tasks ORDER BY id").fetchall() == legacy_tasks
        )


@pytest.mark.parametrize("supervised", [False, True], ids=["manual", "intake"])
def test_starting_runner_rechecks_the_scheduler_managed_root(
    restart_job, monkeypatch, supervised
):
    db, task, _, state, enroll = restart_job
    enroll("queued", supervised=supervised)
    launches = []
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    monkeypatch.setattr(lane, "_spawn_runner", launches.append)
    assert _tick_native(db) == 1
    (command,) = launches

    managed = Path(os.environ["ZEROFACTORY_WORKSPACES_DIR"])
    managed.symlink_to(state.parent, target_is_directory=True)
    # Match the launched child's environment, not the dispatcher's defaults.
    monkeypatch.delenv("ZEROFACTORY_WORKSPACES_DIR")
    monkeypatch.setenv("HOME", lane._ENV["HOME"])
    monkeypatch.setattr(
        lane, "_ticket", lambda *a, **k: pytest.fail("overlapping runner called broker")
    )
    _run_scheduled_native(command)
    assert _job_outcome(db, task) == ("held", "managed_workspace_overlap", 0, 0)


@pytest.mark.parametrize("error", [RuntimeError, OSError])
@pytest.mark.parametrize("supervised", [False, True], ids=["manual", "intake"])
def test_runner_holds_exact_start_when_managed_root_cannot_resolve(
    restart_job, monkeypatch, error, supervised
):
    db, task, _, _, enroll = restart_job
    enroll("queued", supervised=supervised)
    launches = []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: 100)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    monkeypatch.setattr(lane, "_spawn_runner", launches.append)
    assert _tick_native(db) == 1
    (command,) = launches
    if not supervised:
        # Exercise the manual runner's fallback to resolving the configured root.
        command = [arg for arg in command if not arg.startswith("--managed-root=")]
    with closing(lane._connect(db)) as conn:
        selected = dict(lane._job(conn, task))
    managed = Path(os.environ["ZEROFACTORY_WORKSPACES_DIR"])
    failures = _fail_managed_resolve(monkeypatch, managed, error)
    monkeypatch.setattr(
        lane,
        "_ticket",
        lambda *a, **k: pytest.fail("unresolvable runner called broker"),
    )

    _run_scheduled_native(command)
    _run_scheduled_native(command)
    assert failures == [managed]
    with closing(lane._connect(db)) as conn:
        assert dict(lane._job(conn, task)) == {
            **selected,
            "phase": "held",
            "reason": "managed_workspace_resolution_failed",
        }


@pytest.mark.parametrize("outcome", ["admitted", "expired", "cancelled"])
def test_original_runner_can_wait_briefly_for_original_lock(
    restart_job, monkeypatch, outcome
):
    db, task, incarnation, state, enroll = restart_job
    enroll("queued")
    clock = 100
    launches, actions = [], []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    assert _tick_native(db) == 1
    (command,) = launches
    deadline = _launch_deadline(db, task)
    if outcome == "expired":
        clock = deadline - 5_000_000

    def broker(workspace, state, cgroup, action, ticket, argv, *, lock):
        actions.append(action)
        number, phase = (1, "built") if action == "dispatch" else (3, "packaged")
        return incarnation, number, phase

    monkeypatch.setattr(lane, "_ticket", broker)
    with lane._state_dir(state) as fd, lane._existing_runner_lock(fd) as lock:
        assert lock is not None
        inherited = os.dup(lock)
    try:
        with monkeypatch.context() as legacy:
            legacy.setattr(
                lane.time, "sleep", lambda _: pytest.fail("legacy runner waited")
            )
            with closing(lane._connect(db)) as conn:
                lane._run(conn, db, task, incarnation=incarnation)
        assert not actions

        def release_after_contention(delay):
            nonlocal clock, inherited
            assert 0 < delay <= min(0.05, (deadline - clock) / 1_000_000_000)
            assert inherited is not None, (
                "retry waited again after the lock was released"
            )
            if outcome == "expired":
                clock = deadline
            elif outcome == "cancelled":
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute(
                        "UPDATE native_jobs SET phase = 'held', cancel_requested = 1, "
                        "reason = 'cancel_pending' WHERE task_id = ?",
                        (task,),
                    )
            os.close(inherited)
            inherited = None

        monkeypatch.setattr(lane.time, "sleep", release_after_contention)
        _run_scheduled_native(command)
        assert inherited is None, "the original runner did not wait for the lock"
    finally:
        if inherited is not None:
            os.close(inherited)

    _run_scheduled_native(command)
    if outcome == "admitted":
        assert _job_outcome(db, task) == ("packaged", None, 1, 0)
        assert actions == ["dispatch", "package", "status"]
    else:
        expected = (
            ("held", "cancel_pending", 0, 1)
            if outcome == "cancelled"
            else ("starting", None, 0, 0)
        )
        assert _job_outcome(db, task) == expected
        assert not actions


@pytest.mark.parametrize("changed", ["state_owner", "registry_owner", "broker_pin"])
def test_keeper_probe_cannot_authorize_a_runner_after_ownership_changes(
    restart_job, monkeypatch, changed
):
    db, task, _, state, enroll = restart_job
    enroll("queued")
    launches = []
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    assert _tick_native(db) == 1
    (command,) = launches

    def verify(unit, keeper):
        if changed == "state_owner":
            (state / lane._pins._OWNER).unlink()
            return
        with closing(lane._connect(db)) as conn:
            key = _workspace_key(lane._job(conn, task)["workspace"])
        registry = lane._pins._registry_path()
        if changed == "registry_owner":
            (registry / key).unlink()
        else:
            pin_file = registry / f"broker-{key}"
            pin = json.loads(pin_file.read_text(encoding="utf-8"))
            pin["intake_id"] = "c" * 32
            pin_file.write_text(json.dumps(pin), encoding="utf-8")

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    monkeypatch.setattr(
        lane,
        "_ticket",
        lambda *a, **k: pytest.fail("runner lost authority before dispatch"),
    )
    assert lane.main(command[command.index("_run") :]) == 1
    assert _job_outcome(db, task) == ("starting", None, 0, 0)


def test_runner_refuses_dispatch_if_board_reservation_is_lost_after_admission_commit(
    restart_job, monkeypatch
):
    db, task, _, _, enroll = restart_job
    enroll("queued")
    launches = []
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    assert _tick_native(db) == 1
    (command,) = launches
    with closing(lane._connect(db)) as conn:
        key = _workspace_key(lane._job(conn, task)["workspace"])

    real_write = lane._write
    removed = False

    @contextmanager
    def lose_board_reservation_after_commit(conn):
        nonlocal removed
        with real_write(conn):
            yield
        # A separate connection sees the committed admission, not its
        # uncommitted UPDATE or the later error handling transaction.
        if not removed and _job_outcome(db, task) == ("running", None, 0, 0):
            with lane._pins._registry(create=False) as fd:
                os.unlink(key, dir_fd=fd)
            removed = True

    monkeypatch.setattr(lane, "_write", lose_board_reservation_after_commit)
    monkeypatch.setattr(
        lane, "_ticket", lambda *a, **k: pytest.fail("unreserved runner called broker")
    )

    assert lane.main(command[command.index("_run") :]) == 1
    assert removed
    assert _job_outcome(db, task) == ("held", "runner_binding_unavailable", 0, 0)
    assert _tick_native(db) == 0
    assert launches == [command]


def test_overdue_admission_cannot_start_even_when_verified_in_time(
    restart_job, monkeypatch
):
    db, task, incarnation, _, enroll = restart_job
    enroll("starting")
    command = ["_run", "--db", str(db), "--task", task, "--incarnation", incarnation]
    clock = 100
    launches = []
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    monkeypatch.setattr(
        lane, "_ticket", lambda *a, **k: pytest.fail("unadmitted broker")
    )
    _run_scheduled_native(command)
    assert _job_outcome(db, task) == ("starting", None, 0, 0)
    assert _launch_deadline(db, task) is None

    assert _tick_native(db) == 0
    (command,) = launches

    def verify(unit, keeper):
        nonlocal clock
        clock += lane._RUNNER_START_GRACE_NS

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    _run_scheduled_native(command)
    assert _job_outcome(db, task) == ("starting", None, 0, 0)
    assert _tick_native(db) == 0
    assert _job_outcome(db, task) == ("held", "runner_start_unconfirmed", 0, 0)


def _boot_row(db, task):
    with closing(lane._connect(db)) as conn:
        return dict(lane._job(conn, task))


def _no_boot_execution(*args, **kwargs):
    pytest.fail("boot reconciliation must not launch a runner or call the broker")


def test_previous_boot_start_intent_is_not_reinterpreted(restart_job, monkeypatch):
    db, task, _, state, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _PREVIOUS_BOOT)
    enroll("queued")
    launches = []
    clock = 100
    monkeypatch.setattr(lane.time, "monotonic_ns", lambda: clock)
    monkeypatch.setattr(native_intake_systemd, "verify", lambda unit, keeper: None)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: launches.append(cmd)
    )
    assert _tick_native(db) == 1
    (command,) = launches
    original = _boot_row(db, task)
    assert original["runner_start_deadline_ns"] > clock

    clock = 1
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)
    lock = state / lane._pins._LOCK
    lock.unlink()
    key = _workspace_key(original["workspace"])
    (lane._pins._registry_path() / f"broker-{key}").unlink()
    enroll("queued", followup=True)
    with monkeypatch.context() as foreign:
        foreign.setattr(lane, "_existing_runner_lock", _no_boot_execution)
        _run_scheduled_native(command)
    assert _job_outcome(db, task) == ("starting", None, 0, 0)

    assert _tick_native(db) + _tick_native(db) == 1
    assert _boot_row(db, task) == {
        **original,
        "phase": "held",
        "reason": "native_previous_boot",
    }
    assert _job_outcome(db, "next") == ("starting", None, 0, 0)
    assert len(launches) == 2
    assert "--task=next" in launches[1]
    assert not lock.exists()
    assert lane.reserved_native_workspace(Path(original["workspace"]))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT id, status, assignee, worker_pid, pr_url FROM tasks ORDER BY id"
        ).fetchall() == [
            ("legacy", "blocked", "human", None, None),
            (task, "blocked", "human", None, None),
            ("next", "blocked", "human", None, None),
        ]


@pytest.mark.parametrize("phase", ["queued", "running", "held", "packaged"])
def test_previous_boot_uses_exact_durable_broker_pins(restart_job, monkeypatch, phase):
    db, task, _, state, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _PREVIOUS_BOOT)
    enroll("starting" if phase == "running" else phase, supervised=phase == "queued")
    if phase in ("running", "held", "packaged"):
        with closing(lane._connect(db)) as conn, conn:
            if phase == "running":
                conn.execute(
                    "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
                    "WHERE task_id = ?",
                    (task,),
                )
            elif phase == "held":
                conn.execute(
                    "UPDATE native_jobs SET reason = 'cancel_pending', cancel_requested = 1 "
                    "WHERE task_id = ?",
                    (task,),
                )
            else:
                conn.execute(
                    "UPDATE native_jobs SET drained = 1 WHERE task_id = ?", (task,)
                )
    original = _boot_row(db, task)
    workspace = Path(original["workspace"])
    key = _workspace_key(workspace)
    if phase == "queued":
        (state.parent / native_intake._KEEPER).unlink()
    if phase == "packaged":
        # The account-wide records are still present even though the live
        # paths from the package's boot have disappeared.
        bundle = Path(".git") / PACKAGE_BUNDLE_NAME
        (workspace / bundle.parent).mkdir()
        bundle_content = b"original bundle bytes"
        receipt_content = b"original receipt bytes"
        (workspace / bundle).write_bytes(bundle_content)
        (state / _RECEIPT).write_bytes(receipt_content)
        displaced_workspace = workspace.rename(workspace.with_name("old-checkout"))
        displaced_state = state.rename(state.with_name("old-state"))
        Path(original["cgroup"]).rmdir()
    with lane._pins._registry(create=False) as registry:
        pins = [_read_owner(registry, name) for name in (key, f"broker-{key}")]

    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
    monkeypatch.setattr(native_intake_systemd, "verify", _no_boot_execution)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)

    for _ in range(2):
        assert _tick_native(db) == 0
        assert _boot_row(db, task) == {
            **original,
            "phase": "held",
            "reason": "native_previous_boot",
        }
    with lane._pins._registry(create=False) as registry:
        assert [_read_owner(registry, name) for name in (key, f"broker-{key}")] == pins
    assert lane.reserved_native_workspace(workspace)
    if phase == "packaged":
        assert (displaced_workspace / bundle).read_bytes() == bundle_content
        assert (displaced_state / _RECEIPT).read_bytes() == receipt_content
        assert not workspace.exists()
        assert not state.exists()
        assert not Path(original["cgroup"]).exists()


@pytest.mark.parametrize("fault", ["absent", "replaced", "inaccessible", "undrained"])
def test_same_boot_package_holds_only_on_proven_loss_of_a_drained_cgroup(
    restart_job, monkeypatch, fault
):
    db, task, _, _, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
    enroll("packaged", supervised=False)
    with closing(lane._connect(db)) as conn, conn:
        conn.execute(
            "UPDATE native_jobs SET drained = ? WHERE task_id = ?",
            (int(fault != "undrained"), task),
        )
    original = _boot_row(db, task)
    cgroup = Path(original["cgroup"])
    if fault == "replaced":
        cgroup.rename(cgroup.with_name("displaced-cgroup"))
        cgroup.mkdir(mode=0o700)
    elif fault != "inaccessible":
        cgroup.rmdir()
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)

    with monkeypatch.context() as probe:
        if fault == "inaccessible":
            real_stat = os.stat

            def inaccessible(path, *args, **kwargs):
                if isinstance(path, (str, Path)) and Path(path) == cgroup:
                    raise PermissionError("cgroup is not visible to this caller")
                return real_stat(path, *args, **kwargs)

            probe.setattr(os, "stat", inaccessible)

        expected = original
        if fault in ("absent", "replaced"):
            expected = {
                **original,
                "phase": "held",
                "reason": "native_packaged_binding_lost",
            }
        for _ in range(2):
            assert _tick_native(db) == 0
            assert _boot_row(db, task) == expected
    assert lane.reserved_native_workspace(Path(original["workspace"]))
    assert cgroup.exists() == (fault in ("replaced", "inaccessible"))


@pytest.mark.parametrize(
    ("boot", "reason"),
    [
        (_CURRENT_BOOT, "native_packaged_binding_lost"),
        (_PREVIOUS_BOOT, "native_previous_boot"),
    ],
    ids=["same-boot", "previous-boot"],
)
def test_packaged_boot_hold_waits_for_publication_checkout_flock(
    restart_job, monkeypatch, boot, reason
):
    db, task, _, _, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: boot)
    enroll("packaged", supervised=False)
    with closing(lane._connect(db)) as conn, conn:
        conn.execute("UPDATE native_jobs SET drained = 1 WHERE task_id = ?", (task,))
        checkout_lock = _task_checkout_lock_path(conn, db, task)
    original = _boot_row(db, task)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)

    # Use the publisher's actual flock, without a database fence row that
    # could hide a scheduler that never tried to acquire the lock.
    with _checkout_file_lock(checkout_lock) as publishing:
        assert publishing is not None
        Path(original["cgroup"]).rmdir()
        monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
        for _ in range(2):
            assert _tick_native(db) == 0
            assert _boot_row(db, task) == original

    assert _tick_native(db) == 0
    assert _boot_row(db, task) == {**original, "phase": "held", "reason": reason}


@pytest.mark.parametrize(
    ("boot", "reason"),
    [
        (_CURRENT_BOOT, "native_packaged_binding_lost"),
        (_PREVIOUS_BOOT, "native_previous_boot"),
    ],
    ids=["same-boot", "previous-boot"],
)
def test_packaged_boot_hold_waits_for_durable_publication_fence_after_lock_replacement(
    restart_job, monkeypatch, boot, reason
):
    db, task, _, _, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: boot)
    enroll("packaged", supervised=False)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)

    with (
        closing(lane._connect(db)) as publisher,
        closing(sqlite3.connect(db)) as observer,
    ):
        with publisher:
            publisher.execute(
                "UPDATE native_jobs SET drained = 1 WHERE task_id = ?", (task,)
            )
        original = _boot_row(db, task)
        row = publisher.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
        checkout_lock = _task_checkout_lock_path(publisher, db, task)
        fence_query = "SELECT * FROM zf_checkout_fences"
        with (
            lane._state_dir(original["state"]) as state,
            lane._runner_lock(state) as runner,
            _review_checkout_fence(
                publisher,
                task,
                db,
                _review_poll_snapshot(row),
                native_runner_locked=True,
            ) as publishing,
        ):
            assert runner is not None
            assert publishing is not None
            assert observer.execute(fence_query).fetchall() == [(task,)]
            checkout_lock.unlink()
            # The publisher still holds its unlinked inode, but the lock at
            # the stable path is available on a different inode.
            with _checkout_file_lock(checkout_lock) as replacement:
                assert replacement is not None
                assert not os.path.samestat(os.fstat(publishing), os.fstat(replacement))

            Path(original["cgroup"]).rmdir()
            monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
            for _ in range(2):
                assert _tick_native(db) == 0
                assert _boot_row(db, task) == original
                assert observer.execute(fence_query).fetchall() == [(task,)]

        assert observer.execute(fence_query).fetchall() == []
        assert _tick_native(db) == 0
        assert _boot_row(db, task) == {**original, "phase": "held", "reason": reason}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SQLite descriptor binding")
@pytest.mark.parametrize("restore_path", [False, True], ids=["path-swap", "aba"])
def test_bound_db_refuses_actual_sqlite_file_replacement(tmp_path, restore_path):
    db = tmp_path.resolve() / "board.db"
    original = db.with_name("original.db")
    replacement = db.with_name("replacement.db")
    for path, marker in ((db, "original"), (replacement, "replacement")):
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE marker (value TEXT NOT NULL)")
            conn.execute("INSERT INTO marker VALUES (?)", (marker,))

    def swap_path():
        db.rename(original)
        replacement.rename(db)

    def marker_in(conn):
        return conn.execute("SELECT value FROM marker").fetchone()[0]

    opened = []

    def connect():
        if restore_path:
            swap_path()
        conn = lane._connect(db)
        opened.append(marker_in(conn))
        if restore_path:
            db.rename(replacement)
            original.rename(db)
        else:
            swap_path()
        return conn

    with pytest.raises(lane.LaneRefused), open_bound_db(db, connect):
        pytest.fail("a connection to a displaced SQLite file granted native authority")
    assert opened == ["replacement" if restore_path else "original"]

    current, displaced = (db, replacement) if restore_path else (original, db)
    with closing(sqlite3.connect(current)) as conn:
        assert marker_in(conn) == "original"
    with closing(sqlite3.connect(displaced)) as conn:
        assert marker_in(conn) == "replacement"


@pytest.fixture
def watch_failure_board(restart_job, monkeypatch):
    db, task, _, _, enroll = restart_job
    enroll("queued", supervised=False)
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE tasks SET assignee = 'zf-builder' WHERE id = 'legacy'")
        conn.execute(
            "INSERT INTO tasks (id, title, board_slug, status, created_at, updated_at) "
            "VALUES ('parent', 'parent', 'test', 'done', 1, 1)"
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
            "VALUES ('parent', 'legacy', 'blocks', 1)"
        )
    return db, task


def _fail_inotify(monkeypatch, db, operation, error, *, before_failure=None):
    load_library = ctypes.CDLL
    libc = load_library(None, use_errno=True)
    real_add_watch = libc.inotify_add_watch
    failures = []

    def fail():
        if before_failure is not None:
            before_failure()
        failures.append(error)
        ctypes.set_errno(error)
        return -1

    def add_watch(fd, path, mask):
        if os.readlink(path) == os.fsencode(db):
            # All ancestor watches are already installed; the leaf is last.
            return fail()
        return real_add_watch(fd, path, mask)

    if operation == "init":
        libc.inotify_init1 = lambda _flags: fail()
    else:
        libc.inotify_add_watch = add_watch

    def load(name, *args, **kwargs):
        if name is None and kwargs.get("use_errno"):
            return libc
        return load_library(name, *args, **kwargs)

    monkeypatch.setattr(ctypes, "CDLL", load)
    return failures


@pytest.mark.parametrize(
    ("operation", "error"),
    [("init", errno.EMFILE), ("add", errno.ENOSPC), ("add", errno.EACCES)],
    ids=["init-quota", "watch-quota", "watch-permission"],
)
def test_scheduler_unblocks_legacy_without_advancing_native_on_watch_unavailability(
    watch_failure_board, monkeypatch, operation, error
):
    db, task = watch_failure_board
    job = _boot_row(db, task)
    with closing(sqlite3.connect(db)) as conn:
        board_task = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task,)
        ).fetchone()

    failures = _fail_inotify(monkeypatch, db, operation, error)
    result = _cycle(db)

    assert failures == [error]
    assert result["unblocked"] == 1
    assert result.get("native_claimed", 0) == 0
    assert _boot_row(db, task) == job
    with closing(sqlite3.connect(db)) as conn:
        assert (
            conn.execute("SELECT * FROM tasks WHERE id = ?", (task,)).fetchone()
            == board_task
        )
        (legacy_status,) = conn.execute(
            "SELECT status FROM tasks WHERE id = 'legacy'"
        ).fetchone()
        assert legacy_status in ("todo", "running")


@pytest.mark.parametrize("restore_path", [False, True], ids=["path-swap", "aba"])
def test_scheduler_aborts_on_db_replacement_during_unavailable_watch(
    watch_failure_board, monkeypatch, restore_path
):
    db, _ = watch_failure_board
    original = db.with_name("original.db")
    replacement = db.with_name("replacement.db")
    with (
        closing(sqlite3.connect(db)) as source,
        closing(sqlite3.connect(replacement)) as target,
        target,
    ):
        source.backup(target)
        target.execute("UPDATE tasks SET title = 'replacement' WHERE id = 'legacy'")

    def snapshot(path):
        with closing(sqlite3.connect(path)) as conn:
            return tuple(conn.iterdump())

    original_rows = snapshot(db)
    replacement_rows = snapshot(replacement)

    def swap_path():
        db.rename(original)
        replacement.rename(db)
        if restore_path:
            db.rename(replacement)
            original.rename(db)

    failures = _fail_inotify(
        monkeypatch, db, "add", errno.ENOSPC, before_failure=swap_path
    )
    result = run_dispatch_cycle(db)

    assert failures == [errno.ENOSPC]
    assert result["ok"] is False, result
    original_path, replacement_path = (
        (db, replacement) if restore_path else (original, db)
    )
    assert snapshot(original_path) == original_rows
    assert snapshot(replacement_path) == replacement_rows


@pytest.mark.parametrize("restart_job", ["live", "56ca20c"], indirect=True)
def test_0006_draft_does_not_reserve_successor_behind_previous_boot_hold(
    restart_job, monkeypatch
):
    db, task, _, _, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _PREVIOUS_BOOT)
    enroll("held", supervised=False)
    with closing(lane._connect(db)) as conn, conn:
        conn.execute(
            "UPDATE native_jobs SET reason = 'native_previous_boot' WHERE task_id = ?",
            (task,),
        )
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
    enroll("queued", followup=True)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)
    hold = _boot_row(db, task)
    successor = _boot_row(db, "next")

    for _ in range(2):
        assert _tick_native(db) == 0
        assert _boot_row(db, task) == hold
        assert _boot_row(db, "next") == successor


@pytest.mark.parametrize(
    "fault", ["missing_broker", "invalid_boot", "wrong_owner", "invalid_intent"]
)
def test_unknown_undrained_boot_binding_keeps_the_next_job_queued(
    restart_job, monkeypatch, fault
):
    db, task, _, _, enroll = restart_job
    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _PREVIOUS_BOOT)
    enroll("starting" if fault == "invalid_intent" else "held", supervised=False)
    with closing(lane._connect(db)) as conn, conn:
        if fault == "invalid_intent":
            conn.execute(
                "UPDATE native_jobs SET runner_start_deadline_ns = 1, runner_start_lock = ? "
                "WHERE task_id = ?",
                ("not a valid lock identity", task),
            )
        conn.execute(
            "UPDATE native_jobs SET phase = 'held', reason = 'runner_start_unconfirmed' "
            "WHERE task_id = ?",
            (task,),
        )
    original = _boot_row(db, task)
    key = _workspace_key(original["workspace"])
    if fault == "missing_broker":
        (lane._pins._registry_path() / f"broker-{key}").unlink()
    elif fault in ("invalid_boot", "wrong_owner"):
        name = f"broker-{key}" if fault == "invalid_boot" else key
        with lane._pins._registry(create=False) as registry:
            pin = _read_owner(registry, name)
        if fault == "invalid_boot":
            pin["boot_id"] = "00000000-0000-0000-0000-000000000000"
        else:
            pin["task"] = "legacy"
        (lane._pins._registry_path() / name).write_text(
            json.dumps(pin), encoding="utf-8"
        )

    monkeypatch.setattr(native_intake_systemd, "boot_id", lambda: _CURRENT_BOOT)
    enroll("queued", followup=True)
    monkeypatch.setattr(native_intake_systemd, "launch_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)
    successor = _boot_row(db, "next")

    for _ in range(2):
        assert _tick_native(db) == 0
        assert _boot_row(db, task) == original
        assert _boot_row(db, "next") == successor


def test_unavailable_current_boot_cannot_authorize_native_start(
    restart_job, monkeypatch, tmp_path
):
    db, task, _, _, enroll = restart_job
    enroll("queued", supervised=False)
    original = _boot_row(db, task)
    monkeypatch.setattr(native_intake_systemd, "_PROC", tmp_path / "unavailable-proc")
    monkeypatch.setattr(lane, "_spawn_runner", _no_boot_execution)
    monkeypatch.setattr(lane, "_ticket", _no_boot_execution)

    assert _tick_native(db) == 0
    assert _boot_row(db, task) == original


@pytest.mark.parametrize(
    "lost_authority",
    ["keeper", "keeper_fields", "keeper_inode", "registry", "lock", "row"],
)
def test_packager_requires_the_admitted_runner_binding(
    restart_job, monkeypatch, lost_authority
):
    db, task, incarnation, state, enroll = restart_job
    enroll("queued")
    commands, actions = [], []
    receipt = state.parent / native_intake._KEEPER

    def verify(unit, binding):
        if not actions:
            return
        if lost_authority == "keeper":
            raise lane.LaneRefused("keeper exited")
        if lost_authority == "row":
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE native_jobs SET phase = 'held', cancel_requested = 1, "
                    "reason = 'cancel_pending' WHERE task_id = ?",
                    (task,),
                )

    def broker(workspace, state_path, cgroup, action, ticket, argv, *, lock):
        actions.append(action)
        assert action == "dispatch"
        if lost_authority == "keeper_fields":
            updated = json.loads(receipt.read_text(encoding="utf-8"))
            updated["invocation_id"] = "d" * 32
            receipt.write_text(json.dumps(updated), encoding="utf-8")
        if lost_authority == "keeper_inode":
            original = receipt.read_bytes()
            receipt.unlink()
            receipt.touch(mode=0o600)
            receipt.write_bytes(original)
        if lost_authority == "registry":
            key = _workspace_key(workspace)
            with lane._pins._registry(create=False) as fd:
                os.unlink(key, dir_fd=fd)
        if lost_authority == "lock":
            (state / lane._LOCK).rename(state / "previous-lock")
            (state / lane._LOCK).touch(mode=0o600)
        return incarnation, 1, "built"

    monkeypatch.setattr(native_intake_systemd, "verify", verify)
    monkeypatch.setattr(
        native_intake_systemd, "launch_runner", lambda _, cmd, **k: commands.append(cmd)
    )
    monkeypatch.setattr(lane, "_ticket", broker)
    assert _tick_native(db) == 1
    (command,) = commands
    status = lane.main(command[command.index("_run") :])
    if lost_authority == "row":
        assert status == 0
        assert _job_outcome(db, task) == ("held", "cancel_pending", 0, 1)
    else:
        assert status == 1
        assert _job_outcome(db, task) == ("held", "runner_binding_unavailable", 0, 0)
    assert actions == ["dispatch"]


def test_native_scheduler_packages_locally_once_and_projects_board_ownership(
    initialized_db, provisioned, disposable_cgroup, tmp_path, monkeypatch
):
    from dashboard.standalone import app

    db = initialized_db
    source, workspace, options, pipeline, enroll = provisioned
    baseline = _git(source, "rev-parse", "HEAD")
    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, "native", "ordinary")
    enrolled = enroll("native")
    assert enrolled.returncode == 0, (enrolled.stdout, enrolled.stderr)

    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    monkeypatch.delenv("ZEROFACTORY_NATIVE_DISPATCH", raising=False)
    assert _cycle(db).get("native_claimed", 0) == 0
    assert _phases(db, "native", "ordinary") == {"native": "queued"}
    assert _state(pipeline)["phase"] == "ready"

    monkeypatch.setenv("ZEROFACTORY_NATIVE_DISPATCH", "1")
    with Path(os.environ["ZEROFACTORY_LOCK_PATH"]).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        skipped = run_dispatch_cycle(db)
    assert skipped == {"ok": True, "skipped": True, "reason": "concurrent_cycle_active"}
    assert _phases(db, "native") == {"native": "queued"}

    # Independent launcher processes deliberately do not share the scheduler's
    # flock file. Only the SQLite claim can reserve the same queued task once.
    with ThreadPoolExecutor(max_workers=2) as callers:
        futures = [
            callers.submit(_cycle_process, db, tmp_path / f"cycle-{index}.lock")
            for index in range(2)
        ]
        results = [future.result() for future in futures]
    assert all(r["ok"] and not r.get("skipped") for r in results), results
    assert sorted(r.get("native_claimed", 0) for r in results) == [0, 1], results

    # A fresh dispatcher process sees the live, locked builder, not a new claim.
    _wait_for_builder(db, disposable_cgroup)
    restarted = _cycle_process(db, tmp_path / "restarted.lock")
    assert restarted["ok"] and not restarted.get("skipped"), restarted
    assert restarted.get("native_claimed", 0) == 0
    assert _phases(db, "native") == {"native": "running"}
    (workspace / ".git/release-builder").touch()
    # Read the durable receipt directly so diagnostics don't wait on the broker.
    phases = wait_for_package(
        lambda: _phases(db, "native", "ordinary"),
        lambda: Path(options[3], _RECEIPT).read_text(
            encoding="utf-8", errors="replace"
        ),
    )
    assert phases == {"native": "packaged"}
    assert _state(pipeline)["phase"] == "packaged"
    assert _cycle(db).get("native_claimed", 0) == 0
    assert _git(workspace, "rev-parse", "HEAD^") == baseline
    assert _git(workspace, "show", "HEAD:result") == f"baseline\n{_PAYLOAD}"
    assert _git(source, "rev-parse", "HEAD") == baseline

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT id, status, assignee, workspace_path, branch_name, pr_url, worker_pid, "
            "started_at FROM tasks WHERE id IN ('native', 'ordinary') ORDER BY id"
        ).fetchall() == [
            ("native", "blocked", "human", None, None, None, None, None),
            ("ordinary", "blocked", "human", None, None, None, None, None),
        ]

    client = TestClient(app)
    detail = _read_json(client.get(f"{_TASKS}/native"))["task"]
    listing = {task["id"]: task for task in _read_json(client.get(_TASKS))["tasks"]}
    assert not listing["ordinary"]["pipeline_status"]["key"].startswith("native_")
    for task in (detail, listing["native"]):
        status = task["pipeline_status"]
        assert status["key"] == "native_packaged"
        assert "local" in status["reason"].lower()
        assert status["active_session_id"] is None
        assert status["activity"] is None
        assert status["valid_until"] is None
        assert task["workspace_path"] is None
        assert task["branch_name"] is None
        assert task["pr_url"] is None
        assert all(path not in json.dumps(task) for path in options[1::2])

    for action, payload in (
        ("move", {"status": "todo", "assignee": "zf-builder", "actor": "user"}),
        ("recover", {"guidance": "Retry using the legacy builder"}),
        ("dependencies", {"parent_id": "ordinary", "link_type": "blocks"}),
    ):
        response = client.post(f"{_TASKS}/native/{action}", json=payload)
        assert response.status_code == 409, response.text

    run = subprocess.run

    def no_github(command, *args, **kwargs):
        if command[0] == "gh":
            pytest.fail("native task defect report reached GitHub")
        return run(command, *args, **kwargs)

    with monkeypatch.context() as protected:
        protected.setattr(subprocess, "run", no_github)
        response = client.post(
            f"{_TASKS}/native/report-bug",
            json={"title": "Native test issue", "create_issue": True},
        )
    assert response.status_code == 409, response.text
    assert _read_json(client.get(f"{_TASKS}/native"))["task"]["status"] == "blocked"
    assert _phases(db, "native") == {"native": "packaged"}


def test_cancel_drains_a_scheduler_owned_builder(
    initialized_db, provisioned, disposable_cgroup, monkeypatch
):
    _, workspace, _, pipeline, enroll = provisioned
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        _insert_holds(conn, "native")
    _json(enroll("native"))
    monkeypatch.setenv("ZEROFACTORY_NATIVE_DISPATCH", "1")
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    assert _cycle(initialized_db)["native_claimed"] == 1
    _wait_for_builder(initialized_db, disposable_cgroup)
    cancelled = _json(
        _run(
            "-m",
            "dispatcher.native_lane",
            "cancel",
            "--db",
            str(initialized_db),
            "--task=native",
        )
    )
    assert cancelled["phase"] == "cancelled"
    assert not _populated(disposable_cgroup)
    assert _state(pipeline)["phase"] == "cancelled"
    assert _phases(initialized_db, "native") == {"native": "cancelled"}
    (workspace / ".git/release-builder").touch()
    assert _cycle(initialized_db).get("native_claimed", 0) == 0
    assert (workspace / "result").read_text() == "baseline\n"


def test_cancel_loses_to_an_exact_durable_package(initialized_db, provisioned):
    db = initialized_db
    _, workspace, _, pipeline, enroll = provisioned
    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, "native")
    _json(enroll("native"))
    with closing(sqlite3.connect(db)) as conn, conn:
        # Model a runner that has claimed the board job but not recorded its
        # terminal result. Let the real broker build and package the checkout.
        conn.execute(
            "UPDATE native_jobs SET phase = 'starting' WHERE task_id = 'native'"
        )
        conn.execute(
            "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
            "WHERE task_id = 'native'"
        )
    (workspace / ".git/release-builder").touch()
    ticket = _ticket(_state(pipeline))
    _json(_call(pipeline, "dispatch", *ticket, "--", *_BUILDER))
    receipt = _json(_call(pipeline, "package", *ticket, "--", *_CHECK))
    assert receipt == {"incarnation": ticket[0], "number": 3, "phase": "packaged"}
    assert _phases(db, "native") == {"native": "running"}

    refused = _native_admin(db, "native", "cancel")
    assert refused.returncode != 0, refused.stdout
    assert "already has a durable local package" in refused.stderr
    assert _state(pipeline) == receipt
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT phase, cancel_requested, drained, reason FROM native_jobs "
            "WHERE task_id = 'native'"
        ).fetchone() == ("packaged", 0, 1, None)


def test_retire_drained_native_job_releases_only_board_ownership(
    initialized_db, provisioned, disposable_cgroup, monkeypatch
):
    from dashboard.standalone import app
    from dispatcher.native_lane import _runner_lock, _state_dir
    from paths import resolve_local_git_checkout

    db = initialized_db
    _, workspace, options, pipeline, enroll = provisioned
    _, state_path, _ = options[1::2]

    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, "native")
    _json(enroll("native"))
    monkeypatch.setenv("ZEROFACTORY_NATIVE_DISPATCH", "1")
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    monkeypatch.setenv("ZEROFACTORY_SKIP_GIT", "1")
    monkeypatch.setenv("ZEROFACTORY_SKIP_WORKER_SPAWN", "1")
    assert _cycle(db)["native_claimed"] == 1
    deadline = time.monotonic() + _TIMEOUT
    while not _populated(disposable_cgroup):
        assert time.monotonic() < deadline, _phases(db, "native")
        time.sleep(0.02)

    refused = _native_admin(db, "native", "retire")
    assert refused.returncode != 0, refused.stdout
    assert _populated(disposable_cgroup)
    assert _phases(db, "native") == {"native": "running"}

    assert _json(_native_admin(db, "native", "cancel"))["phase"] == "cancelled"
    assert not _populated(disposable_cgroup)
    receipt = _state(pipeline)
    assert (receipt["number"], receipt["phase"]) == (2, "cancelled")
    # Cancellation can prove cgroup drainage before the detached runner
    # closes its inherited lock. Wait for that independent fence as well.
    deadline = time.monotonic() + _TIMEOUT
    with _state_dir(state_path) as state:
        while True:
            with _runner_lock(state) as lock:
                if lock is not None:
                    break
            assert time.monotonic() < deadline
            time.sleep(0.02)

    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        job = conn.execute(
            "SELECT * FROM native_jobs WHERE task_id = 'native'"
        ).fetchone()
        assert (job["phase"], job["drained"]) == ("cancelled", 1)

    retired = {"task_id": "native", "phase": "retired"}
    assert _json(_native_admin(db, "native", "retire")) == retired
    assert _json(_native_admin(db, "native", "status")) == retired
    assert _json(_native_admin(db, "native", "retire")) == retired
    assert _phases(db, "native") == {}
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        (archived,) = conn.execute("SELECT * FROM native_retired_jobs").fetchall()
        assert {key: archived[key] for key in job.keys()} == dict(job)
        assert (archived["broker_number"], archived["broker_phase"]) == (
            receipt["number"],
            receipt["phase"],
        )
        for mutation in (
            "UPDATE native_retired_jobs SET reason = 'rewritten'",
            "DELETE FROM native_retired_jobs",
            "INSERT OR REPLACE INTO native_retired_jobs SELECT * FROM native_retired_jobs",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(mutation)

    reenroll = _enroll(db, "native", options)
    assert reenroll.returncode != 0, reenroll.stdout
    assert "retired" in reenroll.stderr, reenroll.stderr
    assert _state(pipeline) == receipt
    with pytest.raises(ValueError, match="reserved native checkout"):
        resolve_local_git_checkout(workspace)

    client = TestClient(app)
    detail = _read_json(client.get(f"{_TASKS}/native"))["task"]
    assert (detail["status"], detail["assignee"]) == ("blocked", "human")
    assert not detail["pipeline_status"]["key"].startswith("native_")
    for field in (
        "workspace_path",
        "branch_name",
        "pr_url",
        "worker_pid",
        "started_at",
    ):
        assert detail[field] is None
    assert all(path not in json.dumps(detail) for path in options[1::2])

    # Triage keeps the task human-owned and cannot trigger builder dispatch.
    moved = _read_json(
        client.post(
            f"{_TASKS}/native/move",
            json={"status": "triage", "assignee": "human", "actor": "user"},
        )
    )
    assert moved["status"] == "triage"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT status, assignee, workspace_path, pr_url, worker_pid "
            "FROM tasks WHERE id = 'native'"
        ).fetchone() == ("triage", "human", None, None, None)


@pytest.mark.parametrize("restart_job", ["old", "pending"], indirect=True)
def test_retire_requires_admission_migration_before_broker_finalization(
    restart_job, monkeypatch
):
    db, task, incarnation, _, enroll = restart_job
    enroll("held")
    with closing(lane._connect(db)) as conn, conn:
        conn.execute("UPDATE native_jobs SET drained = 1 WHERE task_id = ?", (task,))

    calls = []

    def terminal_receipt(workspace, state, cgroup, action, ticket, argv, *, lock):
        calls.append(action)
        return incarnation, 2, "build_failed"

    monkeypatch.setattr(lane, "_ticket", terminal_receipt)
    with closing(lane._connect(db)) as conn:
        with pytest.raises(lane.LaneRefused, match="requires database migration 0006"):
            lane._retire(conn, db, task)
        assert not calls
        assert lane.native_owned(conn.cursor(), task)
        assert not lane._archived(conn, task)

        # A retirement recorded by an older process can still be replayed.
        columns = ", ".join(lane._job(conn, task).keys())
        with conn:
            conn.execute(
                f"INSERT INTO native_retired_jobs ({columns}, broker_number, broker_phase, retired_at) "
                f"SELECT {columns}, 2, 'build_failed', 1 FROM native_jobs WHERE task_id = ?",
                (task,),
            )
            conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (task,))
        assert lane._retire(conn, db, task) == {"task_id": task, "phase": "retired"}
        assert not calls


def test_retire_refuses_database_terminal_claim_without_broker_evidence(
    initialized_db, provisioned
):
    db = initialized_db
    _, _, _, pipeline, enroll = provisioned
    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, "native")
    _json(enroll("native"))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE native_jobs SET phase = 'cancelled', cancel_requested = 1, drained = 1 "
            "WHERE task_id = 'native'"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM native_jobs WHERE task_id = 'native'")

    refused = _native_admin(db, "native", "retire")
    assert refused.returncode != 0, refused.stdout
    assert _state(pipeline)["phase"] == "ready"
    assert _phases(db, "native") == {"native": "cancelled"}
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT task_id FROM native_retired_jobs").fetchall() == []


def test_second_database_cannot_enroll_or_use_reserved_native_checkout(
    initialized_db, provisioned, tmp_path
):
    from paths import resolve_local_git_checkout

    _, workspace, options, pipeline, enroll = provisioned
    other_db = tmp_path / "other.db"
    with closing(sqlite3.connect(initialized_db)) as conn, conn:
        _insert_holds(conn, "pristine")
    with (
        closing(sqlite3.connect(initialized_db)) as conn,
        closing(sqlite3.connect(other_db)) as other,
    ):
        conn.backup(other)

    _json(enroll("pristine"))
    with pytest.raises(ValueError, match="reserved native checkout"):
        resolve_local_git_checkout(workspace)

    # An exact broker pin permits the original enrollment but cannot
    # be reused by a different database, even for the same task id.
    refused = _enroll(other_db, "pristine", options)
    assert refused.returncode != 0, refused.stdout
    assert "reserved by another database" in refused.stderr
    assert _phases(other_db, "pristine") == {}
    assert _phases(initialized_db, "pristine") == {"pristine": "queued"}
    assert _state(pipeline)["phase"] == "ready"


def test_native_enrollment_refuses_holds_with_legacy_evidence(
    initialized_db, provisioned
):
    db = initialized_db
    _, workspace, _, pipeline, enroll = provisioned
    refused = ("with-pr", "with-worker", "with-journal", "with-link")
    with closing(sqlite3.connect(db)) as conn, conn:
        _insert_holds(conn, *refused, "prerequisite", "pristine")
        conn.execute(
            "UPDATE tasks SET pr_url = ? WHERE id = 'with-pr'",
            ("https://example.invalid/owner/repo/pull/200",),
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = 'with-worker'",
            (json.dumps({"worker_execution_id": "legacy-attempt"}),),
        )
        conn.execute(
            "UPDATE tasks SET metadata = ? WHERE id = 'with-journal'",
            (json.dumps({"pending_checkout_add": {"state": "creating"}}),),
        )
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id, created_at) "
            "VALUES ('prerequisite', 'with-link', 1)"
        )
    for task_id in refused:
        result = enroll(task_id)
        assert result.returncode != 0, (task_id, result.stdout, result.stderr)
    assert _phases(db, *refused) == {}
    assert _state(pipeline)["phase"] == "ready"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('other', 1, 1)"
        )
        conn.execute(
            "INSERT INTO board_repositories "
            "(board_slug, repo_alias, git_url, created_at, updated_at) "
            "VALUES ('other', 'local', ?, 1, 1)",
            (str(workspace),),
        )
    assert enroll("pristine").returncode != 0
    assert _state(pipeline)["phase"] == "ready"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM board_repositories WHERE board_slug = 'other'")
    accepted = enroll("pristine")
    assert accepted.returncode == 0, (accepted.stdout, accepted.stderr)
    assert _phases(db, "pristine") == {"pristine": "queued"}
