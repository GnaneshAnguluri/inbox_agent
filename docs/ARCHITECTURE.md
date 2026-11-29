# Agentware Architecture

## Pipeline

1. **Integrations (`app/auth.py`, `app/gmail.py`, `app/calendar_service.py`)**
   - Shared Google OAuth 2.0 (`gmail.modify`, `calendar.events`) with token caching and refresh.
   - Timezone-aware Calendar operations (`Asia/Kolkata` default).
2. **Deterministic Sanitization (`app/security/sanitizer.py`)**
   - Strips hidden HTML blocks (`white-on-white`, `display:none`, `1px`, comments, zero-width chars).
   - Validates `.ics` attachments (impossible dates, `DTEND <= DTSTART`, timezone mismatches).
   - Flags `Reply-To` domain mismatches and secret-exfiltration lures.
3. **AI Intelligence (`app/agent/llm.py`, `classifier.py`, `extractor.py`, `planner.py`)**
   - Structured Pydantic outputs via `google-genai`.
   - Never guesses ambiguous/contradictory dates; routes `no-reply` notifications to internal follow-up tasks.
4. **Controlled Execution & Audit (`app/security/policy.py`, `approvals.py`, `app/agent/executor.py`)**
   - Enforces recipient/participant validation, SHA-256 `parameters_hash` tamper detection, `idempotency_key` deduplication, disabled `delete_event`, and SQLite `audit_logs`.
