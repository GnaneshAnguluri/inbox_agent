import base64
from unittest.mock import MagicMock
import pytest

from app.gmail import (
    add_label,
    archive_email,
    get_email,
    get_emails,
    search_emails,
    send_email,
)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("utf-8").rstrip("=")


def _mock_gmail_service():
    service = MagicMock()
    sample_msg = {
        "id": "msg_1",
        "threadId": "thr_1",
        "snippet": "Hello world",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": "Hackathon Sync"},
                {"name": "Date", "value": "Fri, 27 Nov 2026 10:00:00 +0530"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("Plain body")}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>HTML body</p>")}},
            ],
        },
    }
    service.users().messages().list().execute.return_value = {"messages": [{"id": "msg_1"}]}
    service.users().messages().get().execute.return_value = sample_msg
    return service


def test_get_emails_mocked():
    svc = _mock_gmail_service()
    emails = get_emails(max_results=5, service=svc)
    assert len(emails) == 1
    assert emails[0]["sender"] == "alice@example.com"
    assert emails[0]["subject"] == "Hackathon Sync"
    assert emails[0]["body_text"] == "Plain body"
    assert emails[0]["body_html"] == "<p>HTML body</p>"


def test_get_email_missing_headers_mocked():
    svc = MagicMock()
    svc.users().messages().get().execute.return_value = {
        "id": "msg_2",
        "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": _b64("Hi")}},
    }
    email = get_email("msg_2", service=svc)
    assert email["subject"] == "(No Subject)"
    assert email["sender"] == "(Unknown Sender)"
    assert email["body_text"] == "Hi"


def test_search_emails_validation():
    svc = _mock_gmail_service()
    results = search_emails("from:alice@example.com", max_results=5, service=svc)
    assert len(results) == 1

    with pytest.raises(ValueError):
        search_emails("", service=svc)


def test_destructive_actions_require_approval():
    svc = _mock_gmail_service()
    with pytest.raises(PermissionError):
        send_email("bob@example.com", "Hi", "Body", service=svc)
    with pytest.raises(PermissionError):
        add_label("msg_1", "Important", service=svc)
    with pytest.raises(PermissionError):
        archive_email("msg_1", service=svc)
