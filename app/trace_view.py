"""Human-readable replay of a JSONL trace: python -m app.trace_view traces/run-*.jsonl"""
import json
import sys
from typing import Any


def _result(e: dict[str, Any]) -> str:
    if e.get("error"):
        return f"ERROR {e['error']}"
    r = e.get("result")
    if isinstance(r, dict):
        if "is_available" in r:
            return f"available={r['is_available']} busy={len(r.get('busy') or [])}"
        if e.get("name") == "send_email":
            args = e.get("args") or {}
            invite = " +invite.ics" if args.get("invite") else ""
            return f"to={args.get('to')}{invite} id={r.get('id')}"
        if e.get("name") == "create_event":
            return f"{r.get('summary')} {r.get('start')} attendees={r.get('attendees')}"
        return f"id={r.get('id', '?')}"
    return ""


def describe(e: dict[str, Any]) -> str:
    t = e.get("type")
    if t == "run_start":
        return f"mode={e.get('mode')} model={e.get('model')} auto={e.get('auto')}"
    if t == "email_received":
        return f"from {e.get('sender')} | {e.get('subject')}"
    if t == "sanitize":
        warnings = e.get("warnings") or []
        return "clean" if not warnings else "FLAGGED: " + "; ".join(warnings)[:140]
    if t == "llm_call":
        return f"{e.get('schema')} {e.get('latency_ms')}ms {e.get('prompt_tokens')}->{e.get('output_tokens')} tokens"
    if t == "plan":
        return ", ".join(a["tool"] for a in e.get("actions") or []) or "no actions"
    if t == "tool_call":
        return f"{e.get('name')} -> {_result(e)}"
    if t == "action_queued":
        return f"{e.get('action')} (risk {e.get('risk')})"
    if t == "policy_decision":
        return f"{e.get('action', '')} {str(e.get('decision', '')).upper()} [{e.get('rule', '')}] {e.get('reason', '')}".strip()
    if t == "verify":
        return f"{e.get('action')} {'PASSED' if e.get('passed') else 'FAILED'}"
    if t == "attendees_added":
        return f"invited from Cc: {e.get('added')}"
    if t == "attendees_filtered":
        return f"dropped {e.get('dropped')} kept {e.get('kept')}"
    if t == "recipient_rebound":
        return f"{e.get('proposed')} -> {e.get('bound')}"
    if t in ("action_failed", "email_failed"):
        return f"{e.get('action', '')} {e.get('error')}".strip()
    if t == "action_cancelled":
        return f"{e.get('action')} because {e.get('because')}"
    if t == "stopped_needs_human":
        return e.get("reason") or "; ".join(e.get("warnings") or [])[:140]
    if t == "kill_switch":
        return f"{e.get('reason')} (cancelled {e.get('cancelled_actions')})"
    if t == "run_end":
        keys = ("emails", "auto_approved", "verified", "blocked", "needs_human", "llm_calls")
        return ", ".join(f"{k}={e.get(k)}" for k in keys if k in e) + f" stopped_by={e.get('stopped_by')}"
    return ""


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python -m app.trace_view <traces/run-*.jsonl>")
        sys.exit(1)
    with open(sys.argv[1], encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            e = json.loads(line)
            print(f"{e['ts'][11:19]} #{e['seq']:<3} {(e.get('email_id') or '-'):<20} {e['type']:<20} {describe(e)}")


if __name__ == "__main__":
    main()
