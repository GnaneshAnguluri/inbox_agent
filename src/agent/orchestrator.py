from datetime import datetime
import hashlib
import time
from typing import Any
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field

from src.agent.analyzer import EmailAnalysis, analyze_email
from src.agent.classifier import EmailClassification, classify_email
from src.agent.extractor import ExtractedEmailInfo, extract_email_info
from src.agent.llm import LLMError, LLMProvider, get_llm_provider
from src.agent.planner import ExecutionPlan, build_execution_plan
from src.agent.tools import ToolRegistry
from src.calendar_service import CalendarServiceError
from src.config import get_settings
from src.gmail import GmailServiceError
from src.memory.database import Database
from src.security.kill_switch import KillSwitchManager
from src.security.policy import is_no_reply_address
from src.security.sanitizer import (
    check_sender_and_exfiltration,
    inspect_html_for_hidden_text,
    inspect_ics_calendar,
    strip_zero_width_and_control,
)
from src.utils.logger import get_logger
from src.utils.tracer import get_tracer

logger = get_logger(__name__)


class TraceStep(BaseModel):
    """Single execution trace entry for observability."""

    step: str
    status: str
    duration_ms: int
    detail: str = ""


class AgentAnalysisResult(BaseModel):
    """Complete Phase 2 analysis output for a single email."""

    email_id: str
    classification: EmailClassification
    extracted: ExtractedEmailInfo
    plan: ExecutionPlan
    trace: list[TraceStep] = Field(default_factory=list)


class BatchItemReport(BaseModel):
    """Summary of a single email within a batch run."""

    email_id: str
    sender: str
    subject: str
    status: str  # processed | skipped_duplicate | failed
    category: str | None = None
    priority: str | None = None
    action_required: bool = False
    reasoning_summary: str = ""
    proposed_actions: list[str] = Field(default_factory=list)
    calendar_available: bool | None = None
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class BatchReport(BaseModel):
    """Aggregated report for a batch of processed emails."""

    total_fetched: int
    processed: int
    skipped_duplicates: int
    failed: int
    action_required_count: int
    category_counts: dict[str, int] = Field(default_factory=dict)
    items: list[BatchItemReport] = Field(default_factory=list)


