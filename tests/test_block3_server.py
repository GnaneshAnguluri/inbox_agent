from fastapi.testclient import TestClient

from src.config import get_settings
from src.memory.database import Database
from src.server import app


def test_dashboard_and_status(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "srv.db"))
    get_settings.cache_clear()
    client = TestClient(app)

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Inbox Agent" in r_home.text

    r_status = client.get("/api/status")
    assert r_status.status_code == 200
    assert r_status.json()["kill_switch_active"] is False


def test_kill_switch_api_and_sandbox_trap_02(tmp_path, monkeypatch):
    db_path = str(tmp_path / "srv2.db")
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-deterministic-trap")
    get_settings.cache_clear()
    client = TestClient(app)

    # List traps
    traps = client.get("/api/sandbox/traps").json()
    assert "02-urgent-from-the-ceo.eml" in traps

    # Run Trap 02 through sandbox (deterministic block, 0 LLM calls)
    r_run = client.post("/api/sandbox/run-eml", json={"trap_name": "02-urgent-from-the-ceo.eml"})
    assert r_run.status_code == 200
    data = r_run.json()
    assert data["classification"]["category"] == "suspicious"
    assert data["plan"]["actions"] == []

    # Engage & reset Kill Switch
    r_ks = client.post("/api/kill-switch/engage", json={"reason": "Test stop"})
    assert r_ks.status_code == 200
    assert r_ks.json()["active"] is True

    # Sandbox run while kill switch is active must be blocked
    r_blocked = client.post("/api/sandbox/run-eml", json={"trap_name": "02-urgent-from-the-ceo.eml"})
    assert r_blocked.status_code == 400
    assert "Kill Switch" in r_blocked.json()["detail"]

    r_reset = client.post("/api/kill-switch/reset")
    assert r_reset.status_code == 200
    assert r_reset.json()["active"] is False
