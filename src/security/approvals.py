from typing import Any, Optional
import uuid

from src.memory.database import Database
from src.security.policy import (
    PolicyViolationError,
    compute_parameters_hash,
    get_risk_level,
    validate_action_policy,
)


class ApprovalManager:
    """Manages pending, approved, rejected, and cancelled action requests with atomic transitions."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def enqueue_action(
        self,
        source_email_id: str,
        action_type: str,
        parameters: dict[str, Any],
        reason: str,
        idempotency_key: Optional[str] = None,
        allowed_recipients: set[str] | None = None,
    ) -> dict[str, Any]:
        validate_action_policy(action_type, parameters, allowed_recipients=allowed_recipients)
        params_hash = compute_parameters_hash(action_type, parameters)
        idem_key = idempotency_key or f"{source_email_id}:{action_type}:{params_hash[:16]}"
        action_id = str(uuid.uuid4())
        risk = get_risk_level(action_type).value

        record = self.db.create_action_approval(
            action_id=action_id,
            source_email_id=source_email_id,
            action_type=action_type,
            parameters=parameters,
            parameters_hash=params_hash,
            idempotency_key=idem_key,
            reason=reason,
            risk_level=risk,
            allowed_recipients=allowed_recipients,
        )
        self.db.log_audit(
            event_type="action_enqueued",
            actor="planner",
            action_id=record["action_id"],
            source_email_id=source_email_id,
            detail={"action_type": action_type, "risk_level": risk, "idempotency_key": idem_key},
        )
        return record

    def get_action(self, action_id: str) -> Optional[dict[str, Any]]:
        return self.db.get_action_approval(action_id)

    def list_pending(self) -> list[dict[str, Any]]:
        return self.db.list_action_approvals(status="pending")

    def approve(
        self, action_id: str, reason: str = "Approved by user", actor: str = "user"
    ) -> Optional[dict[str, Any]]:
        record = self.db.get_action_approval(action_id)
        if not record:
            return None
        updated = self.db.update_action_approval_status(
            action_id, "approved", reason=reason, expected_status="pending"
        )
        if not updated:
            raise PolicyViolationError(
                f"Cannot approve action '{action_id}' with status '{record['approval_status']}'."
            )
        if actor == "user":
            from src.utils.tracer import get_tracer

            get_tracer().emit(
                "policy_decision",
                action=record["action_type"],
                action_id=action_id,
                decision="human_approved",
                rule="manual",
                reason=reason,
            )
        self.db.log_audit(
            event_type="action_approved" if actor == "user" else "auto_approved_by_policy",
            actor=actor,
            action_id=action_id,
            source_email_id=record["source_email_id"],
            detail={"reason": reason},
        )
        return updated

    def reject(self, action_id: str, reason: str = "Rejected by user") -> Optional[dict[str, Any]]:
        record = self.db.get_action_approval(action_id)
        if not record:
            return None
        if record["approval_status"] not in ("pending", "approved"):
            raise PolicyViolationError(
                f"Cannot reject action '{action_id}' with status '{record['approval_status']}'."
            )
        updated = self.db.update_action_approval_status(
            action_id, "rejected", reason=reason, expected_status=record["approval_status"]
        )
        if not updated:
            raise PolicyViolationError(f"Concurrent state change while rejecting '{action_id}'.")
        self.db.log_audit(
            event_type="action_rejected",
            actor="user",
            action_id=action_id,
            source_email_id=record["source_email_id"],
            detail={"reason": reason},
        )
        return updated

    def cancel(self, action_id: str, reason: str = "Cancelled") -> Optional[dict[str, Any]]:
        record = self.db.get_action_approval(action_id)
        if not record:
            return None
        if record["approval_status"] in ("executed", "rejected"):
            raise PolicyViolationError(
                f"Cannot cancel action '{action_id}' with status '{record['approval_status']}'."
            )
        updated = self.db.update_action_approval_status(
            action_id, "cancelled", reason=reason, expected_status=record["approval_status"]
        )
        if not updated:
            raise PolicyViolationError(f"Concurrent state change while cancelling '{action_id}'.")
        self.db.log_audit(
            event_type="action_cancelled",
            actor="user",
            action_id=action_id,
            source_email_id=record["source_email_id"],
            detail={"reason": reason},
        )
        return updated
