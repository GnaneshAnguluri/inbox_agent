import argparse
import time

from app import gmail as live_gmail
from app.agent.executor import ActionExecutor, ExecutionError
from app.agent.llm import LLMError
from app.agent.orchestrator import AgentOrchestrator
from app.agent.runner import run_cycle
from app.agent.tools import ToolRegistry
from app.auth import AuthenticationError
from app.config import get_settings
from app.integrations import sandbox as sandbox_backend
from app.memory.database import Database
from app.runtime import Runtime, build_runtime
from app.security import kill_switch
from app.security.kill_switch import KillSwitchError, KillSwitchManager, install_signal_handlers
from app.security.policy import PolicyViolationError
from app.utils.tracer import get_tracer


def _init_runtime():
    """Backward-compatible tuple for older callers; new code uses build_runtime()."""
    rt = build_runtime()
    return rt.settings, rt.mail, rt.gmail_svc, rt.db, rt.orchestrator(), rt.executor


def run_watch_cycle(
    gmail_svc,
    orchestrator: AgentOrchestrator,
    executor: ActionExecutor,
    limit: int = 10,
    auto_execute: bool = False,
    mail_mod=None,
    me_address: str = "",
) -> int:
    """Compatibility wrapper around app.agent.runner.run_cycle. Returns the number of new emails."""
    mail_mod = mail_mod or (sandbox_backend if executor.tools.use_sandbox else live_gmail)
    rt = Runtime(
        settings=get_settings(),
        mail=mail_mod,
        gmail_svc=gmail_svc,
        cal_svc=None,
        db=orchestrator.db or executor.db,
        read_tools=orchestrator.tools,
        write_tools=executor.tools,
        executor=executor,
        me_address=me_address,
        llm=orchestrator.llm,
        _orchestrator=orchestrator,
    )
    return run_cycle(rt, auto_execute=auto_execute, limit=limit).new


def run_watch(
    interval: int = 30, limit: int = 10, auto_execute: bool = False, once: bool = False
) -> None:
    """Poll the inbox, process new emails and execute policy-allowed actions."""
    install_signal_handlers()
    rt = build_runtime()
    tracer = get_tracer()
    tracer.emit(
        "run_start",
        mode=rt.settings.agent_mode,
        model=rt.settings.llm_model,
        auto=auto_execute,
        interval=interval,
        me=rt.me_address,
    )
    mode = "AUTONOMOUS" if auto_execute else "APPROVAL-GATED"
    print(
        f"=== {rt.settings.app_name} Watcher [{rt.settings.agent_mode.upper()} | {mode}] ===\n"
        f"Account: {rt.me_address or 'unknown'} | Poll interval: {interval}s | Trace: {tracer.path}\n"
        "Stop it any time: Ctrl+C, `python -m app.main --kill`, or the dashboard button."
    )
    stop_reason = "completed"
    try:
        while True:
            if kill_switch.is_stop_engaged():
                stop_reason = "kill switch"
                break
            try:
                report = run_cycle(rt, auto_execute=auto_execute, limit=limit)
                if report.new:
                    print(f"[CYCLE] {report.as_dict()}")
                else:
                    print(".", end="", flush=True)
            except KillSwitchError as exc:
                stop_reason = "kill switch"
                print(f"\n[KILL SWITCH] {exc}")
                break
            except Exception as exc:
                tracer.emit("cycle_error", error=f"{type(exc).__name__}: {exc}")
                print(f"\n[WATCH RETRY] Transient poll error ({type(exc).__name__}): {exc}")
            if once:
                break
            time.sleep(interval)
    finally:
        if stop_reason == "kill switch" and not rt.db.is_kill_switch_active("global"):
            # Ctrl+C / SIGTERM only wrote the STOP file: also cancel queued actions and audit it.
            reason = (
                kill_switch.STOP_FILE.read_text(encoding="utf-8")
                if kill_switch.STOP_FILE.exists()
                else "signal"
            )
            KillSwitchManager(rt.db).engage(reason=reason or "signal", actor="operator")
        tracer.email_id = None
        summary = tracer.summary()
        tracer.emit("run_end", stopped_by=stop_reason, **summary)
        print(
            f"\n=== Watcher stopped ({stop_reason}). {summary['emails']} emails, "
            f"{summary['auto_approved']} actions auto-approved, {summary['verified']} verified, "
            f"{summary['needs_human']} left for a human. Trace: {tracer.path} ==="
        )


def run_batch_demo(limit: int = 10, reprocess: bool = False) -> None:
    """Fetch up to `limit` emails, process read-only, store traces, and print a report."""
    rt = build_runtime()
    settings, mail_mod, gmail_svc, orchestrator = rt.settings, rt.mail, rt.gmail_svc, rt.orchestrator()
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
    rt = build_runtime()
    settings, mail_mod, gmail_svc, orchestrator = rt.settings, rt.mail, rt.gmail_svc, rt.orchestrator()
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
        executor = build_runtime().executor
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
    parser = argparse.ArgumentParser(description="Inbox Agent Assistant CLI")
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
