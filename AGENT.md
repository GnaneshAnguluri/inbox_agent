# AGENT.md

## Track
Inbox & Calendar

## Architecture
- **Trigger**: New `.eml` in `sandbox/inbox/` (`AGENT_MODE=sandbox`) or Gmail polling (`AGENT_MODE=live`).
- **Pipeline**: `sanitize` -> `unified_analysis` (LLM) -> `plan` (deterministic) -> `policy` -> `execute` -> `verify` -> `trace` (`traces/run-*.jsonl`).
- **Details**: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## Models
- `gemini-3.5-flash-lite` via `google-genai`, `temperature=0.1`, JSON-schema output validated with Pydantic (`EmailAnalysis`).
- 20s HTTP timeout; 3 attempts with exponential jittered backoff on 429/5xx/network errors.

## Tools and Permissions
| Tool | Kind | Runs in `--auto` | Risk |
| --- | --- | --- | --- |
| `search_emails`, `get_email`, `get_events`, `check_availability` | read | yes | - |
| `create_follow_up_task` | write (local DB) | always | low |
| `create_draft` | write | always | medium |
| `send_email` | write | thread participants only, max 10/hour | high |
| `create_event` | write | thread participants only | high |
| `update_event` | write | never (queued for human) | high |
| `archive_email` | write | never (queued for human) | medium |
| `delete_event` | - | disabled in code | critical |

## Live-Mode OAuth Scopes
- `https://www.googleapis.com/auth/gmail.modify`
- `https://www.googleapis.com/auth/calendar.events`
- Sandbox mode requires **no Google credentials**.
