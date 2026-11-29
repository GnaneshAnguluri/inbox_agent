"""Calendar invite (.ics, RFC 5545) and human-readable times for outbound mail.

The confirmation email used to say "A calendar invite is on its way" while nothing sent
one. Now the confirmation carries a real METHOD:REQUEST invite that Gmail, Outlook and
Apple Calendar all open with Accept / Decline buttons.
"""
from datetime import datetime, timezone
import hashlib
from zoneinfo import ZoneInfo

from app.config import get_settings


def human_slot(start: datetime, end: datetime, tz_name: str | None = None) -> str:
    """'Wed 02 Dec, 16:00-17:00 IST' in the owner's time zone; adds the end date past midnight."""
    zone = ZoneInfo(tz_name or get_settings().timezone)
    start, end = start.astimezone(zone), end.astimezone(zone)
    tz = start.strftime("%Z")
    if start.date() == end.date():
        return f"{start:%a %d %b}, {start:%H:%M}–{end:%H:%M} {tz}".strip()
    return f"{start:%a %d %b %H:%M} – {end:%a %d %b %H:%M} {tz}".strip()


def invite_uid(subject: str, start_iso: str) -> str:
    digest = hashlib.sha256(f"{subject}|{start_iso}".encode("utf-8")).hexdigest()[:24]
    return f"{digest}@agentware"


def _ics_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def build_ics(invite: dict, organizer: str, attendees: list[str]) -> str:
    """Build a METHOD:REQUEST calendar invite from the policy-validated invite dict."""
    start = datetime.fromisoformat(invite["start"])
    end = datetime.fromisoformat(invite["end"])
    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//Agentware//Inbox Agent//EN",
        "VERSION:2.0",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{invite['uid']}",
        f"DTSTAMP:{_ics_time(datetime.now(timezone.utc))}",
        f"DTSTART:{_ics_time(start)}",
        f"DTEND:{_ics_time(end)}",
        f"SUMMARY:{_ics_escape(invite['summary'])}",
        f"ORGANIZER:mailto:{organizer}",
        *[f"ATTENDEE;ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:{a}" for a in attendees],
        "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"
