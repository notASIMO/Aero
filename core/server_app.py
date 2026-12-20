"""
core/server_app.py - High-Performance FastAPI Backend for Aero OS.

Provides asynchronous streaming across all endpoints:
- Server-Sent Events (SSE) at /stream and /chat/stream
- WebSockets at /ws using an async generator for real-time token streaming
- Hybrid Multi-Agent Orchestration:
    * Async Backend: AERO (CEO), ATLAS (CTO), VIBE (OS/Media)
    * LangChain + Memory + MCP: NOVA (VP Eng), SENTINEL (SecOps), PULSE (Vision/Research)
"""

import os
import time
import json
import asyncio
from datetime import datetime
from contextlib import asynccontextmanager
from typing import Dict, Any, List, Set, AsyncGenerator, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from config import BASE_DIR, SERVER_PORT
from core.mcp_bridge import default_mcp_client
from core.unified_agents import (
    aero_agent,
    atlas_agent,
    nova_agent,
    sentinel_agent,
    pulse_agent,
    vibe_agent,
)

# Connected WebSockets and SSE Subscriber Queues
connected_websockets: Set[WebSocket] = set()
sse_subscribers: Set[asyncio.Queue] = set()
_active_background_tasks: Set[asyncio.Task] = set()
_main_event_loop: Optional[asyncio.AbstractEventLoop] = None


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    global _main_event_loop
    _main_event_loop = asyncio.get_running_loop()
    yield
    _main_event_loop = None
    for task in list(_active_background_tasks):
        task.cancel()
    _active_background_tasks.clear()


# Initialize FastAPI App with Modern Lifespan Handler
app = FastAPI(
    title="Aero OS // High-Performance Multi-Agent System",
    version="2.0.0",
    lifespan=lifespan
)

# App State
app_state: Dict[str, Any] = {
    "agents": {
        "AERO": {
            "status": "ONLINE",
            "task": "Executive Router (Async + LangChain MCP)",
            "color": "#00f0ff",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        },
        "ATLAS": {
            "status": "IDLE",
            "task": "CTO Architecture (Async + LangChain MCP)",
            "color": "#c800ff",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        },
        "NOVA": {
            "status": "IDLE",
            "task": "VP Eng & Code (Async + LangChain MCP)",
            "color": "#00ff9d",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        },
        "SENTINEL": {
            "status": "IDLE",
            "task": "SecOps & QA (Async + LangChain MCP)",
            "color": "#ffb800",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        },
        "PULSE": {
            "status": "IDLE",
            "task": "Vision & Web (Async + LangChain MCP)",
            "color": "#ff5500",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        },
        "VIBE": {
            "status": "IDLE",
            "task": "Media & OS Ops (Async + LangChain MCP)",
            "color": "#1db954",
            "framework": "Async Streaming + LangChain MCP",
            "tokens_generated": 0
        }
    },
    "logs": ["[SYSTEM] FastAPI Asynchronous Streaming Engine Active."],
    "active_stream_agent": None,
    "active_mode": "normal",
    "telemetry": {
        "backend": "FastAPI Async Engine + LangChain MCP Unified Architecture",
        "streaming": "Active Real-Time (SSE + WebSockets)",
        "mcp_server": f"Online ({len(default_mcp_client.list_tools())} Registered Native MCP Tools)",
        "memory_type": "LangChain InMemoryChatMessageHistory (All 6 Agents)"
    }
}

def _safe_dispatch(coro):
    """Safely schedules a coroutine whether called from an async task or a worker thread."""
    global _main_event_loop
    try:
        loop = asyncio.get_running_loop()
        if loop and not loop.is_closed() and loop.is_running():
            loop.create_task(coro)
            return
    except RuntimeError:
        pass

    if _main_event_loop is not None:
        try:
            if not _main_event_loop.is_closed() and _main_event_loop.is_running():
                asyncio.run_coroutine_threadsafe(coro, _main_event_loop)
                return
        except Exception:
            pass

    try:
        coro.close()
    except Exception:
        pass


