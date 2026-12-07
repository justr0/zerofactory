"""Exercise the mounted dashboard in a process with polluted import caches."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from functools import cache
from hashlib import sha256
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
BARE = "hermes_plugins.zerofactory"


def test_file_mount_and_worker_ownership(tmp_path, test_db_path, monkeypatch, dir_link):
    test_db_path.touch()
    for name in ("bound", "alternate"):
        (target := tmp_path / name).mkdir()
        dir_link(target, tmp_path / f"link-{name}")
    monkeypatch.setenv("ZEROFACTORY_DB", str(test_db_path))
    monkeypatch.setenv("ZEROFACTORY_SCAN_ON_IDLE", "0")
    subprocess.run([sys.executable, __file__], cwd=tmp_path, check=True, timeout=15)


def _load(name, path):
    spec = spec_from_file_location(name, path)
    module = sys.modules[name] = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _evict(name):
    for key in list(sys.modules):
        if key == name or key.startswith(f"{name}."):
            del sys.modules[key]


def _unexpected_import(*args):
    raise AssertionError("ambient Zero Factory code used")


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
        pm.observe_windows_worker = lambda seen, pin: seen == pid and pin == identity
    proc = SimpleNamespace(pid=pid, poll=lambda: None)
    proc._zerofactory_worker_execution_id = "test-execution"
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
    dashboard_home = home = Path.cwd() / "dashboard-home"
    constants = sys.modules["hermes_constants"] = ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: home
    cached_key = cache(lambda path: os.path.normcase(str(path.resolve())))
    constants.hermes_home_key = lambda: cached_key(home)

    pkg = f"{BARE}.dashboard"
    decoy_api = f"{pkg}.plugin_api"
    for name in ("hermes_plugins", BARE, pkg, decoy_api, "dispatcher", "migrations"):
        decoy = sys.modules[name] = ModuleType(name)
        decoy.__file__ = str(Path.cwd() / "decoy" / name)
        decoy.__path__ = []
    sys.modules[decoy_api].get_db_conn = _unexpected_import
    sys.modules["dispatcher"].run_dispatch_cycle = _unexpected_import
    sys.modules["migrations"].run_migrations = _unexpected_import

    api, cold = _mount()
    board = _request(cold, "/boards", git_url="https://github.com/org/repo")["slug"]
    title = "Task in the intended database"
    task_id = _request(cold, "/tasks", title=title, board_slug=board)["id"]
    (listed,) = _request(cold, "/tasks")["tasks"]
    assert (listed["title"], listed["pipeline_status"]["key"]) == (title, "triage")

    def status(client):
        state = _request(client, f"/tasks/{task_id}")["task"]["pipeline_status"]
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

    def load_process_manager(package):
        _load(package, ROOT / "__init__.py")
        return import_module(f"{package}.dispatcher.process_manager")

    _evict(BARE)
    home = dashboard_home.with_name("other-home")
    other_pm = load_process_manager(BARE)
    home = dashboard_home
    digest = sha256(constants.hermes_home_key().encode()).hexdigest()
    scope = f"{BARE}__home_{digest[:12]}"
    cli_pm = load_process_manager(scope)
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
    reloaded = load_process_manager(scope)
    assert reloaded.get_worker_process_identity(task_id, db_path=db) == identity

    # Hermes cached this lexical home before the first dashboard mount.
    home = Path.cwd() / "link-bound"
    constants.hermes_home_key()
    del os.environ["ZEROFACTORY_DB"]
    replacement = home.with_name("alternate") / "zerofactory.db"
    replacement.touch()
    home.rename(home.with_name("previous"))
    home.with_name("link-alternate").rename(home)
    _, stale = _mount()
    assert replacement.read_bytes() == b""
    for response in (stale.post("/dispatch/run"), stale.get("/tasks")):
        assert response.status_code == 409, response.text
        assert "restart" in response.json()["detail"].lower()
    assert replacement.read_bytes() == b""


if __name__ == "__main__":
    _scenario(Path(os.environ["ZEROFACTORY_DB"]).resolve())
