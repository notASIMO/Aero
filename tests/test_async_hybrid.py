"""
tests/test_async_hybrid.py - Comprehensive Verification for Asynchronous Hybrid Multi-Agent System.

Tests:
1. FastAPI async endpoints: /state, /deploy, /stream (SSE), /ws (WebSockets).
2. Asynchronous LLM client token streaming via async generator.
3. Half-and-half agent network division (3 Async Backend / 3 LangChain + MCP).
4. LangChain built-in memory components (InMemoryChatMessageHistory) retaining context.
5. LangChain MCP server capabilities (tools/list and tools/call).
"""

import os
import sys
import json
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from core.server_app import app, app_state
from core.async_llm import AsyncStreamingLLM
from core.async_agents import aero_agent, atlas_agent, vibe_agent
from core.langchain_agents import nova_agent, sentinel_agent, pulse_agent
from core.mcp_bridge import default_mcp_server, default_mcp_client, create_langchain_mcp_tools
from langchain_core.messages import HumanMessage, AIMessage

client = TestClient(app)

# ============================================================================
# 1. FASTAPI ENDPOINT & STREAMING TESTS
# ============================================================================

def test_fastapi_root_serves_war_room():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "AERO OS" in resp.text

def test_fastapi_state_returns_hybrid_network():
    resp = client.get("/state")
    assert resp.status_code == 200
    data = resp.json()
    assert "agents" in data
    agents = data["agents"]
    
    # 6 Agents verified
    expected_agents = ["AERO", "ATLAS", "NOVA", "SENTINEL", "PULSE", "VIBE"]
    for ag in expected_agents:
        assert ag in agents

    # Verify all 6 agents have BOTH Async Streaming and LangChain MCP capabilities
    for name, st in agents.items():
        fw = st.get("framework", "")
        assert "Async" in fw, f"Agent {name} missing async streaming: {fw}"
        assert "LangChain" in fw, f"Agent {name} missing LangChain MCP: {fw}"

def test_fastapi_deploy_endpoint():
    resp = client.post("/deploy", json={"command": "Test automated directive"})
    assert resp.status_code == 200
    assert resp.json().get("status") == "streaming_started"

def test_fastapi_websocket_connection_and_streaming():
    with client.websocket_connect("/ws") as ws:
        # Initial state is pushed on connection
        init_data = json.loads(ws.receive_text())
        assert init_data.get("type") == "init"
        assert "agents" in init_data.get("state", {})
        
        # Test ping/pong
        ws.send_text(json.dumps({"action": "ping"}))
        pong = json.loads(ws.receive_text())
        assert pong.get("type") == "pong"


# ============================================================================
# 2. ASYNCHRONOUS STREAMING LLM TESTS
# ============================================================================

def test_async_llm_stream_generator(monkeypatch):
    class _FakeResp:
        status_code = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def aiter_lines(self):
            for tok in ("Systems ", "online, ", "sir."):
                yield f'data: {json.dumps({"choices": [{"delta": {"content": tok}}]})}'
            yield "data: [DONE]"

    class _FakeClient:
        def stream(self, *a, **k): return _FakeResp()

    async def _test():
        llm = AsyncStreamingLLM(api_key="gsk_test_mock_key")
        monkeypatch.setattr(llm, "get_client", lambda: asyncio.sleep(0, result=_FakeClient()))
        tokens = []
        async for token in llm.stream_tokens("Hello Aero", system_instruction="Reply briefly."):
            tokens.append(token)
        return tokens

    tokens = asyncio.run(_test())
    assert "".join(tokens) == "Systems online, sir."


# ============================================================================
# 3. MCP SERVER & CLIENT INTEGRATION TESTS
# ============================================================================

def test_mcp_server_tools_list():
    tools = default_mcp_client.list_tools()
    tool_names = [t["name"] for t in tools]
    assert "execute_powershell" in tool_names
    assert "git_audit" in tool_names
    assert "vscode_bridge" in tool_names
    assert "read_project_file" in tool_names
    assert "write_project_file" in tool_names
    assert "self_heal_aero" in tool_names
    assert "gemini_neon_bridge" in tool_names
    assert "arrange_windows" in tool_names

def test_mcp_tool_execution():
    out = default_mcp_client.call_tool("git_audit", {"subcommand": "status"})
    assert isinstance(out, str)
    assert len(out) > 0

