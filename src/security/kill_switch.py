from pathlib import Path
import signal
import threading
from typing import Any

from src.memory.database import Database
from src.utils.logger import get_logger

logger = get_logger(__name__)

STOP_FILE = Path("STOP")
_flag = threading.Event()


class KillSwitchError(RuntimeError):
    """Raised when the emergency kill switch is engaged."""


KillSwitchEngaged = KillSwitchError


def engage_stop_file(reason: str = "manual") -> None:
    _flag.set()
    STOP_FILE.write_text(reason, encoding="utf-8")


def clear_stop_file() -> None:
    _flag.clear()
    STOP_FILE.unlink(missing_ok=True)


def is_stop_engaged() -> bool:
    return _flag.is_set() or STOP_FILE.exists()


def check(where: str = "runtime") -> None:
    if is_stop_engaged():
        raise KillSwitchError(f"Kill switch engaged; blocked at {where}")


def install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_, s=sig: engage_stop_file(f"signal {s.name}"))
        except ValueError:
            pass


class KillSwitchManager:
    """Global, per-user, and cross-process STOP-file emergency kill switch."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def engage(
        self,
        scope: str = "global",
        reason: str = "Manual emergency stop",
        actor: str = "user",
    ) -> dict[str, Any]:
        engage_stop_file(reason)
        cancelled = self.db.engage_kill_switch(scope=scope, reason=reason, triggered_by=actor)
        self.db.log_audit(
            event_type="kill_switch_engaged",
            actor=actor,
            detail={"scope": scope, "reason": reason, "cancelled_actions": cancelled},
        )
        try:
            from src.utils.tracer import get_tracer

            get_tracer().emit("kill_switch", reason=reason, cancelled_actions=cancelled)
        except Exception:
            pass
        logger.warning("KILL SWITCH ENGAGED scope=%s cancelled=%d", scope, cancelled)
        return {"scope": scope, "active": True, "reason": reason, "cancelled_actions": cancelled}

    def reset(self, scope: str = "global", actor: str = "user") -> dict[str, Any]:
        clear_stop_file()
        self.db.reset_kill_switch(scope=scope)
        self.db.log_audit(
            event_type="kill_switch_reset",
            actor=actor,
            detail={"scope": scope},
        )
        logger.info("Kill switch reset scope=%s", scope)
        return {"scope": scope, "active": False}

    def is_active(self, user_id: str | None = None) -> bool:
        if is_stop_engaged():
            return True
        if self.db.is_kill_switch_active("global"):
            return True
        if user_id and self.db.is_kill_switch_active(f"user:{user_id}"):
            return True
        return False

    def assert_clear(self, user_id: str | None = None) -> None:
        if self.is_active(user_id=user_id):
            raise KillSwitchError("Emergency Kill Switch is active; operation aborted.")
