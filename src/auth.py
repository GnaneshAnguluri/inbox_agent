from pathlib import Path
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from src.config import GOOGLE_SCOPES, get_settings
from src.utils.logger import get_logger

logger = get_logger(__name__)


class AuthenticationError(RuntimeError):
    """Raised when Google OAuth authentication cannot be completed."""


def get_credentials(
    credentials_path: str | Path | None = None,
    token_path: str | Path | None = None,
    scopes: list[str] | None = None,
) -> Credentials:
    """Authenticate with Google OAuth 2.0 and return valid Credentials.

    Reuses and refreshes cached tokens when possible, and falls back to
    browser-based InstalledAppFlow if no valid token is available.
    Never logs or prints tokens or client secrets.
    """
    settings = get_settings()
    creds_file = Path(credentials_path or settings.google_credentials_path)
    token_file = Path(token_path or settings.google_token_path)
    requested_scopes = scopes or GOOGLE_SCOPES

    creds: Credentials | None = None

    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), requested_scopes)
        except Exception as exc:
            logger.warning("Existing token file is unreadable; re-authenticating (%s)", type(exc).__name__)
            creds = None

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(token_file, creds)
            logger.info("Refreshed Google OAuth access token.")
            return creds
        except RefreshError:
            logger.warning("OAuth token refresh failed (revoked or expired); starting new browser flow.")
            if token_file.exists():
                token_file.unlink(missing_ok=True)
            creds = None

    if not creds_file.exists():
        raise AuthenticationError(
            f"OAuth credentials file not found at '{creds_file}'. "
            "Download your Desktop app OAuth client JSON from Google Cloud Console "
            "and place it at that path."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), requested_scopes)
    creds = flow.run_local_server(port=0)
    _save_token(token_file, creds)
    logger.info("Completed Google OAuth authentication and saved token.")
    return creds


def _save_token(token_file: Path, creds: Credentials) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")
