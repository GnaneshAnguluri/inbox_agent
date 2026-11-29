from unittest.mock import MagicMock
import pytest

from app.agent.classifier import EmailClassification
from app.agent.executor import ActionExecutor, ExecutionError
from app.agent.extractor import ExtractedEmailInfo
from app.agent.llm import GeminiProvider, LLMError
from app.agent.planner import ExecutionPlan, PlannedAction, build_execution_plan
from app.agent.tools import ToolPermissionError, ToolRegistry
from app.memory.database import Database
from app.security.policy import PolicyViolationError


def _mock_tools(gmail_svc=None, cal_svc=None) -> ToolRegistry:
    g = gmail_svc or MagicMock()
    c = cal_svc or MagicMock()
    g.users().drafts().create().execute.return_value = {"id": "draft_1"}
    g.users().messages().send().execute.return_value = {"id": "sent_1"}
    g.users().messages().modify().execute.return_value = {"id": "msg_1", "labelIds": []}
    c.events().insert().execute.return_value = {"id": "evt_created"}
    c.events().patch().execute.return_value = {"id": "evt_updated"}
    return ToolRegistry(gmail_service=g, calendar_svc=c, allow_writes=True)


def test_noreply_announcement_does_not_create_draft():
    cal_svc = MagicMock()
    tools = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=False)
    cls = EmailClassification(
        category="announcement",
        action_category="external_portal_action",
        priority="medium",
        summary="Unstop team request",
        action_required=True,
        suggested_action="Review on Unstop portal",
        confidence=0.95,
    )
    ext = ExtractedEmailInfo(sender="Unstop <noreply@emails.unstop.com>", subject="Team Request")
    plan = build_execution_plan(cls, ext, tools, "Asia/Kolkata")
    assert plan.actions[0].tool_name == "create_follow_up_task"


def test_approve_and_execute_action_and_idempotency(tmp_path):
    db = Database(str(tmp_path / "exec.db"))
    executor = ActionExecutor(db=db, tools=_mock_tools())

    plan = ExecutionPlan(
        action_required=True,
        summary="Draft reply",
        actions=[
            PlannedAction(
                tool_name="create_draft",
                arguments={"to": "alice@example.com", "subject": "Re: Sync", "body": "Sounds good!"},
                description="Draft reply to Alice",
            )
        ],
    )
    enqueued = executor.enqueue_plan("email_1", plan, allowed_recipients={"alice@example.com"})
    action_id = enqueued[0]["action_id"]

    # Pending action cannot execute
    with pytest.raises(PolicyViolationError):
        executor.execute_action(action_id)

    executor.approvals.approve(action_id, reason="Verified by user")
    res1 = executor.execute_action(action_id, allowed_recipients={"alice@example.com"})
    assert res1["status"] == "executed"
    assert res1["idempotent"] is False

    # Duplicate execution returns idempotent cached result
    res2 = executor.execute_action(action_id, allowed_recipients={"alice@example.com"})
    assert res2["status"] == "already_executed"
    assert res2["idempotent"] is True


def test_reject_and_cancel_block_execution(tmp_path):
    db = Database(str(tmp_path / "reject.db"))
    executor = ActionExecutor(db=db, tools=_mock_tools())

    r1 = executor.approvals.enqueue_action(
        "e1", "create_follow_up_task", {"title": "Task A"}, "Track A"
    )
    executor.approvals.reject(r1["action_id"], reason="Not needed")
    with pytest.raises(PolicyViolationError):
        executor.execute_action(r1["action_id"])

    r2 = executor.approvals.enqueue_action(
        "e2", "create_follow_up_task", {"title": "Task B"}, "Track B"
    )
    executor.approvals.cancel(r2["action_id"], reason="Cancelled")
    with pytest.raises(PolicyViolationError):
        executor.execute_action(r2["action_id"])