def test_langchain_mcp_tools_creation():
    lc_tools = create_langchain_mcp_tools(default_mcp_client)
    assert len(lc_tools) >= 5
    tool_map = {t.name: t for t in lc_tools}
    assert "write_project_file" in tool_map
    assert "execute_powershell" in tool_map

    # Execute a tool via LangChain StructuredTool interface
    res = tool_map["git_audit"].invoke({"subcommand": "status"})
    assert isinstance(res, str)


# ============================================================================
# 4. LANGCHAIN AGENTS WITH BUILT-IN MEMORY TESTS
# ============================================================================

class _FakeChunk:
    def __init__(self, c):
        self.content = c


class _FakeChatLLM:
    def __init__(self, reply="Mocked agent response, sir."):
        self.reply = reply

    async def astream(self, messages):
        for w in self.reply.split():
            yield _FakeChunk(w + " ")


def test_nova_langchain_agent_memory(monkeypatch):
    monkeypatch.setattr(nova_agent, "_active_llm", lambda: _FakeChatLLM("Cached architecture ready."))
    async def _test():
        nova_agent.memory.clear()
        assert len(nova_agent.memory.messages) == 0

        # Stream a task
        tokens = []
        async for token in nova_agent.stream_task("Analyze architecture for cache", action="code"):
            tokens.append(token)
        return tokens

    tokens = asyncio.run(_test())
    assert len(tokens) > 0
    # Built-in memory must contain the interaction
    assert len(nova_agent.memory.messages) >= 2
    assert isinstance(nova_agent.memory.messages[0], HumanMessage)

def test_sentinel_langchain_agent_mcp(monkeypatch):
    monkeypatch.setattr(sentinel_agent, "_active_llm", lambda: _FakeChatLLM("Security status: PASSED."))
    async def _test():
        sentinel_agent.memory.clear()
        tokens = []
        async for token in sentinel_agent.stream_audit("Write-Output 'Aero Sentinel Active'"):
            tokens.append(token)
        return tokens

    tokens = asyncio.run(_test())
    full = "".join(tokens)
    assert "Aero Sentinel Active" in full or "Auditing" in full
    assert len(sentinel_agent.memory.messages) >= 1

def test_pulse_langchain_agent_research(monkeypatch):
    opened = []
    import webbrowser
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(pulse_agent, "_active_llm", lambda: _FakeChatLLM("Quantum computing uses qubits."))
    async def _test():
        pulse_agent.memory.clear()
        tokens = []
        async for token in pulse_agent.stream_research("Quantum Computing"):
            tokens.append(token)
        return tokens

    tokens = asyncio.run(_test())
    assert len(tokens) > 0
    assert opened and "Quantum" in opened[0]
    assert len(pulse_agent.memory.messages) >= 1


# ============================================================================
# 5. ASYNC BACKEND AGENTS TESTS
# ============================================================================

def test_aero_async_agent(monkeypatch):
    monkeypatch.setattr(aero_agent, "_active_llm", lambda: _FakeChatLLM("All systems operational."))
    async def _test():
        aero_agent.memory.clear()
        tokens = []
        async for tok in aero_agent.stream_orchestration("System status check"):
            tokens.append(tok)
        return tokens

    tokens = asyncio.run(_test())
    assert len(tokens) > 0
    assert len(aero_agent.memory.messages) >= 1
    assert hasattr(aero_agent, "mcp_tools")
    assert len(aero_agent.mcp_tools) > 0

def test_atlas_async_agent(monkeypatch):
    monkeypatch.setattr(atlas_agent, "_active_llm", lambda: _FakeChatLLM("Async queue latency minimal."))
    async def _test():
        atlas_agent.memory.clear()
        tokens = []
        async for tok in atlas_agent.stream_reasoning("Evaluate async queue performance"):
            tokens.append(tok)
        return tokens

    tokens = asyncio.run(_test())
    assert len(tokens) > 0
    assert len(atlas_agent.memory.messages) >= 1
    assert hasattr(atlas_agent, "mcp_tools")
    assert len(atlas_agent.mcp_tools) > 0

def test_vibe_async_agent(monkeypatch):
    import tools as tools_mod
    pressed = []
    monkeypatch.setattr(tools_mod, "press", lambda *k: pressed.append(k))
    async def _test():
        vibe_agent.memory.clear()
        tokens = []
        async for tok in vibe_agent.execute_action("volume_up", "5"):
            tokens.append(tok)
        return tokens

    tokens = asyncio.run(_test())
    full = "".join(tokens)
    assert "VIBE" in full
    assert pressed == [("volup",)] * 5
    assert len(vibe_agent.memory.messages) >= 1
    assert hasattr(vibe_agent, "mcp_tools")
    assert len(vibe_agent.mcp_tools) > 0
