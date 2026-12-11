"""Unit tests for dashboard/routes/cron.py endpoints."""

import builtins
import importlib
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from dashboard.routes import cron as cron_routes
from dispatcher import scheduler
from settings import DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES, DEFAULT_IDLE_SCAN_MAX_TODO


def test_get_cron_jobs(api_client: TestClient, default_board: str):
    """Verify listing cron jobs returns core watchdog and board scanners."""
    res = api_client.get("/api/plugins/zerofactory/cron")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["scheduler_enabled"] is True
    jobs = data["jobs"]
    assert len(jobs) >= 2

    # Check for core watchdog
    watchdog = next(
        (j for j in jobs if j["id"] == "zero-factory-task-queue-check"), None
    )
    assert watchdog is not None
    assert watchdog["category"] == "core"

    # Check for board scanner
    scanner = next(
        (
            j
            for j in jobs
            if j["id"] == f"zero-factory-improvement-scanner-{default_board}"
        ),
        None,
    )
    assert scanner is not None
    assert scanner["name"] == f"{default_board}: Improvement Scanner"
    assert scanner["category"] == "scanner"
    assert scanner["scan_on_idle"] is False
    assert scanner["enabled"] is False

    # Check for board OpenWiki sync
    openwiki = next(
        (j for j in jobs if j["id"] == f"zero-factory-openwiki-update-{default_board}"),
        None,
    )
    assert openwiki is not None
    assert openwiki["name"] == f"{default_board}: OpenWiki Sync"
    assert openwiki["category"] == "openwiki"


def test_cron_flags_accept_trimmed_boolean_settings(api_client: TestClient):
    """Persisted cron flags keep accepting values padded with whitespace."""
    from dashboard.db import get_db_conn

    with get_db_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, 0)",
            [
                ("cron_enabled_zero-factory-task-queue-check", " true "),
                ("enable_cron_scheduler", " yes "),
            ],
        )

    response = api_client.get("/api/plugins/zerofactory/cron")

    assert response.status_code == 200
    data = response.json()
    watchdog = next(
        job for job in data["jobs"] if job["id"] == "zero-factory-task-queue-check"
    )
    assert watchdog["enabled"] is True
    assert data["scheduler_enabled"] is True


def test_get_cron_jobs_scanner_config_error_falls_back(
    api_client: TestClient, default_board: str, monkeypatch
):
    """Use disabled defaults when the scanner config provider raises."""

    def raise_config_error(*args, **kwargs):
        raise RuntimeError("scanner config unavailable")

    monkeypatch.setattr(cron_routes, "get_scanner_cron_config", raise_config_error)

    res = api_client.get("/api/plugins/zerofactory/cron")
    assert res.status_code == 200
    scanner = next(
        job
        for job in res.json()["jobs"]
        if job["id"] == f"zero-factory-improvement-scanner-{default_board}"
    )
    assert scanner["enabled"] is False
    assert scanner["scan_on_idle"] is False
    assert (
        scanner["idle_scan_cooldown_minutes"]
        == cron_routes.DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
    )
    assert scanner["idle_scan_max_todo"] == cron_routes.DEFAULT_IDLE_SCAN_MAX_TODO



def test_cron_listing_uses_connection_database_for_scanner_state(
    tmp_path, monkeypatch
):
    from dispatcher import scanner

    database_one = tmp_path / "database-one.sqlite"
    database_two = tmp_path / "database-two.sqlite"
    monkeypatch.delenv("ZEROFACTORY_SCAN_ON_IDLE", raising=False)
    for database, cooldown, max_todo in (
        (database_one, "3", "2"),
        (database_two, "11", "7"),
    ):
        with sqlite3.connect(database) as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript(
                "CREATE TABLE settings (key TEXT, value TEXT);"
                "CREATE TABLE boards (slug TEXT, description TEXT);"
                "INSERT INTO boards VALUES ('same-board', '');"
            )
            conn.executemany(
                "INSERT INTO settings VALUES (?, ?)",
                [
                    ("scan_on_idle_same-board", "true"),
                    ("idle_scan_cooldown_minutes_same-board", cooldown),
                    ("idle_scan_max_todo_same-board", max_todo),
                ],
            )

    db_one = database_one.resolve()
    db_two = database_two.resolve()
    cooldown_one = scanner._scanner_cooldown_key("same-board", db_one)
    cooldown_two = scanner._scanner_cooldown_key("same-board", db_two)
    active_calls = []

    def active_scanners(*, db_path=None):
        active_calls.append(db_path)
        return {"same-board": 43210} if Path(db_path) == db_one else {}

    with (
        patch.object(
            cron_routes, "get_active_scanner_pids", side_effect=active_scanners
        ),
        patch.dict(
            scanner._last_idle_scan_times,
            {cooldown_one: 111, cooldown_two: 222},
        ),
        sqlite3.connect(db_one) as conn_one,
        sqlite3.connect(db_two) as conn_two,
    ):
        conn_one.row_factory = sqlite3.Row
        conn_two.row_factory = sqlite3.Row
        jobs_one = cron_routes._list_builtin_jobs_with_conn(conn_one)
        jobs_two = cron_routes._list_builtin_jobs_with_conn(conn_two)

    scanner_one = next(job for job in jobs_one if job["category"] == "scanner")
    scanner_two = next(job for job in jobs_two if job["category"] == "scanner")
    assert scanner_one["idle_scan_cooldown_minutes"] == 3
    assert scanner_two["idle_scan_cooldown_minutes"] == 11
    assert scanner_one["idle_scan_max_todo"] == 2
    assert scanner_two["idle_scan_max_todo"] == 7
    assert scanner_one["last_run_at"] == 111
    assert scanner_two["last_run_at"] == 222
    assert scanner_one["status"] == "running"
    assert scanner_two["status"] == "idle"
    assert active_calls == [db_one, db_two]

