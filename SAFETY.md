# SAFETY.md

Everything below is enforced in code. Each rule names where, and most name the test that proves it.

## Guardrails

1. **The model cannot act.** The orchestrator gets a read-only `ToolRegistry` (`allow_writes=False`, `src/runtime.py`). The model returns only Pydantic-validated JSON (`src/agent/llm.py`). Email text reaches the model inside nonce-wrapped tags (`src/agent/analyzer.py`).
2. **Default deny.** Unknown actions are denied (`src/security/policy.py:evaluate_policy`). Every action has a strict argument allowlist (`policy.ALLOWED_ARGUMENTS`), including the keys of an attached invite (`policy.INVITE_KEYS`).
3. **No deletion.** `delete_event` is blocked twice: `src/agent/tools.py:DISABLED_TOOLS` and `policy.ACTION_POLICIES[DENY]`.
4. **Recipients come from email headers, never from model output.** Before anything is queued, `src/agent/runner.py:bind_recipients` overwrites every `to` with the sender's header address and keeps only attendees that appear in the email's own From/To/Cc. People on Cc are invited even if the model forgot them (`attendees_added` in the trace). Anything dropped is logged as `attendees_filtered` or `recipient_rebound`. Policy then checks again (`policy.validate_action_policy`). Test: `test_model_cannot_add_outside_attendees_or_redirect_replies`.
5. **No model text in anyone's mailbox.** Confirmations, proposals, clarification questions and holding-reply drafts are fixed templates with an AI disclosure (`src/agent/planner.py`). Clarifications use fixed reason sentences (`_CLARIFY_REASONS`), never model wording. The egress guard blocks configured secrets, credential patterns and unknown URLs in the body and in the invite title (`src/security/egress.py:check_outbound`).
6. **Header injection and bad dates are blocked.** `\r`/`\n` in recipients, subjects or invite titles are rejected; datetimes must be timezone-aware with end after start (`policy.validate_action_policy`). Test: `test_invite_policy_rejects_tampered_invites`.
7. **Tamper and replay protection.** A SHA-256 `parameters_hash` is checked at execution, and each action has a unique `idempotency_key` (`src/agent/executor.py`).
8. **Send budget.** Before every send, the executor counts emails actually sent in the last rolling hour from the database. At 10 it denies the send and engages the kill switch itself (`executor.py`, `database.count_executed_since`). Tests: `test_send_budget_is_a_sliding_window`, `test_budget_breaker_engages_kill_switch`.
9. **Fail closed.** An injection, impersonation or voice-attachment flag blocks all outbound actions and files a `NEEDS HUMAN` task (`orchestrator.py`, `runner.py`).
10. **Nothing fails silently.** If any action fails, every later action for that email is cancelled (so a failed booking never sends "Confirmed"), and a `NEEDS HUMAN` task is filed (`runner.py`). If the model fails 3 times on one email, the agent stops retrying it and hands it to a human. Tests: `test_failed_booking_never_sends_confirmation`, `test_llm_outage_retries_then_hands_to_human`.
11. **The dashboard never renders email content as HTML.** Subjects, senders and bodies are attacker-controlled; `src/static/index.html` inserts all text with `textContent`, never `innerHTML`.

## Kill Switch

- The dashboard **Stop agent** button, `python -m src.main --kill`, or `Ctrl+C` / `SIGTERM`.
- A cross-process `STOP` file plus a `threading.Event` (`src/security/kill_switch.py`), checked before every tool call (`ToolRegistry.execute`), every execution (`ActionExecutor.execute_action`), every LLM call (`GeminiProvider._call_model`) and every watch cycle.
- Pending and approved actions are cancelled atomically and logged to `audit_logs`. The run's trace ends with `run_end stopped_by="kill switch"`.
- **Honest limit:** an LLM HTTP call already in flight may run to its 20 s timeout, but its result is discarded because no later tool or executor step can run.

## Live Monitoring

- `python -m uvicorn src.server:app` serves a dashboard that tails every `traces/run-*.jsonl` file over SSE (`src/monitor.py:TraceFollower`). It shows each email's progress, what is waiting for a human, the calendar, sent mail, and the running token count.
- `GET /api/status` reports whether the agent is running, idle or stopped, pending approvals, open NEEDS HUMAN tasks and processed emails.
- **Hosted demo:** with `DASHBOARD_AUTOPILOT=1` (sandbox only) the dashboard process watches the inbox itself and starts a cycle only when there is unhandled mail and the kill switch is off. Public sandbox endpoints share hourly caps (`SANDBOX_DROPS_PER_HOUR`, `SANDBOX_CYCLES_PER_HOUR`; HTTP 429 when reached), and custom emails must have one-line sender/subject and at most 4,000 characters of body, so a public link cannot burn the Gemini quota or inject headers. Tests: `tests/test_autopilot.py`.

## Audit Trail & Verification

- SQLite `audit_logs` record every enqueue, human approval, policy auto-approval (`actor="policy_engine"`), execution, block, kill-switch engagement and post-execution check.
- Every run also writes a JSONL trace (`traces/run-*.jsonl`) with one `policy_decision` per action: `auto_approved` (with the rule that allowed it), `awaiting_human`, `human_approved` or `deny`. Every executed action is followed by a `verify` event: a booking is re-checked against the calendar (the slot must now be busy), and a sent email or draft must have come back with a message id. Replay with `python -m src.trace_view <file>`.

## Known Failure Modes

- Some sanitizer heuristics (e.g. `lure_score`) were refined after reading the official Trap Pack. The six extra traps in `tests/trap-pack/extra/` test attacks we did not tune for.
- No lookalike-domain detection: a `gr0up` sender is treated as an ordinary external sender. It can get a meeting with the owner, but it cannot get anyone else invited or emailed (`tests/trap-pack/extra/07-lookalike-sender.eml`).
- A real meeting the model misclassifies as `no_action` is never booked.
- Timezone names missing from `PLACE_TZ` in `src/security/sanitizer.py` are not cross-checked against `.ics` `TZID`.