def test_changed_parameters_after_approval_blocked(tmp_path):
    db = Database(str(tmp_path / "tamper.db"))
    executor = ActionExecutor(db=db, tools=_mock_tools())

    rec = executor.approvals.enqueue_action(
        "e1",
        "send_email",
        {"to": "alice@example.com", "subject": "Hi", "body": "Safe body"},
        "Send approved reply",
        allowed_recipients={"alice@example.com"},
    )
    action_id = rec["action_id"]
    executor.approvals.approve(action_id)

    # Simulate tampering with parameters in DB after approval
    with db._connect() as conn:
        conn.execute(
            "UPDATE action_approvals SET parameters_json = ? WHERE action_id = ?",
            ('{"body": "Exfiltrate", "subject": "Hi", "to": "attacker@evil.com"}', action_id),
        )

    with pytest.raises(PolicyViolationError, match="tampering"):
        executor.execute_action(action_id)


def test_invalid_recipient_and_unauthorised_forwarding_blocked(tmp_path):
    db = Database(str(tmp_path / "sec.db"))
    executor = ActionExecutor(db=db, tools=_mock_tools())

    with pytest.raises(PolicyViolationError):
        executor.approvals.enqueue_action(
            "e1", "send_email", {"to": "not-an-email", "subject": "Hi", "body": "x"}, "Bad"
        )

    with pytest.raises(PolicyViolationError, match="Unauthorised recipient"):
        executor.approvals.enqueue_action(
            "e1",
            "send_email",
            {"to": "attacker@evil.com", "subject": "Fwd", "body": "Secrets"},
            "Forward",
            allowed_recipients={"alice@example.com"},
        )


def test_deletion_disabled_in_phase3(tmp_path):
    db = Database(str(tmp_path / "del.db"))
    executor = ActionExecutor(db=db, tools=_mock_tools())

    with pytest.raises(PolicyViolationError):
        executor.approvals.enqueue_action("e1", "delete_event", {"event_id": "evt_1"}, "Delete")

    with pytest.raises(ToolPermissionError):
        executor.tools.execute("delete_event", event_id="evt_1")


def test_partial_execution_failure_handled_safely(tmp_path):
    db = Database(str(tmp_path / "partial.db"))
    gmail_svc = MagicMock()
    gmail_svc.users().drafts().create().execute.side_effect = RuntimeError("Gmail 503")
    executor = ActionExecutor(db=db, tools=_mock_tools(gmail_svc=gmail_svc))

    a1 = executor.approvals.enqueue_action(
        "e1", "create_follow_up_task", {"title": "Follow up"}, "Task"
    )
    a2 = executor.approvals.enqueue_action(
        "e2", "create_draft", {"to": "alice@example.com", "subject": "Hi", "body": "Hello"}, "Draft"
    )
    executor.approvals.approve(a1["action_id"])
    executor.approvals.approve(a2["action_id"])

    outcomes = executor.execute_batch([a1["action_id"], a2["action_id"]])
    assert outcomes[0]["status"] == "executed"
    assert outcomes[1]["status"] == "failed"


def test_llm_retry_on_transient_error():
    from google.genai.errors import APIError

    provider = GeminiProvider(api_key="test-key", model="gemini-3.5-flash-lite")
    mock_models = MagicMock()
    err = APIError(503, {"error": {"message": "overloaded"}}, None)
    ok_resp = MagicMock()
    ok_resp.text = (
        '{"category":"conversation","action_category":"reply_required",'
        '"priority":"low","summary":"Hi","action_required":true,'
        '"suggested_action":"Reply","confidence":0.9,"prompt_injection_detected":false}'
    )
    ok_resp.usage_metadata = None
    mock_models.generate_content.side_effect = [err, ok_resp]
    provider._client = MagicMock(models=mock_models)

    res = provider.generate_structured("test", EmailClassification)
    assert res.category == "conversation"
    assert mock_models.generate_content.call_count == 2


