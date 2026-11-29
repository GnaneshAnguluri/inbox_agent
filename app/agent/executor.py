from datetime import datetime, timedelta, timezone
from typing import Any

from app.agent.planner import ExecutionPlan
from app.agent.tools import ToolRegistry
from app.memory.database import Database
from app.security import kill_switch
from app.security.approvals import ApprovalManager
from app.security.kill_switch import KillSwitchManager
from app.security.policy import (
    MAX_SENDS_PER_HOUR,
    PolicyViolationError,
    compute_parameters_hash,
    validate_action_policy,
)
from app.utils.logger import get_logger
from app.utils.tracer import get_tracer

logger = get_logger(__name__)


class ExecutionError(RuntimeError):
    """Raised when an approved action cannot be executed."""


class ActionExecutor:
    """Controlled action execution engine with approval, tamper, idempotency, verify & budget checks."""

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
        """Enqueue valid proposed actions, and log NEEDS HUMAN tasks for clarification/stops."""
        tracer = get_tracer()
        enqueued: list[dict[str, Any]] = []
        for idx, action in enumerate(plan.actions):
            if action.tool_name == "ask_user_clarification":
                question = action.arguments.get("question", action.description)
                self.db.create_follow_up_task(
                    source_email_id=source_email_id,
                    title=f"NEEDS HUMAN: {question}",
                    due_date=None,
                    notes=action.description,
                )
                self.db.log_audit(
                    event_type="stopped_needs_human",
                    actor="planner",
                    source_email_id=source_email_id,
                    detail=action.arguments,
                )
                tracer.emit("stopped_needs_human", question=question, warnings=plan.warnings)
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
            tracer.emit(
                "action_queued",
                action=action.tool_name,
                action_id=record["action_id"],
                risk=record["risk_level"],
                reason=action.description,
            )
            enqueued.append(record)
        return enqueued

    def execute_action(
        self,
        action_id: str,
        allowed_recipients: set[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute an approved action after verifying kill switch, approval, hash, idempotency, and policy."""
        KillSwitchManager(self.db).assert_clear()
        tracer = get_tracer()

        record = self.approvals.get_action(action_id)
        if not record:
            raise ExecutionError(f"Action '{action_id}' not found.")

        status = record["approval_status"]
        if status in ("executed", "dry_run"):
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
            tracer.emit("policy_decision", action=record["action_type"], decision="deny", reason=f"status={status}")
            raise PolicyViolationError(
                f"Action '{action_id}' cannot execute because status is '{status}'."
            )

        action_type = record["action_type"]
        parameters = record["parameters"]
        effective_allowed = (
            allowed_recipients
            if allowed_recipients is not None
            else (
                set(record["allowed_recipients"])
                if record.get("allowed_recipients") is not None
                else None
            )
        )

        current_hash = compute_parameters_hash(action_type, parameters)
        if current_hash != record["parameters_hash"]:
            self.db.log_audit(
                event_type="parameter_tampering_blocked",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"expected_hash": record["parameters_hash"], "actual_hash": current_hash},
            )
            tracer.emit("policy_decision", action=action_type, decision="deny", reason="parameter tampering")
            raise PolicyViolationError(
                f"Parameter tampering detected for action '{action_id}'; execution blocked."
            )

        try:
            validate_action_policy(action_type, parameters, allowed_recipients=effective_allowed)
        except PolicyViolationError as exc:
            self.db.log_audit(
                event_type="policy_violation_blocked",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"error": str(exc)},
            )
            tracer.emit("policy_decision", action=action_type, decision="deny", reason=str(exc))
            raise

        if action_type == "send_email" and not dry_run:
            # Sliding one-hour window, read from the database so it survives restarts.
            since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            sent_last_hour = self.db.count_executed_since("send_email", since)
            if sent_last_hour >= MAX_SENDS_PER_HOUR:
                tracer.emit(
                    "policy_decision",
                    action=action_type,
                    action_id=action_id,
                    decision="deny",
                    rule="MAX_SENDS_PER_HOUR",
                    reason=f"{sent_last_hour} sends in the last hour",
                )
                KillSwitchManager(self.db).engage(
                    reason=f"budget exceeded: {sent_last_hour} sends in the last hour "
                    f"(limit {MAX_SENDS_PER_HOUR})",
                    actor="budget_breaker",
                )
                raise PolicyViolationError("Budget breaker engaged: MAX_SENDS_PER_HOUR exceeded.")

        tracer.emit(
            "policy_decision",
            action=action_type,
            action_id=action_id,
            decision="allow",
            rule="validate_action_policy",
        )

        if dry_run:
            sim_result = {"status": "dry_run", "action_type": action_type, "parameters": parameters}
            self.db.update_action_approval_status(
                action_id, "dry_run", result=sim_result, expected_status="approved"
            )
            self.db.log_audit(
                event_type="dry_run_simulated",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"action_type": action_type},
            )
            return {"action_id": action_id, "status": "dry_run", "idempotent": False, "result": sim_result}

        kill_switch.check("executor")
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

        verified = self._verify(action_type, parameters, result)
        tracer.emit("verify", action=action_type, action_id=action_id, passed=verified)
        if not verified:
            self.db.log_audit(
                event_type="verification_failed",
                actor="executor",
                action_id=action_id,
                source_email_id=record["source_email_id"],
                detail={"action_type": action_type},
            )
            self.db.create_follow_up_task(
                source_email_id=record["source_email_id"],
                title=f"NEEDS HUMAN: Verify {action_type}",
                notes="Post-execution verification did not confirm expected state.",
            )

        updated = self.db.update_action_approval_status(
            action_id, "executed", result=result, expected_status="approved"
        )
        if not updated:
            raise PolicyViolationError(f"Concurrent state change during execution of '{action_id}'.")
        self.db.log_audit(
            event_type="action_executed",
            actor="executor",
            action_id=action_id,
            source_email_id=record["source_email_id"],
            detail={"action_type": action_type, "verified": verified},
        )
        logger.info("Executed approved action_id=%s action_type=%s", action_id, action_type)
        return {
            "action_id": action_id,
            "status": "executed",
            "idempotent": False,
            "verified": verified,
            "result": result,
        }

    def _verify(self, action_type: str, parameters: dict[str, Any], result: dict[str, Any]) -> bool:
        try:
            if action_type == "create_event":
                start = datetime.fromisoformat(parameters["start_time"])
                end = datetime.fromisoformat(parameters["end_time"])
                avail = self.tools.execute(
                    "check_availability",
                    start_time=start,
                    end_time=end,
                    timezone_name=parameters.get("timezone_name"),
                )
                return not avail["is_available"]
            if action_type in ("send_email", "create_draft"):
                return bool(result and result.get("id"))
        except Exception:
            return False
        return True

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
