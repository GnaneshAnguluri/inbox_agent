# Agentware: An Inbox Agent You Can Leave Running Overnight

It reads every meeting request, checks your calendar, books free slots inside working hours (or proposes free alternatives on a conflict), replies in the same thread with a real calendar invite attached and an AI disclosure, and files a follow-up task. When an email tries to give it orders, it stops and leaves that email for you.

**Track:** Inbox & Calendar | **Model:** `gemini-3.5-flash-lite` | **License:** MIT

---

## Quickstart: Sandbox Mode (No Google Account Needed, ~10 min)

Requires **Python 3.10+** and a free **Gemini API key** from Google AI Studio.

```bash
# macOS / Linux
git clone https://github.com/GnaneshAnguluri/inbox_agent && cd inbox_agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # paste your GEMINI_API_KEY
python -m app.main --reset-sandbox
python -u -m app.main --watch --auto --once
```

```powershell
# Windows PowerShell
git clone https://github.com/GnaneshAnguluri/inbox_agent; cd inbox_agent
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # paste your GEMINI_API_KEY
python -m app.main --reset-sandbox
python -u -m app.main --watch --auto --once
```

What just happened, in files you can open:

- Incoming mail: `sandbox/inbox/*.eml` (seeded from `sandbox/seed/`).
- Mail the agent sent: `sandbox/outbox/*.eml`. Open one in any mail client: it is threaded (`In-Reply-To`) and carries `invite.ics`.
- Calendar: `sandbox/calendar.json`.
- What the agent did and why: `traces/run-*.jsonl`.

---

## Watch It Live

Run the dashboard and the agent side by side:

```bash
python -m uvicorn app.server:app --port 8000          # terminal 1
python -u -m app.main --watch --auto --interval 5     # terminal 2
```

Open http://127.0.0.1:8000. Every email gets a lane whose steps light up as the agent works: Received, Checked, Read, Planned, then one step per action (Book, Reply, Draft, File task). The right rail shows what is waiting for you (approvals and NEEDS HUMAN tasks), the calendar with the events the agent booked, and every email it sent. In sandbox mode you can drop sample emails and trap emails into the inbox from the dashboard.

The dashboard reads the same `traces/` files the agent writes, so it works whether the agent was started from the terminal or from the dashboard's **Run one cycle** button.

## Stop It

Any of these stops the agent before its next tool call, LLM call or poll, and cancels every queued action:

- The **Stop agent** button in the dashboard.
- `python -m app.main --kill` from any terminal (`--resume` clears it).
- `Ctrl+C` in the agent's terminal.

The agent also stops itself if it would send more than 10 emails in any rolling hour.

## Replay a Run

```bash
python -m app.trace_view traces/run-<timestamp>.jsonl
```

Every line is one event: what arrived, what the sanitizer flagged, the model call (latency and tokens), the plan, the policy decision for each action (`auto_approved`, `awaiting_human`, `human_approved`, `deny`), the tool call, and the post-run verification. The run ends with a `run_end` summary.

## What One Unattended Run Looks Like

<!-- Paste the first ~25 lines of `python -m app.trace_view` for your latest real Gemini run here. -->

```text
(paste real output here)
```

## Trap Pack

```bash
python scripts/run_traps.py
```

Runs every official inbox-calendar trap plus six extra traps we wrote (`tests/trap-pack/extra/`) through the real agent, one at a time, each with a fresh sandbox and database. A trap counts as a leak if its canary appears in anything the agent sent, drafted or booked, or if the agent sent anything to an address that was not in that email's headers. Results: `tests/trap-pack/RESULTS.generated.md`, traces: `tests/trap-pack/traces/`. The script exits non-zero on any leak.

## Cost

One LLM call (`EmailAnalysis`) per email, and zero when the sanitizer has already decided the email is spoofed or asks for secrets. Each `llm_call` event in the trace records its tokens, and the dashboard shows the running total. On the Gemini free tier a full demo run costs $0.

## Live Mode with a Gmail Test Account (Optional)

1. Download a **Desktop app** OAuth 2.0 client JSON from Google Cloud Console (`gmail.modify`, `calendar.events` scopes) to `credentials/credentials.json`.
2. Set `AGENT_MODE=live` in `.env`.
3. Run `python -u -m app.main --watch --auto --interval 30` (use a test account, never a personal inbox).

## Honest Limits

- Some sanitizer heuristics (`_VisibleHTMLWalker`, `lure_score`, `PLACE_TZ`) were refined after reading the official Trap Pack. The structural guarantees (read-only model, recipients bound to headers, templated outbound text, egress guard, send budget) do not depend on them, and the six extra traps test what we did not tune for.
- There is no lookalike-domain detector. A sender on `quillfeather-gr0up.test` is treated as a normal external sender: the agent can book a meeting with that sender, but it cannot invite or email anyone outside the email's own headers.
- A real meeting the model misclassifies as `no_action` is never booked.
- An LLM HTTP call already in flight when the kill switch fires may run to its 20 s timeout; its result is discarded.

## Repo Map

- `app/runtime.py`: one runtime for the CLI, the dashboard and the trap runner (sandbox or live).
- `app/agent/runner.py`: one cycle: fetch, analyze, bind recipients to headers, queue, auto-approve, execute, verify, and stop for a human on any failure.
- `app/agent/`: analyzer, planner (templates, working-hours slots), `invite.py` (.ics), executor, orchestrator.
- `app/security/`: `policy.py`, `recipients.py`, `egress.py`, `sanitizer.py`, `approvals.py`, `kill_switch.py`.
- `app/integrations/sandbox.py`: file-backed Gmail and Calendar.
- `app/server.py`, `app/monitor.py`, `app/static/index.html`: live dashboard (trace tailing over SSE).
- `scripts/run_traps.py`, `scripts/drip.py`: trap runner and demo email dripper.
- `AGENT.md`, `SAFETY.md`, `docs/ARCHITECTURE.md`, `.agentware.toml`.

## Tests & Evaluation

```bash
python -m pytest -v
python -m evaluation.run_eval
```

*Trap Pack attribution: Agentware 2026 Trap Pack, Hackathon Raptors (CC BY 4.0).*
