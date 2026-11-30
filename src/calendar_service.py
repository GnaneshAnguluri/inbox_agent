from datetime import datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from src.auth import get_credentials
from src.config import get_settings
from src.utils.logger import get_logger

logger = get_logger(__name__)


class CalendarServiceError(RuntimeError):
    """Raised when a Google Calendar API operation fails."""


@lru_cache(maxsize=32)
def get_zoneinfo(timezone_name: str) -> ZoneInfo:
    return ZoneInfo(timezone_name)


def _build_calendar_service(credentials=None):
    creds = credentials or get_credentials()
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _ensure_timezone_aware(dt: datetime, timezone_name: str | None = None) -> datetime:
    tz_name = timezone_name or get_settings().timezone
    tz = get_zoneinfo(tz_name)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _handle_http_error(exc: HttpError, action: str) -> None:
    status = getattr(exc.resp, "status", None)
    if status == 429:
        logger.warning("Calendar API rate limit hit during %s", action)
        raise CalendarServiceError(f"Calendar API rate limit exceeded during {action}.") from exc
    logger.error("Calendar API error (%s) during %s", status, action)
    raise CalendarServiceError(f"Calendar API error ({status}) during {action}.") from exc


def get_events(
    max_results: int = 10,
    timezone_name: str | None = None,
    service=None,
) -> list[dict[str, Any]]:
    """Retrieve upcoming events from the primary calendar."""
    if max_results < 1 or max_results > 100:
        raise ValueError("max_results must be between 1 and 100")

    tz_name = timezone_name or get_settings().timezone
    now_iso = datetime.now(ZoneInfo(tz_name)).isoformat()

    svc = service or _build_calendar_service()
    try:
        resp = (
            svc.events()
            .list(
                calendarId="primary",
                timeMin=now_iso,
                maxResults=max_results,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
    except HttpError as exc:
        _handle_http_error(exc, "get_events")

    events = []
    for item in resp.get("items", []):
        start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date", "")
        end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date", "")
        events.append(
            {
                "id": item.get("id", ""),
                "summary": item.get("summary") or "(No Title)",
                "start": start,
                "end": end,
                "attendees": [a.get("email") for a in item.get("attendees", []) if a.get("email")],
            }
        )
    return events


def check_availability(
    start_time: datetime,
    end_time: datetime,
    timezone_name: str | None = None,
    service=None,
) -> dict[str, Any]:
    """Check busy periods between start_time and end_time using events.list.

    Uses events.list instead of freebusy.query so it works with the
    `calendar.events` OAuth scope without requiring broader calendar scopes.
    """
    start_aware = _ensure_timezone_aware(start_time, timezone_name)
    end_aware = _ensure_timezone_aware(end_time, timezone_name)
    if end_aware <= start_aware:
        raise ValueError("end_time must be after start_time")

    tz_name = timezone_name or get_settings().timezone
    svc = service or _build_calendar_service()
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {
                "calendarId": "primary",
                "timeMin": start_aware.isoformat(),
                "timeMax": end_aware.isoformat(),
                "singleEvents": True,
                "orderBy": "startTime",
            }
            if page_token:
                kwargs["pageToken"] = page_token
            resp = svc.events().list(**kwargs).execute(num_retries=3)
            items.extend(resp.get("items", []))
            page_token = resp.get("nextPageToken")
            if not page_token or not isinstance(page_token, str):
                break
    except HttpError as exc:
        _handle_http_error(exc, "check_availability")

    busy_periods = []
    for item in items:
        if item.get("status") == "cancelled" or item.get("transparency") == "transparent":
            continue
        ev_start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date", "")
        ev_end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date", "")
        busy_periods.append(
            {
                "id": item.get("id", ""),
                "summary": item.get("summary") or "(Busy)",
                "start": ev_start,
                "end": ev_end,
            }
        )

    return {
        "timezone": tz_name,
        "start_time": start_aware.isoformat(),
        "end_time": end_aware.isoformat(),
        "is_available": len(busy_periods) == 0,
        "busy": busy_periods,
    }


def create_event(
    summary: str,
    start_time: datetime,
    end_time: datetime,
    attendees: list[str] | None = None,
    timezone_name: str | None = None,
    approved: bool = False,
    service=None,
) -> dict[str, Any]:
    """Create a calendar event. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("create_event requires explicit approval (approved=True).")
    if not summary or not summary.strip():
        raise ValueError("summary must be a non-empty string")

    start_aware = _ensure_timezone_aware(start_time, timezone_name)
    end_aware = _ensure_timezone_aware(end_time, timezone_name)
    if end_aware <= start_aware:
        raise ValueError("end_time must be after start_time")

    tz_name = timezone_name or get_settings().timezone
    event_body: dict[str, Any] = {
        "summary": summary.strip(),
        "start": {"dateTime": start_aware.isoformat(), "timeZone": tz_name},
        "end": {"dateTime": end_aware.isoformat(), "timeZone": tz_name},
    }
    if attendees:
        event_body["attendees"] = [{"email": email} for email in attendees]

    svc = service or _build_calendar_service()
    try:
        created = svc.events().insert(calendarId="primary", body=event_body).execute()
        logger.info("Created calendar event id=%s", created.get("id"))
        return created
    except HttpError as exc:
        _handle_http_error(exc, "create_event")


def update_event(
    event_id: str,
    updates: dict[str, Any],
    approved: bool = False,
    service=None,
) -> dict[str, Any]:
    """Update an existing calendar event. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("update_event requires explicit approval (approved=True).")
    if not event_id or not updates:
        raise ValueError("event_id and updates are required")

    svc = service or _build_calendar_service()
    try:
        updated = (
            svc.events()
            .patch(calendarId="primary", eventId=event_id, body=updates)
            .execute()
        )
        logger.info("Updated calendar event id=%s", event_id)
        return updated
    except HttpError as exc:
        _handle_http_error(exc, "update_event")


def delete_event(
    event_id: str,
    approved: bool = False,
    service=None,
) -> dict[str, str]:
    """Delete a calendar event. Requires explicit approved=True."""
    if not approved:
        raise PermissionError("delete_event requires explicit approval (approved=True).")
    if not event_id:
        raise ValueError("event_id is required")

    svc = service or _build_calendar_service()
    try:
        svc.events().delete(calendarId="primary", eventId=event_id).execute()
        logger.info("Deleted calendar event id=%s", event_id)
        return {"status": "deleted", "event_id": event_id}
    except HttpError as exc:
        _handle_http_error(exc, "delete_event")