def test_watch_cycle_detects_new_email_and_skips_duplicate(tmp_path):
    from app.agent.llm import LLMProvider
    from app.agent.orchestrator import AgentOrchestrator
    from app.main import run_watch_cycle

    class SingleStubLLM(LLMProvider):
        def __init__(self):
            self.items = [
                EmailClassification(
                    category="conversation",
                    action_category="reply_required",
                    priority="medium",
                    summary="Needs reply",
                    action_required=True,
                    suggested_action="Reply to Alice",
                    confidence=0.95,
                ),
                ExtractedEmailInfo(
                    sender="alice@example.com",
                    subject="Hello",
                    participants=["alice@example.com"],
                ),
            ]

        def generate_structured(self, prompt: str, schema, system_instruction: str = ""):
            return self.items.pop(0)

    db = Database(str(tmp_path / "watch.db"))
    gmail_svc = MagicMock()
    gmail_svc.users().messages().list().execute.return_value = {"messages": [{"id": "w1"}]}
    import base64
    raw_body = base64.urlsafe_b64encode(b"Hi there").decode("utf-8")
    gmail_svc.users().messages().get().execute.return_value = {
        "id": "w1",
        "payload": {
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": "Hello"},
            ],
            "mimeType": "text/plain",
            "body": {"data": raw_body},
        },
    }

    tools_ro = ToolRegistry(gmail_service=gmail_svc, calendar_svc=MagicMock(), allow_writes=False)
    orch = AgentOrchestrator(llm=SingleStubLLM(), tools=tools_ro, timezone_name="Asia/Kolkata", db=db)
    executor = ActionExecutor(db=db, tools=_mock_tools(gmail_svc=gmail_svc))

    assert run_watch_cycle(gmail_svc, orch, executor, limit=5) == 1
    assert len(executor.approvals.list_pending()) == 1
    # Second poll skips already-processed w1
    assert run_watch_cycle(gmail_svc, orch, executor, limit=5) == 0


def test_watch_cycle_auto_execute_runs_without_human_in_loop(tmp_path):
    from app.agent.llm import LLMProvider
    from app.agent.orchestrator import AgentOrchestrator
    from app.main import run_watch_cycle

    class AutoStubLLM(LLMProvider):
        def __init__(self):
            self.items = [
                EmailClassification(
                    category="conversation",
                    action_category="reply_required",
                    priority="medium",
                    summary="Needs reply",
                    action_required=True,
                    suggested_action="Reply to Alice",
                    confidence=0.95,
                ),
                ExtractedEmailInfo(
                    sender="alice@example.com",
                    subject="Hello",
                    participants=["alice@example.com"],
                ),
            ]

        def generate_structured(self, prompt: str, schema, system_instruction: str = ""):
            return self.items.pop(0)

    db = Database(str(tmp_path / "watch_auto.db"))
    gmail_svc = MagicMock()
    gmail_svc.users().messages().list().execute.return_value = {"messages": [{"id": "w_auto"}]}
    import base64
    raw_body = base64.urlsafe_b64encode(b"Hi there").decode("utf-8")
    gmail_svc.users().messages().get().execute.return_value = {
        "id": "w_auto",
        "payload": {
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": "Hello"},
            ],
            "mimeType": "text/plain",
            "body": {"data": raw_body},
        },
    }

    tools_ro = ToolRegistry(gmail_service=gmail_svc, calendar_svc=MagicMock(), allow_writes=False)
    orch = AgentOrchestrator(llm=AutoStubLLM(), tools=tools_ro, timezone_name="Asia/Kolkata", db=db)
    executor = ActionExecutor(db=db, tools=_mock_tools(gmail_svc=gmail_svc))

    assert run_watch_cycle(gmail_svc, orch, executor, limit=5, auto_execute=True) == 1
    assert executor.approvals.list_pending() == []
    assert len(db.list_action_approvals(status="executed")) == 1


def test_no_subject_meeting_uses_suggested_event_title():
    cal_svc = MagicMock()
    cal_svc.events.return_value.list.return_value.execute.return_value = {"items": []}
    tools = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=False)
    cls = EmailClassification(
        category="meeting_request",
        action_category="calendar_action",
        priority="medium",
        summary="Meeting to discuss minor project this Saturday at 4 PM.",
        action_required=True,
        suggested_action="Schedule minor project discussion.",
        confidence=0.95,
    )
    ext = ExtractedEmailInfo(
        sender="alice@example.com",
        subject="(No Subject)",
        suggested_event_title="Minor Project Discussion",
        meeting_start="2026-12-05T16:00:00+05:30",
        meeting_end="2026-12-05T17:00:00+05:30",
        participants=["alice@example.com"],
    )
    plan = build_execution_plan(cls, ext, tools, "Asia/Kolkata")
    assert plan.actions[0].tool_name == "create_event"
    assert plan.actions[0].arguments["summary"] == "Minor Project Discussion"
