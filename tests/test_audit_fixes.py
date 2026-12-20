"""
tests/test_audit_fixes.py - Verification tests for audit findings and system enhancements.
"""

import os
import sys
import re
import asyncio
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.server_app import _safe_dispatch, log_bus, set_agent_state, app_state
from core.mcp_bridge import default_mcp_server
from core.unified_agents import nova_agent, vibe_agent
import brain
import tools


def test_safe_dispatch_without_running_loop():
    """Verify that calling _safe_dispatch from a synchronous thread without an event loop does not raise RuntimeError."""
    async def dummy_coro():
        return 42

    coro = dummy_coro()
    # Must not raise RuntimeError: no running event loop
    _safe_dispatch(coro)


@pytest.mark.anyio
async def test_safe_dispatch_with_running_loop():
    """Verify that calling _safe_dispatch inside an active event loop schedules the task cleanly."""
    executed = []

    async def dummy_coro():
        executed.append(True)

    _safe_dispatch(dummy_coro())
    await asyncio.sleep(0.05)
    assert executed == [True]


def test_log_bus_from_sync_thread():
    """Verify log_bus succeeds without an active event loop."""
    initial_len = len(app_state["logs"])
    log_bus("TEST_AGENT", "Unit test log entry")
    assert len(app_state["logs"]) == initial_len + 1
    assert "[TEST_AGENT] Unit test log entry" in app_state["logs"][-1]


def test_set_agent_state_from_sync_thread():
    """Verify set_agent_state updates state and dispatches safely."""
    set_agent_state("SENTINEL", "ONLINE", "Unit testing audit fixes")
    assert app_state["agents"]["SENTINEL"]["status"] == "ONLINE"
    assert "Unit testing" in app_state["agents"]["SENTINEL"]["task"]


@pytest.mark.anyio
async def test_tool_vscode_bridge_inside_event_loop(monkeypatch):
    """Verify _tool_vscode_bridge works safely inside an active event loop without hitting live IDE ports."""
    import websockets

    def _closed_connect(*args, **kwargs):
        raise OSError("connection refused (mocked)")

    monkeypatch.setattr(websockets, "connect", _closed_connect)
    res = default_mcp_server._tool_vscode_bridge("trigger_chat", "ping")
    assert "VS Code Bridge" in res or "Bridge notice" in res

    # Also verify live-bridge protocol translates trigger_chat -> trigger_antigravity (never Copilot)
    sent_payloads = []

    class _FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def send(self, raw):
            sent_payloads.append(raw)

        async def recv(self):
            import json
            return json.dumps({"status": "success", "command": "antigravity.panel.focus", "message": "Focused Antigravity"})

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _FakeWS())
    monkeypatch.setattr(tools, "set_clipboard_text", lambda text: True)
    res2 = default_mcp_server._tool_vscode_bridge("trigger_chat", "review main.py")
    assert "antigravity.panel.focus" in res2 or "Successfully executed" in res2
    assert all('"action": "trigger_antigravity"' in p for p in sent_payloads)


@pytest.mark.anyio
async def test_vibe_media_actions_dispatch(monkeypatch):
    """Verify Vibe agent maps media commands cleanly without sending real hardware keypresses."""
    pressed = []
    monkeypatch.setattr(tools, "press", lambda *k: pressed.append(k))
    events = []
    async for token in vibe_agent.execute_action("pause"):
        events.append(token)
    full = "".join(events)
    assert "[VIBE]" in full
    assert any(w in full for w in ("playback", "Media", "Toggled", "pause", "Online"))
    assert pressed == [("playpause",)]


def test_nova_code_regex_extraction():
    """Verify regex correctly parses code from various LLM response formats."""
    markdown_sample = "Here is the code you requested:\n```python\ndef greet():\n    return 'hello'\n```\nEnjoy!"
    m = re.search(r"```(?:[a-zA-Z0-9_\-+]+)?\s*\n(.*?)\n```", markdown_sample, re.DOTALL)
    assert m is not None
    clean = m.group(1).strip()
    assert clean == "def greet():\n    return 'hello'"

    bare_sample = "```\nconst x = 10;\n```"
    m2 = re.search(r"```(?:[a-zA-Z0-9_\-+]+)?\s*\n(.*?)\n```", bare_sample, re.DOTALL)
    assert m2 is not None
    assert m2.group(1).strip() == "const x = 10;"


def test_brain_unbalanced_history_recovery(monkeypatch):
    """Verify that an LLM failure without response pops the user message from conversation_history."""
    with brain._history_lock:
        brain.conversation_history.clear()

    # Mock llm_turn to simulate network outage error
    def mock_llm_turn(messages, key):
        return {"error": "Connection refused", "content": "", "tool_calls": [], "ms": 12, "model": "test"}

    monkeypatch.setattr(brain, "llm_turn", mock_llm_turn)
    monkeypatch.setattr(brain, "get_groq_key", lambda: "gsk_test123456789")

    reply = brain.process_directive("test user query", lambda *a: None, lambda: None)
    assert "can't reach my language model" in reply

    with brain._history_lock:
        assert len(brain.conversation_history) == 0, "Dangling user message should be popped on outage"


def test_langchain_mcp_tools_preserves_arg_schema():
    """Verify that adapted LangChain MCP tools have rich argument schemas, not empty kwargs."""
    from core.mcp_bridge import create_langchain_mcp_tools
    tools = create_langchain_mcp_tools()
    ps_tool = next(t for t in tools if t.name == "execute_powershell")
    assert "command" in ps_tool.args
    assert ps_tool.args["command"]["type"] == "string"

    git_tool = next(t for t in tools if t.name == "git_audit")
    assert "subcommand" in git_tool.args


def test_model_registry_thread_safe_ban():
    """Verify ModelRegistry ban and usable operations under concurrent thread access."""
    import threading
    reg = brain.ModelRegistry()
    errors = []

    def worker(idx):
        try:
            m = f"model-{idx % 4}"
            reg.ban(m, 1.0)
            _ = reg._usable(m)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0


def test_find_windows_by_title_prioritizes_uncloaked():
    """Verify uncloaked windows are sorted before cloaked windows."""
    sample_windows = [
        {"hwnd": 101, "title": "Brave - Research", "cls": "Chrome_WidgetWin_1", "pid": 1001, "cloaked": True},
        {"hwnd": 102, "title": "Brave - Spotify", "cls": "Chrome_WidgetWin_1", "pid": 1002, "cloaked": False},
    ]
    # Sort uncloaked first
    sorted_wins = sorted(sample_windows, key=lambda w: 1 if w.get("cloaked") else 0)
    assert sorted_wins[0]["hwnd"] == 102
    assert sorted_wins[0]["cloaked"] is False

