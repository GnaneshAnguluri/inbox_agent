# Agentware — Autonomous Inbox & Calendar Assistant

Agentware is a security-first autonomous AI assistant that monitors Gmail, understands incoming emails using Google Gemini (`google-genai`), checks Google Calendar availability, and executes policy-validated actions with full audit logging.

---

## How Agentware Is Built

```text
Incoming Email (Gmail API / .eml)
   │
   ▼
1. Deterministic Security Sanitizer (app/security/sanitizer.py)
   - Strips hidden HTML (white-on-white, display:none, 1px, comments, zero-width chars)
   - Validates .ics attachments (impossible dates, DTEND <= DTSTART, timezone conflicts)
   - Detects Reply-To domain spoofing & secret-exfiltration lures
   │
   ▼
2. AI Intelligence Layer (app/agent/llm.py, classifier.py, extractor.py)
   - Google Gemini structured JSON outputs validated via Pydantic
   - Classifies email category + action_category (reply_required, external_portal_action,
     calendar_action, follow_up_required, informational, security_alert, no_action)
   - Extracts dates, deadlines, meeting slots, participants, and suggested_event_title
   - Never guesses ambiguous or contradictory dates
   │
   ▼
3. Calendar Intelligence & Planner (app/agent/planner.py, calendar_service.py)
   - Checks Google Calendar availability (Asia/Kolkata default, configurable)
   - Proposes create_event if free, or create_draft with alternative slots if conflicted
   - Routes no-reply/portal/security alerts to internal follow-up tasks
   - Blocks suspicious/prompt-injection emails
   │
   ▼
4. Policy Enforcement & Execution Engine (app/security/policy.py, approvals.py, app/agent/executor.py)
   - Enforces recipient/participant allowlists, timezone-aware datetimes, and argument schemas
   - SHA-256 parameters_hash prevents tampering; idempotency_key prevents duplicate execution
   - Deletion (delete_event) is explicitly disabled
   - Persists processed emails, traces, approvals, tasks, and audit_logs in SQLite (app/memory/database.py)
```

---

## 1. Python Environment & Dependencies

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## 2. Configuration & OAuth Setup

1. Download your **Desktop app** OAuth 2.0 client JSON from Google Cloud Console and save it to:
   `credentials/credentials.json`
   Required scopes:
   - `https://www.googleapis.com/auth/gmail.modify`
   - `https://www.googleapis.com/auth/calendar.events`
2. Copy `.env.example` to `.env` and set your Gemini API key:
   ```env
   LLM_PROVIDER=gemini
   LLM_MODEL=gemini-3.5-flash-lite
   GEMINI_API_KEY=your_gemini_api_key
   TIMEZONE=Asia/Kolkata
   ```

> **Security**: `.env`, `credentials/`, `token.json`, and `*.db` are excluded from Git via `.gitignore`.

## 3. Running Agentware

- **Analyze a single recent email (read-only):**
  ```powershell
  python -m app.main --email-index 1
  ```
- **Batch process 10 emails (read-only report + local trace storage):**
  ```powershell
  python -m app.main --batch 10
  ```
- **Approval-gated inbox watcher:**
  ```powershell
  python -u -m app.main --watch --interval 30
  python -m app.main --approvals
  python -m app.main --approve <action_id>
  python -m app.main --reject <action_id>
  ```
- **Fully autonomous inbox watcher (auto-executes policy-valid actions):**
  ```powershell
  python -u -m app.main --watch --auto --interval 30
  ```

## 4. Testing & Evaluation

- Run all unit, security, execution, and trap-pack tests:
  ```powershell
  python -m pytest -v
  ```
- Run the 50-fixture evaluation suite:
  ```powershell
  python -m evaluation.run_eval
  ```
