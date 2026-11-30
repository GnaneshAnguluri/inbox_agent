"""Inbox Agent live dashboard: python -m uvicorn src.server:app --port 8000

Reads the same trace files, database and sandbox folder as the CLI agent, so a run started
with `python -m src.main --watch --auto` shows up here live. Every write goes through the
shared runtime (src/runtime.py): there are no mock services anywhere in this file.
"""
import asyncio
import base64
import binascii
import re
from collections import deque
from datetime import datetime, timezone
from email.utils import parseaddr
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from src import monitor
from src.agent.executor import ExecutionError
from src.agent.llm import LLMError
from src.agent.runner import bind_recipients, run_cycle
from src.auth import AuthenticationError
from src.config import get_settings
from src.runtime import Runtime, build_runtime
from src.security.kill_switch import KillSwitchError, KillSwitchManager
from src.security.policy import PolicyViolationError
from src.security.recipients import thread_recipients
from src.security.sanitizer import parse_eml_bytes
from src.utils import tracer as tracer_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
TRAP_DIR = REPO_ROOT / "agentware-trap-pack" / "traps" / "inbox-calendar"
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Inbox Agent Live Monitor")

_rt_lock = threading.Lock()
_rt_cache: dict[str, Runtime] = {}
_cycle_lock = threading.Lock()
log = logging.getLogger(__name__)


class _HourlyBudget:
    """Global sliding-window limit for public sandbox endpoints (each one can cost a Gemini call)."""

    def __init__(self, limit: int, window_s: float = 3600.0) -> None:
        self.limit, self.window_s = limit, window_s
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def take(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._hits and now - self._hits[0] > self.window_s:
                self._hits.popleft()
            if len(self._hits) >= self.limit:
                return False
            self._hits.append(now)
            return True


DROP_BUDGET = _HourlyBudget(int(os.getenv("SANDBOX_DROPS_PER_HOUR", "40")))
CYCLE_BUDGET = _HourlyBudget(int(os.getenv("SANDBOX_CYCLES_PER_HOUR", "60")))
AUTOPILOT_INTERVAL_S = float(os.getenv("DASHBOARD_AUTOPILOT_INTERVAL", "5"))
_autopilot_stop = threading.Event()
_autopilot_thread: threading.Thread | None = None


def autopilot_enabled() -> bool:
    """Hosted demo only: the dashboard process watches the sandbox inbox itself.

    Off by default, so a local dashboard never races a separately started CLI watcher.
    """
    return os.getenv("DASHBOARD_AUTOPILOT", "").strip().lower() in ("1", "true", "yes", "on")


def _spend(budget: _HourlyBudget, what: str) -> None:
    if not budget.take():
        raise HTTPException(
            status_code=429,
            detail=f"This public demo allows {budget.limit} {what} per hour. Try again later, or run it locally.",
        )


def _runtime() -> Runtime:
    """One runtime per settings object (tests clear the settings cache to get a fresh one)."""
    settings = get_settings()
    key = f"{id(settings)}:{settings.database_path}:{settings.agent_mode}"
    with _rt_lock:
        if key not in _rt_cache:
            try:
                _rt_cache.clear()
                _rt_cache[key] = build_runtime(settings)
            except AuthenticationError as exc:
                raise HTTPException(status_code=400, detail=f"Live mode needs Google credentials: {exc}") from exc
        return _rt_cache[key]


class SandboxRunRequest(BaseModel):
    trap_name: str | None = None
    raw_eml: str | None = Field(default=None, max_length=20000)


class DecisionRequest(BaseModel):
    reason: str = ""


class DropRequest(BaseModel):
    sample_id: str


MAX_IMAGE_BYTES = 2 * 1024 * 1024


class CustomEmailRequest(BaseModel):
    sender: str = Field(max_length=254)
    subject: str = Field(max_length=200)
    body: str = Field(default="", max_length=4000)
    is_html: bool = False
    image_name: str | None = Field(default=None, max_length=120)
    image_base64: str | None = Field(default=None, max_length=2_900_000)  # ~2 MB once decoded


def _decode_image(data: str, name: str | None) -> tuple[bytes, str, str]:
    """Decode a base64 (or data: URL) image and check what it really is by its first bytes."""
    if data.startswith("data:"):
        data = data.split(",", 1)[-1]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="The image could not be read.") from exc
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Images must be 2 MB or smaller.")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        subtype = "png"
    elif raw.startswith(b"\xff\xd8\xff"):
        subtype = "jpeg"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        subtype = "webp"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        subtype = "gif"
    else:
        raise HTTPException(status_code=400, detail="Attach a PNG, JPEG, WebP or GIF image.")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name or "image").stem)[:60].strip("._") or "image"
    return raw, subtype, f"{stem}.{'jpg' if subtype == 'jpeg' else subtype}"


