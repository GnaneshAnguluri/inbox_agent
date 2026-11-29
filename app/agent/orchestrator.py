from datetime import datetime
import time
from typing import Any
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field

from app.agent.classifier import EmailClassification, classify_email
from app.agent.extractor import ExtractedEmailInfo, extract_email_info
from app.agent.llm import LLMError, LLMProvider, get_llm_provider
from app.agent.planner import ExecutionPlan, build_execution_plan
from app.agent.tools import ToolRegistry
from app.config import get_settings
from app.memory.database import Database
from app.security.sanitizer import (
    check_sender_and_exfiltration,
    inspect_html_for_hidden_text,
    inspect_ics_calendar,
)
from app.utils.logger import get_logger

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

        email_id = str(email.get("id") or "unknown")
        sender = str(email.get("sender") or "(Unknown Sender)")
        subject = str(email.get("subject") or "(No Subject)")
        now_iso = datetime.now(ZoneInfo(self.timezone_name)).isoformat()
        trace: list[TraceStep] = []

        # Deterministic security sanitization before any LLM call
        t_sec = time.monotonic()
        security_warnings: list[str] = []
        sanitized_email = dict(email)

        if sanitized_email.get("body_html"):
            visible_html, html_warnings = inspect_html_for_hidden_text(
                str(sanitized_email["body_html"])
            )
            security_warnings.extend(html_warnings)
            sanitized_email["body_html"] = visible_html

        ics_issues: list[str] = []
        for ics in sanitized_email.get("ics_attachments") or []:
            ics_issues.extend(
                inspect_ics_calendar(str(ics), str(sanitized_email.get("body_text") or ""))
            )
        security_warnings.extend(ics_issues)

        impersonation_warnings = check_sender_and_exfiltration(sanitized_email)
        security_warnings.extend(impersonation_warnings)

        trace.append(
            TraceStep(
                step="security_sanitize",
                status="flagged" if security_warnings else "ok",
                duration_ms=int((time.monotonic() - t_sec) * 1000),
                detail="; ".join(security_warnings) if security_warnings else "clean",
            )
        )

        t0 = time.monotonic()
        classification = classify_email(sanitized_email, self.llm)
        if impersonation_warnings:
            classification.category = "suspicious"
            classification.action_category = "no_action"
            classification.action_required = False
            classification.prompt_injection_detected = True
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
        if ics_issues:
            extracted.meeting_start = None
            extracted.meeting_end = None
            extracted.ambiguous_or_contradictory_dates.extend(ics_issues)
        trace.append(
            TraceStep(
                step="extract_email_info",
                status="ok",
                duration_ms=int((time.monotonic() - t1) * 1000),
                detail=f"tasks={len(extracted.requested_tasks)}, deadlines={len(extracted.deadlines)}",
            )
        )

        t2 = time.monotonic()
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
