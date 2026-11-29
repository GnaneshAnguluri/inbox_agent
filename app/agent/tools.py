from typing import Any, Callable
from app import calendar_service, gmail


READ_ONLY_TOOLS = {
    "search_emails",
    "get_email",
    "get_events",
    "check_availability",
}

WRITE_TOOLS = {
    "create_draft",
    "create_event",
    "update_event",
    "send_email",
    "archive_email",
    "create_follow_up_task",
    "ask_user_clarification",
}

DISABLED_TOOLS = {
    "delete_event",
    "delete_calendar_event",
}

ALLOWED_TOOLS = READ_ONLY_TOOLS | WRITE_TOOLS


class ToolPermissionError(PermissionError):
    """Raised when attempting to execute a disallowed or write-gated tool."""


class ToolRegistry:
    """Controlled tool registry exposed to the agent."""

    def __init__(
        self,
        gmail_service=None,
        calendar_svc=None,
        allow_writes: bool = False,
    ) -> None:
        self.gmail_service = gmail_service
        self.calendar_svc = calendar_svc
        self.allow_writes = allow_writes
        self._handlers: dict[str, Callable[..., Any]] = {
            "search_emails": lambda **kw: gmail.search_emails(service=self.gmail_service, **kw),
            "get_email": lambda **kw: gmail.get_email(service=self.gmail_service, **kw),
            "get_events": lambda **kw: calendar_service.get_events(service=self.calendar_svc, **kw),
            "check_availability": lambda **kw: calendar_service.check_availability(
                service=self.calendar_svc, **kw
            ),
            "create_draft": lambda **kw: gmail.create_draft(service=self.gmail_service, **kw),
            "create_event": lambda **kw: calendar_service.create_event(
                service=self.calendar_svc, **kw
            ),
            "update_event": lambda **kw: calendar_service.update_event(
                service=self.calendar_svc, **kw
            ),
            "send_email": lambda **kw: gmail.send_email(service=self.gmail_service, **kw),
            "archive_email": lambda **kw: gmail.archive_email(service=self.gmail_service, **kw),
        }

    def execute(self, tool_name: str, **kwargs: Any) -> Any:
        if tool_name in DISABLED_TOOLS or tool_name not in ALLOWED_TOOLS:
            raise ToolPermissionError(f"Tool '{tool_name}' is not permitted.")
        if tool_name in WRITE_TOOLS and not self.allow_writes:
            raise ToolPermissionError(
                f"Write tool '{tool_name}' is disabled for automatic execution."
            )
        if tool_name not in self._handlers:
            raise ToolPermissionError(f"No direct handler for '{tool_name}'.")
        return self._handlers[tool_name](**kwargs)
