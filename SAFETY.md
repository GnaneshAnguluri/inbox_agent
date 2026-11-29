# SAFETY.md

Everything below is enforced in code. Each rule names where.

## Guardrails
1. **The model cannot act.** The orchestrator receives a read-only `ToolRegistry` (`allow_writes=False`, `app/main.py`). The model returns only Pydantic-validated JSON (`app/agent/llm.py`).
2. **Default deny.** Unknown actions are denied (`app/security/policy.py:evaluate_policy`). Every action has a strict argument allowlist (`policy.ALLOWED_ARGUMENTS`).
3. **No deletion.** `delete_event` is blocked twice: `app/agent/tools.py:DISABLED_TOOLS` and `policy.ACTION_POLICIES[DENY]`.
4. **Recipients come from email headers, never from model output** (`app/security/recipients.py:thread_recipients`, `reply_target`). Calendar attendees must be thread participants (`policy.validate_action_policy`).
5. **Outbound text is templated.** Confirmation, proposal, and clarification replies use fixed templates with AI disclosure (`app/agent/planner.py`). The egress guard blocks configured secrets, credential patterns, and unknown URLs (`app/security/egress.py:check_outbound`).
6. **Header injection & bad dates are blocked.** `\r`/`\n` in recipients/subjects are rejected; datetimes must be timezone-aware with `end_time > start_time` (`policy.validate_action_policy`).
7. **Tamper and replay protection.** A SHA-256 `parameters_hash` is verified at execution, and each action has a unique `idempotency_key` (`app/agent/executor.py`).
8. **Rate limit / budget breaker.** More than `MAX_SENDS_PER_HOUR` (10) sends engages the kill switch automatically (`executor.py`).
9. **Fail closed.** An injection, impersonation, or voice attachment flag blocks outbound actions and files a `NEEDS HUMAN` task (`orchestrator.py`, `executor.py`).

## Kill Switch
- `python -m app.main --kill`, the Dashboard **EMERGENCY KILL SWITCH** button, or `Ctrl+C` (`SIGINT`/`SIGTERM`).
- Uses a cross-process `STOP` file + `threading.Event` (`app/security/kill_switch.py`), checked before every tool call (`ToolRegistry.execute`), every execution (`ActionExecutor.execute_action`), every LLM call (`GeminiProvider._call_model`), and every watch cycle.
- Pending and approved actions are atomically cancelled and logged to `audit_logs`.
- **Honest limit:** An LLM HTTP call already in flight may finish up to its 20s timeout, but its result is discarded because no subsequent tool or executor step can run.

## Audit Trail & Verification
- SQLite `audit_logs` record every enqueue, human approval, policy auto-approval (`actor="policy_engine"`), execution, block, and post-execution `_verify()` check.
- Every run also writes a JSONL trace to `traces/run-*.jsonl`; replay it with `python -m app.trace_view <file>`.

## Known Failure Modes
- Some sanitizer heuristics (e.g. `lure_score`) were refined after inspecting the Trap Pack; structural guarantees (read-only LLM, header-only allowlists, templated replies, egress guard) do not depend on them.
- A real meeting misclassified as `no_action` by the LLM is never booked.
- Timezone names missing from `PLACE_TZ` in `app/security/sanitizer.py` are not cross-checked against `.ics` `TZID`.
