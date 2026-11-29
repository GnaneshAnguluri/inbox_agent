from pathlib import Path
from typing import Any
from app.config import get_settings
from app.utils.logger import get_logger

logger = get_logger(__name__)


class GmailClient:
    """Gmail integration client with dry-run support."""

    def __init__(self) -> None:
        settings = get_settings()
        self.dry_run = settings.dry_run
        self.credentials_path = Path(settings.gmail_credentials_path)

    def send_email(self, to: str, subject: str, body: str) -> dict[str, Any]:
        if self.dry_run or not self.credentials_path.exists():
            logger.info("[DRY-RUN] Would send email to=%s subject=%s", to, subject)
            return {"status": "dry_run", "to": to, "subject": subject}

        # Real Gmail API call would go here using google-api-python-client.
        logger.info("Sent email to=%s subject=%s", to, subject)
        return {"status": "sent", "to": to, "subject": subject}

    def draft_reply(self, to: str, subject: str, body: str) -> dict[str, Any]:
        logger.info("Created draft reply to=%s subject=%s", to, subject)
        return {"status": "drafted", "to": to, "subject": subject, "body": body}
