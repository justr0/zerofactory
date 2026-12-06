"""Hermes' file-loaded dashboard API must not pick up another checkout's routes."""

import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("qualified", ["cold", "scoped"])
def test_file_loaded_api_projects_tasks_from_the_installed_checkout(
    api_client, default_board, tmp_path, qualified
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
        'from fastapi import APIRouter\nrouter = APIRouter()\n'
        '@router.get("/tasks")\ndef list_tasks():\n    return {"tasks": []}\n',
        encoding="utf-8",
    )
    (decoy / "plugin_api.py").write_text(
        'def get_db_conn():\n    raise AssertionError("decoy database used")\n',
        encoding="utf-8",
    )
    (decoy.parent / "paths.py").touch()
    (decoy.parent / "settings.py").touch()

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """\
                import importlib.util
                import sys
                import types
                from pathlib import Path

                from fastapi import FastAPI
                from fastapi.testclient import TestClient

                root, decoy, mode, task_id, title = sys.argv[1:]
                root = Path(root)
                decoy = Path(decoy)
                sys.path[:0] = [str(decoy), str(decoy.parent)]
                import dashboard.plugin_api
                import paths
                import routes
                import settings

                def load(name, path, search=None):
                    spec = importlib.util.spec_from_file_location(
                        name, path, submodule_search_locations=search,
                    )
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[name] = module
                    spec.loader.exec_module(module)
                    return module

                namespace = types.ModuleType('hermes_plugins')
                namespace.__path__ = []
                sys.modules[namespace.__name__] = namespace
                # A bare Hermes name belonging to a different checkout must never win.
                decoy_pkg = types.ModuleType('hermes_plugins.zerofactory')
                decoy_pkg.__path__ = [str(decoy.parent)]
                sys.modules[decoy_pkg.__name__] = decoy_pkg
                load(f'{decoy_pkg.__name__}.dashboard', decoy / '__init__.py', [str(decoy)])
                load(f'{decoy_pkg.__name__}.dashboard.plugin_api', decoy / 'plugin_api.py')

                if mode == 'scoped':
                    scope = 'hermes_plugins.zerofactory__home_cafecafecafe'
                    plugin = load(scope, root / '__init__.py', [str(root)])
                    assert callable(plugin.register)
                    qualified = sys.modules[f'{scope}.dashboard.plugin_api']

                flat = load('hermes_dashboard_plugin_zerofactory', root / 'dashboard' / 'plugin_api.py')
                if mode == 'scoped':
                    assert flat.router is qualified.router
                    assert flat.get_task is qualified.get_task
                    assert flat._DB_INITIALIZED_PATHS is qualified._DB_INITIALIZED_PATHS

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
                """
            ),
            str(PLUGIN_ROOT),
            str(decoy),
            qualified,
            created.json()["id"],
            title,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
