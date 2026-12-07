"""Exercise the mounted dashboard in a process with polluted import caches."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from contextvars import ContextVar
from hashlib import sha256
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
BARE = "hermes_plugins.zerofactory"


def test_file_mount_schema_and_worker_ownership(tmp_path, test_db_path, monkeypatch):
    test_db_path.touch()
    monkeypatch.setenv("ZEROFACTORY_DB", str(test_db_path))
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=tmp_path,
        check=True,
        timeout=15,
    )


def _load(name, path, *, package=False):
    spec = spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)] if package else None
    )
    module = sys.modules[name] = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _evict(name):
    for key in list(sys.modules):
        if key == name or key.startswith(f"{name}."):
            del sys.modules[key]


def _unexpected_import(*args):
    raise AssertionError("ambient Zero Factory code used")


def _decoys():
    dashboard = f"{BARE}.dashboard"
    api = f"{dashboard}.plugin_api"
    for name in ("hermes_plugins", BARE, dashboard, api, "dispatcher", "migrations"):
        module = sys.modules[name] = ModuleType(name)
        module.__file__ = str(Path.cwd() / "decoy" / name)
        module.__path__ = []
    sys.modules[api].get_db_conn = _unexpected_import
    sys.modules["dispatcher"].run_dispatch_cycle = _unexpected_import
    sys.modules["migrations"].run_migrations = _unexpected_import


def _mount():
    api = _load("hermes_dashboard_plugin_zerofactory", ROOT / "dashboard/plugin_api.py")
    app = FastAPI()
    app.include_router(api.router)
    return api, TestClient(app)


def _request(client, path, *, post=False, **payload):
    response = client.post(path, json=payload) if post or payload else client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def _worker_fixture(db, task_id, mounted_pm, cli_pm, other_pm):
    pid = 12345
    identity = {
        "platform": "windows",
        "version": mounted_pm._WORKER_WINDOWS_IDENTITY_VERSION,
        "pid": pid,
        "db_path": str(db),
        "token": "1" * 32,
        "boot_id": "2" * 16,
        "creation_time": 99,
    }
    # Simulate OS liveness, not the registered-handle check.
    for pm in (mounted_pm, cli_pm, other_pm):
        pm.IS_WINDOWS = True
        pm._win_pid_alive = lambda observed: observed == pid
        pm.observe_windows_worker = lambda observed, pin: (
            observed == pid and pin == identity
        )
    proc = SimpleNamespace(
        pid=pid, _zerofactory_worker_execution_id="test-execution", poll=lambda: None
    )
    metadata = dict(
        worker_pid=pid,
        started_at=1,
        worker_execution_id=proc._zerofactory_worker_execution_id,
        worker_process_identity=identity,
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET status='running', assignee='zf-builder', "
            "worker_pid=?, started_at=1, metadata=? WHERE id=?",
            (pid, json.dumps(metadata), task_id),
        )
    return proc, identity


def _scenario(db):
    home = ContextVar("home", default=Path.cwd() / "dashboard-home")
    constants = sys.modules["hermes_constants"] = ModuleType("hermes_constants")
    constants.get_hermes_home = home.get
    constants.hermes_home_key = lambda: os.path.normcase(str(home.get().resolve()))
    _decoys()
    api, cold = _mount()
    board = _request(cold, "/boards", git_url="https://github.com/example/project.git")[
        "slug"
    ]
    title = "Task in the intended database"
    task_id = _request(cold, "/tasks", title=title, board_slug=board)["id"]
    path = f"/tasks/{task_id}"
    (listed,) = _request(cold, "/tasks")["tasks"]
    assert (listed["title"], listed["pipeline_status"]["key"]) == (title, "triage")

    def status(client):
        state = _request(client, path)["task"]["pipeline_status"]
        return state["key"], state.get("worker_execution_id")

    assert status(cold) == ("triage", None)
    # Exercise the real dispatcher with a completed prerequisite.
    child = _request(cold, "/tasks", title="Dependent task", parent_id=task_id)["id"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
        conn.execute(
            "UPDATE tasks SET status='blocked', assignee='zf-reviewer', metadata=? WHERE id=?",
            ('{"reviewer_orphan_recovered": true}', child),
        )
    assert _request(cold, "/dispatch/run", post=True)["unblocked"] == 1
    assert _request(cold, f"/tasks/{child}")["task"]["status"] == "todo"

    _evict(BARE)
    token = home.set(Path.cwd() / "other-home")
    _load(BARE, ROOT / "__init__.py", package=True)
    other_pm = import_module(f"{BARE}.dispatcher.process_manager")
    home.reset(token)
    digest = sha256(constants.hermes_home_key().encode()).hexdigest()
    scope = f"{BARE}__home_{digest[:12]}"
    _load(scope, ROOT / "__init__.py", package=True)
    cli_pm = import_module(f"{scope}.dispatcher.process_manager")
    dashboard = api.get_task.__module__.removesuffix(".routes.tasks")
    mounted_pm = import_module(f"{dashboard}.pipeline_status").pm
    proc, identity = _worker_fixture(db, task_id, mounted_pm, cli_pm, other_pm)
    assert other_pm._register_active_worker(task_id, proc, db, identity)
    _, warm = _mount()
    assert status(warm)[0] == "worker_unconfirmed"
    assert cli_pm._register_active_worker(task_id, proc, db, identity)
    active = ("building_active", proc._zerofactory_worker_execution_id)
    assert status(cold) == active == status(warm)

    _evict(scope)
    assert status(warm) == active
    assert _request(warm, "/health/stuck-tasks")["tasks"][0]["id"] == task_id
    scratch = _request(warm, "/tasks", title="Created during eviction")["id"]
    task = _request(cold, f"/tasks/{scratch}")["task"]
    assert (task["title"], task["status"]) == ("Created during eviction", "triage")
    assert scope not in sys.modules
    _load(scope, ROOT / "__init__.py", package=True)
    reloaded = import_module(f"{scope}.dispatcher.process_manager")
    assert reloaded.get_worker_process_identity(task_id, db_path=db) == identity


if __name__ == "__main__":
    _scenario(Path(os.environ["ZEROFACTORY_DB"]).resolve())
