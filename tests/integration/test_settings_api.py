"""Integration tests for Settings API endpoints (/api/plugins/zerofactory/settings)."""

from fastapi.testclient import TestClient


def test_get_and_patch_settings(api_client: TestClient):
    """Verify getting default settings and patching settings values."""
    # 1. GET defaults
    res = api_client.get("/api/plugins/zerofactory/settings")
    assert res.status_code == 200
    data = res.json()
    assert "settings" in data
    settings = data["settings"]
    assert "max_active_tasks" in settings
    assert "max_diff_lines" in settings
    assert "task_timeout_seconds" in settings
    assert "inactivity_timeout_seconds" in settings

    # 2. PATCH settings
    patch_res = api_client.patch(
        "/api/plugins/zerofactory/settings",
        json={
            "max_active_tasks": 7,
            "max_concurrent_llm_workers": 3,
            "max_diff_lines": 1000,
            "task_timeout_seconds": 7200,
            "inactivity_timeout_seconds": 1800,
        },
    )
    assert patch_res.status_code == 200
    updated = patch_res.json()["settings"]
    assert updated["max_active_tasks"] == 7
    assert updated["max_concurrent_llm_workers"] == 3
    assert updated["max_diff_lines"] == 1000
    assert updated["task_timeout_seconds"] == 7200
    assert updated["inactivity_timeout_seconds"] == 1800

    # 3. GET verifies persistence
    get_after = api_client.get("/api/plugins/zerofactory/settings").json()["settings"]
    assert get_after["max_active_tasks"] == 7
    assert get_after["max_diff_lines"] == 1000
    assert get_after["task_timeout_seconds"] == 7200
    assert get_after["inactivity_timeout_seconds"] == 1800


def test_sync_profiles_endpoint(api_client: TestClient, monkeypatch):
    """Verify POST /settings/profiles/sync calls ensure_zf_profiles and returns response."""
    called = {}

    def mock_ensure_zf_profiles(force=False, update_prompts=False):
        called["force"] = force
        called["update_prompts"] = update_prompts
        return {
            "created": [],
            "updated": ["zf-orchestrator", "zf-builder", "zf-reviewer"],
            "existing": [],
        }

    from dashboard.routes import settings as settings_route

    monkeypatch.setattr(settings_route, "ensure_zf_profiles", mock_ensure_zf_profiles)

    res = api_client.post("/api/plugins/zerofactory/settings/profiles/sync?force=true")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert "result" in data
    assert called["force"] is True
    assert called["update_prompts"] is True
