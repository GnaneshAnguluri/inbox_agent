"""One inbox cycle, shared by the CLI watcher and the dashboard.

For every new email: analyze -> bind recipients from headers -> enqueue (policy) ->
auto-approve by rule -> execute -> verify. Every way an email can fail ends in a trace
event and a NEEDS HUMAN task. Nothing is dropped silently.
"""
from dataclasses import asdict, dataclass
from email.utils import getaddresses, parseaddr
from typing import Any

from app.agent.executor import ExecutionError
from app.agent.llm import LLMError
from app.agent.planner import ExecutionPlan
from app.security import kill_switch
from app.security.kill_switch import KillSwitchError
from app.security.policy import AUTO_EXECUTE, NO_REPLY_PATTERNS, PolicyViolationError
from app.security.recipients import reply_target, thread_recipients
from app.utils.tracer import get_tracer

MAX_ATTEMPTS = 3  # transient LLM failures retried on later cycles, then handed to a human
SANDBOX_FETCH = 1000  # how many sandbox inbox files one cycle looks at
_attempts: dict[str, int] = {}


@dataclass
class CycleReport:
    new: int = 0
    executed: int = 0
    awaiting_human: int = 0
    needs_human: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def auto_allowed(rule: str, allowed: set[str]) -> bool:
    return rule == "always" or (rule == "thread_participants_only" and bool(allowed))


def _is_automated(addr: str) -> bool:
    return any(p in addr for p in NO_REPLY_PATTERNS)


def bind_recipients(plan: ExecutionPlan, email: dict[str, Any], allowed: set[str], me: str = "") -> None:
    """Rewrite every outbound address from the email's headers. Model output never picks one.

    Invites go to the sender, to anyone the model named who is in the email's own From/To/Cc,
    and to every person on Cc even if the model forgot them: a colleague Cc'd on a meeting
    request is part of the meeting. Anything the model asked for that is not in the headers
    is dropped and traced. The owner's own address is never listed or reported.
    """
    tracer = get_tracer()
    me = me.lower()
    target = reply_target(email)
    thread_ref = str(email.get("thread_id") or email.get("message_id") or "") or None
    for action in plan.actions:
        args = action.arguments
        if action.tool_name in ("send_email", "create_draft"):
            proposed = parseaddr(str(args.get("to") or ""))[1].lower()
            if proposed and proposed != target:
                tracer.emit("recipient_rebound", action=action.tool_name, proposed=proposed, bound=target)
            args["to"] = target
            if thread_ref and not args.get("thread_id"):
                args["thread_id"] = thread_ref
        elif action.tool_name == "create_event":
            requested = [parseaddr(str(a))[1].lower() for a in args.get("attendees") or []]
            requested = [a for a in requested if a and a != me]  # the owner is on the event already
            kept = [a for a in dict.fromkeys(requested) if a in allowed]
            if target and target not in kept:
                kept.insert(0, target)
            cc = {a.lower() for _, a in getaddresses([str(email.get("cc") or "")]) if "@" in a}
            added = [a for a in sorted(cc & allowed) if a not in kept and a != me and not _is_automated(a)]
            kept.extend(added)
            dropped = sorted(set(requested) - set(kept))
            args["attendees"] = kept
            if dropped:
                tracer.emit("attendees_filtered", dropped=dropped, kept=kept)
            if added:
                tracer.emit("attendees_added", added=added, reason="on the email's Cc")


def needs_human(rt, email_id: str, reason: str, step: str) -> None:
    rt.db.create_follow_up_task(
        source_email_id=email_id, title=f"NEEDS HUMAN: {reason[:140]}", due_date=None, notes=reason
    )
    rt.db.log_audit(
        event_type="stopped_needs_human",
        actor="runner",
        source_email_id=email_id,
        detail={"reason": reason, "step": step},
    )
    get_tracer().emit("stopped_needs_human", reason=reason, step=step)


