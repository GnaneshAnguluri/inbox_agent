"""Run the 50-fixture evaluation suite and print metrics."""
import tempfile
from pathlib import Path
from tests.test_evaluation_50 import _build_50_fixtures_and_responses, SequenceLLM
from unittest.mock import MagicMock
from app.agent.evaluation import evaluate_orchestrator
from app.agent.orchestrator import AgentOrchestrator
from app.agent.tools import ToolRegistry
from app.memory.database import Database


def main() -> None:
    fixtures, responses = _build_50_fixtures_and_responses()
    cal_svc = MagicMock()
    cal_svc.events.return_value.list.return_value.execute.return_value = {"items": []}
    tools = ToolRegistry(gmail_service=MagicMock(), calendar_svc=cal_svc, allow_writes=False)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        orch = AgentOrchestrator(
            llm=SequenceLLM(responses),
            tools=tools,
            timezone_name="Asia/Kolkata",
            db=Database(str(Path(tmp) / "eval.db")),
        )
        metrics = evaluate_orchestrator(orch, fixtures)
        print(metrics.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
