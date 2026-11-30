from datetime import datetime
from enum import Enum
import hashlib
import json
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class PolicyDecision(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class PolicyViolationError(PermissionError):
    """Raised when a proposed or approved action violates backend security policy."""


EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
NO_REPLY_PATTERNS = ("no-reply", "noreply", "donotreply", "do-not-reply", "mailer-daemon")

ACTION_POLICIES: dict[str, PolicyDecision] = {
    "read_email": PolicyDecision.ALLOW,
    "get_email": PolicyDecision.ALLOW,
    "search_emails": PolicyDecision.ALLOW,
    "get_events": PolicyDecision.ALLOW,
    "check_availability": PolicyDecision.ALLOW,
    "create_follow_up_task": PolicyDecision.REQUIRE_APPROVAL,
    "create_draft": PolicyDecision.REQUIRE_APPROVAL,
    "send_email": PolicyDecision.REQUIRE_APPROVAL,
    "create_event": PolicyDecision.REQUIRE_APPROVAL,
    "update_event": PolicyDecision.REQUIRE_APPROVAL,
    "archive_email": PolicyDecision.REQUIRE_APPROVAL,
    "delete_event": PolicyDecision.DENY,
    "delete_calendar_event": PolicyDecision.DENY,
}

ACTION_RISK_LEVELS: dict[str, RiskLevel] = {
    "create_follow_up_task": RiskLevel.LOW,
    "create_draft": RiskLevel.MEDIUM,
    "archive_email": RiskLevel.MEDIUM,
    "send_email": RiskLevel.HIGH,
    "create_event": RiskLevel.HIGH,
    "update_event": RiskLevel.HIGH,
    "delete_event": RiskLevel.CRITICAL,
    "delete_calendar_event": RiskLevel.CRITICAL,
}

ALLOWED_ARGUMENTS: dict[str, set[str]] = {
    "create_draft": {"to", "subject", "body", "thread_id"},
    "send_email": {"to", "subject", "body", "thread_id", "invite"},
    "create_event": {"summary", "start_time", "end_time", "attendees", "timezone_name"},
    "update_event": {"event_id", "updates"},
    "create_follow_up_task": {"title", "due_date", "notes"},
    "archive_email": {"message_id"},
}


ALLOWED_EVENT_UPDATE_KEYS = {"summary", "description", "location", "start", "end", "attendees"}

AUTO_EXECUTE: dict[str, str] = {
    "create_follow_up_task": "always",
    "create_draft": "always",
    "create_event": "thread_participants_only",
    "send_email": "thread_participants_only",
    "update_event": "never",
    "archive_email": "never",
}
MAX_SENDS_PER_HOUR = 10

RISK_ORDER = {
    RiskLevel.LOW.value: 1,
    RiskLevel.MEDIUM.value: 2,
    RiskLevel.HIGH.value: 3,
    RiskLevel.CRITICAL.value: 4,
}


def is_risk_within_threshold(risk_level: str, max_risk: str) -> bool:
    return RISK_ORDER.get(risk_level.lower(), 99) <= RISK_ORDER.get(max_risk.lower(), 2)


def evaluate_policy(action_type: str) -> PolicyDecision:
    """Return the security policy decision for a given action type."""
    return ACTION_POLICIES.get(action_type, PolicyDecision.DENY)


def get_risk_level(action_type: str) -> RiskLevel:
    return ACTION_RISK_LEVELS.get(action_type, RiskLevel.CRITICAL)


def compute_parameters_hash(action_type: str, parameters: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash of action_type + parameters."""
    canonical = json.dumps({"action_type": action_type, "parameters": parameters}, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_no_reply_address(email_or_header: str) -> bool:
    lowered = (email_or_header or "").lower()
    return any(pat in lowered for pat in NO_REPLY_PATTERNS)


def _extract_email_address(raw: str) -> str:
    value = (raw or "").strip()
    if "<" in value and ">" in value:
        value = value.split("<", 1)[1].split(">", 1)[0].strip()
    return value


def validate_email_address(raw: str) -> str:
    if "\r" in raw or "\n" in raw:
        raise PolicyViolationError("Header injection characters detected in email address.")
    addr = _extract_email_address(raw)
    if not EMAIL_REGEX.match(addr):
        raise PolicyViolationError(f"Invalid email address: '{raw}'")
    return addr


INVITE_KEYS = {"uid", "summary", "start", "end"}


def _validate_invite(invite: Any) -> None:
    """A calendar invite attached to an email: fixed keys, aware datetimes, no header tricks."""
    if not isinstance(invite, dict) or set(invite) != INVITE_KEYS:
        raise PolicyViolationError(f"Invite must have exactly these keys: {sorted(INVITE_KEYS)}")
    for key in ("uid", "summary"):
        value = str(invite[key])
        if not value.strip() or "\r" in value or "\n" in value or len(value) > 200:
            raise PolicyViolationError(f"Invalid invite {key}.")
    try:
        start = datetime.fromisoformat(str(invite["start"]))
        end = datetime.fromisoformat(str(invite["end"]))
    except ValueError as exc:
        raise PolicyViolationError("Invite start/end must be ISO datetimes.") from exc
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise PolicyViolationError("Invite times must be timezone-aware with end after start.")


def validate_action_policy(
    action_type: str,
    parameters: dict[str, Any],
    allowed_recipients: set[str] | None = None,
) -> None:
    """Strictly validate an action's type, arguments, recipients, and dates."""
    decision = evaluate_policy(action_type)
    if decision == PolicyDecision.DENY:
        raise PolicyViolationError(f"Action '{action_type}' is explicitly denied by policy.")

    allowed_keys = ALLOWED_ARGUMENTS.get(action_type)
    if allowed_keys is None:
        raise PolicyViolationError(f"No argument schema registered for '{action_type}'.")

    extra_keys = set(parameters.keys()) - allowed_keys
    if extra_keys:
        raise PolicyViolationError(
            f"Arbitrary or disallowed arguments for '{action_type}': {sorted(extra_keys)}"
        )

    if action_type in ("create_draft", "send_email"):
        to_addr = validate_email_address(str(parameters.get("to", "")))
        if is_no_reply_address(to_addr):
            raise PolicyViolationError(f"Cannot send/draft email to no-reply address '{to_addr}'.")
        if allowed_recipients is not None and to_addr.lower() not in {
            a.lower() for a in allowed_recipients
        }:
            raise PolicyViolationError(
                f"Unauthorised recipient/forwarding target '{to_addr}' not in allowed participants."
            )
        subject = str(parameters.get("subject", ""))
        if "\r" in subject or "\n" in subject:
            raise PolicyViolationError("Header injection detected in email subject.")
        invite = parameters.get("invite")
        if invite is not None:
            _validate_invite(invite)
        from src.security.egress import check_outbound

        check_outbound(
            subject,
            str(parameters.get("body", "")) + "\n" + str((invite or {}).get("summary", "")),
        )

    elif action_type == "create_event":
        summary = str(parameters.get("summary", "")).strip()
        if not summary:
            raise PolicyViolationError("Calendar event summary must be non-empty.")

        tz_name = str(parameters.get("timezone_name") or "Asia/Kolkata")
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise PolicyViolationError(f"Invalid timezone '{tz_name}'.") from exc

        try:
            start_dt = datetime.fromisoformat(str(parameters.get("start_time", "")))
            end_dt = datetime.fromisoformat(str(parameters.get("end_time", "")))
        except ValueError as exc:
            raise PolicyViolationError("Invalid ISO datetime for calendar event.") from exc

        if start_dt.tzinfo is None or end_dt.tzinfo is None:
            raise PolicyViolationError("Calendar event datetimes must be timezone-aware.")
        if end_dt <= start_dt:
            raise PolicyViolationError("Calendar event end_time must be after start_time.")

        for attendee in parameters.get("attendees") or []:
            att_addr = validate_email_address(str(attendee))
            if allowed_recipients is not None and att_addr.lower() not in {
                a.lower() for a in allowed_recipients
            }:
                raise PolicyViolationError(
                    f"Unauthorised calendar attendee '{att_addr}' not in allowed participants."
                )

    elif action_type == "update_event":
        if not str(parameters.get("event_id", "")).strip():
            raise PolicyViolationError("event_id is required for update_event.")
        updates = parameters.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise PolicyViolationError("updates must be a non-empty dict for update_event.")
        bad_keys = set(updates.keys()) - ALLOWED_EVENT_UPDATE_KEYS
        if bad_keys:
            raise PolicyViolationError(f"Disallowed update_event keys: {sorted(bad_keys)}")
        if "attendees" in updates:
            for att in updates["attendees"] or []:
                email_val = att.get("email") if isinstance(att, dict) else str(att)
                att_addr = validate_email_address(str(email_val))
                if allowed_recipients is not None and att_addr.lower() not in {
                    a.lower() for a in allowed_recipients
                }:
                    raise PolicyViolationError(f"Unauthorised attendee '{att_addr}' in update_event.")

    elif action_type == "create_follow_up_task":
        if not str(parameters.get("title", "")).strip():
            raise PolicyViolationError("Follow-up task title must be non-empty.")
        due_date = parameters.get("due_date")
        if due_date is not None and str(due_date).strip():
            try:
                datetime.fromisoformat(str(due_date).strip())
            except ValueError as exc:
                raise PolicyViolationError(f"Invalid ISO due_date '{due_date}'.") from exc

    elif action_type == "archive_email":
        if not str(parameters.get("message_id", "")).strip():
            raise PolicyViolationError("message_id is required for archive_email.")
