import argparse
import time
from googleapiclient.discovery import build

from app.agent.executor import ActionExecutor, ExecutionError
from app.agent.llm import LLMError, get_llm_provider
from app.agent.orchestrator import AgentOrchestrator
from app.agent.tools import ToolRegistry
from app.auth import AuthenticationError, get_credentials
from app.config import get_settings
from app.gmail import get_emails, get_profile
from app.memory.database import Database
from app.security.policy import PolicyViolationError


def _init_runtime():
    settings = get_settings()
    creds = get_credentials()
    llm = get_llm_provider()
    gmail_svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
    cal_svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
    db = Database(settings.database_path)
    read_tools = ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=False)
    write_tools = ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=True)
    orchestrator = AgentOrchestrator(
        llm=llm,
        tools=read_tools,
        timezone_name=settings.timezone,
        db=db,
    )
    executor = ActionExecutor(db=db, tools=write_tools)
    return settings, gmail_svc, db, orchestrator, executor


def run_watch_cycle(
    gmail_svc,
    orchestrator: AgentOrchestrator,
    executor: ActionExecutor,
    limit: int = 10,
    auto_execute: bool = False,
) -> int:
    """Fetch recent emails, process unseen ones, and enqueue (or auto-execute) actions."""
    emails = get_emails(max_results=limit, service=gmail_svc)
    new_count = 0
    for email in emails:
        email_id = str(email.get("id") or "unknown")
        if orchestrator.db is not None and orchestrator.db.has_processed_email(email_id):
            continue

        new_count += 1
        try:
            res = orchestrator.process_email(email)
            print(
                f"\n[NEW EMAIL] {res.extracted.subject} (From: {res.extracted.sender})\n"
                f"  Category: {res.classification.category} | Action: {res.classification.action_category} | "
                f"Priority: {res.classification.priority}\n"
                f"  Summary: {res.classification.summary}"
            )
            if res.plan.warnings:
                print(f"  Warnings: {res.plan.warnings}")
            if res.plan.actions:
                allowed = {
                    p for p in (res.extracted.participants or [res.extracted.sender]) if "@" in p
                }
                enqueued = executor.enqueue_plan(
                    source_email_id=res.email_id,
                    plan=res.plan,
                    allowed_recipients=allowed or None,
                )
                for rec in enqueued:
                    if auto_execute:
                        executor.approvals.approve(
                            rec["action_id"], reason="Auto-approved in autonomous mode"
                        )
                        outcome = executor.execute_action(
                            rec["action_id"], allowed_recipients=allowed or None
                        )
                        print(
                            f"  [AUTO-EXECUTED] action_id={rec['action_id']} | "
                            f"type={rec['action_type']} | status={outcome['status']}"
                        )
                    else:
                        print(
                            f"  [QUEUED FOR APPROVAL] action_id={rec['action_id']} | "
                            f"type={rec['action_type']} | risk={rec['risk_level']}"
                        )
        except (LLMError, ExecutionError, PolicyViolationError, ValueError) as exc:
            print(f"\n[EMAIL/POLICY BLOCKED OR ERROR] id={email_id}: {exc}")
    return new_count


def run_watch(interval: int = 30, limit: int = 10, auto_execute: bool = False) -> None:
    """Continuously poll Gmail for new emails and process/execute actions."""
    settings, gmail_svc, _, orchestrator, executor = _init_runtime()
    profile = get_profile(service=gmail_svc)
    mode = "AUTONOMOUS (auto-execute policy-valid actions)" if auto_execute else "APPROVAL-GATED"
    print(
        f"=== {settings.app_name} Inbox Watcher [{mode}] ===\n"
        f"Account: {profile.get('emailAddress', 'unknown')} | Poll interval: {interval}s\n"
        "Press Ctrl+C to stop."
    )
    while True:
        try:
            new_count = run_watch_cycle(
                gmail_svc, orchestrator, executor, limit=limit, auto_execute=auto_execute
            )
            if new_count == 0:
                print(".", end="", flush=True)
        except Exception as exc:
            print(f"\n[WATCH RETRY] Transient poll error ({type(exc).__name__}): {exc}")
        time.sleep(interval)


def run_batch_demo(limit: int = 10, reprocess: bool = False) -> None:
    """Fetch up to `limit` emails, process read-only, store traces, and print a report."""
    settings, gmail_svc, _, orchestrator, _ = _init_runtime()
    print(f"=== {settings.app_name} Read-Only Batch Workflow (limit={limit}) ===")

    profile = get_profile(service=gmail_svc)
    print(f"Connected Gmail: {profile.get('emailAddress', 'unknown')}")

    emails = get_emails(max_results=limit, service=gmail_svc)
    report = orchestrator.process_batch(emails, reprocess=reprocess)

    print("\n=== Batch Report ===")
    print(
        f"Fetched: {report.total_fetched} | Processed: {report.processed} | "
        f"Skipped Duplicates: {report.skipped_duplicates} | Failed: {report.failed} | "
        f"Action Required: {report.action_required_count}"
    )
    print(f"Categories: {report.category_counts}")

    for idx, item in enumerate(report.items, start=1):
        print(f"\n[{idx}] {item.subject} (From: {item.sender})")
        print(f"    Status: {item.status} | Category: {item.category} | Priority: {item.priority}")
        if item.reasoning_summary:
            print(f"    Reasoning: {item.reasoning_summary}")
        if item.calendar_available is not None:
            print(f"    Calendar Available: {item.calendar_available}")
        if item.proposed_actions:
            print(f"    Proposed Actions: {item.proposed_actions}")
        if item.warnings:
            print(f"    Warnings: {item.warnings}")
        if item.error:
            print(f"    Error: {item.error}")


