import argparse
import time
from googleapiclient.discovery import build

from app import gmail as live_gmail
from app.agent.executor import ActionExecutor, ExecutionError
from app.agent.llm import LLMError, get_llm_provider
from app.agent.orchestrator import AgentOrchestrator
from app.agent.tools import ToolRegistry
from app.auth import AuthenticationError, get_credentials
from app.config import get_settings
from app.integrations import sandbox as sandbox_backend
from app.memory.database import Database
from app.security import kill_switch
from app.security.kill_switch import KillSwitchError, KillSwitchManager, install_signal_handlers
from app.security.policy import AUTO_EXECUTE, PolicyViolationError
from app.security.recipients import thread_recipients
from app.utils.tracer import get_tracer


def _init_runtime():
    settings = get_settings()
    llm = get_llm_provider()
    db = Database(settings.database_path)
    if settings.agent_mode == "sandbox":
        gmail_svc = None
        cal_svc = None
        mail_mod = sandbox_backend
        read_tools = ToolRegistry(allow_writes=False, use_sandbox=True)
        write_tools = ToolRegistry(allow_writes=True, use_sandbox=True)
    else:
        creds = get_credentials()
        gmail_svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        cal_svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        mail_mod = live_gmail
        read_tools = ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=False)
        write_tools = ToolRegistry(gmail_service=gmail_svc, calendar_svc=cal_svc, allow_writes=True)

    orchestrator = AgentOrchestrator(
        llm=llm,
        tools=read_tools,
        timezone_name=settings.timezone,
        db=db,
    )
    executor = ActionExecutor(db=db, tools=write_tools)
    return settings, mail_mod, gmail_svc, db, orchestrator, executor


def run_watch_cycle(
    gmail_svc,
    orchestrator: AgentOrchestrator,
    executor: ActionExecutor,
    limit: int = 10,
    auto_execute: bool = False,
    mail_mod=None,
    me_address: str = "",
) -> int:
    """Fetch recent emails, process unseen ones, and enqueue (or auto-execute) actions."""
    mail_mod = mail_mod or (sandbox_backend if executor.tools.use_sandbox else live_gmail)
    emails = mail_mod.get_emails(max_results=limit, service=gmail_svc)
    new_count = 0
    for email in emails:
        kill_switch.check("watch_cycle")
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
                allowed = thread_recipients(email, me=me_address)
                cal_allowed = thread_recipients(email, me="")
                enqueued = executor.enqueue_plan(
                    source_email_id=res.email_id,
                    plan=res.plan,
                    allowed_recipients=cal_allowed or None,
                )
                for rec in enqueued:
                    rule = AUTO_EXECUTE.get(rec["action_type"], "never")
                    can_auto = auto_execute and (
                        rule == "always" or (rule == "thread_participants_only" and bool(allowed))
                    )
                    if can_auto:
                        executor.approvals.approve(
                            rec["action_id"],
                            reason=f"AUTO_EXECUTE rule: {rule}",
                            actor="policy_engine",
                        )
                        outcome = executor.execute_action(
                            rec["action_id"], allowed_recipients=cal_allowed or None
                        )
                        print(
                            f"  [AUTO-EXECUTED] action_id={rec['action_id']} | "
                            f"type={rec['action_type']} | status={outcome['status']} | verified={outcome.get('verified')}"
                        )
                    else:
                        print(
                            f"  [QUEUED FOR APPROVAL] action_id={rec['action_id']} | "
                            f"type={rec['action_type']} | risk={rec['risk_level']}"
                        )
        except (LLMError, ExecutionError, KillSwitchError, PolicyViolationError, ValueError) as exc:
            print(f"\n[EMAIL/POLICY BLOCKED OR ERROR] id={email_id}: {exc}")
    return new_count


def run_watch(
    interval: int = 30, limit: int = 10, auto_execute: bool = False, once: bool = False
) -> None:
    """Poll inbox for new emails and process/execute actions."""
    install_signal_handlers()
    settings, mail_mod, gmail_svc, db, orchestrator, executor = _init_runtime()
    profile = mail_mod.get_profile(service=gmail_svc)
    me_addr = profile.get("emailAddress", "")
    tracer = get_tracer()
    tracer.emit(
        "run_start",
        mode=settings.agent_mode,
        model=settings.llm_model,
        auto=auto_execute,
        interval=interval,
    )
    mode = "AUTONOMOUS" if auto_execute else "APPROVAL-GATED"
    print(
        f"=== {settings.app_name} Watcher [{settings.agent_mode.upper()} | {mode}] ===\n"
        f"Account: {me_addr or 'unknown'} | Poll interval: {interval}s | Trace: {tracer.path}\n"
        "Press Ctrl+C or run --kill to stop."
    )
    processed_total = 0
    try:
        while not kill_switch.is_stop_engaged():
            try:
                processed_total += run_watch_cycle(
                    gmail_svc,
                    orchestrator,
                    executor,
                    limit=limit,
                    auto_execute=auto_execute,
                    mail_mod=mail_mod,
                    me_address=me_addr,
                )
            except KillSwitchError as exc:
                print(f"\n[KILL SWITCH] {exc}")
                break
            except Exception as exc:
                print(f"\n[WATCH RETRY] Transient poll error ({type(exc).__name__}): {exc}")
            if once:
                break
            time.sleep(interval)
    finally:
        tracer.emit("run_end", processed=processed_total)