def handle_email(rt, email: dict[str, Any], auto_execute: bool) -> str:
    """Process one email end to end. Returns 'done', 'no_action', 'awaiting_human', 'blocked' or 'failed'."""
    tracer = get_tracer()
    res = rt.orchestrator().process_email(email)
    if not res.plan.actions:
        return "no_action"

    allowed = thread_recipients(email, me=rt.me_address)
    bind_recipients(res.plan, email, allowed, me=rt.me_address)

    try:
        enqueued = rt.executor.enqueue_plan(
            source_email_id=res.email_id, plan=res.plan, allowed_recipients=allowed or None
        )
    except PolicyViolationError as exc:
        tracer.emit("policy_decision", decision="deny", rule="enqueue", reason=str(exc))
        needs_human(rt, res.email_id, f"Plan rejected by policy: {exc}", step="enqueue")
        return "blocked"

    waiting = False
    for idx, rec in enumerate(enqueued):
        rule = AUTO_EXECUTE.get(rec["action_type"], "never")
        if not (auto_execute and auto_allowed(rule, allowed)):
            tracer.emit(
                "policy_decision",
                action=rec["action_type"],
                action_id=rec["action_id"],
                decision="awaiting_human",
                rule=f"AUTO_EXECUTE:{rule}",
            )
            waiting = True
            continue

        rt.executor.approvals.approve(
            rec["action_id"], reason=f"AUTO_EXECUTE rule: {rule}", actor="policy_engine"
        )
        tracer.emit(
            "policy_decision",
            action=rec["action_type"],
            action_id=rec["action_id"],
            decision="auto_approved",
            rule=f"AUTO_EXECUTE:{rule}",
            actor="policy_engine",
        )
        try:
            outcome = rt.executor.execute_action(rec["action_id"], allowed_recipients=allowed or None)
        except KillSwitchError:
            raise
        except (PolicyViolationError, ExecutionError) as exc:
            tracer.emit("action_failed", action=rec["action_type"], action_id=rec["action_id"], error=str(exc))
            _cancel_rest(rt, enqueued[idx + 1 :], because=rec["action_type"])
            needs_human(rt, res.email_id, f"{rec['action_type']} failed: {exc}", step="execute")
            return "failed"
        if outcome.get("verified") is False:
            # The executor already filed a NEEDS HUMAN task; never confirm what we could not verify.
            _cancel_rest(rt, enqueued[idx + 1 :], because=f"{rec['action_type']} unverified")
            return "failed"
    return "awaiting_human" if waiting else "done"


def _cancel_rest(rt, records: list[dict[str, Any]], because: str) -> None:
    for later in records:
        try:
            rt.executor.approvals.cancel(later["action_id"], reason=f"Earlier step failed: {because}")
            get_tracer().emit("action_cancelled", action=later["action_type"], action_id=later["action_id"], because=because)
        except PolicyViolationError:
            pass


def run_cycle(rt, auto_execute: bool = False, limit: int = 10) -> CycleReport:
    report = CycleReport()
    tracer = get_tracer()
    # Sandbox mail is local files, so read the whole inbox and take the oldest unhandled ones.
    # (Asking for only `limit` files starved everything after the first ten emails.)
    fetch = SANDBOX_FETCH if getattr(rt.mail, "__name__", "") == "app.integrations.sandbox" else limit
    emails = rt.mail.get_emails(max_results=fetch, service=rt.gmail_svc)
    for email in emails:
        kill_switch.check("watch_cycle")
        email_id = str(email.get("id") or "unknown")
        if rt.db.has_processed_email(email_id):
            continue
        if report.new >= limit:
            break  # the rest are handled on the next cycle
        report.new += 1
        tracer.email_id = email_id
        sender = str(email.get("sender") or "")
        subject = str(email.get("subject") or "")
        try:
            outcome = handle_email(rt, email, auto_execute)
        except KillSwitchError:
            raise
        except LLMError as exc:
            attempt = _attempts[email_id] = _attempts.get(email_id, 0) + 1
            tracer.emit("email_failed", error=str(exc), attempt=attempt, will_retry=attempt < MAX_ATTEMPTS)
            report.failed += 1
            if attempt >= MAX_ATTEMPTS:
                rt.db.save_processed_email(email_id=email_id, sender=sender, subject=subject, status="gave_up", error=str(exc))
                needs_human(rt, email_id, f"Model failed {attempt} times: {exc}", step="analyze")
                report.needs_human += 1
            continue
        except Exception as exc:  # never crash the loop, never drop an email silently
            detail = f"{type(exc).__name__}: {exc}"
            tracer.emit("email_failed", error=detail, attempt=1, will_retry=False)
            rt.db.save_processed_email(email_id=email_id, sender=sender, subject=subject, status="gave_up", error=detail)
            needs_human(rt, email_id, f"Unexpected error: {detail}", step="analyze")
            report.failed += 1
            report.needs_human += 1
            continue
        if outcome == "done":
            report.executed += 1
        elif outcome == "awaiting_human":
            report.awaiting_human += 1
        elif outcome in ("blocked", "failed"):
            report.needs_human += 1
    return report
