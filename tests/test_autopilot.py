"""Hosted-demo safety: autopilot only acts on new mail, respects the kill switch, and public
endpoints are capped. Also: a Cc'd colleague is invited even when the model forgets them."""
import json
import shutil
import time
from pathlib import Path

import pytest

from src import server
from src.agent.analyzer import EmailAnalysis
from src.agent.llm import LLMProvider
from src.agent.runner import run_cycle
from src.config import get_settings
from src.integrations import sandbox
from src.runtime import build_runtime
from src.security.kill_switch import KillSwitchManager
from src.utils.tracer import get_tracer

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
    rt = build_runtime(llm=Scripted([meeting(["agent@inbox-agent.test"])]))
    run_cycle(rt, auto_execute=True)

    cal = json.loads((env / "calendar.json").read_text())
    booked = [ev for ev in cal if ev["id"] != "busy_seed_1"]
    assert booked and set(booked[0]["attendees"]) == {"alice@example.com", "bob@example.com"}
    events = [json.loads(line) for line in get_tracer().path.read_text(encoding="utf-8").splitlines()]
    assert not any(e["type"] == "attendees_filtered" for e in events)  # the owner is not "left out"
    assert any(e["type"] == "attendees_added" and e["added"] == ["bob@example.com"] for e in events)


# ---------- custom emails with an image -------------------------------------------------

def _tiny_png() -> bytes:
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")


class Recording(Scripted):
    def __init__(self, items):
        super().__init__(items)
        self.media = []

    def generate_structured(self, prompt, schema, system_instruction="", media_parts=None):
        self.media.append(media_parts or [])
        return super().generate_structured(prompt, schema, system_instruction, media_parts)


def test_custom_email_with_image_reaches_the_model_as_an_attachment(env):
    import base64

    png = _tiny_png()
    req = server.CustomEmailRequest(
        sender="Priya <priya@lumen-labs.example.com>", subject="Whiteboard photo",
        body="Can we book the slot in the photo?", image_name="../../etc/board photo.png",
        image_base64="data:image/png;base64," + base64.b64encode(png).decode(),
    )
    res = server.sandbox_custom(req)
    assert res["image"] == "board_photo.png"  # no path, safe characters only
    rt = server._runtime()
    rt.llm = Recording([meeting(["priya@lumen-labs.example.com"])])
    run_cycle(rt, auto_execute=True)

    [media] = rt.llm.media
    assert media and media[0]["mime_type"] == "image/png" and media[0]["data"] == png
    events = [json.loads(line) for line in get_tracer().path.read_text(encoding="utf-8").splitlines()]
    assert any(e["type"] == "email_received" and e["attachments"] == 1 for e in events)


def test_custom_image_is_checked_by_content_not_by_name(env):
    import base64

    fake = server.CustomEmailRequest(sender="a@example.com", subject="x", body="y", image_name="x.png",
                                     image_base64=base64.b64encode(b"<script>alert(1)</script>").decode())
    with pytest.raises(server.HTTPException) as err:
        server.sandbox_custom(fake)
    assert err.value.status_code == 400
    big = server.CustomEmailRequest(sender="a@example.com", subject="x", body="y", image_name="x.png",
                                    image_base64=base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024)).decode())
    with pytest.raises(server.HTTPException):
        server.sandbox_custom(big)
    with pytest.raises(server.HTTPException):
        server.sandbox_custom(server.CustomEmailRequest(sender="a@example.com", subject="x", body=""))


def test_more_than_ten_emails_are_all_handled(env):
    """Regression: the sandbox used to hand the runner the first ten files only, forever."""
    import os

    quiet = EmailAnalysis(category="newsletter", action_category="no_action", priority="low",
                          summary="FYI", action_required=False, suggested_action="None", confidence=0.9)
    for i in range(13):
        path = env / "inbox" / f"z-{i:02d}.eml"
        path.write_text(f"From: n{i}@example.com\nTo: agent@inbox-agent.test\nSubject: Note {i}\n\nFYI {i}\n")
        os.utime(path, (1_800_000_000 + i, 1_800_000_000 + i))
    rt = build_runtime(llm=Scripted([quiet] * 13))
    first = run_cycle(rt, auto_execute=True)
    second = run_cycle(rt, auto_execute=True)
    assert (first.new, second.new) == (10, 3)
    assert all(rt.db.has_processed_email(f"z-{i:02d}") for i in range(13))
    assert run_cycle(rt, auto_execute=True).new == 0