def test_cron_import_fallback_uses_canonical_scanner_defaults(monkeypatch):
    """The disabled scanner import fallback reports settings.py defaults."""
    original_import = builtins.__import__

    def fail_dispatcher_imports(name, *args, **kwargs):
        if any(
            module in name
            for module in (
                "dispatcher.scanner",
                "dispatcher.scheduler",
                "dispatcher.worktree",
            )
        ):
            raise ImportError("dispatcher imports unavailable")
        return original_import(name, *args, **kwargs)

    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(builtins, "__import__", fail_dispatcher_imports)
            importlib.reload(cron_routes)

            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript(
                "CREATE TABLE settings (key TEXT, value TEXT);"
                "CREATE TABLE boards (slug TEXT, description TEXT);"
                "INSERT INTO boards VALUES ('fallback-board', '');"
            )
            jobs = cron_routes._list_builtin_jobs_with_conn(conn)
            scanner = next(job for job in jobs if job["category"] == "scanner")

            assert (
                scanner["idle_scan_cooldown_minutes"]
                == DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
            )
            assert scanner["idle_scan_max_todo"] == DEFAULT_IDLE_SCAN_MAX_TODO
            assert scanner["enabled"] is False
            assert scanner["scan_on_idle"] is False
    finally:
        importlib.reload(cron_routes)


def test_toggle_scheduler(api_client: TestClient):
    """Verify toggling scheduler."""
    res = api_client.post(
        "/api/plugins/zerofactory/cron/scheduler/toggle",
        json={"enabled": False},
    )
    assert res.status_code == 200
    assert res.json()["scheduler_enabled"] is False

    res2 = api_client.post(
        "/api/plugins/zerofactory/cron/scheduler/toggle",
        json={"enabled": True},
    )
    assert res2.status_code == 200
    assert res2.json()["scheduler_enabled"] is True


def test_cron_sync(api_client: TestClient):
    """Verify syncing cron jobs."""
    res = api_client.post("/api/plugins/zerofactory/cron/sync")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["synced"] >= 1


def test_cron_job_update_and_reset(api_client: TestClient, default_board: str):
    """Scanner settings are isolated per board and reset to board defaults."""
    job_id = f"zero-factory-improvement-scanner-{default_board}"
    second_board_res = api_client.post(
        "/api/plugins/zerofactory/boards",
        json={"git_url": "https://github.com/example/second-board.git"},
    )
    assert second_board_res.status_code == 200
    second_board = second_board_res.json()["slug"]
    second_job_id = f"zero-factory-improvement-scanner-{second_board}"

    for target_job_id, cooldown, max_todo in (
        (job_id, 30, 5),
        (second_job_id, 45, 7),
    ):
        res = api_client.put(
            f"/api/plugins/zerofactory/cron/{target_job_id}",
            json={
                "idle_scan_cooldown_minutes": cooldown,
                "idle_scan_max_todo": max_todo,
            },
        )
        assert res.status_code == 200

    jobs = api_client.get("/api/plugins/zerofactory/cron").json()["jobs"]
    scanners = {job["id"]: job for job in jobs}
    assert scanners[job_id]["idle_scan_cooldown_minutes"] == 30
    assert scanners[job_id]["idle_scan_max_todo"] == 5
    assert scanners[second_job_id]["idle_scan_cooldown_minutes"] == 45
    assert scanners[second_job_id]["idle_scan_max_todo"] == 7

    res_reset = api_client.post(f"/api/plugins/zerofactory/cron/{job_id}/reset")
    assert res_reset.status_code == 200
    assert res_reset.json()["ok"] is True

    jobs = api_client.get("/api/plugins/zerofactory/cron").json()["jobs"]
    scanners = {job["id"]: job for job in jobs}
    assert (
        scanners[job_id]["idle_scan_cooldown_minutes"]
        == cron_routes.DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
    )
    assert (
        scanners[job_id]["idle_scan_max_todo"] == cron_routes.DEFAULT_IDLE_SCAN_MAX_TODO
    )
    assert scanners[second_job_id]["idle_scan_cooldown_minutes"] == 45
    assert scanners[second_job_id]["idle_scan_max_todo"] == 7


