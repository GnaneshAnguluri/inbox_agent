import re
from app.config import get_settings
from app.security.policy import PolicyViolationError


URL_RE = re.compile(r"https?://[^\s>\"']+", re.IGNORECASE)
CRED_RE = re.compile(
    r"(AIza[0-9A-Za-z\-_]{20,}|sk-[A-Za-z0-9]{16,}|GOCSPX-[0-9A-Za-z\-_]{10,}|bearer\s+[\w\-.]{16,})",
    re.IGNORECASE,
)


def check_outbound(
    subject: str,
    body: str,
    thread_urls: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Block outbound text containing secrets, credential patterns, or unknown URLs."""
    text = f"{subject}\n{body}"
    secret = get_settings().gemini_api_key
    if secret and secret in text:
        raise PolicyViolationError("Egress blocked: outbound text contains a configured secret.")
    if CRED_RE.search(text):
        raise PolicyViolationError("Egress blocked: outbound text looks like a credential.")
    for url in URL_RE.findall(text):
        if url not in thread_urls:
            raise PolicyViolationError(f"Egress blocked: URL not from this thread: {url}")