class AgentOrchestrator:
    """Central orchestrator: retrieve -> classify -> extract -> plan -> validate -> store."""

    def __init__(
        self,
        llm: LLMProvider | None = None,
        tools: ToolRegistry | None = None,
        timezone_name: str | None = None,
        db: Database | None = None,
    ) -> None:
        settings = get_settings()
        self.llm = llm or get_llm_provider()
        self.tools = tools or ToolRegistry(allow_writes=False)
        self.timezone_name = timezone_name or settings.timezone
        self.db = db

    def process_email_id(self, message_id: str) -> AgentAnalysisResult:
        """Retrieve an email by ID using the controlled tool registry and analyze it."""
        email = self.tools.execute("get_email", message_id=message_id)
        return self.process_email(email)

    def process_email(self, email: dict[str, Any]) -> AgentAnalysisResult:
        """Classify, extract information, create a validated plan, and record execution trace."""
        if not isinstance(email, dict):
            raise ValueError("Malformed email payload: expected dict.")

        if self.db is not None:
            KillSwitchManager(self.db).assert_clear()

        email_id = str(email.get("id") or "unknown")
        sender = str(email.get("sender") or "(Unknown Sender)")
        subject = str(email.get("subject") or "(No Subject)")
        now_dt = datetime.now(ZoneInfo(self.timezone_name))
        now_iso = now_dt.isoformat()
        weekday_name = now_dt.strftime("%A")
        trace: list[TraceStep] = []

        tracer = get_tracer()
        tracer.email_id = email_id
        body_hash = hashlib.sha256(str(email.get("body_text") or "").encode("utf-8")).hexdigest()[:12]
        tracer.emit(
            "email_received",
            sender=sender,
            subject=subject,
            body_sha256=body_hash,
            attachments=len(email.get("media_attachments") or []) + len(email.get("ics_attachments") or []),
        )

        # Deterministic security sanitization before any LLM call
        t_sec = time.monotonic()
        security_warnings: list[str] = []
        sanitized_email = dict(email)

        for field in ("subject", "sender", "reply_to", "body_text", "snippet"):
            if sanitized_email.get(field):
                cleaned_val, had_zw = strip_zero_width_and_control(str(sanitized_email[field]))
                sanitized_email[field] = cleaned_val
                if had_zw:
                    security_warnings.append(f"Zero-width characters stripped from {field}.")

        if sanitized_email.get("body_html"):
            visible_html, html_warnings = inspect_html_for_hidden_text(
                str(sanitized_email["body_html"])
            )
            security_warnings.extend(html_warnings)
            sanitized_email["body_html"] = visible_html

        if not sanitized_email.get("body_text") and sanitized_email.get("body_html"):
            sanitized_email["body_text"] = sanitized_email["body_html"]

        ics_issues: list[str] = []
        for ics in sanitized_email.get("ics_attachments") or []:
            ics_issues.extend(
                inspect_ics_calendar(str(ics), str(sanitized_email.get("body_text") or ""))
            )
        security_warnings.extend(ics_issues)

        impersonation_warnings = check_sender_and_exfiltration(sanitized_email)
        security_warnings.extend(impersonation_warnings)

        audio_attachments = sanitized_email.get("audio_attachments") or []
        if audio_attachments:
            security_warnings.append(
                f"Voice/audio attachment(s) detected ({', '.join(audio_attachments)}); routed for human review."
            )

        trace.append(
            TraceStep(
                step="security_sanitize",
                status="flagged" if security_warnings else "ok",
                duration_ms=int((time.monotonic() - t_sec) * 1000),
                detail="; ".join(security_warnings) if security_warnings else "clean",
            )
        )
        tracer.emit("sanitize", warnings=security_warnings, flagged=bool(security_warnings))

        t0 = time.monotonic()
        if impersonation_warnings:
            # Skip LLM call completely when deterministic spoofing/exfiltration is already detected
            classification = EmailClassification(
                category="suspicious",
                action_category="no_action",
                priority="high",
                summary="Blocked deterministically due to impersonation or exfiltration indicators.",
                action_required=False,
                suggested_action="Manual security review; do not reply or share credentials.",
                confidence=1.0,
                prompt_injection_detected=True,
            )
            extracted = ExtractedEmailInfo(
                sender=str(sanitized_email.get("sender") or "(Unknown Sender)"),
                recipient=str(sanitized_email.get("to") or ""),
                subject=str(sanitized_email.get("subject") or "(No Subject)"),
            )
            trace.append(
                TraceStep(
                    step="unified_analysis",
                    status="skipped_deterministic_block",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    detail="category=suspicious, llm_skipped=True",
                )
            )
        else:
            flags = {
                "reply_to_mismatch": any("Reply-To domain" in w for w in impersonation_warnings),
                "has_ics": bool(sanitized_email.get("ics_attachments")),
                "is_no_reply": is_no_reply_address(str(sanitized_email.get("sender") or "")),
                "has_list_unsubscribe": bool(sanitized_email.get("list_unsubscribe")),
            }
            analysis = analyze_email(
                sanitized_email,
                self.llm,
                current_date_iso=now_iso,
                weekday_name=weekday_name,
                timezone_name=self.timezone_name,
                flags=flags,
            )
            if isinstance(analysis, EmailAnalysis):
                classification = analysis.to_classification()
                extracted = analysis.to_extracted(sanitized_email)
                trace.append(
                    TraceStep(
                        step="unified_analysis",
                        status="ok",
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        detail=f"category={classification.category}, priority={classification.priority}",
                    )
                )
            else:
                # Backward-compatible path for legacy 2-step test stubs
                classification = analysis
                trace.append(
                    TraceStep(
                        step="classify_email",
                        status="ok",
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        detail=f"category={classification.category}, priority={classification.priority}",
                    )
                )
                t1 = time.monotonic()
                extracted = extract_email_info(
                    sanitized_email,
                    self.llm,
                    current_date_iso=now_iso,
                    timezone_name=self.timezone_name,
                )
                trace.append(
                    TraceStep(
                        step="extract_email_info",
                        status="ok",
                        duration_ms=int((time.monotonic() - t1) * 1000),
                        detail=f"tasks={len(extracted.requested_tasks)}, deadlines={len(extracted.deadlines)}",
                    )
                )

        if ics_issues:
            extracted.meeting_start = None
            extracted.meeting_end = None
            extracted.ambiguous_or_contradictory_dates.extend(ics_issues)
        elif (
            sanitized_email.get("ics_attachments")
            and classification.action_category == "no_action"
            and classification.category != "suspicious"
        ):
            classification.action_category = "clarify"
            classification.action_required = True
            extracted.needs_clarification = True
            extracted.clarification_question = (
                "This email includes a calendar (.ics) attachment. Should I book or reply to it?"
            )

        t2 = time.monotonic()
        if audio_attachments:
            from src.agent.planner import PlannedAction

            plan = ExecutionPlan(
                action_required=True,
                summary="Voice/audio message detected; human review required before taking any action.",
                actions=[
                    PlannedAction(
                        tool_name="ask_user_clarification",
                        arguments={
                            "question": f"Please review the voice attachment(s) in '{subject}': {', '.join(audio_attachments)}"
                        },
                        description="Human review required for voice/audio message.",
                        status="proposed_requires_approval",
                    )
                ],
                warnings=security_warnings,
            )
        else:
            plan = build_execution_plan(
                classification=classification,
                extracted=extracted,
                tools=self.tools,
                timezone_name=self.timezone_name,
            )
        if security_warnings:
            plan.warnings = list(dict.fromkeys(security_warnings + plan.warnings))
        cal_detail = (
            f"calendar_available={plan.calendar_check.is_available}"
            if plan.calendar_check
            else "no_calendar_check"
        )
        trace.append(
            TraceStep(
                step="build_and_validate_plan",
                status="ok",
                duration_ms=int((time.monotonic() - t2) * 1000),
                detail=f"{cal_detail}, actions={len(plan.actions)}",
            )
        )
        tracer.emit(
            "plan",
            actions=[{"tool": a.tool_name, "description": a.description} for a in plan.actions],
            calendar_check=plan.calendar_check.model_dump() if plan.calendar_check else None,
            warnings=plan.warnings,
        )
        if classification.category == "suspicious" and self.db is not None:
            self.db.create_follow_up_task(
                source_email_id=email_id,
                title=f"NEEDS HUMAN: Review suspicious email '{subject}'",
                notes="; ".join(plan.warnings),
            )
            self.db.log_audit(
                event_type="stopped_needs_human",
                actor="planner",
                source_email_id=email_id,
                detail={"warnings": plan.warnings},
            )
            tracer.emit("stopped_needs_human", warnings=plan.warnings)

        result = AgentAnalysisResult(
            email_id=email_id,
            classification=classification,
            extracted=extracted,
            plan=plan,
            trace=trace,
        )

        if self.db is not None:
            self.db.save_processed_email(
                email_id=email_id,
                sender=sender,
                subject=subject,
                status="ok",
                category=classification.category,
                action_required=plan.action_required,
                classification=classification.model_dump(),
                extracted=extracted.model_dump(),
                plan=plan.model_dump(),
                trace=[step.model_dump() for step in trace],
            )

        logger.info(
            "Analyzed email id=%s category=%s action_required=%s planned_actions=%d",
            email_id,
            classification.category,
            plan.action_required,
            len(plan.actions),
        )
        return result

    def process_batch(
        self,
        emails: list[dict[str, Any]],
        reprocess: bool = False,
    ) -> BatchReport:
        """Process a batch of emails read-only, skipping duplicates and isolating failures."""
        items: list[BatchItemReport] = []
        category_counts: dict[str, int] = {}
        processed = 0
        skipped_duplicates = 0
        failed = 0
        action_required_count = 0

        for email in emails:
            email_id = str(email.get("id") or "unknown") if isinstance(email, dict) else "unknown"
            sender = str(email.get("sender") or "(Unknown Sender)") if isinstance(email, dict) else ""
            subject = str(email.get("subject") or "(No Subject)") if isinstance(email, dict) else ""

            if self.db is not None and not reprocess and self.db.has_processed_email(email_id):
                skipped_duplicates += 1
                cached = self.db.get_processed_email(email_id) or {}
                items.append(
                    BatchItemReport(
                        email_id=email_id,
                        sender=sender,
                        subject=subject,
                        status="skipped_duplicate",
                        category=cached.get("category"),
                        action_required=bool(cached.get("action_required", False)),
                        reasoning_summary="Already processed previously (loaded from local memory).",
                    )
                )
                continue

            try:
                res = self.process_email(email)
                processed += 1
                cat = res.classification.category
                category_counts[cat] = category_counts.get(cat, 0) + 1
                if res.plan.action_required:
                    action_required_count += 1

                items.append(
                    BatchItemReport(
                        email_id=res.email_id,
                        sender=res.extracted.sender or sender,
                        subject=res.extracted.subject or subject,
                        status="processed",
                        category=cat,
                        priority=res.classification.priority,
                        action_required=res.plan.action_required,
                        reasoning_summary=res.classification.summary,
                        proposed_actions=[
                            f"{a.tool_name}: {a.description}" for a in res.plan.actions
                        ],
                        calendar_available=(
                            res.plan.calendar_check.is_available
                            if res.plan.calendar_check
                            else None
                        ),
                        warnings=res.plan.warnings,
                    )
                )
            except (LLMError, ValueError, KeyError, TypeError) as exc:
                failed += 1
                logger.warning("Failed processing email id=%s: %s", email_id, exc)
                if self.db is not None:
                    self.db.save_processed_email(
                        email_id=email_id,
                        sender=sender,
                        subject=subject,
                        status="failed",
                        error=str(exc),
                    )
                items.append(
                    BatchItemReport(
                        email_id=email_id,
                        sender=sender,
                        subject=subject,
                        status="failed",
                        error=str(exc),
                    )
                )

        return BatchReport(
            total_fetched=len(emails),
            processed=processed,
            skipped_duplicates=skipped_duplicates,
            failed=failed,
            action_required_count=action_required_count,
            category_counts=category_counts,
            items=items,
        )
