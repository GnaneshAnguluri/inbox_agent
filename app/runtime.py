"""One place that builds the agent's runtime, shared by the CLI and the dashboard.

Before this module, app/main.py and app/server.py each wired their own tools, and the
server fell back to MagicMock services when Google credentials were missing. Now both
call build_runtime(): sandbox mode always gets the file-backed sandbox, live mode always
gets real Google services, and nothing in app/ imports unittest.mock.
"""
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from app.agent.executor import ActionExecutor
from app.agent.llm import LLMProvider, get_llm_provider
from app.agent.orchestrator import AgentOrchestrator
from app.agent.tools import ToolRegistry
from app.config import Settings, get_settings
from app.integrations import sandbox as sandbox_backend
from app.memory.database import Database


@dataclass
class Runtime:
    settings: Settings
    mail: ModuleType  # module exposing get_emails() and get_profile()
    gmail_svc: Any
    cal_svc: Any
    db: Database
    read_tools: ToolRegistry
    write_tools: ToolRegistry
    executor: ActionExecutor
    me_address: str
    llm: LLMProvider | None = None
    _orchestrator: AgentOrchestrator | None = field(default=None, repr=False)

    @property
    def is_sandbox(self) -> bool:
        return self.settings.agent_mode == "sandbox"

    def orchestrator(self) -> AgentOrchestrator:
        """Built lazily, so the dashboard can start without a Gemini key."""
        if self._orchestrator is None:
            self.llm = self.llm or get_llm_provider()
            self._orchestrator = AgentOrchestrator(
                llm=self.llm,
                tools=self.read_tools,
                timezone_name=self.settings.timezone,
                db=self.db,
            )
        return self._orchestrator


def build_runtime(settings: Settings | None = None, llm: LLMProvider | None = None) -> Runtime:
    settings = settings or get_settings()
    db = Database(settings.database_path)

    if settings.agent_mode == "sandbox":
        gmail_svc = cal_svc = None
        mail: ModuleType = sandbox_backend
        read_tools = ToolRegistry(allow_writes=False, use_sandbox=True)
        write_tools = ToolRegistry(allow_writes=True, use_sandbox=True)
    else:
        from googleapiclient.discovery import build

        from app import gmail as live_gmail
        from app.auth import get_credentials

        creds = get_credentials()
        gmail_svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        cal_svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        mail = live_gmail
        read_tools = ToolRegistry(
            gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=False, use_sandbox=False
        )
        write_tools = ToolRegistry(
            gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=True, use_sandbox=False
        )

    me = str(mail.get_profile(service=gmail_svc).get("emailAddress", ""))
    return Runtime(
        settings=settings,
        mail=mail,
        gmail_svc=gmail_svc,
        cal_svc=cal_svc,
        db=db,
        read_tools=read_tools,
        write_tools=write_tools,
        executor=ActionExecutor(db=db, tools=write_tools),
        me_address=me,
        llm=llm,
    )
