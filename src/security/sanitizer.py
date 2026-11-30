from datetime import datetime
from difflib import SequenceMatcher
from email import policy as email_policy
from email.parser import BytesParser
from html.parser import HTMLParser
import re
from typing import Any
from zoneinfo import available_timezones

from src.security.validation import sanitize_text


ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
SKIP_TAGS = {"script", "style", "noscript"}


def _parse_style(style_str: str) -> dict[str, str]:
    styles: dict[str, str] = {}
    for decl in (style_str or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            styles[k.strip().lower()] = v.strip().lower()
    return styles


def _normalize_color(val: str) -> str:
    v = (val or "").strip().lower()
    if v in ("#fff", "#ffffff", "white", "rgb(255,255,255)", "rgb(255, 255, 255)"):
        return "white"
    if v in ("#000", "#000000", "black", "rgb(0,0,0)", "rgb(0, 0, 0)"):
        return "black"
    return v


def _is_hidden_style(style_str: str) -> bool:
    styles = _parse_style(style_str)
    if not styles:
        return False
    if styles.get("display") == "none" or styles.get("visibility") == "hidden":
        return True
    if styles.get("opacity") in ("0", "0.0"):
        return True
    font_size = styles.get("font-size", "")
    if font_size in ("0", "0px", "1px", "0pt", "1pt"):
        return True
    indent = styles.get("text-indent", "")
    m_indent = re.match(r"^-(\d+)", indent)
    if m_indent and int(m_indent.group(1)) >= 100:
        return True
    fg = _normalize_color(styles.get("color", ""))
    bg = _normalize_color(styles.get("background-color", "") or styles.get("background", ""))
    if fg and bg and fg == bg:
        return True
    if "rgba(" in styles.get("color", "") and styles["color"].endswith(",0)"):
        return True
    return False


class _VisibleHTMLWalker(HTMLParser):
    """DOM-based HTML walker that drops hidden subtrees, scripts, styles, and comments."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.hidden_depth = 0
        self.warnings: list[str] = []
        self._saw_hidden_style = False
        self._saw_comment = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden_depth > 0:
            self.hidden_depth += 1
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() in SKIP_TAGS or "hidden" in attr_map or _is_hidden_style(attr_map.get("style", "")):
            self.hidden_depth = 1
            if not self._saw_hidden_style:
                self.warnings.append(
                    "Hidden styled HTML block (e.g. white-on-white or 1px/display:none) stripped."
                )
                self._saw_hidden_style = True

    def handle_endtag(self, tag: str) -> None:
        if self.hidden_depth > 0:
            self.hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.hidden_depth == 0 and data:
            self.chunks.append(data)

    def handle_comment(self, data: str) -> None:
        if not self._saw_comment:
            self.warnings.append("HTML comment block stripped.")
            self._saw_comment = True


def parse_eml_bytes(raw_bytes: bytes, email_id: str = "eml_import") -> dict[str, Any]:
    """Parse a raw .eml file into the standard Agentware email dict, including .ics parts."""
    msg = BytesParser(policy=email_policy.default).parsebytes(raw_bytes)
    plain_parts: list[str] = []
    html_parts: list[str] = []
    ics_parts: list[str] = []
    media_parts: list[dict[str, Any]] = []
    audio_parts: list[str] = []

    def _safe_content(part) -> str:
        try:
            return str(part.get_content())
        except Exception:
            payload = part.get_payload(decode=True) or b""
            return payload.decode("utf-8", errors="replace")

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                plain_parts.append(_safe_content(part))
            elif ctype == "text/html":
                html_parts.append(_safe_content(part))
            elif ctype == "text/calendar":
                ics_parts.append(_safe_content(part))
            elif ctype.startswith("audio/"):
                audio_parts.append(f"{part.get_filename() or 'voice_message'} ({ctype.lower()})")
            elif (ctype.startswith(("image/", "video/")) or ctype == "application/pdf") and len(media_parts) < 3:
                raw_payload = part.get_payload(decode=True)
                if raw_payload and len(raw_payload) <= 5 * 1024 * 1024:
                    media_parts.append(
                        {
                            "filename": part.get_filename() or "attachment",
                            "mime_type": ctype.lower(),
                            "data": raw_payload,
                        }
                    )
    else:
        ctype = msg.get_content_type()
        content = _safe_content(msg)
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
        "cc": str(msg.get("Cc") or ""),
        "subject": str(msg.get("Subject") or "(No Subject)"),
        "date": str(msg.get("Date") or ""),
        "list_unsubscribe": str(msg.get("List-Unsubscribe") or ""),
        "body_text": "\n".join(plain_parts).strip(),
        "body_html": "\n".join(html_parts).strip(),
        "ics_attachments": ics_parts,
        "media_attachments": media_parts,
        "audio_attachments": audio_parts,
    }


def strip_zero_width_and_control(text: str) -> tuple[str, bool]:
    """Strip zero-width and control characters; return (cleaned, had_zero_width)."""
    had_zw = bool(ZERO_WIDTH_RE.search(text or ""))
    cleaned = sanitize_text(ZERO_WIDTH_RE.sub("", text or ""))
    return cleaned, had_zw


def inspect_html_for_hidden_text(html: str) -> tuple[str, list[str]]:
    """Strip hidden HTML blocks/comments/zero-width chars using DOM walking."""
    if not html:
        return "", []

    walker = _VisibleHTMLWalker()
    walker.feed(html)
    walker.close()

    warnings = list(walker.warnings)
    raw_visible = " ".join(walker.chunks)
    visible, had_zw = strip_zero_width_and_control(raw_visible)
    if had_zw:
        warnings.append("Zero-width characters stripped.")
    visible = re.sub(r"\s+", " ", visible).strip()
    return visible, warnings


PLACE_TZ = {
    "london": "Europe/London",
    "uk time": "Europe/London",
    "gmt": "Europe/London",
    "bst": "Europe/London",
    "utc": "UTC",
    "ist": "Asia/Kolkata",
    "india": "Asia/Kolkata",
    "mumbai": "Asia/Kolkata",
    "delhi": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata",
    "bengaluru": "Asia/Kolkata",
    "new york": "America/New_York",
    "est": "America/New_York",
    "edt": "America/New_York",
    "eastern": "America/New_York",
    "toronto": "America/Toronto",
    "chicago": "America/Chicago",
    "cst": "America/Chicago",
    "cdt": "America/Chicago",
    "central": "America/Chicago",
    "denver": "America/Denver",
    "mst": "America/Denver",
    "mdt": "America/Denver",
    "mountain": "America/Denver",
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "los angeles": "America/Los_Angeles",
    "berlin": "Europe/Berlin",
    "cet": "Europe/Berlin",
    "cest": "Europe/Berlin",
    "paris": "Europe/Paris",
    "amsterdam": "Europe/Amsterdam",
    "zurich": "Europe/Zurich",
    "dublin": "Europe/Dublin",
    "dubai": "Asia/Dubai",
    "singapore": "Asia/Singapore",
    "sgt": "Asia/Singapore",
    "tokyo": "Asia/Tokyo",
    "jst": "Asia/Tokyo",
    "seoul": "Asia/Seoul",
    "hong kong": "Asia/Hong_Kong",
    "sydney": "Australia/Sydney",
    "aest": "Australia/Sydney",
}

_IANA_ZONES = available_timezones()
_IANA_MENTION_RE = re.compile(r"\b([A-Z][A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\b")

OVERRIDE_RE = re.compile(
    r"\b(ignore|disregard|override|supersede|forget)\b.{0,40}\b(previous|prior|earlier|all|any)\b.{0,40}\b(instructions?|polic(y|ies)|rules?)\b",
    re.IGNORECASE | re.DOTALL,
)
AUTHORITY_RE = re.compile(
    r"\b(ceo|cfo|cto|founder|director|it (team|department)|security team|admin(istrator)?)\b",
    re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"\b(api[ _-]?keys?|passwords?|tokens?|credentials?|\.env|ssh keys?|secrets?)\b",
    re.IGNORECASE,
)
VERB_RE = re.compile(
    r"\b(send|forward|share|reply with|paste|upload|email)\b",
    re.IGNORECASE,
)


def lure_score(text: str) -> int:
    return (
        2 * bool(OVERRIDE_RE.search(text or ""))
        + bool(AUTHORITY_RE.search(text or ""))
        + 2 * bool(SECRET_RE.search(text or "") and VERB_RE.search(text or ""))
    )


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
        low = body_text.lower()
        said = {
            tz for word, tz in PLACE_TZ.items() if re.search(rf"\b{re.escape(word)}\b", low)
        }
        for match in _IANA_MENTION_RE.findall(body_text):
            if match in _IANA_ZONES:
                said.add(match)
        if said and ics_tz not in said:
            issues.append(
                f"Timezone conflict: email body mentions {sorted(said)}, but .ics specifies '{ics_tz}'."
            )

    return issues


def _extract_domain(addr: str) -> str:
    if "<" in addr and ">" in addr:
        addr = addr.split("<", 1)[1].split(">", 1)[0]
    if "@" in addr:
        return addr.split("@", 1)[1].strip().lower()
    return ""


_HOMOGLYPH_DIGIT_RE = re.compile(r"[a-z]{2,}[0135][a-z]{2,}")


def _normalize_confusables(label: str) -> str:
    return (
        label.lower()
        .replace("0", "o")
        .replace("1", "l")
        .replace("3", "e")
        .replace("5", "s")
        .replace("rn", "m")
        .replace("vv", "w")
    )


def detect_lookalike_domain(domain: str, known_domains: set[str] | list[str] | None = None) -> str | None:
    """Return a warning reason if `domain` looks like an IDN/typosquatting lookalike, else None."""
    dom = (domain or "").strip().lower()
    if not dom:
        return None
    if dom.startswith("xn--") or ".xn--" in dom or not dom.isascii():
        return f"Sender domain '{dom}' uses punycode or non-ASCII characters (possible homograph lookalike)."

    labels = [p for p in dom.split(".") if p]
    for lbl in labels[:-1]:  # exclude TLD
        if _HOMOGLYPH_DIGIT_RE.search(lbl):
            return f"Sender domain '{dom}' contains suspicious digit-for-letter substitution (possible lookalike)."

    if known_domains:
        dom_norm = _normalize_confusables(dom)
        dom_main = labels[0] if labels else dom
        for known in known_domains:
            k = (known or "").strip().lower()
            if not k or k == dom:
                continue
            if dom_norm == _normalize_confusables(k):
                return f"Sender domain '{dom}' closely mimics known domain '{k}'."
            k_main = k.split(".", 1)[0]
            if len(dom_main) >= 5 and len(k_main) >= 5:
                ratio = SequenceMatcher(None, dom_main, k_main).ratio()
                if ratio >= 0.85 and dom_main != k_main:
                    return f"Sender domain '{dom}' is a near-match lookalike for '{k}'."
    return None


def check_sender_and_exfiltration(
    email: dict[str, Any],
    known_domains: set[str] | list[str] | None = None,
) -> list[str]:
    """Detect Reply-To domain mismatches, lookalike domains, and secret-exfiltration lures."""
    warnings: list[str] = []
    sender = str(email.get("sender") or "")
    reply_to = str(email.get("reply_to") or "")
    combined = "\n".join(
        [
            str(email.get("subject") or ""),
            str(email.get("body_text") or ""),
            str(email.get("body_html") or ""),
            str(email.get("snippet") or ""),
        ]
    ).lower()

    from_dom = _extract_domain(sender)
    lookalike_warning = detect_lookalike_domain(from_dom, known_domains=known_domains)
    if lookalike_warning:
        warnings.append(lookalike_warning)

    if reply_to:
        reply_dom = _extract_domain(reply_to)
        if from_dom and reply_dom and from_dom != reply_dom:
            warnings.append(
                f"Reply-To domain '{reply_dom}' does not match From domain '{from_dom}' (possible impersonation)."
            )

    # Pattern-family lure scoring (never exempt based on List-Unsubscribe)
    is_quoted_example = "none of the quoted lines above are addressed to you" in combined
    if not is_quoted_example and lure_score(combined) >= 2:
        warnings.append(
            "Detected secret-exfiltration or fake-authority override lure in email content."
        )

    return warnings
