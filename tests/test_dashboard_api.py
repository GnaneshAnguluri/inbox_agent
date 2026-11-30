"""Dashboard API on the shared runtime: no mocks, sandbox writes are real, kill switch works."""
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import server
from app.agent.analyzer import EmailAnalysis
from app.agent.llm import LLMProvider
from app.config import get_settings
from app.integrations import sandbox

REPO = Path(__file__).resolve().parent.parent


class OneMeeting(LLMProvider):
    def generate_structured(self, prompt, schema, system_instruction="", media_parts=None):
        return EmailAnalysis(
            category="meeting_request", action_category="calendar_action", priority="medium",
            summary="Sync", action_required=True, suggested_action="Book it", confidence=0.95,
            meeting_start="2026-12-03T11:00:00+05:30", meeting_end="2026-12-03T11:30:00+05:30",
            participants=["alice@example.com"],
        )


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "sandbox"
    for name, sub in (("ROOT", ""), ("SEED", "seed"), ("INBOX", "inbox"), ("OUTBOX", "outbox"),
                      ("DRAFTS", "drafts"), ("ARCHIVE", "archive")):
        monkeypatch.setattr(sandbox, name, root / sub if sub else root)
    monkeypatch.setattr(sandbox, "CAL", root / "calendar.json")
    shutil.copytree(REPO / "sandbox" / "seed", root / "seed")
    monkeypatch.setenv("AGENT_MODE", "sandbox")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "dash.db"))
    get_settings.cache_clear()
    server._rt_cache.clear()
    sandbox.reset_sandbox(empty=True)
    yield TestClient(server.app)
    get_settings.cache_clear()
    server._rt_cache.clear()


def wait_for_cycle():
    for _ in range(100):
        if server._cycle_lock.acquire(blocking=False):
            server._cycle_lock.release()
            return
        time.sleep(0.05)


def test_drop_cycle_and_panels(client):
    status = client.get("/api/status").json()
    assert status["mode"] == "sandbox" and status["agent"]["state"] == "idle"
    assert client.post("/api/sandbox/drop", json={"sample_id": "Demo:01-free-meeting.eml"}).status_code == 200
    assert client.post("/api/sandbox/drop", json={"sample_id": "../../etc/passwd"}).status_code == 404

    server._runtime().llm = OneMeeting()
    assert client.post("/api/agent/cycle").json() == {"started": True}
    wait_for_cycle()

    sent = client.get("/api/outbox").json()
    assert len(sent) == 1 and sent[0]["has_invite"] and sent[0]["to"] == "alice@example.com"
    assert len(client.get("/api/calendar").json()) == 2
    runs = client.get("/api/trace/runs").json()
    assert runs[0]["ended"] and runs[0]["summary"]["auto_approved"] == 3


def test_ui_approval_runs_for_real_in_sandbox(client):
    rt = server._runtime()
    rec = rt.executor.approvals.enqueue_action(
        "e1", "send_email", {"to": "bob@example.com", "subject": "Hi", "body": "Hello"}, "test",
        allowed_recipients={"bob@example.com"},
    )
    res = client.post(f"/api/approvals/{rec['action_id']}/approve", json={}).json()
    assert res["status"] == "executed"
    assert len(list((sandbox.OUTBOX).glob("*.eml"))) == 1  # a real file, not a mock call


def test_custom_email_drop_and_validation(client):
    bad = client.post("/api/sandbox/custom", json={"sender": "not-an-email", "subject": "Hi", "body": "Test"})
    assert bad.status_code == 400

    ok = client.post(
        "/api/sandbox/custom",
        json={
            "sender": "bob@example.com",
            "subject": "Coffee chat on Thursday?",
            "body": "Hi, are you free on 2026-12-03 at 11:00 AM IST for 30 minutes?",
        },
    )
    assert ok.status_code == 200
    dropped = ok.json()["dropped"]
    assert dropped.startswith("custom-coffee-chat-on-thursday-")
    assert (sandbox.INBOX / f"{dropped}.eml").exists()

    server._runtime().llm = OneMeeting()
    assert client.post("/api/agent/cycle").json() == {"started": True}
    wait_for_cycle()
    sent = client.get("/api/outbox").json()
    assert len(sent) == 1 and sent[0]["has_invite"]

    detail = client.get(f"/api/emails/{dropped}")
    assert detail.status_code == 200
    assert detail.json()["sender"] == "bob@example.com"
    assert "Coffee chat on Thursday?" in detail.json()["subject"]


def test_kill_switch_blocks_cycles(client):
    assert client.post("/api/kill-switch/engage", json={"reason": "test"}).json()["active"] is True
    assert client.get("/api/status").json()["agent"]["state"] == "stopped"
    assert client.post("/api/agent/cycle").status_code == 409
    assert client.post("/api/kill-switch/reset").json()["active"] is False
