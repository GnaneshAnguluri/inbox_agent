from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo
import pytest

from app.calendar_service import (
    check_availability,
    create_event,
    delete_event,
    get_events,
    update_event,
)


def _mock_calendar_service():
    svc = MagicMock()
    svc.events().list().execute.return_value = {
        "items": [
            {
                "id": "evt_1",
                "summary": "Team Standup",
                "start": {"dateTime": "2026-11-28T10:00:00+05:30"},
                "end": {"dateTime": "2026-11-28T10:30:00+05:30"},
                "attendees": [{"email": "alice@example.com"}],
            }
        ]
    }
    svc.freebusy().query().execute.return_value = {
        "calendars": {"primary": {"busy": []}}
    }
    return svc


def test_get_events_mocked():
    svc = _mock_calendar_service()
    events = get_events(max_results=5, service=svc)
    assert len(events) == 1
    assert events[0]["summary"] == "Team Standup"
    assert events[0]["attendees"] == ["alice@example.com"]


def test_check_availability_mocked():
    svc = MagicMock()
    svc.events().list().execute.return_value = {"items": []}
    tz = ZoneInfo("Asia/Kolkata")
    start = datetime(2026, 11, 28, 11, 0, tzinfo=tz)
    end = start + timedelta(hours=1)
    result = check_availability(start, end, service=svc)
    assert result["timezone"] == "Asia/Kolkata"
    assert result["is_available"] is True
    assert result["busy"] == []


def test_check_availability_invalid_range():
    svc = _mock_calendar_service()
    start = datetime(2026, 11, 28, 12, 0)
    end = datetime(2026, 11, 28, 11, 0)
    with pytest.raises(ValueError):
        check_availability(start, end, service=svc)


def test_calendar_mutations_require_approval():
    svc = _mock_calendar_service()
    start = datetime(2026, 11, 28, 11, 0)
    end = start + timedelta(hours=1)

    with pytest.raises(PermissionError):
        create_event("Sync", start, end, service=svc)
    with pytest.raises(PermissionError):
        update_event("evt_1", {"summary": "Updated"}, service=svc)
    with pytest.raises(PermissionError):
        delete_event("evt_1", service=svc)
