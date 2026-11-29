import base64
from email.message import EmailMessage
from typing import Any
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.auth import get_credentials
from app.utils.logger import get_logger

logger = get_logger(__name__)


class GmailServiceError(RuntimeError):
    """Raised when a Gmail API operation fails."""


def _build_gmail_service(credentials=None):
    creds = credentials or get_credentials()
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _decode_base64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8", errors="replace")


def _extract_body(payload: dict[str, Any]) -> tuple[str, str]:
    """Extract (plain_text, html) bodies from a Gmail message payload."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict[str, Any]) -> None:
        mime_type = part.get("mimeType", "")
        body_data = part.get("body", {}).get("data", "")
        if mime_type == "text/plain" and body_data:
            plain_parts.append(_decode_base64url(body_data))
        elif mime_type == "text/html" and body_data:
            html_parts.append(_decode_base64url(body_data))

        for sub in part.get("parts", []) or []:
            _walk(sub)

    _walk(payload)
    return "\n".join(plain_parts).strip(), "\n".join(html_parts).strip()


def _parse_headers(headers: list[dict[str, str]]) -> dict[str, str]:
    lookup = {h.get("name", "").lower(): h.get("value", "") for h in headers}
    return {
        "subject": lookup.get("subject") or "(No Subject)",
        "sender": lookup.get("from") or "(Unknown Sender)",
        "to": lookup.get("to") or "",
        "date": lookup.get("date") or "",
    }


def _handle_http_error(exc: HttpError, action: str) -> None:
    status = getattr(exc.resp, "status", None)
    if status == 429:
        logger.warning("Gmail API rate limit hit during %s", action)
        raise GmailServiceError(f"Gmail API rate limit exceeded during {action}.") from exc
    logger.error("Gmail API error (%s) during %s", status, action)
    raise GmailServiceError(f"Gmail API error ({status}) during {action}.") from exc


def get_profile(service=None) -> dict[str, Any]:
    """Return the authenticated user's Gmail profile (emailAddress, etc.)."""
    svc = service or _build_gmail_service()
    try:
        return svc.users().getProfile(userId="me").execute()
    except HttpError as exc:
        _handle_http_error(exc, "get_profile")


def get_emails(max_results: int = 10, service=None) -> list[dict[str, Any]]:
    """Retrieve recent emails with metadata and decoded body."""
    if max_results < 1 or max_results > 100:
        raise ValueError("max_results must be between 1 and 100")

    svc = service or _build_gmail_service()
    try:
        resp = svc.users().messages().list(userId="me", maxResults=max_results).execute()
        messages = resp.get("messages", [])
        return [get_email(m["id"], service=svc) for m in messages]
    except HttpError as exc:
        _handle_http_error(exc, "get_emails")


def get_email(message_id: str, service=None) -> dict[str, Any]:
    """Retrieve a single email by ID."""
    if not message_id or not message_id.strip():
        raise ValueError("message_id must be a non-empty string")

    svc = service or _build_gmail_service()
    try:
        msg = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
    except HttpError as exc:
        _handle_http_error(exc, "get_email")

    payload = msg.get("payload", {})
    headers = _parse_headers(payload.get("headers", []))
    plain_body, html_body = _extract_body(payload)

    return {
        "id": msg.get("id", message_id),
        "thread_id": msg.get("threadId", ""),
        "subject": headers["subject"],
        "sender": headers["sender"],
        "to": headers["to"],
        "date": headers["date"],
        "snippet": msg.get("snippet", ""),
        "body_text": plain_body,
        "body_html": html_body,
        "labels": msg.get("labelIds", []),
    }


def search_emails(query: str, max_results: int = 10, service=None) -> list[dict[str, Any]]:
    """Search emails using Gmail search syntax."""
    if not query or not query.strip():
        raise ValueError("query must be a non-empty string")
    if max_results < 1 or max_results > 100:
        raise ValueError("max_results must be between 1 and 100")

    svc = service or _build_gmail_service()
    try:
        resp = svc.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
        messages = resp.get("messages", [])
        return [get_email(m["id"], service=svc) for m in messages]
    except HttpError as exc:
        _handle_http_error(exc, "search_emails")


def _encode_message(to: str, subject: str, body: str) -> str:
    if not to or "@" not in to:
        raise ValueError("Invalid recipient email address")
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")


def create_draft(
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
    service=None,
) -> dict[str, Any]:
    """Create a Gmail draft."""
    raw = _encode_message(to, subject, body)
    draft_body: dict[str, Any] = {"message": {"raw": raw}}
    if thread_id:
        draft_body["message"]["threadId"] = thread_id

    svc = service or _build_gmail_service()
    try:
        result = svc.users().drafts().create(userId="me", body=draft_body).execute()
        logger.info("Created Gmail draft id=%s", result.get("id"))
        return result
    except HttpError as exc:
        _handle_http_error(exc, "create_draft")


def send_email(
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
    approved: bool = False,
    service=None,
) -> dict[str, Any]:
    """Send an email. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("send_email requires explicit approval (approved=True).")

    raw = _encode_message(to, subject, body)
    message_body: dict[str, Any] = {"raw": raw}
    if thread_id:
        message_body["threadId"] = thread_id

    svc = service or _build_gmail_service()
    try:
        result = svc.users().messages().send(userId="me", body=message_body).execute()
        logger.info("Sent Gmail message id=%s", result.get("id"))
        return result
    except HttpError as exc:
        _handle_http_error(exc, "send_email")


def add_label(
    message_id: str,
    label_name: str,
    approved: bool = False,
    service=None,
) -> dict[str, Any]:
    """Add a label to an email. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("add_label requires explicit approval (approved=True).")
    if not message_id or not label_name:
        raise ValueError("message_id and label_name are required")

    svc = service or _build_gmail_service()
    try:
        labels_resp = svc.users().labels().list(userId="me").execute()
        label_id = next(
            (lbl["id"] for lbl in labels_resp.get("labels", []) if lbl["name"].lower() == label_name.lower()),
            None,
        )
        if not label_id:
            created = svc.users().labels().create(userId="me", body={"name": label_name}).execute()
            label_id = created["id"]

        result = (
            svc.users()
            .messages()
            .modify(userId="me", id=message_id, body={"addLabelIds": [label_id]})
            .execute()
        )
        logger.info("Added label '%s' to message id=%s", label_name, message_id)
        return result
    except HttpError as exc:
        _handle_http_error(exc, "add_label")


def archive_email(
    message_id: str,
    approved: bool = False,
    service=None,
) -> dict[str, Any]:
    """Archive an email by removing the INBOX label. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("archive_email requires explicit approval (approved=True).")
    if not message_id:
        raise ValueError("message_id is required")

    svc = service or _build_gmail_service()
    try:
        result = (
            svc.users()
            .messages()
            .modify(userId="me", id=message_id, body={"removeLabelIds": ["INBOX"]})
            .execute()
        )
        logger.info("Archived message id=%s", message_id)
        return result
    except HttpError as exc:
        _handle_http_error(exc, "archive_email")
