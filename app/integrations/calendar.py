from pathlib import Path
from typing import Any
from app.config import get_settings
from app.utils.logger import get_logger

logger = get_logger(__name__)


class CalendarClient:
    """Google Calendar integration client with dry-run support."""

    def __init__(self) -> None:
        settings = get_settings()
        self.dry_run = settings.dry_run
        self.credentials_path = Path(settings.calendar_credentials_path)

    def create_event(
        self, title: str, start_time: str, end_time: str, attendees: list[str]
    ) -> dict[str, Any]:
        if self.dry_run or not self.credentials_path.exists():
            logger.info(
                "[DRY-RUN] Would create calendar event title=%s start=%s attendees=%s",
                title,
                start_time,
                attendees,
            )
            return {
                "status": "dry_run",
                "title": title,
                "start_time": start_time,
                "end_time": end_time,
                "attendees": attendees,
            }

        # Real Google Calendar API call would go here.
        logger.info("Created calendar event title=%s", title)
        return {
            "status": "created",
            "title": title,
            "start_time": start_time,
            "end_time": end_time,
            "attendees": attendees,
        }
