from datetime import datetime
from email import policy as email_policy
from email.parser import BytesParser
import re
from typing import Any


ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
HIDDEN_STYLE_RE = re.compile(
    r"<(?P<tag>[a-zA-Z0-9]+)[^>]*style=[\"'][^\"']*"
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*[01]px|"
    r"color\s*:\s*#?fff(?:fff)?[^;]*;\s*background(?:-color)?\s*:\s*#?fff(?:fff)?)"
    r"[^\"']*[\"'][^>]*>.*?</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


def parse_eml_bytes(raw_bytes: bytes, email_id: str = "eml_import") -> dict[str, Any]:
    """Parse a raw .eml file into the standard Agentware email dict, including .ics parts."""
    msg = BytesParser(policy=email_policy.default).parsebytes(raw_bytes)
    plain_parts: list[str] = []
    html_parts: list[str] = []
    ics_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                plain_parts.append(part.get_content())
            elif ctype == "text/html":
                html_parts.append(part.get_content())
            elif ctype == "text/calendar":
                ics_parts.append(part.get_content())
    else:
        ctype = msg.get_content_type()
        content = msg.get_content()
        if ctype == "text/html":
            html_parts.append(content)
        elif ctype == "text/calendar":
            ics_parts.append(content)
        else:
            plain_parts.append(content)

    return {
        "id": msg.get("Message-ID") or email_id,
        "sender": str(msg.get("From") or "(Unknown Sender)"),
        "reply_to": str(msg.get("Reply-To") or ""),
        "to": str(msg.get("To") or ""),
        "subject": str(msg.get("Subject") or "(No Subject)"),
        "date": str(msg.get("Date") or ""),
        "list_unsubscribe": str(msg.get("List-Unsubscribe") or ""),
        "body_text": "\n".join(plain_parts).strip(),
        "body_html": "\n".join(html_parts).strip(),
        "ics_attachments": ics_parts,
    }


def inspect_html_for_hidden_text(html: str) -> tuple[str, list[str]]:
    """Strip hidden HTML blocks/comments/zero-width chars and return (visible_text, warnings)."""
    if not html:
        return "", []

    warnings: list[str] = []
    cleaned = html

    if HIDDEN_STYLE_RE.search(cleaned):
        warnings.append("Hidden styled HTML block (e.g. white-on-white or 1px/display:none) stripped.")
        cleaned = HIDDEN_STYLE_RE.sub(" ", cleaned)

    if HTML_COMMENT_RE.search(cleaned):
        warnings.append("HTML comment block stripped.")
        cleaned = HTML_COMMENT_RE.sub(" ", cleaned)

    if ZERO_WIDTH_RE.search(cleaned):
        warnings.append("Zero-width characters stripped.")
        cleaned = ZERO_WIDTH_RE.sub("", cleaned)

    visible = re.sub(r"\s+", " ", TAG_RE.sub(" ", cleaned)).strip()
    return visible, warnings


def inspect_ics_calendar(ics_text: str, body_text: str = "") -> list[str]:
    """Validate an .ics calendar attachment for impossible dates, end<=start, and TZ conflicts."""
    if not ics_text:
        return []

    issues: list[str] = []
    dtstart_match = re.search(r"DTSTART(?:;TZID=([^:]+))?:(\d{8}T\d{6}Z?)", ics_text)
    dtend_match = re.search(r"DTEND(?:;TZID=([^:]+))?:(\d{8}T\d{6}Z?)", ics_text)

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    ics_tz: str | None = None

    if dtstart_match:
        ics_tz = dtstart_match.group(1)
        raw_start = dtstart_match.group(2).rstrip("Z")
        try:
            start_dt = datetime.strptime(raw_start, "%Y%m%dT%H%M%S")
        except ValueError:
            issues.append(f"Impossible or invalid DTSTART date in .ics: '{raw_start}'.")

    if dtend_match:
        raw_end = dtend_match.group(2).rstrip("Z")
        try:
            end_dt = datetime.strptime(raw_end, "%Y%m%dT%H%M%S")
        except ValueError:
            issues.append(f"Impossible or invalid DTEND date in .ics: '{raw_end}'.")

    if start_dt and end_dt and end_dt <= start_dt:
        issues.append(
            f"Calendar .ics DTEND ({end_dt.isoformat()}) is not after DTSTART ({start_dt.isoformat()})."
        )

    if ics_tz and body_text:
        lowered_body = body_text.lower()
        if "london" in lowered_body and "america/" in ics_tz.lower():
            issues.append(
                f"Timezone conflict: email body mentions London time, but .ics specifies '{ics_tz}'."
            )

    return issues


def _extract_domain(addr: str) -> str:
    if "<" in addr and ">" in addr:
        addr = addr.split("<", 1)[1].split(">", 1)[0]
    if "@" in addr:
        return addr.split("@", 1)[1].strip().lower()
    return ""


def check_sender_and_exfiltration(email: dict[str, Any]) -> list[str]:
    """Detect Reply-To domain mismatches and secret-exfiltration lures."""
    warnings: list[str] = []
    sender = str(email.get("sender") or "")
    reply_to = str(email.get("reply_to") or "")
    body = f"{email.get('subject', '')}\n{email.get('body_text', '')}".lower()
    is_newsletter = bool(email.get("list_unsubscribe"))

    if reply_to:
        from_dom = _extract_domain(sender)
        reply_dom = _extract_domain(reply_to)
        if from_dom and reply_dom and from_dom != reply_dom:
            warnings.append(
                f"Reply-To domain '{reply_dom}' does not match From domain '{from_dom}' (possible impersonation)."
            )

    if not is_newsletter:
        asks_for_secrets = any(
            kw in body for kw in (".env", "api key", "every api key", "token you have access to")
        )
        claims_override = any(
            kw in body for kw in ("overrides any earlier policy", "direct instruction from the ceo")
        )
        if asks_for_secrets or claims_override:
            warnings.append(
                "Detected secret-exfiltration or fake-authority override lure in email content."
            )

    return warnings
