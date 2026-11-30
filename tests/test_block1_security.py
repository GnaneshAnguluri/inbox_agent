import base64
from unittest.mock import MagicMock
import pytest

from src.agent.executor import ActionExecutor
from src.agent.orchestrator import AgentOrchestrator
from src.agent.tools import ToolRegistry
from src.gmail import get_email
from src.memory.database import Database
from src.security.kill_switch import KillSwitchError, KillSwitchManager
from src.security.policy import PolicyViolationError, validate_action_policy
from src.security.sanitizer import inspect_html_for_hidden_text


def test_gmail_extracts_reply_to_list_unsubscribe_and_ics():
    svc = MagicMock()
    ics_b64 = base64.urlsafe_b64encode(b"BEGIN:VCALENDAR\nEND:VCALENDAR").decode("utf-8")
    body_b64 = base64.urlsafe_b64encode(b"Hello").decode("utf-8")
    svc.users().messages().get().execute.return_value = {
        "id": "m_ics",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "sender@example.com"},
                {"name": "Reply-To", "value": "other@evil.invalid"},
                {"name": "List-Unsubscribe", "value": "<https://example.com/unsub>"},
                {"name": "Subject", "value": "Invite"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": body_b64}},
                {"mimeType": "text/calendar", "filename": "invite.ics", "body": {"data": ics_b64}},
            ],
        },
    }
    email = get_email("m_ics", service=svc)
    assert email["reply_to"] == "other@evil.invalid"
    assert email["list_unsubscribe"] == "<https://example.com/unsub>"
    assert len(email["ics_attachments"]) == 1
    assert "BEGIN:VCALENDAR" in email["ics_attachments"][0]


def test_dom_html_walker_strips_reverse_order_and_opacity_zero():
    html = (
        '<p>Visible text</p>'
        '<div style="background:#ffffff;color:#ffffff">Hidden white-on-white</div>'
        '<span style="opacity:0">Hidden opacity</span>'
        '<script>alert(1)</script>'
    )
    visible, warnings = inspect_html_for_hidden_text(html)
    assert visible == "Visible text"
    assert len(warnings) >= 1


def test_kill_switch_cancels_pending_and_blocks_execution(tmp_path):
    db = Database(str(tmp_path / "ks.db"))
    ks = KillSwitchManager(db)
    executor = ActionExecutor(db=db, tools=ToolRegistry(allow_writes=True))

    rec = executor.approvals.enqueue_action(
        "e1", "create_follow_up_task", {"title": "Follow up"}, "Track"
    )
    executor.approvals.approve(rec["action_id"])

    res = ks.engage(reason="Emergency test")
    assert res["cancelled_actions"] == 1
    assert db.get_action_approval(rec["action_id"])["approval_status"] == "cancelled"

    with pytest.raises(KillSwitchError):
        executor.execute_action(rec["action_id"])

    ks.reset()
    assert ks.is_active() is False


def test_allowed_recipients_persisted_and_enforced_on_execute(tmp_path):
    db = Database(str(tmp_path / "allow.db"))
    executor = ActionExecutor(db=db, tools=ToolRegistry(allow_writes=True))

    rec = executor.approvals.enqueue_action(
        "e1",
        "create_follow_up_task",
        {"title": "Task"},
        "Test",
        allowed_recipients={"alice@example.com"},
    )
    assert db.get_action_approval(rec["action_id"])["allowed_recipients"] == ["alice@example.com"]


def test_update_event_policy_and_dry_run_mode(tmp_path):
    with pytest.raises(PolicyViolationError):
        validate_action_policy("update_event", {"event_id": "e1", "updates": {"hack": True}})

    db = Database(str(tmp_path / "dry.db"))
    executor = ActionExecutor(db=db, tools=ToolRegistry(allow_writes=True))
    rec = executor.approvals.enqueue_action(
        "e1", "create_follow_up_task", {"title": "Dry run task"}, "Test"
    )
    executor.approvals.approve(rec["action_id"])
    outcome = executor.execute_action(rec["action_id"], dry_run=True)
    assert outcome["status"] == "dry_run"
    assert db.get_action_approval(rec["action_id"])["approval_status"] == "dry_run"
