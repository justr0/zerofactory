"""Hermes' file-loaded dashboard API must not pick up another checkout's routes."""

import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "mode", ["cold", "scoped", "two-scopes", "cold-then-cli", "dispatch"]
)
def test_file_loaded_api_projects_tasks_from_the_installed_checkout(
    api_client, default_board, initialized_db, tmp_path, mode
):
    title = "Task in the intended database"
    created = api_client.post(
        "/api/plugins/zerofactory/tasks",
        json={"title": title, "board_slug": default_board, "status": "triage"},
    )
    assert created.status_code == 200, created.text

    # A separate checkout can precede the installed dashboard on sys.path
    # after CLI plugin discovery. Its generic modules may already be cached.
    decoy = tmp_path / "decoy" / "dashboard"
    decoy.mkdir(parents=True)
    (decoy / "__init__.py").touch()
    (decoy / "routes.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/tasks")\ndef list_tasks():\n    return {"tasks": []}\n',
        encoding="utf-8",
    )
    (decoy / "plugin_api.py").write_text(
        'def get_db_conn():\n    raise AssertionError("decoy database used")\n',
        encoding="utf-8",
    )
    (decoy.parent / "paths.py").touch()
    (decoy.parent / "settings.py").touch()
    (decoy.parent / "dispatcher.py").write_text(
        "def run_dispatch_cycle(*args, **kwargs):\n"
        '    raise AssertionError("ambient dispatcher used")\n',
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """\
                import importlib
                import importlib.util
                import json
                import os
                import sqlite3
                import sys
                import types
                from contextlib import closing
                from contextvars import ContextVar
                from hashlib import sha256
                from pathlib import Path

                from fastapi import FastAPI
                from fastapi.testclient import TestClient

                root, decoy, db, mode, task_id, title = sys.argv[1:]
                root = Path(root)
                decoy = Path(decoy)
                db = Path(db).resolve()
                os.environ.update(
                    ZEROFACTORY_DISABLE_DISPATCHER='1',
                    ZEROFACTORY_SKIP_GIT='1',
                    ZEROFACTORY_SKIP_WORKER_SPAWN='1',
                    ZEROFACTORY_SCAN_ON_IDLE='0',
                )
                sys.path[:0] = [str(decoy), str(decoy.parent)]
                import dashboard.plugin_api
                import paths
                import routes
                import settings
                if mode == 'dispatch':
                    import dispatcher
                    assert Path(dispatcher.__file__) == decoy.parent / 'dispatcher.py'

                def load(name, path, search=None):
                    spec = importlib.util.spec_from_file_location(
                        name, path, submodule_search_locations=search,
                    )
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[name] = module
                    spec.loader.exec_module(module)
                    return module

                # Model the installed Hermes loader without depending on a local
                # Hermes installation. The key comes from the context, not HERMES_HOME.
                home = ContextVar('home', default=Path.cwd() / 'dashboard-home')
                constants = types.ModuleType('hermes_constants')
                constants.get_hermes_home = home.get

                def hermes_home_key(path=None):
                    candidate = home.get() if path is None else Path(path)
                    return os.path.normcase(str(candidate.expanduser().resolve()))

                constants.hermes_home_key = hermes_home_key
                sys.modules[constants.__name__] = constants

                namespace = types.ModuleType('hermes_plugins')
                namespace.__path__ = []
                sys.modules[namespace.__name__] = namespace
                bare = 'hermes_plugins.zerofactory'
                bare_owners = {}

                def directory_name():
                    key = constants.hermes_home_key()
                    if bare_owners.setdefault(bare, key) == key:
                        return bare
                    return f'{bare}__home_{sha256(key.encode("utf-8")).hexdigest()[:12]}'

                def evict_cli(name):
                    # Hermes evicts the entire package prefix before importing it.
                    for cached in list(sys.modules):
                        if cached == name or cached.startswith(f'{name}.'):
                            sys.modules.pop(cached, None)

                def load_cli(name):
                    evict_cli(name)
                    plugin = load(name, root / '__init__.py', [str(root)])
                    assert callable(plugin.register)

                worker_mode = mode in ('two-scopes', 'cold-then-cli')
                other = home.set(Path.cwd() / 'other-home')
                assert directory_name() == bare
                if worker_mode:
                    load_cli(bare)
                    other_pm = importlib.import_module(f'{bare}.dispatcher.process_manager')
                    other_config = importlib.import_module(f'{bare}.dispatcher.config')
                else:
                    # A bare Hermes name from a different checkout must never win.
                    decoy_pkg = types.ModuleType(bare)
                    decoy_pkg.__path__ = [str(decoy.parent)]
                    sys.modules[bare] = decoy_pkg
                    load(f'{bare}.dashboard', decoy / '__init__.py', [str(decoy)])
                    load(f'{bare}.dashboard.plugin_api', decoy / 'plugin_api.py')
                home.reset(other)
                scope = directory_name()
                assert scope != bare

                if mode in ('scoped', 'two-scopes'):
                    load_cli(scope)

                flat = load(
                    'hermes_dashboard_plugin_zerofactory', root / 'dashboard' / 'plugin_api.py'
                )

                app = FastAPI()
                app.include_router(flat.router)
                with TestClient(app) as client:
                    response = client.get('/tasks')
                    assert response.status_code == 200, response.text
                    listed = next(task for task in response.json()['tasks'] if task['id'] == task_id)
                    response = client.get(f'/tasks/{task_id}')
                    assert response.status_code == 200, response.text
                    for task in (listed, response.json()['task']):
                        assert task['title'] == title, task
                        status = task['pipeline_status']
                        assert (status['key'], status['label']) == ('triage', 'Triage'), status

                    def worker_status():
                        response = client.get(f'/tasks/{task_id}')
                        assert response.status_code == 200, response.text
                        return response.json()['task']['pipeline_status']

                    if worker_mode:
                        dashboard_package = flat.get_task.__module__.removesuffix('.routes.tasks')
                        pipeline = importlib.import_module(f'{dashboard_package}.pipeline_status')
                        mounted_pm = pipeline.pm
                        mounted_config = importlib.import_module(f'{mounted_pm.__package__}.config')
                        assert mounted_pm._active_workers is not other_pm._active_workers
                        assert mounted_pm._active_workers_lock is not other_pm._active_workers_lock
                        assert mounted_config._dispatcher_lock is not other_config._dispatcher_lock

                        # Windows needs the local handle in addition to OS liveness.
                        # Simulate only the OS observation; don't spawn or signal.
                        pid = 12345
                        execution = 'test-execution'
                        identity = {
                            'platform': 'windows',
                            'version': mounted_pm._WORKER_WINDOWS_IDENTITY_VERSION,
                            'pid': pid,
                            'db_path': str(db),
                            'token': '1' * 32,
                            'boot_id': '2' * 16,
                            'creation_time': 99,
                        }
                        for pm in (mounted_pm, other_pm):
                            pm.IS_WINDOWS = True
                            pm._win_pid_alive = lambda observed_pid: observed_pid == pid
                            pm.observe_windows_worker = (
                                lambda observed_pid, observed_identity:
                                observed_pid == pid and observed_identity == identity
                            )

                        def register_worker(pm):
                            proc = types.SimpleNamespace(
                                pid=pid, _zerofactory_worker_execution_id=execution,
                                poll=lambda: None,
                            )
                            assert pm._register_active_worker(task_id, proc, db, identity)

                        scheduler = importlib.import_module(f'{mounted_pm.__package__}.scheduler')
                        with closing(sqlite3.connect(db)) as conn, conn:
                            scheduler._ensure_superseded_worker_stop_table(conn.cursor())
                            conn.execute(
                                "UPDATE tasks SET status = 'running', assignee = 'zf-builder', "
                                "worker_pid = ?, started_at = 1, metadata = ? WHERE id = ?",
                                (pid, json.dumps({
                                    'worker_pid': pid,
                                    'started_at': 1,
                                    'worker_execution_id': execution,
                                    'worker_process_identity': identity,
                                }), task_id),
                            )
                        register_worker(other_pm)
                        assert worker_status()['key'] == 'worker_unconfirmed'

                        def scoped_worker_module():
                            pm = importlib.import_module(f'{scope}.dispatcher.process_manager')
                            config = importlib.import_module(f'{scope}.dispatcher.config')
                            assert pm._active_workers is mounted_pm._active_workers
                            assert pm._active_workers_lock is mounted_pm._active_workers_lock
                            assert config._dispatcher_lock is mounted_config._dispatcher_lock
                            return pm

                        def assert_active_worker():
                            status = worker_status()
                            assert (status['key'], status['label'], status['worker_execution_id']) == (
                                'building_active', 'Implementing', execution
                            ), status

                        if mode == 'cold-then-cli':
                            load_cli(scope)

                        cli_pm = scoped_worker_module()
                        register_worker(cli_pm)
                        assert_active_worker()

                        if mode == 'two-scopes':
                            evict_cli(scope)
                            assert_active_worker()
                            # This GET resolves the dispatcher at request time,
                            # so bound handler references alone are not enough.
                            response = client.get('/health/stuck-tasks')
                            assert response.status_code == 200, response.text
                            assert response.json()['running_count'] == 1, response.text

                            scratch_title = 'Task created while the CLI is evicted'
                            response = client.post(
                                '/tasks', json={
                                    'title': scratch_title, 'status': 'triage',
                                    'board_slug': listed['board_slug'],
                                }
                            )
                            assert response.status_code == 200, response.text
                            scratch_id = response.json()['id']
                            with closing(sqlite3.connect(db)) as conn:
                                assert conn.execute(
                                    'SELECT title, status FROM tasks WHERE id = ?', (scratch_id,)
                                ).fetchone() == (scratch_title, 'triage')
                            assert scope not in sys.modules

                            load_cli(scope)
                            assert scoped_worker_module() is not cli_pm
                            assert_active_worker()

                    if mode == 'dispatch':
                        # A completed prerequisite releases the child. Keep the
                        # recovered reviewer queued for verdict polling, not spawning.
                        with closing(sqlite3.connect(db)) as conn, conn:
                            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
                            conn.execute(
                                "INSERT INTO tasks (id, title, status, assignee, metadata, "
                                "board_slug, created_at, updated_at) "
                                "SELECT 'child', 'Dependent task', 'blocked', 'zf-reviewer', ?, "
                                "board_slug, created_at, updated_at FROM tasks WHERE id = ?",
                                (json.dumps({'reviewer_orphan_recovered': True}), task_id),
                            )
                            conn.execute(
                                "INSERT INTO task_links (parent_id, child_id, link_type, created_at) "
                                "VALUES (?, 'child', 'blocks', 1)", (task_id,)
                            )

                        response = client.post('/dispatch/run')
                        assert response.status_code == 200, response.text
                        result = response.json()
                        assert result['ok'] and result['unblocked'] == 1, result
                        assert (
                            result['dispatched'], result['prs_opened'], result['scans_triggered']
                        ) == (0, 0, 0), result
                        with closing(sqlite3.connect(db)) as conn:
                            assert conn.execute(
                                "SELECT status FROM tasks WHERE id = 'child'"
                            ).fetchone() == ('todo',)
                            assert conn.execute(
                                "SELECT actor FROM task_activity WHERE task_id = 'child' AND action = 'unblock'"
                            ).fetchall() == [('dispatcher',)]
                """
            ),
            str(PLUGIN_ROOT),
            str(decoy),
            str(initialized_db),
            mode,
            created.json()["id"],
            title,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
