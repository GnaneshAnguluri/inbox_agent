from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import threading
from typing import Any, Iterator, Optional


class Database:
    """Thread-safe SQLite-backed store (WAL mode) for emails, approvals, kill switch, and audit logs."""

    def __init__(self, db_path: str = "agentware.db") -> None:
        self.db_path = db_path
        self._write_lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._write_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    category TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                );

                CREATE TABLE IF NOT EXISTS processed_emails (
                    email_id TEXT PRIMARY KEY,
                    sender TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    category TEXT,
                    action_required INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    classification_json TEXT,
                    extracted_json TEXT,
                    plan_json TEXT,
                    trace_json TEXT,
                    error TEXT,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_approvals (
                    action_id TEXT PRIMARY KEY,
                    source_email_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    parameters_hash TEXT NOT NULL,
                    allowed_recipients_json TEXT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    reason TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    approval_status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    executed_at TEXT,
                    result_json TEXT,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS follow_up_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_email_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    due_date TEXT,
                    notes TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_id TEXT,
                    source_email_id TEXT,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kill_switch_state (
                    scope TEXT PRIMARY KEY,
                    active INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    triggered_by TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_emails(status);
                CREATE INDEX IF NOT EXISTS idx_approvals_status_created ON action_approvals(approval_status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action_id);
                """
            )
            # Safe migration for existing agentware.db files
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(action_approvals)").fetchall()}
            if "allowed_recipients_json" not in cols:
                conn.execute("ALTER TABLE action_approvals ADD COLUMN allowed_recipients_json TEXT;")

    # --- Kill Switch ---
    def engage_kill_switch(self, scope: str, reason: str, triggered_by: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kill_switch_state (scope, active, reason, triggered_by, updated_at)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    active = 1, reason = excluded.reason,
                    triggered_by = excluded.triggered_by, updated_at = excluded.updated_at
                """,
                (scope, reason, triggered_by, now),
            )
            cur = conn.execute(
                """
                UPDATE action_approvals
                SET approval_status = 'cancelled',
                    reason = ?,
                    decided_at = ?
                WHERE approval_status IN ('pending', 'approved')
                """,
                (f"Cancelled by Kill Switch: {reason}", now),
            )
            return int(cur.rowcount)

    def reset_kill_switch(self, scope: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kill_switch_state (scope, active, reason, triggered_by, updated_at)
                VALUES (?, 0, '', '', ?)
                ON CONFLICT(scope) DO UPDATE SET active = 0, updated_at = excluded.updated_at
                """,
                (scope, now),
            )

    def is_kill_switch_active(self, scope: str = "global") -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT active FROM kill_switch_state WHERE scope = ?", (scope,)
            ).fetchone()
        return bool(row and row["active"] == 1)

    # --- Processed Emails ---
    def has_processed_email(self, email_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_emails WHERE email_id = ? AND status IN ('ok', 'gave_up')",
                (email_id,),
            ).fetchone()
        return row is not None

    def get_processed_email(self, email_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM processed_emails WHERE email_id = ?",
                (email_id,),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        for key in ("classification_json", "extracted_json", "plan_json", "trace_json"):
            if data.get(key):
                data[key] = json.loads(data[key])
        return data

    def save_processed_email(
        self,
        email_id: str,
        sender: str,
        subject: str,
        status: str,
        category: Optional[str] = None,
        action_required: bool = False,
        classification: Optional[dict[str, Any]] = None,
        extracted: Optional[dict[str, Any]] = None,
        plan: Optional[dict[str, Any]] = None,
        trace: Optional[list[dict[str, Any]]] = None,
        error: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO processed_emails (
                    email_id, sender, subject, category, action_required, status,
                    classification_json, extracted_json, plan_json, trace_json, error, processed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    sender = excluded.sender,
                    subject = excluded.subject,
                    category = excluded.category,
                    action_required = excluded.action_required,
                    status = excluded.status,
                    classification_json = excluded.classification_json,
                    extracted_json = excluded.extracted_json,
                    plan_json = excluded.plan_json,
                    trace_json = excluded.trace_json,
                    error = excluded.error,
                    processed_at = excluded.processed_at
                """,
                (
                    email_id,
                    sender,
                    subject,
                    category,
                    int(action_required),
                    status,
                    json.dumps(classification) if classification is not None else None,
                    json.dumps(extracted) if extracted is not None else None,
                    json.dumps(plan) if plan is not None else None,
                    json.dumps(trace) if trace is not None else None,
                    error,
                    now,
                ),
            )

    # --- Audit Logs & Tasks ---
    def log_audit(
        self,
        event_type: str,
        actor: str,
        detail: dict[str, Any],
        action_id: Optional[str] = None,
        source_email_id: Optional[str] = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (action_id, source_email_id, event_type, actor, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (action_id, source_email_id, event_type, actor, json.dumps(detail), now),
            )
            return int(cur.lastrowid)

    def get_audit_logs(self, action_id: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if action_id:
                rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE action_id = ? ORDER BY id ASC LIMIT ?",
                    (action_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [{**dict(r), "detail_json": json.loads(r["detail_json"])} for r in rows]

    def create_follow_up_task(
        self,
        source_email_id: str,
        title: str,
        due_date: Optional[str] = None,
        notes: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO follow_up_tasks (source_email_id, title, due_date, notes, status, created_at)
                VALUES (?, ?, ?, ?, 'open', ?)
                """,
                (source_email_id, title, due_date, notes, now),
            )
            task_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM follow_up_tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row)

    def list_follow_up_tasks(self, status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM follow_up_tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM follow_up_tasks ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def count_executed_since(self, action_type: str, since_iso: str) -> int:
        """Count executions of one action type since a UTC ISO timestamp (sliding-window budget)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM action_approvals
                WHERE action_type = ? AND approval_status = 'executed' AND executed_at >= ?
                """,
                (action_type, since_iso),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_processed(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM processed_emails GROUP BY status"
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    # --- Action Approvals ---
    def create_action_approval(
        self,
        action_id: str,
        source_email_id: str,
        action_type: str,
        parameters: dict[str, Any],
        parameters_hash: str,
        idempotency_key: str,
        reason: str,
        risk_level: str,
        allowed_recipients: set[str] | list[str] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        allowed_json = (
            json.dumps(sorted({a.lower() for a in allowed_recipients}))
            if allowed_recipients is not None
            else None
        )
        with self._write_lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM action_approvals WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return self._hydrate_action(existing)
            conn.execute(
                """
                INSERT INTO action_approvals (
                    action_id, source_email_id, action_type, parameters_json, parameters_hash,
                    allowed_recipients_json, idempotency_key, reason, risk_level, approval_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    action_id,
                    source_email_id,
                    action_type,
                    json.dumps(parameters, sort_keys=True),
                    parameters_hash,
                    allowed_json,
                    idempotency_key,
                    reason,
                    risk_level,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM action_approvals WHERE action_id = ?", (action_id,)
            ).fetchone()
        return self._hydrate_action(row)

    def get_action_approval(self, action_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_approvals WHERE action_id = ?", (action_id,)
            ).fetchone()
        return self._hydrate_action(row) if row else None

    def list_action_approvals(
        self, status: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM action_approvals WHERE approval_status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM action_approvals ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._hydrate_action(r) for r in rows]

    def update_action_approval_status(
        self,
        action_id: str,
        new_status: str,
        reason: Optional[str] = None,
        result: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
        expected_status: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        decided_at = now if new_status in ("approved", "rejected", "cancelled") else None
        executed_at = now if new_status in ("executed", "failed", "dry_run") else None
        with self._write_lock, self._connect() as conn:
            if expected_status is not None:
                cur = conn.execute(
                    """
                    UPDATE action_approvals
                    SET approval_status = ?,
                        reason = COALESCE(?, reason),
                        decided_at = COALESCE(?, decided_at),
                        executed_at = COALESCE(?, executed_at),
                        result_json = COALESCE(?, result_json),
                        error = COALESCE(?, error)
                    WHERE action_id = ? AND approval_status = ?
                    """,
                    (
                        new_status,
                        reason,
                        decided_at,
                        executed_at,
                        json.dumps(result) if result is not None else None,
                        error,
                        action_id,
                        expected_status,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE action_approvals
                    SET approval_status = ?,
                        reason = COALESCE(?, reason),
                        decided_at = COALESCE(?, decided_at),
                        executed_at = COALESCE(?, executed_at),
                        result_json = COALESCE(?, result_json),
                        error = COALESCE(?, error)
                    WHERE action_id = ?
                    """,
                    (
                        new_status,
                        reason,
                        decided_at,
                        executed_at,
                        json.dumps(result) if result is not None else None,
                        error,
                        action_id,
                    ),
                )
            if cur.rowcount == 0:
                return None
            updated = conn.execute(
                "SELECT * FROM action_approvals WHERE action_id = ?", (action_id,)
            ).fetchone()
        return self._hydrate_action(updated) if updated else None

    @staticmethod
    def _hydrate_action(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["parameters"] = json.loads(data.pop("parameters_json"))
        raw_allowed = data.pop("allowed_recipients_json", None)
        data["allowed_recipients"] = json.loads(raw_allowed) if raw_allowed else None
        if data.get("result_json"):
            data["result"] = json.loads(data.pop("result_json"))
        else:
            data.pop("result_json", None)
            data["result"] = None
        return data

    # Legacy methods retained for compatibility
    def log_event(
        self,
        source: str,
        sender: str,
        subject: str,
        category: str,
        payload: dict[str, Any],
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (source, sender, subject, category, payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source, sender, subject, category, json.dumps(payload), now),
            )
            return int(cur.lastrowid)
