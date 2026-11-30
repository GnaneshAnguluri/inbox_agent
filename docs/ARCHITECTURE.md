# Inbox Agent Architecture

## One runtime, three entry points

`src/runtime.py:build_runtime()` builds the mail backend (sandbox files or Gmail), the calendar, the database, a read-only tool registry for the model and a write-enabled registry for the executor. The CLI watcher (`src/main.py`), the dashboard (`src/server.py`) and the trap runner (`scripts/run_traps.py`) all use it, so a demo, a trap run and a live run take the same code path. Nothing in `src/` uses mocks.

## One cycle (`src/agent/runner.py:run_cycle`)

1. **Fetch** unprocessed emails (an email counts as processed once it is handled or given up on).
2. **Sanitize** (`src/security/sanitizer.py`): strip hidden HTML (white-on-white, `display:none`, 1 px, comments, zero-width characters), validate `.ics` attachments (impossible dates, `DTEND <= DTSTART`, time-zone mismatches), flag `Reply-To` domain mismatches and secret-exfiltration lures. A spoofed or exfiltration email stops here: no LLM call, a `NEEDS HUMAN` task.
3. **Analyze** (`src/agent/analyzer.py`): one structured Gemini call inside nonce-wrapped tags, validated as `EmailAnalysis`. Up to 3 attempts across cycles, then `gave_up` and a task for a human.
4. **Plan** (`src/agent/planner.py`): deterministic. Free slot: book, reply with an invite, file a follow-up. Busy slot: propose two free slots inside working hours (09:00-18:00, weekdays, owner time zone), written for people ("Wed 02 Dec, 16:00-17:00 IST"). Ambiguous date: ask the sender with fixed reason sentences. Every outbound body is a template.
5. **Bind recipients** (`runner.bind_recipients`): `to` becomes the sender's header address; attendees are cut down to the addresses in the email's From/To/Cc. Every change is a trace event.
6. **Queue and decide** (`src/security/approvals.py`, `policy.py`): each action is queued with a parameters hash and idempotency key, then `auto_approved` by the policy table, `awaiting_human`, or `deny`.
7. **Execute and verify** (`src/agent/executor.py`): policy and egress checks run again at execution, the rolling-hour send budget is checked against the database, then the tool runs and `_verify` checks the result. If anything fails, the rest of that email's actions are cancelled and a `NEEDS HUMAN` task is filed.

## Usefulness pieces

- `src/agent/invite.py`: `human_slot` for readable times and `build_ics` for a `METHOD:REQUEST` invite. Sandbox and Gmail both attach it as `invite.ics`.
- Sandbox replies carry `In-Reply-To` and `References` set to the original Message-ID. In live mode the reply is sent with the Gmail `threadId`, so it stays in the owner's Gmail thread.

## Observability

- `src/utils/tracer.py`: one JSONL file per run in `traces/` (or `TRACE_DIR`), with per-run counts and token totals in `run_end`.
- `src/monitor.py`: `TraceFollower` tails every trace file by byte offset (safe with half-written lines) and feeds the dashboard's SSE stream.
- `src/trace_view.py`: readable replay of a trace file.

## Integrations

- `src/auth.py`, `src/gmail.py`, `src/calendar_service.py`: Google OAuth 2.0 (`gmail.modify`, `calendar.events`) with token caching and refresh; time-zone-aware calendar calls (`Asia/Kolkata` by default).
- `src/integrations/sandbox.py`: the same interface over `.eml` files and `calendar.json`.
