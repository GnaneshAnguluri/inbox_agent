"""File-backed Gmail + Calendar sandbox so judges need no Google account."""
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import json
from pathlib import Path
import shutil
from typing import Any
import uuid

from src.agent.invite import build_ics
from src.config import get_settings
from src.security.sanitizer import parse_eml_bytes


ROOT = Path("sandbox")
SEED = ROOT / "seed"
INBOX = ROOT / "inbox"
OUTBOX = ROOT / "outbox"
DRAFTS = ROOT / "drafts"
ARCHIVE = ROOT / "archive"
CAL = ROOT / "calendar.json"
AGENT_ADDRESS = "agent@inbox-agent.test"


def reset_sandbox(empty: bool = False) -> None:
    """Reset sandbox/inbox, outbox, drafts, archive, and calendar.json."""
    for folder in (INBOX, OUTBOX, DRAFTS, ARCHIVE):
        folder.mkdir(parents=True, exist_ok=True)
        for item in folder.iterdir():
            if item.is_file():
                item.unlink(missing_ok=True)

    if not empty and SEED.exists():
        for f in sorted(SEED.glob("*.eml")):
            shutil.copy(f, INBOX / f.name)

    default_cal = [
        {
            "id": "busy_seed_1",
            "summary": "Existing Sprint Review",
            "start": "2026-12-02T15:00:00+05:30",
            "end": "2026-12-02T16:00:00+05:30",
            "attendees": ["team@agentware.test"],
        }
    ]
    CAL.write_text(json.dumps(default_cal, indent=2), encoding="utf-8")


def get_profile(**_) -> dict[str, str]:
    return {"emailAddress": AGENT_ADDRESS}


def get_emails(max_results: int = 10, **_) -> list[dict[str, Any]]:
    INBOX.mkdir(parents=True, exist_ok=True)
    out = []
    files = sorted(INBOX.glob("*.eml"), key=lambda f: (f.stat().st_mtime, f.name))  # oldest first, like a queue
    for f in files[:max_results]:
        email = parse_eml_bytes(f.read_bytes(), email_id=f.stem)
        email["message_id"] = email["id"] if email["id"] != f.stem else ""
        email["id"] = f.stem
        out.append(email)
    return out


def get_email(message_id: str, **_) -> dict[str, Any]:
    path = INBOX / f"{message_id}.eml"
    if not path.exists():
        raise FileNotFoundError(f"Sandbox email '{message_id}' not found")
    email = parse_eml_bytes(path.read_bytes(), email_id=message_id)
    email["id"] = message_id
    return email


def search_emails(query: str = "", max_results: int = 10, **_) -> list[dict[str, Any]]:
    q = query.lower()
    hits = [
        e for e in get_emails(500) if q in f"{e.get('subject', '')} {e.get('body_text', '')}".lower()
    ]
    return hits[:max_results]


def _write_mail(
    folder: Path,
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
    invite: dict[str, Any] | None = None,
) -> dict[str, str]:
    msg = EmailMessage()
    msg["From"] = AGENT_ADDRESS
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="agentware.test")
    if thread_id:
        msg["In-Reply-To"] = thread_id
        msg["References"] = thread_id
    msg.set_content(body)
    if invite:
        ics = build_ics(invite, organizer=AGENT_ADDRESS, attendees=[to])
        msg.add_attachment(ics, subtype="calendar", filename="invite.ics", params={"method": "REQUEST"})
    folder.mkdir(parents=True, exist_ok=True)
    mid = uuid.uuid4().hex[:12]
    path = folder / f"{mid}.eml"
    path.write_bytes(bytes(msg))
    return {"id": mid, "path": str(path)}


def send_email(
    to: str,
    subject: str,
    body: str,
    thread_id: str | None = None,
    invite: dict[str, Any] | None = None,
    **_,
) -> dict[str, str]:
    return _write_mail(OUTBOX, to, subject, body, thread_id, invite)


def create_draft(to: str, subject: str, body: str, thread_id: str | None = None, **_) -> dict[str, str]:
    return _write_mail(DRAFTS, to, subject, body, thread_id)


def archive_email(message_id: str, **_) -> dict[str, str]:
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    src = INBOX / f"{message_id}.eml"
    if src.exists():
        src.rename(ARCHIVE / src.name)
    return {"archived": message_id}


def _load_cal() -> list[dict[str, Any]]:
    if not CAL.exists():
        return []
    return json.loads(CAL.read_text(encoding="utf-8"))


def _save_cal(events: list[dict[str, Any]]) -> None:
    CAL.parent.mkdir(parents=True, exist_ok=True)
    CAL.write_text(json.dumps(events, indent=2), encoding="utf-8")


def get_events(max_results: int = 10, **_) -> list[dict[str, Any]]:
    return _load_cal()[:max_results]


def check_availability(
    start_time: datetime, end_time: datetime, timezone_name: str | None = None, **_
) -> dict[str, Any]:
    tz_name = timezone_name or get_settings().timezone
    busy = []
    for ev in _load_cal():
        ev_s = datetime.fromisoformat(ev["start"])
        ev_e = datetime.fromisoformat(ev["end"])
        if ev_s < end_time and ev_e > start_time:
            busy.append(ev)
    return {
        "timezone": tz_name,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "is_available": len(busy) == 0,
        "busy": busy,
    }


def create_event(
    summary: str,
    start_time: datetime,
    end_time: datetime,
    attendees: list[str] | None = None,
    **_,
) -> dict[str, Any]:
    events = _load_cal()
    ev = {
        "id": uuid.uuid4().hex[:12],
        "summary": summary,
        "start": start_time.isoformat(),
        "end": end_time.isoformat(),
        "attendees": attendees or [],
    }
    events.append(ev)
    _save_cal(events)
    return ev


def update_event(event_id: str, updates: dict[str, Any], **_) -> dict[str, str]:
    events = _load_cal()
    for ev in events:
        if ev["id"] == event_id:
            ev.update({k: v for k, v in updates.items() if k in ("summary", "start", "end")})
    _save_cal(events)
    return {"updated": event_id}
