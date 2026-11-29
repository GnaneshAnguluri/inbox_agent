"""Keep every test away from the real traces/ folder and the real STOP file."""
import pytest

from app.security import kill_switch
from app.utils import tracer as tracer_mod


@pytest.fixture(autouse=True)
def _isolate_runtime_files(tmp_path, monkeypatch):
    trace_dir = tmp_path / "traces"
    monkeypatch.setenv("TRACE_DIR", str(trace_dir))
    monkeypatch.setattr(kill_switch, "STOP_FILE", tmp_path / "STOP")
    kill_switch._flag.clear()
    tracer_mod.reset_tracer(folder=str(trace_dir))
    yield
    kill_switch._flag.clear()
    tracer_mod._TRACER = None
