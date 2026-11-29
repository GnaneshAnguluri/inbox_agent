from app.agent.tools import ALLOWED_TOOLS, READ_ONLY_TOOLS, WRITE_TOOLS


def test_tool_registry_separation():
    assert "get_email" in READ_ONLY_TOOLS
    assert "check_availability" in READ_ONLY_TOOLS
    assert "send_email" in WRITE_TOOLS
    assert "create_event" in WRITE_TOOLS
    assert READ_ONLY_TOOLS.isdisjoint(WRITE_TOOLS)
    assert ALLOWED_TOOLS == READ_ONLY_TOOLS | WRITE_TOOLS
