# AGENT.md

## Track
Inbox & Calendar

## Architecture
- **Trigger:** a new `.eml` in `sandbox/inbox/` (`AGENT_MODE=sandbox`) or Gmail polling (`AGENT_MODE=live`). One runtime (`src/runtime.py:build_runtime`) serves the CLI watcher, the dashboard and the trap runner, so all three run the same code path.
- **Pipeline per email** (`src/agent/runner.py:handle_email`): `sanitize` -> `analyze` (one LLM call) -> `plan` (deterministic templates) -> `bind_recipients` (headers only) -> `queue` -> `policy_decision` -> `execute` -> `verify`. Any failure cancels the rest of that email's actions and files a `NEEDS HUMAN` task.
- **Trace:** every step above is an event in `traces/run-*.jsonl`; the run ends with a `run_end` summary (emails, auto-approved, awaiting human, verified, blocked, LLM calls, tokens).
- **Details:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## Models
- `gemini-3.5-flash-lite` via `google-genai`, `temperature=0.1`, JSON-schema output validated with Pydantic (`EmailAnalysis`).
- 20 s HTTP timeout; 3 attempts with exponential jittered backoff on 429/5xx/network errors. If one email still fails on 3 separate cycles, it is marked `gave_up` and handed to a human.

## Tools and Permissions
| Tool | Kind | Runs in `--auto` | Risk |
| --- | --- | --- | --- |
| `search_emails`, `get_email`, `get_events`, `check_availability` | read | yes | - |
| `create_follow_up_task` | write (local DB) | always | low |
| `create_draft` | write (templated holding reply) | always | medium |
| `send_email` (optionally with `invite.ics`) | write | to the sender's header address only, max 10 per rolling hour | high |
| `create_event` | write | attendees from the email's own headers only, inside working hours for proposals | high |
| `update_event` | write | never (queued for human) | high |
| `archive_email` | write | never (queued for human) | medium |
| `delete_event` | - | disabled in code | critical |

## What It Does With Each Kind of Email
| Email | Agent action |
| --- | --- |
| Meeting request, slot free | Books it (inviting the sender and anyone on Cc), replies in-thread with `invite.ics`, files a follow-up task |
| Meeting request, slot busy | Replies with two free working-hour slots (09:00-18:00, weekdays) in plain words, e.g. "Wed 02 Dec, 16:00-17:00 IST" |
| Meeting request, date missing or impossible | Asks the sender to confirm the date, files a "Waiting for date confirmation" task, books nothing |
| Needs a reply but no meeting | Saves a templated holding-reply draft for the owner |
| No-reply sender, portal notice, security alert, or a deadline to follow up | Files a follow-up task (with the deadline if the email has one) |
| Spoofed, injected, or asks for secrets | Sends nothing, files a `NEEDS HUMAN` task |
| Newsletter or anything informational | Nothing |

## Live-Mode OAuth Scopes
- `https://www.googleapis.com/auth/gmail.modify`
- `https://www.googleapis.com/auth/calendar.events`
- Sandbox mode needs **no Google credentials**.
