from datetime import datetime
from typing import Any

from app.agent.planner import ExecutionPlan
from app.agent.tools import ToolRegistry
from app.memory.database import Database
from app.security.approvals import ApprovalManager
from app.security.policy import (
    PolicyViolationError,
    compute_parameters_hash,
    validate_action_policy,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)


class ExecutionError(RuntimeError):
    """Raised when an approved action cannot be executed."""


class ActionExecutor:
    """Controlled action execution engine with approval, tamper, and idempotency checks."""

    def __init__(
        self,
        db: Database,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.db = db
        self.approvals = ApprovalManager(db)
        self.tools = tools or ToolRegistry(allow_writes=True)

    def enqueue_plan(
        self,
        source_email_id: str,
        plan: ExecutionPlan,
        allowed_recipients: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Enqueue all valid proposed actions from an ExecutionPlan into pending approvals."""
        enqueued: list[dict[str, Any]] = []
        for idx, action in enumerate(plan.actions):
            if action.tool_name == "ask_user_clarification":
                continue
            idem_key = f"{source_email_id}:{idx}:{action.tool_name}"
            record = self.approvals.enqueue_action(
                source_email_id=source_email_id,
                action_type=action.tool_name,
                parameters=action.arguments,
                reason=action.description,
                idempotency_key=idem_key,
                allowed_recipients=allowed_recipients,
            )
            enqueued.append(record)
        return enqueued

    def execute_action(
        self,
        action_id: str,
        allowed_recipients: set[str] | None = None,
    ) -> dict[str, Any]:
        """Execute an approved action after verifying approval, hash, idempotency, and policy."""
        record = self.approvals.get_action(action_id)
        if not record:
            raise ExecutionError(f"Action '{action_id}' not found.")

        status = record["approval_status"]
        if status == "executed":
            self.db.log_audit(
                event_type="duplicate_execution_prevented",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"idempotency_key": record["idempotency_key"]},
            )
            return {
                "action_id": action_id,
                "status": "already_executed",
                "idempotent": True,
                "result": record.get("result"),
            }

        if status != "approved":
            self.db.log_audit(
                event_type="unapproved_execution_blocked",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"approval_status": status},
            )
            raise PolicyViolationError(
                f"Action '{action_id}' cannot execute because status is '{status}'."
            )

        action_type = record["action_type"]
        parameters = record["parameters"]

        # Verify parameters were not tampered with after approval
        current_hash = compute_parameters_hash(action_type, parameters)
        if current_hash != record["parameters_hash"]:
            self.db.log_audit(
                event_type="parameter_tampering_blocked",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"expected_hash": record["parameters_hash"], "actual_hash": current_hash},
            )
            raise PolicyViolationError(
                f"Parameter tampering detected for action '{action_id}'; execution blocked."
            )

        # Re-validate backend security policy
        try:
            validate_action_policy(action_type, parameters, allowed_recipients=allowed_recipients)
        except PolicyViolationError as exc:
            self.db.log_audit(
                event_type="policy_violation_blocked",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"error": str(exc)},
            )
            raise

        try:
            result = self._dispatch(record["source_email_id"], action_type, parameters)
        except Exception as exc:
            self.db.update_action_approval_status(action_id, "failed", error=str(exc))
            self.db.log_audit(
                event_type="execution_failed",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"action_type": action_type, "error": str(exc)},
            )
            raise ExecutionError(f"Execution failed for '{action_id}': {exc}") from exc

        self.db.update_action_approval_status(action_id, "executed", result=result)
        self.db.log_audit(
            event_type="action_executed",
            actor="executor",
            action_id=action_id,
            source_email_id=record["source_email_id"],
            detail={"action_type": action_type},
        )
        logger.info("Executed approved action_id=%s action_type=%s", action_id, action_type)
        return {"action_id": action_id, "status": "executed", "idempotent": False, "result": result}

    def execute_batch(
        self,
        action_ids: list[str],
        allowed_recipients: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute multiple approved actions safely, isolating partial failures."""
        outcomes: list[dict[str, Any]] = []
        for aid in action_ids:
            try:
                outcomes.append(self.execute_action(aid, allowed_recipients=allowed_recipients))
            except (ExecutionError, PolicyViolationError) as exc:
                outcomes.append({"action_id": aid, "status": "failed", "error": str(exc)})
        return outcomes

    def _dispatch(
        self, source_email_id: str, action_type: str, parameters: dict[str, Any]
    ) -> dict[str, Any]:
        if action_type == "create_follow_up_task":
            return self.db.create_follow_up_task(
                source_email_id=source_email_id,
                title=parameters["title"],
                due_date=parameters.get("due_date"),
                notes=parameters.get("notes", ""),
            )
        if action_type == "create_draft":
            return self.tools.execute("create_draft", **parameters)
        if action_type == "send_email":
            return self.tools.execute("send_email", approved=True, **parameters)
        if action_type == "create_event":
            start_dt = datetime.fromisoformat(parameters["start_time"])
            end_dt = datetime.fromisoformat(parameters["end_time"])
            return self.tools.execute(
                "create_event",
                summary=parameters["summary"],
                start_time=start_dt,
                end_time=end_dt,
                attendees=parameters.get("attendees"),
                timezone_name=parameters.get("timezone_name"),
                approved=True,
            )
        if action_type == "update_event":
            return self.tools.execute("update_event", approved=True, **parameters)
        if action_type == "archive_email":
            return self.tools.execute("archive_email", approved=True, **parameters)
        raise PolicyViolationError(f"Unsupported action_type '{action_type}'.")