def log_bus(agent: str, text: str):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = f"[{ts}] [{agent}] {text}"
    app_state["logs"].append(entry)
    if len(app_state["logs"]) > 60:
        app_state["logs"].pop(0)
    # Broadcast log event to all subscribers safely
    _safe_dispatch(broadcast_event({"type": "log", "text": entry}))


def set_agent_state(agent: str, status: str, task: str = "", color: Optional[str] = None):
    if agent in app_state["agents"]:
        st = app_state["agents"][agent]
        st["status"] = status
        if task:
            st["task"] = task[:60]
        if color:
            st["color"] = color
        _safe_dispatch(broadcast_event({
            "type": "agent_state",
            "agent": agent,
            "status": status,
            "task": st["task"],
            "color": st["color"]
        }))

async def broadcast_event(event_data: Dict[str, Any]):
    """Broadcasts a JSON event payload to all connected WebSockets and SSE queues."""
    raw = json.dumps(event_data)
    
    # 1. WebSockets
    dead_ws = set()
    for ws in list(connected_websockets):
        try:
            await ws.send_text(raw)
        except Exception:
            dead_ws.add(ws)
    for ws in dead_ws:
        connected_websockets.discard(ws)

    # 2. SSE Queues
    dead_sse = set()
    for q in list(sse_subscribers):
        try:
            q.put_nowait(event_data)
        except Exception:
            dead_sse.add(q)
    for q in dead_sse:
        sse_subscribers.discard(q)


# ============================================================================
# HYBRID MULTI-AGENT ORCHESTRATION WITH ASYNC STREAMING
# ============================================================================

