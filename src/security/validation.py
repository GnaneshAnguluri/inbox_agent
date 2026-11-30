import re
from pydantic import BaseModel, Field, field_validator


EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class IncomingMessage(BaseModel):
    """Validated incoming message payload."""

    source: str = Field(default="gmail", min_length=1, max_length=50)
    sender: str = Field(..., min_length=3, max_length=254)
    subject: str = Field(..., min_length=1, max_length=300)
    body: str = Field(..., min_length=1, max_length=10000)

    @field_validator("sender")
    @classmethod
    def validate_sender(cls, value: str) -> str:
        if not EMAIL_REGEX.match(value.strip()):
            raise ValueError("Invalid sender email address")
        return value.strip()


def sanitize_text(text: str) -> str:
    """Strip control characters and normalize whitespace."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return cleaned.strip()