def test_scanner_update_accepts_zero_and_rejects_negative(
    api_client: TestClient, default_board: str
):
    """Zero disables the todo cap; negative values remain invalid."""
    job_id = f"zero-factory-improvement-scanner-{default_board}"
    url = f"/api/plugins/zerofactory/cron/{job_id}"

    for value in (0, 3):
        res = api_client.put(url, json={"idle_scan_max_todo": value})
        assert res.status_code == 200
        assert res.json()["ok"] is True

        jobs_res = api_client.get("/api/plugins/zerofactory/cron")
        assert jobs_res.status_code == 200
        scanner = next(job for job in jobs_res.json()["jobs"] if job["id"] == job_id)
        assert scanner["idle_scan_max_todo"] == value

    negative_res = api_client.put(url, json={"idle_scan_max_todo": -1})
    assert negative_res.status_code == 422

    jobs_res = api_client.get("/api/plugins/zerofactory/cron")
    scanner = next(job for job in jobs_res.json()["jobs"] if job["id"] == job_id)
    assert scanner["idle_scan_max_todo"] == 3


@pytest.mark.parametrize(
    "reason",
    [None, "dispatcher_disabled", "concurrent_cycle_active", "error", "import_error"],
)
def test_cron_run_job(api_client: TestClient, monkeypatch, reason):
    if reason == "import_error":
        original_import = builtins.__import__

        def fail_scheduler_import(name, *args, **kwargs):
            if name == "dispatcher.scheduler":
                raise ImportError("dispatcher scheduler unavailable")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fail_scheduler_import)
        expected = {"detail": "Dispatch cycle error: dispatcher scheduler unavailable"}
    else:
        if reason == "error":
            cycle = {"ok": False, "error": "Dispatch transaction failed"}
            expected = {"detail": cycle["error"]}
        elif reason:
            cycle = {"ok": True, "skipped": True, "reason": reason}
            expected = {**cycle, "message": f"Dispatch skipped: {reason}"}
        else:
            cycle = {"ok": True, "reaped": 2, "dispatched": 1}
            expected = {
                "ok": True,
                "message": "Dispatched cycle: 2 reaped, 1 dispatched",
            }
        monkeypatch.setattr(scheduler, "run_dispatch_cycle", lambda *, prepare: cycle)
    res = api_client.post(
        "/api/plugins/zerofactory/cron/zero-factory-task-queue-check/run"
    )
    assert res.status_code == (400 if "detail" in expected else 200)
    assert res.json() == expected


