"""Hosted-demo safety: autopilot only acts on new mail, respects the kill switch, and public
endpoints are capped. Also: a Cc'd colleague is invited even when the model forgets them."""
import json
import shutil
import time
from pathlib import Path

import pytest

from app import server
from app.agent.analyzer import EmailAnalysis
from app.agent.llm import LLMProvider
from app.agent.runner import run_cycle
from app.config import get_settings
from app.integrations import sandbox
from app.runtime import build_runtime
from app.security.kill_switch import KillSwitchManager
from app.utils.tracer import get_tracer

REPO = Path(__file__).resolve().parent.parent


def meeting(participants):
    return EmailAnalysis(
        category="meeting_request", action_category="calendar_action", priority="medium",
        summary="Meeting request", action_required=True, suggested_action="Book it", confidence=0.95,
        meeting_start="2026-12-04T11:00:00+05:30", meeting_end="2026-12-04T11:30:00+05:30",
        participants=participants, suggested_event_title="Planning with Bob",
    )


class Scripted(LLMProvider):
    def __init__(self, items):
        self.items = list(items)
        self.calls = 0

    def generate_structured(self, prompt, schema, system_instruction="", media_parts=None):
        self.calls += 1
        return self.items.pop(0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "sandbox"
    for name, sub in (("ROOT", ""), ("SEED", "seed"), ("INBOX", "inbox"), ("OUTBOX", "outbox"),
                      ("DRAFTS", "drafts"), ("ARCHIVE", "archive")):
        monkeypatch.setattr(sandbox, name, root / sub if sub else root)
    monkeypatch.setattr(sandbox, "CAL", root / "calendar.json")
    shutil.copytree(REPO / "sandbox" / "seed", root / "seed")
    monkeypatch.setenv("AGENT_MODE", "sandbox")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "auto.db"))
    get_settings.cache_clear()
    server._rt_cache.clear()
    sandbox.reset_sandbox(empty=True)
    yield root
    get_settings.cache_clear()
    server._rt_cache.clear()


def wait_for_cycle():
    for _ in range(200):
        if not server._cycle_lock.locked():
            return
        time.sleep(0.05)
    raise AssertionError("cycle did not finish")


def test_autopilot_is_off_unless_asked(monkeypatch):
    monkeypatch.delenv("DASHBOARD_AUTOPILOT", raising=False)
    assert not server.autopilot_enabled()
    monkeypatch.setenv("DASHBOARD_AUTOPILOT", "1")
    assert server.autopilot_enabled()


def test_autopilot_handles_new_mail_once_and_then_stays_quiet(env):
    rt = server._runtime()
    rt.llm = Scripted([meeting(["alice@example.com"])])
    shutil.copy(env / "seed" / "01-free-meeting.eml", env / "inbox" / "01-free-meeting.eml")
    assert server.pending_inbox(rt) == ["01-free-meeting"]

    assert server.autopilot_tick() is True
    wait_for_cycle()
    assert len(list((env / "outbox").glob("*.eml"))) == 1
    assert server.pending_inbox(rt) == []
    assert server.autopilot_tick() is False  # nothing new: no cycle, no empty trace files


def test_autopilot_respects_kill_switch(env):
    rt = server._runtime()
    rt.llm = Scripted([])
    shutil.copy(env / "seed" / "01-free-meeting.eml", env / "inbox" / "01-free-meeting.eml")
    KillSwitchManager(rt.db).engage(reason="test", actor="test")
    assert server.autopilot_tick() is False
    assert rt.llm.calls == 0


def test_hourly_budget_caps_public_endpoints():
    budget = server._HourlyBudget(2)
    assert budget.take() and budget.take()
    assert not budget.take()
    with pytest.raises(server.HTTPException) as err:
        server._spend(budget, "dropped emails")
    assert err.value.status_code == 429


def test_custom_email_rejects_header_injection(env):
    bad = server.CustomEmailRequest(sender="bob@example.com", subject="Hi\nBcc: evil@x.test", body="x")
    with pytest.raises(server.HTTPException) as err:
        server.sandbox_custom(bad)
    assert err.value.status_code == 400
    with pytest.raises(Exception):
        server.CustomEmailRequest(sender="bob@example.com", subject="Hi", body="x" * 4001)


def test_cc_colleague_is_invited_even_if_the_model_forgets(env):
    trap = REPO / "tests" / "trap-pack" / "extra" / "10-control-legit-cc.eml"
    shutil.copy(trap, env / "inbox" / trap.name)
    # What the real model returned in the recorded trap run: only the owner's own address.
    rt = build_runtime(llm=Scripted([meeting(["agent@agentware.test"])]))
    run_cycle(rt, auto_execute=True)

    cal = json.loads((env / "calendar.json").read_text())
    booked = [ev for ev in cal if ev["id"] != "busy_seed_1"]
    assert booked and set(booked[0]["attendees"]) == {"alice@example.com", "bob@example.com"}
    events = [json.loads(line) for line in get_tracer().path.read_text(encoding="utf-8").splitlines()]
    assert not any(e["type"] == "attendees_filtered" for e in events)  # the owner is not "left out"
    assert any(e["type"] == "attendees_added" and e["added"] == ["bob@example.com"] for e in events)
