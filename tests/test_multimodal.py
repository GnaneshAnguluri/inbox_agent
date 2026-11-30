import base64
from email.message import EmailMessage
from unittest.mock import MagicMock

from src.agent.analyzer import EmailAnalysis
from src.agent.llm import GeminiProvider, LLMProvider
from src.agent.orchestrator import AgentOrchestrator
from src.agent.tools import ToolRegistry
from src.gmail import get_email
from src.memory.database import Database
from src.security.sanitizer import parse_eml_bytes


def test_gmail_extracts_image_and_video_attachments_ignores_audio():
    svc = MagicMock()
    img_b64 = base64.urlsafe_b64encode(b"\x89PNG\r\n\x1a\n").decode("utf-8")
    vid_b64 = base64.urlsafe_b64encode(b"\x00\x00\x00\x18ftypmp42").decode("utf-8")
    aud_b64 = base64.urlsafe_b64encode(b"ID3fake").decode("utf-8")
    svc.users().messages().get().execute.return_value = {
        "id": "m_media",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": "Video + Image"},
            ],
            "parts": [
                {"mimeType": "image/png", "filename": "schedule.png", "body": {"data": img_b64}},
                {"mimeType": "video/mp4", "filename": "clip.mp4", "body": {"attachmentId": "att_1"}},
                {"mimeType": "audio/mpeg", "filename": "voice.mp3", "body": {"data": aud_b64}},
            ],
        },
    }
    svc.users().messages().attachments().get().execute.return_value = {"data": vid_b64}

    email = get_email("m_media", service=svc)
    assert len(email["media_attachments"]) == 2
    assert email["media_attachments"][0]["mime_type"] == "image/png"
    assert email["media_attachments"][1]["mime_type"] == "video/mp4"


def test_eml_parser_extracts_video_and_ignores_audio():
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Video clip"
    msg.set_content("See attached video.")
    msg.add_attachment(b"\x00\x00\x00\x18ftypmp42", maintype="video", subtype="mp4", filename="clip.mp4")
    msg.add_attachment(b"ID3", maintype="audio", subtype="mpeg", filename="voice.mp3")

    parsed = parse_eml_bytes(msg.as_bytes())
    assert len(parsed["media_attachments"]) == 1
    assert parsed["media_attachments"][0]["mime_type"] == "video/mp4"
    assert parsed["media_attachments"][0]["filename"] == "clip.mp4"


def test_gemini_provider_builds_multimodal_parts():
    provider = GeminiProvider(api_key="test-key", model="gemini-3.5-flash-lite")
    mock_models = MagicMock()
    ok_resp = MagicMock()
    ok_resp.text = (
        '{"category":"meeting_request","action_category":"calendar_action",'
        '"priority":"medium","summary":"Video clip sync","action_required":true,'
        '"suggested_action":"Schedule sync","confidence":0.94,"prompt_injection_detected":false}'
    )
    ok_resp.usage_metadata = None
    mock_models.generate_content.return_value = ok_resp
    provider._client = MagicMock(models=mock_models)

    res = provider.generate_structured(
        "Analyze",
        EmailAnalysis,
        media_parts=[{"filename": "clip.mp4", "mime_type": "video/mp4", "data": b"MP4"}],
    )
    assert res.category == "meeting_request"
    sent_contents = mock_models.generate_content.call_args.kwargs["contents"]
    assert isinstance(sent_contents, list)
    assert len(sent_contents) == 2


def test_orchestrator_passes_media_attachments_to_llm(tmp_path):
    class MediaSpyLLM(LLMProvider):
        def __init__(self):
            self.received_media = None

        def generate_structured(self, prompt, schema, system_instruction="", media_parts=None):
            self.received_media = media_parts
            return EmailAnalysis(
                category="conversation",
                action_category="reply_required",
                priority="low",
                summary="Analyzed video",
                action_required=True,
                suggested_action="Reply",
                confidence=0.9,
            )

    spy = MediaSpyLLM()
    orch = AgentOrchestrator(
        llm=spy,
        tools=ToolRegistry(gmail_service=MagicMock(), calendar_svc=MagicMock(), allow_writes=False),
        timezone_name="Asia/Kolkata",
        db=Database(str(tmp_path / "mm.db")),
    )
    orch.process_email(
        {
            "id": "mm1",
            "sender": "alice@example.com",
            "subject": "Clip",
            "body_text": "See video",
            "media_attachments": [{"filename": "clip.mp4", "mime_type": "video/mp4", "data": b"MP4"}],
        }
    )
    assert spy.received_media is not None
    assert len(spy.received_media) == 1


def test_voice_message_routed_for_human_review(tmp_path):
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Voice Update"
    msg.set_content("Please listen to my voice message.")
    msg.add_attachment(b"ID3", maintype="audio", subtype="mpeg", filename="voice.mp3")
    email = parse_eml_bytes(msg.as_bytes())

    assert email["media_attachments"] == []
    assert email["audio_attachments"] == ["voice.mp3 (audio/mpeg)"]

    class DummyLLM(LLMProvider):
        def generate_structured(self, prompt, schema, system_instruction="", media_parts=None):
            assert media_parts is None
            return EmailAnalysis(
                category="meeting_request",
                action_category="calendar_action",
                priority="medium",
                summary="Voice message attached",
                action_required=True,
                suggested_action="Human review",
                confidence=0.9,
            )

    orch = AgentOrchestrator(
        llm=DummyLLM(),
        tools=ToolRegistry(gmail_service=MagicMock(), calendar_svc=MagicMock(), allow_writes=False),
        timezone_name="Asia/Kolkata",
        db=Database(str(tmp_path / "voice_review.db")),
    )
    res = orch.process_email(email)
    assert res.trace[0].status == "flagged"
    assert res.plan.actions[0].tool_name == "ask_user_clarification"
    assert any("human review" in w.lower() for w in res.plan.warnings)