def _hold_dispatcher_owner_lock() -> int:
    """Hold the owner lock the way a dispatch loop in another process would."""
    from dispatcher import fcntl

    owner_path = Path(os.environ["ZEROFACTORY_LOCK_PATH"] + ".owner")
    fd = os.open(str(owner_path), os.O_RDWR | os.O_CREAT, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@pytest.mark.parametrize("held", [True, False], ids=["owner_elsewhere", "unowned"])
def test_cron_run_queue_check_gated_on_loop_owner(
    api_client: TestClient, monkeypatch, held
):
    """The queue-check run route cycles only when no other loop owner exists."""
    cycles = []

    def fake_cycle(*, prepare):
        cycles.append(prepare)
        return {"ok": True, "reaped": 0, "dispatched": 0}

    monkeypatch.setattr(scheduler, "run_dispatch_cycle", fake_cycle)
    lock_fd = _hold_dispatcher_owner_lock() if held else None
    try:
        res = api_client.post(
            "/api/plugins/zerofactory/cron/zero-factory-task-queue-check/run"
        )
    finally:
        if lock_fd is not None:
            from dispatcher import fcntl

            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    assert res.status_code == 200
    if held:
        assert res.json() == {
            "ok": True,
            "skipped": True,
            "reason": "dispatcher_owned_elsewhere",
            "message": "Dispatch skipped: dispatcher_owned_elsewhere",
        }
        assert cycles == []
    else:
        assert len(cycles) == 1
        assert res.json() == {
            "ok": True,
            "message": "Dispatched cycle: 0 reaped, 0 dispatched",
        }


def test_cron_run_unknown_job(api_client: TestClient):
    res = api_client.post("/api/plugins/zerofactory/cron/unknown-job-id/run")
    assert res.status_code == 400


def test_cron_job_pause_persists_status(api_client: TestClient, default_board: str):
    """Verify pausing a job updates its enabled flag and paused state in GET /cron."""
    job_id = f"zero-factory-improvement-scanner-{default_board}"

    # Pause job
    res_pause = api_client.post(
        f"/api/plugins/zerofactory/cron/{job_id}/toggle",
        json={"enabled": False},
    )
    assert res_pause.status_code == 200
    assert res_pause.json()["enabled"] is False

    # Check GET /cron reflects paused state
    res = api_client.get("/api/plugins/zerofactory/cron")
    assert res.status_code == 200
    jobs = res.json()["jobs"]
    scanner = next((j for j in jobs if j["id"] == job_id), None)
    assert scanner is not None
    assert scanner["enabled"] is False
    assert scanner["state"] == "paused"

    # Resume job
    res_resume = api_client.post(
        f"/api/plugins/zerofactory/cron/{job_id}/toggle",
        json={"enabled": True},
    )
    assert res_resume.status_code == 200
    assert res_resume.json()["enabled"] is True

    # Check GET /cron reflects active state
    res2 = api_client.get("/api/plugins/zerofactory/cron")
    scanner2 = next((j for j in res2.json()["jobs"] if j["id"] == job_id), None)
    assert scanner2 is not None
    assert scanner2["enabled"] is True
    assert scanner2["state"] == "active"


def test_scanner_job_preserves_embedded_prefix_in_board_slug(
    api_client: TestClient, monkeypatch
):
    slug = "demo-zero-factory-improvement-scanner-lab"
    created = api_client.post(
        "/api/plugins/zerofactory/boards",
        json={"slug": slug, "git_url": "https://github.com/example/scanner-lab.git"},
    )
    assert created.status_code == 200
    job_id = f"zero-factory-improvement-scanner-{slug}"
    resolved_slugs = []
    killed_slugs = []
    monkeypatch.setattr(
        cron_routes,
        "resolve_task_repo_path",
        lambda cursor, board_slug, repo: resolved_slugs.append(board_slug) or None,
    )
    monkeypatch.setattr(
        cron_routes, "spawn_board_scanner", lambda board_slug, path: 1234
    )
    monkeypatch.setattr(
        cron_routes,
        "kill_board_scanner",
        lambda board_slug: killed_slugs.append(board_slug),
    )

    triggered = api_client.post(f"/api/plugins/zerofactory/cron/{job_id}/run")
    assert triggered.status_code == 200
    assert f"board '{slug}'" in triggered.json()["message"]
    assert resolved_slugs == [slug]

    updated = api_client.put(
        f"/api/plugins/zerofactory/cron/{job_id}",
        json={
            "scan_on_idle": True,
            "idle_scan_cooldown_minutes": 37,
            "idle_scan_max_todo": 6,
        },
    )
    assert updated.status_code == 200
    scanner = next(
        job
        for job in api_client.get("/api/plugins/zerofactory/cron").json()["jobs"]
        if job["id"] == job_id
    )
    assert scanner["scan_on_idle"] is True
    assert scanner["idle_scan_cooldown_minutes"] == 37
    assert scanner["idle_scan_max_todo"] == 6

    toggled = api_client.post(
        f"/api/plugins/zerofactory/cron/{job_id}/toggle", json={"enabled": False}
    )
    assert toggled.status_code == 200
    assert killed_slugs == [slug]

    reset = api_client.post(f"/api/plugins/zerofactory/cron/{job_id}/reset")
    assert reset.status_code == 200
    scanner = next(
        job
        for job in api_client.get("/api/plugins/zerofactory/cron").json()["jobs"]
        if job["id"] == job_id
    )
    assert scanner["scan_on_idle"] is False
    assert (
        scanner["idle_scan_cooldown_minutes"]
        == cron_routes.DEFAULT_IDLE_SCAN_COOLDOWN_MINUTES
    )
    assert scanner["idle_scan_max_todo"] == cron_routes.DEFAULT_IDLE_SCAN_MAX_TODO
