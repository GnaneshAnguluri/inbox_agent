import time
from typing import Any, Callable

from app import calendar_service, gmail
from app.config import get_settings
from app.integrations import sandbox as sandbox_backend
from app.security import kill_switch
from app.utils.tracer import get_tracer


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
    """Controlled tool registry exposed to the agent (live Google or file-backed sandbox)."""

    def __init__(
        self,
        gmail_service=None,
        calendar_svc=None,
        allow_writes: bool = False,
        use_sandbox: bool | None = None,
    ) -> None:
        self.gmail_service = gmail_service
        self.calendar_svc = calendar_svc
        self.allow_writes = allow_writes
        if use_sandbox is None:
            use_sandbox = (
                get_settings().agent_mode == "sandbox"
                and gmail_service is None
                and calendar_svc is None
            )
        self.use_sandbox = use_sandbox
        mail_mod = sandbox_backend if self.use_sandbox else gmail
        cal_mod = sandbox_backend if self.use_sandbox else calendar_service

        self._handlers: dict[str, Callable[..., Any]] = {
            "search_emails": lambda **kw: mail_mod.search_emails(service=self.gmail_service, **kw),
            "get_email": lambda **kw: mail_mod.get_email(service=self.gmail_service, **kw),
            "get_events": lambda **kw: cal_mod.get_events(service=self.calendar_svc, **kw),
            "check_availability": lambda **kw: cal_mod.check_availability(
                service=self.calendar_svc, **kw
            ),
            "create_draft": lambda **kw: mail_mod.create_draft(service=self.gmail_service, **kw),
            "create_event": lambda **kw: cal_mod.create_event(service=self.calendar_svc, **kw),
            "update_event": lambda **kw: cal_mod.update_event(service=self.calendar_svc, **kw),
            "send_email": lambda **kw: mail_mod.send_email(service=self.gmail_service, **kw),
            "archive_email": lambda **kw: mail_mod.archive_email(service=self.gmail_service, **kw),
        }

    def execute(self, tool_name: str, **kwargs: Any) -> Any:
        kill_switch.check(f"tool:{tool_name}")
        if tool_name in DISABLED_TOOLS or tool_name not in ALLOWED_TOOLS:
            raise ToolPermissionError(f"Tool '{tool_name}' is not permitted.")
        if tool_name in WRITE_TOOLS and not self.allow_writes:
            raise ToolPermissionError(
                f"Write tool '{tool_name}' is disabled for automatic execution."
            )
        if tool_name not in self._handlers:
            raise ToolPermissionError(f"No direct handler for '{tool_name}'.")

        t0 = time.monotonic()
        tracer = get_tracer()
        try:
            result = self._handlers[tool_name](**kwargs)
        except Exception as exc:
            tracer.emit(
                "tool_call",
                name=tool_name,
                args=kwargs,
                error=str(exc),
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
            raise
        tracer.emit(
            "tool_call",
            name=tool_name,
            args=kwargs,
            result=result,
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        return result