def run_demo(email_index: int | None = None) -> None:
    """Run the Phase 2 CLI demo: fetch recent emails and analyze one with the AI agent."""
    settings, gmail_svc, _, orchestrator, _ = _init_runtime()
    print(f"=== {settings.app_name} Phase 2 AI Agent Demo ===")

    profile = get_profile(service=gmail_svc)
    print(f"Connected Gmail: {profile.get('emailAddress', 'unknown')}")

    emails = get_emails(max_results=5, service=gmail_svc)
    if not emails:
        print("No emails found in inbox.")
        return

    print("\n--- Recent Emails ---")
    for idx, email in enumerate(emails, start=1):
        print(f"{idx}. {email['sender']} | {email['subject']} | {email['date']}")

    if email_index is None:
        raw = input(f"\nSelect an email to analyze (1-{len(emails)}, default 1): ").strip()
        email_index = int(raw) if raw.isdigit() else 1

    if email_index < 1 or email_index > len(emails):
        print(f"Invalid selection {email_index}; defaulting to 1.")
        email_index = 1

    selected = emails[email_index - 1]
    print(f"\nAnalyzing email #{email_index}: {selected['subject']} ...")

    result = orchestrator.process_email(selected)

    print("\n=== Classification ===")
    print(result.classification.model_dump_json(indent=2))

    print("\n=== Extracted Information ===")
    print(result.extracted.model_dump_json(indent=2))

    if result.plan.calendar_check:
        print("\n=== Calendar Availability ===")
        print(result.plan.calendar_check.model_dump_json(indent=2))

    print("\n=== Proposed Action Plan ===")
    print(result.plan.model_dump_json(indent=2))

    print("\n=== Execution Trace ===")
    for step in result.trace:
        print(f"- {step.step}: {step.status} ({step.duration_ms}ms) | {step.detail}")


def _handle_approvals_cli(args) -> None:
    settings = get_settings()
    db = Database(settings.database_path)
    if args.approvals:
        pending = db.list_action_approvals(status="pending")
        if not pending:
            print("No pending approvals.")
            return
        for rec in pending:
            print(
                f"- {rec['action_id']} | {rec['action_type']} | risk={rec['risk_level']} | "
                f"reason={rec['reason']} | params={rec['parameters']}"
            )
    elif args.approve:
        _, _, _, _, executor = _init_runtime()
        rec = executor.approvals.approve(args.approve, reason="Approved via CLI")
        if not rec:
            print(f"Action '{args.approve}' not found.")
            return
        outcome = executor.execute_action(args.approve)
        print("Executed:", outcome)
    elif args.reject:
        _, _, _, _, executor = _init_runtime()
        rec = executor.approvals.reject(args.reject, reason="Rejected via CLI")
        print("Rejected:" if rec else "Not found:", args.reject)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agentware Assistant CLI")
    parser.add_argument("--email-index", type=int, default=None, help="1-based email index to analyze")
    parser.add_argument("--batch", type=int, default=None, help="Process N recent emails in batch mode")
    parser.add_argument("--reprocess", action="store_true", help="Reprocess already-seen email IDs")
    parser.add_argument("--watch", action="store_true", help="Continuously watch inbox for new emails")
    parser.add_argument("--auto", action="store_true", help="Automatically approve and execute policy-valid actions in --watch mode")
    parser.add_argument("--interval", type=int, default=30, help="Polling interval in seconds for --watch")
    parser.add_argument("--approvals", action="store_true", help="List pending action approvals")
    parser.add_argument("--approve", type=str, default=None, help="Approve and execute an action_id")
    parser.add_argument("--reject", type=str, default=None, help="Reject an action_id")
    args = parser.parse_args()

    try:
        if args.approvals or args.approve or args.reject:
            _handle_approvals_cli(args)
        elif args.watch:
            run_watch(interval=args.interval, auto_execute=args.auto)
        elif args.batch is not None:
            run_batch_demo(limit=args.batch, reprocess=args.reprocess)
        else:
            run_demo(email_index=args.email_index)
    except (AuthenticationError, LLMError, ExecutionError, PolicyViolationError) as exc:
        print(f"\n[ERROR] {exc}")