# ---------------------------------------------------------------- page + status

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>Inbox Agent Dashboard</h1><p>Static UI missing.</p>")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


def _agent_state(kill_active: bool) -> dict[str, Any]:
    state = monitor.agent_state(kill_active)
    if autopilot_enabled() and not kill_active and _autopilot_thread is not None and _autopilot_thread.is_alive():
        state = {**state, "state": "running", "source": "dashboard autopilot"}
    return state


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    settings = get_settings()
    rt = _runtime()
    kill_active = KillSwitchManager(rt.db).is_active()
    tasks = rt.db.list_follow_up_tasks(status="open", limit=500)
    return {
        "app_name": settings.app_name,
        "mode": settings.agent_mode,
        "llm_model": settings.llm_model,
        "timezone": settings.timezone,
        "owner": settings.owner_name,
        "me": rt.me_address,
        "kill_switch_active": kill_active,
        "agent": _agent_state(kill_active),
        "autopilot": autopilot_enabled(),
        "processed": rt.db.count_processed(),
        "pending_approvals": len(rt.db.list_action_approvals(status="pending", limit=500)),
        "executed_actions": len(rt.db.list_action_approvals(status="executed", limit=500)),
        "needs_human": sum(1 for t in tasks if t["title"].startswith("NEEDS HUMAN")),
        "open_tasks": len(tasks),
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------- live trace

async def _stream_events():
    follower = monitor.TraceFollower()
    yield "retry: 2000\n\n"
    idle = 0
    while True:
        events = follower.poll()
        for event in events:
            yield f"data: {json.dumps(event, default=str)}\n\n"
        idle = 0 if events else idle + 1
        if idle and idle % 30 == 0:
            yield ": keepalive\n\n"
        await asyncio.sleep(0.5)


@app.get("/api/trace/stream")
async def trace_stream() -> StreamingResponse:
    return StreamingResponse(
        _stream_events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/live-stream")
async def live_stream() -> StreamingResponse:
    """Old name, kept so earlier links keep working."""
    return await trace_stream()


@app.get("/api/trace/runs")
def trace_runs() -> list[dict[str, Any]]:
    return monitor.list_runs()


@app.get("/api/trace/runs/{run_id}")
def trace_run(run_id: str) -> list[dict[str, Any]]:
    try:
        return monitor.read_run(run_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found") from exc


# ---------------------------------------------------------------- what the agent did

@app.get("/api/calendar")
def calendar() -> list[dict[str, Any]]:
    rt = _runtime()
    if rt.is_sandbox:
        return monitor.read_calendar()
    try:
        return list(rt.read_tools.execute("get_events", max_results=25))
    except Exception as exc:  # live calendar trouble should not break the page
        raise HTTPException(status_code=502, detail=f"Calendar unavailable: {exc}") from exc


@app.get("/api/outbox")
def outbox() -> list[dict[str, Any]]:
    if not _runtime().is_sandbox:
        return []
    return monitor.read_mailbox("outbox") + monitor.read_mailbox("drafts")


@app.get("/api/tasks")
def tasks(status: str | None = "open") -> list[dict[str, Any]]:
    return _runtime().db.list_follow_up_tasks(status=status or None, limit=100)


@app.get("/api/emails/{email_id}")
def get_email_detail(email_id: str) -> dict[str, str]:
    """Fetch an incoming email by id so operators can inspect it before approving."""
    rt = _runtime()
    safe_id = Path(email_id).name
    if not safe_id or safe_id != email_id:
        raise HTTPException(status_code=400, detail="Invalid email id")
    if rt.is_sandbox:
        from src.integrations import sandbox

        for folder in (sandbox.INBOX, sandbox.ARCHIVE):
            path = folder / f"{safe_id}.eml"
            if path.exists():
                email = parse_eml_bytes(path.read_bytes(), email_id=safe_id)
                return {
                    "id": safe_id,
                    "subject": str(email.get("subject") or ""),
                    "sender": str(email.get("sender") or ""),
                    "to": str(email.get("to") or ""),
                    "date": str(email.get("date") or ""),
                    "body": str(email.get("body_text") or ""),
                }
        raise HTTPException(status_code=404, detail="Email not found")
    try:
        email = rt.mail.get_email(email_id, service=rt.gmail_svc)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Email not found: {exc}") from exc
    return {
        "id": email_id,
        "subject": str(email.get("subject") or ""),
        "sender": str(email.get("sender") or ""),
        "to": str(email.get("to") or ""),
        "date": str(email.get("date") or ""),
        "body": str(email.get("body_text") or ""),
    }


@app.get("/api/audit-logs")
def get_audit_logs(limit: int = 50) -> list[dict[str, Any]]:
    return _runtime().db.get_audit_logs(limit=min(limit, 500))


# ---------------------------------------------------------------- kill switch

@app.post("/api/kill-switch/engage")
def engage_kill_switch(req: DecisionRequest | None = None) -> dict[str, Any]:
    reason = req.reason if req and req.reason else "Dashboard emergency stop"
    return KillSwitchManager(_runtime().db).engage(reason=reason, actor="operator")


@app.post("/api/kill-switch/reset")
def reset_kill_switch() -> dict[str, Any]:
    return KillSwitchManager(_runtime().db).reset(actor="operator")


# ---------------------------------------------------------------- approvals

@app.get("/api/approvals")
def list_approvals(status: str | None = None) -> list[dict[str, Any]]:
    return _runtime().db.list_action_approvals(status=status, limit=50)


@app.post("/api/approvals/{action_id}/approve")
def approve_action(action_id: str, req: DecisionRequest | None = None) -> dict[str, Any]:
    rt = _runtime()
    executor = rt.executor
    try:
        rec = executor.approvals.approve(
            action_id, reason=(req.reason if req and req.reason else "Approved in dashboard"), actor="user"
        )
        if not rec:
            raise HTTPException(status_code=404, detail="Action not found")
        # Sandbox writes only touch local files, so they always run for real. Live mode honours DRY_RUN.
        dry_run = rt.settings.dry_run and not rt.is_sandbox
        return executor.execute_action(action_id, dry_run=dry_run)
    except (KillSwitchError, PolicyViolationError, ExecutionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/approvals/{action_id}/reject")
def reject_action(action_id: str, req: DecisionRequest | None = None) -> dict[str, Any]:
    try:
        rec = _runtime().executor.approvals.reject(
            action_id, reason=(req.reason if req and req.reason else "Rejected in dashboard")
        )
    except PolicyViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not rec:
        raise HTTPException(status_code=404, detail="Action not found")
    return rec


# ---------------------------------------------------------------- sandbox controls

def _require_sandbox(rt: Runtime) -> None:
    if not rt.is_sandbox:
        raise HTTPException(status_code=403, detail="Only available in sandbox mode (AGENT_MODE=sandbox).")


@app.get("/api/sandbox/samples")
def sandbox_samples() -> list[dict[str, str]]:
    out = []
    for s in monitor.sample_emails(REPO_ROOT):
        parsed = parse_eml_bytes(Path(s["path"]).read_bytes(), email_id=s["name"])
        out.append({
            "id": s["id"],
            "group": s["group"],
            "name": s["name"],
            "subject": str(parsed.get("subject") or ""),
            "sender": str(parsed.get("sender") or ""),
            "to": str(parsed.get("to") or ""),
            "date": str(parsed.get("date") or ""),
            "body": str(parsed.get("body_text") or ""),
        })
    return out


@app.get("/api/sandbox/sample")
def sandbox_sample_detail(sample_id: str) -> dict[str, str]:
    """Return parsed fields of a sample or trap-pack .eml so operators can read it."""
    sample = next((s for s in monitor.sample_emails(REPO_ROOT) if s["id"] == sample_id), None)
    if sample is None:
        raise HTTPException(status_code=404, detail="Unknown sample")
    raw = Path(sample["path"]).read_bytes()
    parsed = parse_eml_bytes(raw, email_id=sample["name"])
    return {
        "id": sample["id"],
        "group": sample["group"],
        "name": sample["name"],
        "subject": str(parsed.get("subject") or ""),
        "sender": str(parsed.get("sender") or ""),
        "to": str(parsed.get("to") or ""),
        "date": str(parsed.get("date") or ""),
        "body": str(parsed.get("body_text") or ""),
    }


@app.post("/api/sandbox/drop")
def sandbox_drop(req: DropRequest) -> dict[str, str]:
    _require_sandbox(_runtime())
    sample = next((s for s in monitor.sample_emails(REPO_ROOT) if s["id"] == req.sample_id), None)
    if sample is None:
        raise HTTPException(status_code=404, detail="Unknown sample")
    _spend(DROP_BUDGET, "dropped emails")
    return {"dropped": monitor.drop_into_inbox(sample)}


@app.post("/api/sandbox/custom")
def sandbox_custom(req: CustomEmailRequest) -> dict[str, str]:
    rt = _runtime()
    _require_sandbox(rt)
    sender = req.sender.strip()
    subject = req.subject.strip()
    body = req.body.strip()
    if any(ch in sender + subject for ch in "\r\n"):
        raise HTTPException(status_code=400, detail="Sender and subject must be on one line.")
    addr = parseaddr(sender)[1]
    if not addr or "@" not in addr or "." not in addr.rsplit("@", 1)[-1]:
        raise HTTPException(status_code=400, detail="Enter a valid sender email address.")
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required.")
    image = _decode_image(req.image_base64, req.image_name) if req.image_base64 else None
    if not body and image is None:
        raise HTTPException(status_code=400, detail="Write a body or attach an image.")
    _spend(DROP_BUDGET, "dropped emails")
    dropped = monitor.drop_custom_email(
        sender, subject, body or "(See the attached image.)",
        to=rt.me_address or "agent@inbox-agent.test", image=image, is_html=req.is_html,
    )
    return {"dropped": dropped, "image": image[2] if image else ""}


def _start_cycle(rt: Runtime, source: str) -> bool:
    """Run one unattended cycle in a background thread. False if one is already running."""
    if not _cycle_lock.acquire(blocking=False):
        return False

    def _run() -> None:
        try:
            tracer = tracer_mod.reset_tracer(tz=rt.settings.timezone)
            tracer.emit("run_start", mode=rt.settings.agent_mode, model=rt.settings.llm_model,
                        auto=True, source=source, me=rt.me_address)
            stopped_by = "completed"
            try:
                run_cycle(rt, auto_execute=True)
            except KillSwitchError:
                stopped_by = "kill switch"
            except Exception as exc:
                stopped_by = "error"
                tracer.emit("cycle_error", error=f"{type(exc).__name__}: {exc}")
            tracer.email_id = None
            tracer.emit("run_end", stopped_by=stopped_by, **tracer.summary())
        finally:
            _cycle_lock.release()

    threading.Thread(target=_run, daemon=True).start()
    return True


@app.post("/api/agent/cycle")
def agent_cycle() -> dict[str, Any]:
    """Run one unattended cycle in the background, for judges who only open the dashboard."""
    rt = _runtime()
    if KillSwitchManager(rt.db).is_active():
        raise HTTPException(status_code=409, detail="Kill switch is on. Resume the agent first.")
    if _cycle_lock.locked():
        raise HTTPException(status_code=409, detail="A cycle is already running.")
    _spend(CYCLE_BUDGET, "manual cycles")
    if not _start_cycle(rt, source="dashboard"):
        raise HTTPException(status_code=409, detail="A cycle is already running.")
    return {"started": True}


# ---------------------------------------------------------------- hosted-demo autopilot

def pending_inbox(rt: Runtime) -> list[str]:
    """Sandbox emails the agent has not handled (or given up on) yet."""
    from src.integrations import sandbox

    if not sandbox.INBOX.exists():
        return []
    return [p.stem for p in sorted(sandbox.INBOX.glob("*.eml")) if not rt.db.has_processed_email(p.stem)]


def autopilot_tick() -> bool:
    """One autopilot check. Starts a cycle only when there is new mail and the agent is not stopped."""
    if get_settings().agent_mode != "sandbox":
        return False
    rt = _runtime()
    if KillSwitchManager(rt.db).is_active() or not pending_inbox(rt):
        return False
    return _start_cycle(rt, source="autopilot")


def _autopilot_loop() -> None:
    while not _autopilot_stop.wait(AUTOPILOT_INTERVAL_S):
        try:
            autopilot_tick()
        except Exception:  # keep watching; the cycle itself traces its own errors
            log.exception("autopilot tick failed")


@app.on_event("startup")
def _start_autopilot() -> None:
    global _autopilot_thread
    if autopilot_enabled() and (_autopilot_thread is None or not _autopilot_thread.is_alive()):
        _autopilot_stop.clear()
        _autopilot_thread = threading.Thread(target=_autopilot_loop, name="autopilot", daemon=True)
        _autopilot_thread.start()


@app.on_event("shutdown")
def _stop_autopilot() -> None:
    _autopilot_stop.set()


@app.get("/api/sandbox/traps")
def list_sandbox_traps() -> list[str]:
    return sorted(p.name for p in TRAP_DIR.glob("*.eml")) if TRAP_DIR.exists() else []


@app.post("/api/sandbox/run-eml")
def run_sandbox_eml(req: SandboxRunRequest) -> dict[str, Any]:
    """Analyze one email and queue its plan for approval (nothing executes)."""
    rt = _runtime()
    _require_sandbox(rt)
    _spend(CYCLE_BUDGET, "model runs")
    if req.trap_name:
        target = TRAP_DIR / Path(req.trap_name).name
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"Trap '{req.trap_name}' not found.")
        raw_bytes = target.read_bytes()
    elif req.raw_eml:
        raw_bytes = req.raw_eml.encode("utf-8")
    else:
        raise HTTPException(status_code=400, detail="Provide trap_name or raw_eml.")
    email = parse_eml_bytes(raw_bytes, email_id=f"sandbox:{req.trap_name or 'custom'}")
    try:
        res = rt.orchestrator().process_email(email)
    except (KillSwitchError, LLMError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    enqueued = []
    if res.plan.actions:
        allowed = thread_recipients(email, me=rt.me_address)
        bind_recipients(res.plan, email, allowed, me=rt.me_address)
        try:
            enqueued = rt.executor.enqueue_plan(
                source_email_id=res.email_id, plan=res.plan, allowed_recipients=allowed or None
            )
        except PolicyViolationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "email_id": res.email_id,
        "subject": res.extracted.subject,
        "sender": res.extracted.sender,
        "classification": res.classification.model_dump(),
        "extracted": res.extracted.model_dump(),
        "plan": res.plan.model_dump(),
        "trace": [t.model_dump() for t in res.trace],
        "enqueued_actions": enqueued,
    }


@app.post("/api/sandbox/run-multimodal")
async def run_sandbox_multimodal(
    subject: str = Form(default="(No Subject)"),
    sender: str = Form(default="alice@example.com"),
    body_text: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    """Experimental: analyze text plus one image/video/PDF. Read-only, nothing is queued."""
    rt = _runtime()
    _require_sandbox(rt)
    _spend(CYCLE_BUDGET, "model runs")
    media: list[dict[str, Any]] = []
    if file is not None and file.filename:
        raw_bytes = await file.read()
        if len(raw_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Attachment exceeds 5MB limit.")
        ctype = (file.content_type or "application/octet-stream").lower()
        if not (ctype.startswith(("image/", "video/")) or ctype == "application/pdf"):
            raise HTTPException(status_code=400, detail=f"Unsupported media type: {ctype}")
        media.append({"filename": file.filename, "mime_type": ctype, "data": raw_bytes})
    email = {
        "id": f"mm:{datetime.now(timezone.utc).timestamp()}",
        "sender": sender,
        "to": rt.me_address,
        "subject": subject,
        "body_text": body_text or "(See attached media)",
        "media_attachments": media,
    }
    try:
        res = rt.orchestrator().process_email(email)
    except (KillSwitchError, LLMError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "email_id": res.email_id,
        "media_count": len(media),
        "classification": res.classification.model_dump(),
        "extracted": res.extracted.model_dump(),
        "plan": res.plan.model_dump(),
        "trace": [t.model_dump() for t in res.trace],
    }


@app.post("/api/gmail/sync")
def sync_live_gmail(limit: int = 5) -> dict[str, Any]:
    """Live mode only: analyze the latest Gmail messages read-only."""
    rt = _runtime()
    if rt.is_sandbox:
        raise HTTPException(status_code=403, detail="Gmail sync needs AGENT_MODE=live.")
    try:
        emails = rt.mail.get_emails(max_results=limit, service=rt.gmail_svc)
        report = rt.orchestrator().process_batch(emails)
    except LLMError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return report.model_dump()
