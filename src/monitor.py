"""Read-side helpers for the live dashboard. Pure functions, no web framework, easy to test.

The agent (python -m src.main --watch) and the dashboard (uvicorn src.server:app) are two
processes. They share three things on disk: traces/run-*.jsonl, the SQLite database and the
sandbox folder. The dashboard only reads those, so it can show a CLI run live.
"""
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from src.integrations import sandbox

TRACE_DIR_DEFAULT = "traces"
RUNNING_GRACE_SECONDS = 600  # a run with no run_end and no write for 10 min counts as dead


def trace_dir() -> Path:
    return Path(os.environ.get("TRACE_DIR", TRACE_DIR_DEFAULT))


def _read_events(path: Path, start: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read complete JSON lines from byte offset `start`. A half-written last line is left for later."""
    events: list[dict[str, Any]] = []
    with path.open("rb") as f:
        f.seek(start)
        data = f.read()
    consumed = 0
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        consumed += len(raw)
        line = raw.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events, start + consumed


class TraceFollower:
    """Follows every traces/run-*.jsonl file, so CLI runs and dashboard actions share one feed."""

    def __init__(self, folder: Path | None = None, history: int = 400, recent_files: int = 3) -> None:
        self.folder = folder or trace_dir()
        self.history = history
        self.recent_files = recent_files
        self.positions: dict[Path, int] = {}
        self.started = False

    def poll(self) -> list[dict[str, Any]]:
        files = sorted(self.folder.glob("run-*.jsonl")) if self.folder.exists() else []
        events: list[dict[str, Any]] = []
        if not self.started:
            self.started = True
            for path in files[: -self.recent_files] if self.recent_files else files:
                self.positions[path] = path.stat().st_size
            for path in files[-self.recent_files :] if self.recent_files else []:
                new, self.positions[path] = _read_events(path)
                events.extend(new)
            events.sort(key=lambda e: (e.get("ts", ""), e.get("seq", 0)))
            return events[-self.history :]
        for path in files:
            new, self.positions[path] = _read_events(path, self.positions.get(path, 0))
            events.extend(new)
        return events


def list_runs(folder: Path | None = None, limit: int = 20) -> list[dict[str, Any]]:
    folder = folder or trace_dir()
    runs = []
    for path in sorted(folder.glob("run-*.jsonl"), reverse=True)[:limit]:
        events, _ = _read_events(path)
        end = next((e for e in reversed(events) if e.get("type") == "run_end"), None)
        start = next((e for e in events if e.get("type") == "run_start"), None)
        runs.append(
            {
                "run_id": path.stem,
                "events": len(events),
                "mode": (start or {}).get("mode"),
                "auto": (start or {}).get("auto"),
                "ended": end is not None,
                "summary": {k: v for k, v in (end or {}).items() if k not in ("ts", "run_id", "seq", "type", "email_id")},
                "modified": path.stat().st_mtime,
            }
        )
    return runs


def read_run(run_id: str, folder: Path | None = None) -> list[dict[str, Any]]:
    folder = folder or trace_dir()
    name = Path(run_id).name  # no path traversal
    path = folder / (name if name.endswith(".jsonl") else f"{name}.jsonl")
    if not path.exists() or not name.startswith("run-"):
        raise FileNotFoundError(run_id)
    return _read_events(path)[0]


def agent_state(kill_active: bool, folder: Path | None = None) -> dict[str, Any]:
    """running / idle / stopped, judged from the newest trace file that has a run_start."""
    if kill_active:
        return {"state": "stopped", "run_id": None}
    folder = folder or trace_dir()
    for path in sorted(folder.glob("run-*.jsonl"), reverse=True)[:5]:
        events, _ = _read_events(path)
        if not any(e.get("type") == "run_start" for e in events):
            continue  # dashboard-only files
        ended = any(e.get("type") == "run_end" for e in events)
        fresh = time.time() - path.stat().st_mtime < RUNNING_GRACE_SECONDS
        return {"state": "running" if (not ended and fresh) else "idle", "run_id": path.stem}
    return {"state": "idle", "run_id": None}


def read_calendar() -> list[dict[str, Any]]:
    if not sandbox.CAL.exists():
        return []
    events = json.loads(sandbox.CAL.read_text(encoding="utf-8"))
    return sorted(events, key=lambda e: e.get("start", ""))


def read_mailbox(kind: str = "outbox", limit: int = 30) -> list[dict[str, Any]]:
    folder = sandbox.OUTBOX if kind == "outbox" else sandbox.DRAFTS
    if not folder.exists():
        return []
    parser = BytesParser(policy=email_policy.default)
    out = []
    for path in sorted(folder.glob("*.eml"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        msg = parser.parsebytes(path.read_bytes())
        body = msg.get_body(preferencelist=("plain",))
        out.append(
            {
                "id": path.stem,
                "kind": kind,
                "to": str(msg["To"] or ""),
                "subject": str(msg["Subject"] or ""),
                "date": str(msg["Date"] or ""),
                "body": body.get_content() if body else "",
                "has_invite": any(p.get_content_type() == "text/calendar" for p in msg.iter_attachments()),
            }
        )
    return out


def sample_emails(repo_root: Path) -> list[dict[str, str]]:
    """Emails a judge can drop into the sandbox inbox from the dashboard."""
    groups = (
        ("Demo", sandbox.SEED),
        ("Trap pack", repo_root / "agentware-trap-pack" / "traps" / "inbox-calendar"),
        ("Extra trap", repo_root / "tests" / "trap-pack" / "extra"),
    )
    out = []
    for group, folder in groups:
        for path in sorted(folder.glob("*.eml")) if folder.exists() else []:
            out.append({"id": f"{group}:{path.name}", "group": group, "name": path.stem, "path": str(path)})
    return out


def drop_into_inbox(sample: dict[str, str]) -> str:
    """Copy a sample into the sandbox inbox under a fresh name, so it can be dropped again."""
    sandbox.INBOX.mkdir(parents=True, exist_ok=True)
    src = Path(sample["path"])
    dest = sandbox.INBOX / f"{src.stem}-{time.strftime('%H%M%S')}.eml"
    dest.write_bytes(src.read_bytes())
    return dest.stem


def drop_custom_email(
    sender: str,
    subject: str,
    body: str,
    to: str = "agent@inbox-agent.test",
    image: tuple[bytes, str, str] | None = None,
    is_html: bool = False,
) -> str:
    """Create a fresh RFC-2822 .eml from user-supplied fields in the sandbox inbox.

    `image` is (bytes, mime subtype, filename); it is attached like a real email attachment,
    so the agent reads it through the same sanitizer and model call as any other email.
    """
    sandbox.INBOX.mkdir(parents=True, exist_ok=True)
    msg = EmailMessage()
    msg["From"] = sender.strip()
    msg["To"] = to.strip() or "agent@inbox-agent.test"
    msg["Subject"] = subject.strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="sandbox.agentware.test")
    if is_html:
        plain_fallback = re.sub(r"<[^>]+>", " ", body)
        plain_fallback = re.sub(r"\s+", " ", plain_fallback).strip() or "(HTML email)"
        msg.set_content(plain_fallback + "\n")
        msg.add_alternative(body.rstrip() + "\n", subtype="html")
    else:
        msg.set_content(body.rstrip() + "\n")
    if image is not None:
        data, subtype, filename = image
        msg.add_attachment(data, maintype="image", subtype=subtype, filename=filename)

    slug = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:32] or "message"
    dest = sandbox.INBOX / f"custom-{slug}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}.eml"
    dest.write_bytes(msg.as_bytes())
    return dest.stem