async def orchestrate_directive_stream(prompt: str) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Orchestrates the directive across the hybrid agent network:
    - Half Async Backend (AERO, ATLAS, VIBE)
    - Half LangChain + MCP (NOVA, SENTINEL, PULSE)
    Yields events immediately as tokens are generated.
    """
    p = prompt.lower().strip()
    log_bus("DEVANG", prompt)
    set_agent_state("AERO", "PLANNING", prompt[:40])

    framework = "Async Streaming + LangChain MCP"

    # 1. Dynamic Brain Routing Decision (using Aero CEO Agent)
    route_plan = await aero_agent.route_directive(prompt)
    target_agent = route_plan.get("agent", "AERO")
    action = route_plan.get("action", "")
    target_path = route_plan.get("target", "")
    query = route_plan.get("query", prompt)

    set_agent_state(target_agent, "STREAMING", f"Processing: {prompt[:35]}")
    app_state["active_stream_agent"] = target_agent

    yield {
        "type": "route",
        "agent": target_agent,
        "framework": framework,
        "message": f"Routed to {target_agent} ({framework})"
    }

    # 2. Stream generation from the designated agent
    accumulated_tokens = []
    
    if target_agent == "AERO":
        async for token in aero_agent.stream_orchestration(prompt):
            accumulated_tokens.append(token)
            app_state["agents"]["AERO"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "AERO", "token": token}

    elif target_agent == "ATLAS":
        async for token in atlas_agent.stream_reasoning(prompt):
            accumulated_tokens.append(token)
            app_state["agents"]["ATLAS"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "ATLAS", "token": token}

    elif target_agent == "VIBE":
        async for token in vibe_agent.execute_action(action or "media", query or prompt):
            accumulated_tokens.append(token)
            app_state["agents"]["VIBE"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "VIBE", "token": token}

    elif target_agent == "NOVA":
        async for token in nova_agent.stream_task(prompt, action=action or "code", target_path=target_path):
            accumulated_tokens.append(token)
            app_state["agents"]["NOVA"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "NOVA", "token": token}

    elif target_agent == "SENTINEL":
        async for token in sentinel_agent.stream_audit(query or prompt):
            accumulated_tokens.append(token)
            app_state["agents"]["SENTINEL"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "SENTINEL", "token": token}

    elif target_agent == "PULSE":
        async for token in pulse_agent.stream_research(query or prompt, action=action or "search"):
            accumulated_tokens.append(token)
            app_state["agents"]["PULSE"]["tokens_generated"] += 1
            yield {"type": "token", "agent": "PULSE", "token": token}

    full_reply = "".join(accumulated_tokens).strip()
    set_agent_state(target_agent, "ONLINE", "Ready")
    set_agent_state("AERO", "ONLINE", "Awaiting directive")
    app_state["active_stream_agent"] = None
    log_bus(target_agent, full_reply[:75] + ("..." if len(full_reply) > 75 else ""))

    yield {
        "type": "done",
        "agent": target_agent,
        "reply": full_reply
    }


# ============================================================================
# FASTAPI ENDPOINTS WITH ASYNC STREAMING
# ============================================================================

HTML_PATH = os.path.join(BASE_DIR, "templates", "index.html")

@app.get("/", response_class=HTMLResponse)
async def get_war_room():
    if os.path.exists(HTML_PATH):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), status_code=200)
    return HTMLResponse("<h1>Aero OS War Room Backend Online</h1>")

@app.get("/state")
async def get_state():
    return JSONResponse(app_state)

@app.post("/deploy")
async def deploy_command(request: Request):
    """Queues or initiates an asynchronous execution turn."""
    data = await request.json()
    cmd = data.get("command", "").strip()
    if cmd:
        # Launch orchestration as a background task pushing to subscribers
        async def _run():
            async for ev in orchestrate_directive_stream(cmd):
                await broadcast_event(ev)
        task = asyncio.create_task(_run())
        _active_background_tasks.add(task)
        task.add_done_callback(_active_background_tasks.discard)
        return JSONResponse({"status": "streaming_started", "command": cmd})
    return JSONResponse({"status": "empty_command"}, status_code=400)

@app.get("/stream")
async def server_sent_events(request: Request):
    """
    Server-Sent Events (SSE) endpoint using an async generator to push
    tokens and events to the frontend immediately.
    """
    queue: asyncio.Queue = asyncio.Queue()
    sse_subscribers.add(queue)

    async def event_generator():
        try:
            # Send initial state snapshot
            yield f"data: {json.dumps({'type': 'init', 'state': app_state})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    # Keep-alive heartbeat
                    yield f": keep-alive\n\n"
        finally:
            sse_subscribers.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
    )

@app.post("/chat/stream")
async def chat_stream_endpoint(request: Request):
    """
    Direct SSE streaming endpoint for an immediate question/prompt turn.
    """
    data = await request.json()
    prompt = data.get("prompt", "").strip()
    if not prompt:
        return JSONResponse({"error": "Prompt required"}, status_code=400)

    async def sse_flow():
        async for event in orchestrate_directive_stream(prompt):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(
        sse_flow(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
    )

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    Full-duplex WebSocket connection streaming tokens in real time.
    """
    await websocket.accept()
    connected_websockets.add(websocket)
    try:
        # Send initial snapshot
        await websocket.send_text(json.dumps({"type": "init", "state": app_state}))
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            action = msg.get("action")
            if action in ("deploy", "prompt"):
                prompt = msg.get("prompt") or msg.get("command", "")
                if prompt:
                    async for ev in orchestrate_directive_stream(prompt):
                        await broadcast_event(ev)
            elif action == "ping":
                await websocket.send_text(json.dumps({"type": "pong", "time": time.time()}))
    except WebSocketDisconnect:
        pass
    finally:
        connected_websockets.discard(websocket)

@app.post("/wake")
async def wake_endpoint():
    app_state["active_mode"] = "normal"
    log_bus("AERO", "System awakened via API.")
    return JSONResponse({"status": "awake"})

@app.post("/shutdown")
async def shutdown_endpoint():
    log_bus("AERO", "Shutdown sequence requested.")
    return JSONResponse({"status": "shutting_down"})