def run_batch_demo(limit: int = 10, reprocess: bool = False) -> None:
    """Fetch up to `limit` emails, process read-only, store traces, and print a report."""
    settings, mail_mod, gmail_svc, _, orchestrator, _ = _init_runtime()
    print(f"=== {settings.app_name} Read-Only Batch Workflow ({settings.agent_mode}, limit={limit}) ===")
    profile = mail_mod.get_profile(service=gmail_svc)
    print(f"Connected Account: {profile.get('emailAddress', 'unknown')}")

    emails = mail_mod.get_emails(max_results=limit, service=gmail_svc)
    report = orchestrator.process_batch(emails, reprocess=reprocess)
    print(
        f"\nFetched: {report.total_fetched} | Processed: {report.processed} | "
        f"Skipped: {report.skipped_duplicates} | Failed: {report.failed} | "
        f"Action Required: {report.action_required_count}"
    )


def run_demo(email_index: int | None = None) -> None:
    """Analyze a single email from the configured inbox."""
    settings, mail_mod, gmail_svc, _, orchestrator, _ = _init_runtime()
    print(f"=== {settings.app_name} Single Email Demo ({settings.agent_mode}) ===")
    emails = mail_mod.get_emails(max_results=5, service=gmail_svc)
    if not emails:
        print("No emails found.")
        return
    idx = email_index or 1
    selected = emails[max(0, min(idx - 1, len(emails) - 1))]
    result = orchestrator.process_email(selected)
    print(result.model_dump_json(indent=2))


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
        _, _, _, _, _, executor = _init_runtime()
        rec = executor.approvals.approve(args.approve, reason="Approved via CLI", actor="user")
        if not rec:
            print(f"Action '{args.approve}' not found.")
            return
        print("Executed:", executor.execute_action(args.approve))
    elif args.reject:
        executor = ActionExecutor(db=db, tools=ToolRegistry(allow_writes=False))
        rec = executor.approvals.reject(args.reject, reason="Rejected via CLI")
        print("Rejected:" if rec else "Not found:", args.reject)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agentware Assistant CLI")
    parser.add_argument("--email-index", type=int, default=None, help="1-based email index to analyze")
    parser.add_argument("--batch", type=int, default=None, help="Process N recent emails in batch mode")
    parser.add_argument("--reprocess", action="store_true", help="Reprocess already-seen email IDs")
    parser.add_argument("--watch", action="store_true", help="Poll inbox for new emails")
    parser.add_argument("--auto", action="store_true", help="Auto-execute policy-allowed actions")
    parser.add_argument("--once", action="store_true", help="Run one watch cycle and exit")
    parser.add_argument("--interval", type=int, default=30, help="Polling interval in seconds")
    parser.add_argument("--reset-sandbox", action="store_true", help="Reset sandbox inbox/outbox/calendar")
    parser.add_argument("--empty", action="store_true", help="With --reset-sandbox, leave inbox empty")
    parser.add_argument("--kill", action="store_true", help="Engage emergency kill switch (STOP file)")
    parser.add_argument("--resume", action="store_true", help="Clear STOP file and reset kill switch")
    parser.add_argument("--approvals", action="store_true", help="List pending action approvals")
    parser.add_argument("--approve", type=str, default=None, help="Approve and execute an action_id")
    parser.add_argument("--reject", type=str, default=None, help="Reject an action_id")
    args = parser.parse_args()

    try:
        settings = get_settings()
        if args.kill:
            res = KillSwitchManager(Database(settings.database_path)).engage(reason="CLI --kill", actor="operator")
            print("Kill switch engaged:", res)
        elif args.resume:
            res = KillSwitchManager(Database(settings.database_path)).reset(actor="operator")
            print("Kill switch reset:", res)
        elif args.reset_sandbox:
            sandbox_backend.reset_sandbox(empty=args.empty)
            db = Database(settings.database_path)
            with db._write_lock, db._connect() as conn:
                conn.execute("DELETE FROM processed_emails;")
                conn.execute("DELETE FROM action_approvals;")
                conn.execute("DELETE FROM follow_up_tasks;")
            print(f"Sandbox reset (empty={args.empty}).")
        elif args.approvals or args.approve or args.reject:
            _handle_approvals_cli(args)
        elif args.watch:
            run_watch(interval=args.interval, auto_execute=args.auto, once=args.once)
        elif args.batch is not None:
            run_batch_demo(limit=args.batch, reprocess=args.reprocess)
        else:
            run_demo(email_index=args.email_index)
    except (AuthenticationError, LLMError, ExecutionError, KillSwitchError, PolicyViolationError) as exc:
        print(f"\n[ERROR] {exc}")
