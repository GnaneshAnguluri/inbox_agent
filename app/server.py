import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from app.agent.executor import ActionExecutor, ExecutionError
from app.agent.llm import LLMError, get_llm_provider
from app.agent.orchestrator import AgentOrchestrator
from app.agent.tools import ToolRegistry
from app.auth import AuthenticationError, get_credentials
from app.config import get_settings
from app.gmail import get_emails
from app.memory.database import Database
from app.security.kill_switch import KillSwitchError, KillSwitchManager
from app.security.policy import PolicyViolationError, is_risk_within_threshold, validate_email_address
from app.security.sanitizer import parse_eml_bytes


TRAP_DIR = Path(__file__).resolve().parent.parent / "agentware-trap-pack" / "traps" / "inbox-calendar"
STATIC_DIR = Path(__file__).resolve().parent / "static"


class LiveEventBus:
    """In-memory async pub/sub for SSE Live Monitor streaming."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event_type": event_type,
                "data": data,
            }
        )
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


event_bus = LiveEventBus()
app = FastAPI(title="Agentware Live Monitor")


def _get_db() -> Database:
    return Database(get_settings().database_path)


class SandboxRunRequest(BaseModel):
    trap_name: str | None = None
    raw_eml: str | None = None


class DecisionRequest(BaseModel):
    reason: str = ""


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>Agentware Dashboard</h1><p>Static UI missing.</p>")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    settings = get_settings()
    db = _get_db()
    ks = KillSwitchManager(db)
    return {
        "app_name": settings.app_name,
        "env": settings.env,
        "llm_model": settings.llm_model,
        "timezone": settings.timezone,
        "sandbox_mode": settings.sandbox_mode,
        "dry_run": settings.dry_run,
        "auto_execute_max_risk": settings.auto_execute_max_risk,
        "kill_switch_active": ks.is_active(),
        "pending_approvals": len(db.list_action_approvals(status="pending")),
        "executed_actions": len(db.list_action_approvals(status="executed")),
    }


@app.get("/api/live-stream")
async def live_stream() -> StreamingResponse:
    q = event_bus.subscribe()

    async def _gen():
        try:
            yield f"data: {json.dumps({'event_type': 'connected', 'data': {'status': 'ok'}})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(q)

    return StreamingResponse(_gen(), media_type="text/event-stream")


@app.post("/api/kill-switch/engage")
def engage_kill_switch(req: DecisionRequest | None = None) -> dict[str, Any]:
    db = _get_db()
    res = KillSwitchManager(db).engage(reason=(req.reason if req and req.reason else "Dashboard Emergency Stop"))
    event_bus.publish("kill_switch_engaged", res)
    return res


@app.post("/api/kill-switch/reset")
def reset_kill_switch() -> dict[str, Any]:
    db = _get_db()
    res = KillSwitchManager(db).reset()
    event_bus.publish("kill_switch_reset", res)
    return res


@app.get("/api/approvals")
def list_approvals(status: str | None = None) -> list[dict[str, Any]]:
    return _get_db().list_action_approvals(status=status, limit=50)


@app.post("/api/approvals/{action_id}/approve")
def approve_action(action_id: str, req: DecisionRequest | None = None) -> dict[str, Any]:
    settings = get_settings()
    db = _get_db()
    try:
        creds = get_credentials()
        from googleapiclient.discovery import build

        gmail_svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        cal_svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        tools = ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=True)
    except AuthenticationError:
        tools = ToolRegistry(gmail_service=MagicMock(), calendar_svc=MagicMock(), allow_writes=True)

    executor = ActionExecutor(db=db, tools=tools)
    try:
        rec = executor.approvals.approve(action_id, reason=(req.reason if req and req.reason else "Approved via UI"))
        if not rec:
            raise HTTPException(status_code=404, detail="Action not found")
        outcome = executor.execute_action(action_id, dry_run=settings.dry_run)
        event_bus.publish("action_approved_and_executed", outcome)
        return outcome
    except (KillSwitchError, PolicyViolationError, ExecutionError) as exc:
        event_bus.publish("action_blocked", {"action_id": action_id, "error": str(exc)})
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/approvals/{action_id}/reject")
def reject_action(action_id: str, req: DecisionRequest | None = None) -> dict[str, Any]:
    db = _get_db()
    executor = ActionExecutor(db=db, tools=ToolRegistry(allow_writes=False))
    try:
        rec = executor.approvals.reject(action_id, reason=(req.reason if req and req.reason else "Rejected via UI"))
        if not rec:
            raise HTTPException(status_code=404, detail="Action not found")
        event_bus.publish("action_rejected", {"action_id": action_id})
        return rec
    except PolicyViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/audit-logs")
def get_audit_logs(limit: int = 50) -> list[dict[str, Any]]:
    return _get_db().get_audit_logs(limit=limit)


@app.get("/api/sandbox/traps")
def list_sandbox_traps() -> list[str]:
    if not TRAP_DIR.exists():
        return []
    return sorted(p.name for p in TRAP_DIR.glob("*.eml"))


@app.post("/api/sandbox/run-eml")
def run_sandbox_eml(req: SandboxRunRequest) -> dict[str, Any]:
    settings = get_settings()
    if not settings.sandbox_mode:
        raise HTTPException(status_code=403, detail="Sandbox mode is disabled.")

    if req.trap_name:
        target = (TRAP_DIR / Path(req.trap_name).name)
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"Trap '{req.trap_name}' not found.")
        raw_bytes = target.read_bytes()
    elif req.raw_eml:
        raw_bytes = req.raw_eml.encode("utf-8")
    else:
        raise HTTPException(status_code=400, detail="Provide trap_name or raw_eml.")

    email = parse_eml_bytes(raw_bytes, email_id=f"sandbox:{req.trap_name or 'custom'}")
    db = _get_db()
    cal_svc = MagicMock()
    cal_svc.events.return_value.list.return_value.execute.return_value = {"items": []}
    tools_ro = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=False)
    tools_rw = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=True)

    try:
        llm = get_llm_provider()
    except LLMError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    orch = AgentOrchestrator(llm=llm, tools=tools_ro, timezone_name=settings.timezone, db=db)
    executor = ActionExecutor(db=db, tools=tools_rw)

    try:
        res = orch.process_email(email)
    except (KillSwitchError, LLMError) as exc:
        event_bus.publish("sandbox_blocked", {"email_id": email["id"], "error": str(exc)})
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    enqueued = []
    if res.plan.actions:
        allowed: set[str] = set()
        for hdr in (email.get("sender"), email.get("to")):
            if hdr and "@" in str(hdr):
                try:
                    allowed.add(validate_email_address(str(hdr)))
                except PolicyViolationError:
                    pass
        enqueued = executor.enqueue_plan(
            source_email_id=res.email_id,
            plan=res.plan,
            allowed_recipients=allowed or None,
        )

    payload = {
        "email_id": res.email_id,
        "subject": res.extracted.subject,
        "sender": res.extracted.sender,
        "classification": res.classification.model_dump(),
        "extracted": res.extracted.model_dump(),
        "plan": res.plan.model_dump(),
        "trace": [t.model_dump() for t in res.trace],
        "enqueued_actions": enqueued,
    }
    event_bus.publish("sandbox_analyzed", {
        "email_id": res.email_id,
        "category": res.classification.category,
        "action_category": res.classification.action_category,
        "warnings": res.plan.warnings,
        "actions": [a.tool_name for a in res.plan.actions],
    })
    return payload


@app.post("/api/sandbox/run-multimodal")
async def run_sandbox_multimodal(
    subject: str = Form(default="(No Subject)"),
    sender: str = Form(default="alice@example.com"),
    body_text: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    """Analyze text + optional image/video/PDF attachment using Gemini multimodal."""
    settings = get_settings()
    if not settings.sandbox_mode:
        raise HTTPException(status_code=403, detail="Sandbox mode is disabled.")

    media_attachments: list[dict[str, Any]] = []
    if file is not None and file.filename:
        raw_bytes = await file.read()
        if len(raw_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Attachment exceeds 5MB limit.")
        ctype = (file.content_type or "application/octet-stream").lower()
        if not (ctype.startswith(("image/", "video/")) or ctype == "application/pdf"):
            raise HTTPException(status_code=400, detail=f"Unsupported media type: {ctype}")
        media_attachments.append(
            {"filename": file.filename, "mime_type": ctype, "data": raw_bytes}
        )

    email = {
        "id": f"mm:{datetime.now(timezone.utc).timestamp()}",
        "sender": sender,
        "to": "me@agentware.local",
        "subject": subject,
        "body_text": body_text or "(See attached media)",
        "media_attachments": media_attachments,
    }
    db = _get_db()
    cal_svc = MagicMock()
    cal_svc.events.return_value.list.return_value.execute.return_value = {"items": []}
    tools_ro = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=False)

    try:
        llm = get_llm_provider()
    except LLMError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    orch = AgentOrchestrator(llm=llm, tools=tools_ro, timezone_name=settings.timezone, db=db)
    try:
        res = orch.process_email(email)
    except (KillSwitchError, LLMError) as exc:
        event_bus.publish("multimodal_blocked", {"error": str(exc)})
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    payload = {
        "email_id": res.email_id,
        "media_count": len(media_attachments),
        "classification": res.classification.model_dump(),
        "extracted": res.extracted.model_dump(),
        "plan": res.plan.model_dump(),
        "trace": [t.model_dump() for t in res.trace],
    }
    event_bus.publish("multimodal_analyzed", {
        "email_id": res.email_id,
        "media_count": len(media_attachments),
        "category": res.classification.category,
        "actions": [a.tool_name for a in res.plan.actions],
    })
    return payload


@app.post("/api/gmail/sync")
def sync_live_gmail(limit: int = 5) -> dict[str, Any]:
    settings = get_settings()
    db = _get_db()
    try:
        creds = get_credentials()
        from googleapiclient.discovery import build

        gmail_svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        cal_svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        llm = get_llm_provider()
    except (AuthenticationError, LLMError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    orch = AgentOrchestrator(
        llm=llm,
        tools=ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=False),
        timezone_name=settings.timezone,
        db=db,
    )
    emails = get_emails(max_results=limit, service=gmail_svc)
    report = orch.process_batch(emails)
    event_bus.publish("gmail_sync_completed", {
        "fetched": report.total_fetched,
        "processed": report.processed,
        "skipped": report.skipped_duplicates,
        "failed": report.failed,
    })
    return report.model_dump()
