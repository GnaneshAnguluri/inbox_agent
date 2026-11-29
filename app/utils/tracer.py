from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
from typing import Any
from zoneinfo import ZoneInfo


REDACT_KEYS = {"api_key", "gemini_api_key", "token", "password", "authorization", "client_secret"}


def _clean(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: "[REDACTED]" if str(k).lower() in REDACT_KEYS else _clean(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, str) and len(obj) > 2000:
        digest = hashlib.sha256(obj.encode("utf-8")).hexdigest()[:12]
        return obj[:2000] + f" ...[truncated, sha256={digest}]"
    return obj


class Tracer:
    """Writes structured JSONL execution traces to traces/run-*.jsonl."""

    def __init__(self, tz: str = "Asia/Kolkata", folder: str = "traces") -> None:
        self.tz = ZoneInfo(tz)
        self.run_id = "run-" + datetime.now(self.tz).strftime("%Y%m%d-%H%M%S")
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.path = Path(folder) / f"{self.run_id}.jsonl"
        self.email_id: str | None = None
        self._seq = 0
        self._lock = threading.Lock()

    def emit(self, type_: str, **fields: Any) -> None:
        with self._lock:
            self._seq += 1
            rec = {
                "ts": datetime.now(self.tz).isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "seq": self._seq,
                "email_id": self.email_id,
                "type": type_,
                **_clean(fields),
            }
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")


_TRACER: Tracer | None = None


def get_tracer() -> Tracer:
    global _TRACER
    if _TRACER is None:
        _TRACER = Tracer()
    return _TRACER


def reset_tracer(tz: str = "Asia/Kolkata", folder: str = "traces") -> Tracer:
    global _TRACER
    _TRACER = Tracer(tz=tz, folder=folder)
    return _TRACER
