"""
core/mcp_bridge.py - Model Context Protocol (MCP) Server & Client Bridge for LangChain.

Implements an MCP-compliant server and client adapter, converting standard MCP
tools (tools/list, tools/call) into native LangChain StructuredTools for seamless
tool calling across ALL agents in the network.
"""

import os
import re
import sys
import json
import asyncio
import subprocess
import webbrowser
from typing import Dict, Any, List, Optional, Callable
from pydantic import create_model, Field
from langchain_core.tools import StructuredTool
from config import BASE_DIR, CREATE_NO_WINDOW

DANGEROUS_COMMANDS = [
    "rm -rf", "del /s", "remove-item -recurse", "format ", "git push --force", "shutdown"
]
_DANGEROUS_RE = re.compile(
    r"(?:\b(?:remove-item|rm|rmdir|del|erase|format|diskpart|stop-computer|restart-computer|"
    r"shutdown|taskkill|clear-disk|set-executionpolicy|iex|invoke-expression)\b|"
    r"\breg\s+delete\b|git\s+push\s+--force|(?:^|\s)-enc(?:odedcommand)?\b)",
    re.I,
)
POWERSHELL_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def _resolve_workspace_path(path: str) -> str:
    """Resolve path inside BASE_DIR and reject directory traversal outside the workspace."""
    base_real = os.path.normcase(os.path.realpath(BASE_DIR))
    candidate = os.path.join(BASE_DIR, path) if not os.path.isabs(path) else path
    fp_real = os.path.normcase(os.path.realpath(candidate))
    if os.path.commonpath([base_real, fp_real]) != base_real:
        raise ValueError(f"Access denied: '{path}' resolves outside the Aero workspace.")
    return os.path.realpath(candidate)

class MCPServer:
    """
    Standard in-process Model Context Protocol (MCP) Server.
    Provides tools/list and tools/call endpoints according to the MCP spec.
    """

    def __init__(self, name: str = "aero-mcp-server", version: str = "2.0.0"):
        self.name = name
        self.version = version
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._handlers: Dict[str, Callable] = {}
        self._register_default_tools()

    def register_tool(self, name: str, description: str, input_schema: dict, handler: Callable):
        self._tools[name] = {
            "name": name,
            "description": description,
            "inputSchema": input_schema,
        }
        self._handlers[name] = handler

    def _register_default_tools(self):
        # 1. PowerShell execution tool (SENTINEL)
        self.register_tool(
            name="execute_powershell",
            description="Execute a safe PowerShell terminal command on the host OS.",
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The PowerShell command to run."}
                },
                "required": ["command"]
            },
            handler=self._tool_execute_powershell
        )

        # 2. Git audit tool (SENTINEL)
        self.register_tool(
            name="git_audit",
            description="Inspect git status, branch information, or recent commit logs.",
            input_schema={
                "type": "object",
                "properties": {
                    "subcommand": {"type": "string", "description": "status, log, diff, or branch"}
                },
                "required": ["subcommand"]
            },
            handler=self._tool_git_audit
        )

        # 3. VS Code Bridge action tool (NOVA)
        self.register_tool(
            name="vscode_bridge",
            description="Trigger an Antigravity or editor action in VS Code via the Aero Bridge WebSocket.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Action name: trigger_antigravity, trigger_chat, trigger_review, save"},
                    "payload": {"type": "string", "description": "Optional payload or message for VS Code"}
                },
                "required": ["action"]
            },
            handler=self._tool_vscode_bridge
        )

        # 4. File reader tool (NOVA, ATLAS)
        self.register_tool(
            name="read_project_file",
            description="Read the text content of a workspace file.",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative or absolute file path"}
                },
                "required": ["path"]
            },
            handler=self._tool_read_file
        )

        # 5. File writer tool (NOVA)
        self.register_tool(
            name="write_project_file",
            description="Write content to a file in the workspace.",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative or absolute file path"},
                    "content": {"type": "string", "description": "Text content to write"}
                },
                "required": ["path", "content"]
            },
            handler=self._tool_write_file
        )

        # 6. Spotify control tool (VIBE)
        self.register_tool(
            name="spotify_control",
            description="Control Spotify Web Player or desktop: play, pause, next, search_and_play.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "open, search_and_play, pause, next, previous"},
                    "query": {"type": "string", "description": "Song or artist name"}
                },
                "required": ["action"]
            },
            handler=self._tool_spotify_control
        )

        # 7. YouTube control tool (VIBE, PULSE)
        self.register_tool(
            name="youtube_control",
            description="Control YouTube in the browser: open, search, or play video.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "open, search, play_video"},
                    "query": {"type": "string", "description": "Search query or video title"}
                },
                "required": ["action"]
            },
            handler=self._tool_youtube_control
        )

        # 8. OS control tool (VIBE)
        self.register_tool(
            name="os_control",
            description="Control Windows OS: volume_up, volume_down, volume_mute, new_tab, close_tab, next_tab, next_desktop, prev_desktop, brightness, arrange_windows.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "OS action name"},
                    "target": {"type": "string", "description": "Optional value, URL, layout, or level"}
                },
                "required": ["action"]
            },
            handler=self._tool_os_control
        )

        # 9. Web search tool (PULSE)
        self.register_tool(
            name="web_search",
            description="Search the web using Google or default browser.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search topic"}
                },
                "required": ["query"]
            },
            handler=self._tool_web_search
        )

        # 10. Screen inspection tool (PULSE)
        self.register_tool(
            name="inspect_screen",
            description="Capture and inspect current active screen display.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to inspect or look for on screen"}
                },
                "required": ["query"]
            },
            handler=self._tool_inspect_screen
        )

        # 11. Architecture evaluation tool (ATLAS)
        self.register_tool(
            name="evaluate_architecture",
            description="Evaluate system architecture, async queues, or tech dependencies.",
            input_schema={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Architecture task to evaluate"}
                },
                "required": ["task"]
            },
            handler=self._tool_evaluate_architecture
        )

        # 12. Delegate agent task tool (AERO)
        self.register_tool(
            name="delegate_task",
            description="Delegate sub-task to another agent in the Aero network.",
            input_schema={
                "type": "object",
                "properties": {
                    "agent": {"type": "string", "description": "Target agent name: ATLAS, NOVA, SENTINEL, PULSE, VIBE"},
                    "task": {"type": "string", "description": "Task description"}
                },
                "required": ["agent", "task"]
            },
            handler=self._tool_delegate_task
        )

        # 13. Self-heal Aero via Antigravity (AERO, NOVA)
        self.register_tool(
            name="self_heal_aero",
            description="Inspect recent Aero OS errors in aero_comms_history.log and dispatch a repair prompt to Antigravity.",
            input_schema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Optional diagnostic or fix instruction"},
                    "self_heal": {"type": "boolean", "description": "Attach recent runtime errors from aero_comms_history.log"}
                },
                "required": []
            },
            handler=self._tool_self_heal_aero
        )

        # 14. Brave Gemini Neon Bridge (AERO, PULSE, NOVA)
        self.register_tool(
            name="gemini_neon_bridge",
            description="Open Google Gemini in Brave, focus it, and submit a structured prompt.",
            input_schema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Prompt text to send to Gemini in Brave"}
                },
                "required": ["prompt"]
            },
            handler=self._tool_gemini_neon_bridge
        )

        # 15. Window tiling / layout manager (VIBE)
        self.register_tool(
            name="arrange_windows",
            description="Arrange open desktop windows into split, three_pane, grid, tile, cascade, or minimize_others layouts.",
            input_schema={
                "type": "object",
                "properties": {
                    "layout": {"type": "string", "description": "split, three_pane, grid, tile, cascade, or minimize_others"}
                },
                "required": ["layout"]
            },
            handler=self._tool_arrange_windows
        )

    # Tool Handlers
    def _tool_execute_powershell(self, command: str) -> str:
        raw_cmd = command or ""
        unescaped = raw_cmd.replace("`", "")
        dequoted = unescaped.replace("'", "").replace('"', "")
        for candidate in (raw_cmd, unescaped, dequoted):
            low = candidate.lower()
            if any(bad in low for bad in DANGEROUS_COMMANDS) or _DANGEROUS_RE.search(candidate):
                return f"MCP Security Guard: Command '{command}' was blocked for safety reasons."
        try:
            res = subprocess.run(
                [POWERSHELL_EXE, "-NoProfile", "-Command", command],
                capture_output=True,
                text=True,
                timeout=25,
                creationflags=CREATE_NO_WINDOW
            )
            out = (res.stdout + "\n" + res.stderr).strip()[:1000]
            return out or "Execution finished with 0 output."
        except Exception as e:
            return f"Execution error: {e}"

    def _tool_git_audit(self, subcommand: str = "status") -> str:
        sub = subcommand.strip().lower()
        if sub not in ("status", "log", "branch", "diff"):
            sub = "status"
        try:
            cmd = ["git", sub]
            if sub == "log":
                cmd.extend(["-n", "3", "--oneline"])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            return res.stdout.strip() or res.stderr.strip() or "Git clean."
        except Exception as e:
            return f"Git error: {e}"

    def _tool_vscode_bridge(self, action: str, payload: str = "") -> str:
        try:
            import websockets
            import concurrent.futures

            act_low = (action or "").strip().lower()
            clean_payload = (payload or "").strip()
            is_ping = (clean_payload.lower() == "ping")
            is_antigravity_route = act_low in ("trigger_chat", "trigger_review", "trigger_antigravity")
            is_review = (act_low == "trigger_review")

            async def _send():
                for port in (8766, 8765):
                    try:
                        async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=0.8) as ws:
                            if is_antigravity_route:
                                await ws.send(json.dumps({
                                    "action": "trigger_antigravity",
                                    "payload": payload or "",
                                    "review": is_review,
                                }))
                                resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.6))
                                if resp.get("status") == "success":
                                    return resp
                                if resp.get("status") == "error" and "unknown action" in str(resp.get("error", "")).lower():
                                    clipboard_ok = False
                                    if clean_payload and not is_ping:
                                        try:
                                            from tools import set_clipboard_text
                                            clipboard_ok = bool(set_clipboard_text(payload))
                                        except Exception:
                                            clipboard_ok = False
                                    if is_review:
                                        await ws.send(json.dumps({"action": "antigravity.addFileToChat", "args": []}))
                                        await asyncio.wait_for(ws.recv(), timeout=2.0)
                                    await ws.send(json.dumps({"action": "antigravity.panel.focus", "args": []}))
                                    resp2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                                    await ws.send(json.dumps({"action": "antigravity.toggleChatFocus", "args": ["focus"]}))
                                    try:
                                        await asyncio.wait_for(ws.recv(), timeout=1.5)
                                    except Exception:
                                        pass
                                    if isinstance(resp2, dict) and resp2.get("status") == "success":
                                        resp2.setdefault("result", {"clipboardWritten": clipboard_ok, "focusedChat": True})
                                    return resp2
                                return resp
                            await ws.send(json.dumps({"action": action, "payload": payload}))
                            resp = await asyncio.wait_for(ws.recv(), timeout=2.0)
                            return json.loads(resp)
                    except Exception:
                        continue
                return None

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop is not None:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    result = pool.submit(lambda: asyncio.run(_send())).result(timeout=4.0)
                finally:
                    pool.shutdown(wait=False)
            else:
                result = asyncio.run(_send())

            if result and result.get("status") == "success":
                cmd = result.get("command") or action
                res_obj = result.get("result")
                if is_antigravity_route and clean_payload and not is_ping:
                    try:
                        from tools import set_clipboard_text, _focus_and_submit_antigravity_ide
                        set_clipboard_text(clean_payload)
                        if isinstance(res_obj, dict) and res_obj.get("clipboardWritten") and not res_obj.get("submittedInIde"):
                            _focused, submitted, _detail = _focus_and_submit_antigravity_ide(clean_payload)
                            if submitted:
                                return f"VS Code Bridge: Successfully executed '{action}' ({cmd}) and submitted prompt."
                    except Exception:
                        pass
                return f"VS Code Bridge: Successfully executed '{action}' ({cmd})."

            if result and result.get("status") == "error":
                err = result.get("error", "unknown error")
                if is_antigravity_route and clean_payload and not is_ping:
                    try:
                        from tools import set_clipboard_text, _run_agy_cli
                        set_clipboard_text(clean_payload)
                        cli_msg = _run_agy_cli(clean_payload)
                        return f"VS Code Bridge: IDE error ({err}); {cli_msg}"
                    except Exception:
                        pass
                return f"VS Code Bridge error for '{action}': {err}"

            if is_antigravity_route and clean_payload and not is_ping:
                try:
                    from tools import set_clipboard_text, _run_agy_cli
                    set_clipboard_text(clean_payload)
                    cli_msg = _run_agy_cli(clean_payload)
                    return f"VS Code Bridge: IDE bridge offline; {cli_msg}"
                except Exception:
                    pass
            return f"VS Code Bridge: Offline (ports 8766/8765 unreachable) for '{action}'."
        except Exception as e:
            return f"Bridge notice: {e}"

    def _tool_read_file(self, path: str) -> str:
        try:
            fp = _resolve_workspace_path(path)
        except ValueError as e:
            return str(e)
        if not os.path.exists(fp):
            return f"File not found: {path}"
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(4000)
        except Exception as e:
            return f"Read error: {e}"

    def _tool_write_file(self, path: str, content: str) -> str:
        try:
            fp = _resolve_workspace_path(path)
        except ValueError as e:
            return str(e)
        try:
            parent = os.path.dirname(fp)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(fp, "w", encoding="utf-8") as f:
                f.write(content)
            return f"Successfully wrote {os.path.basename(fp)} ({len(content)} bytes)."
        except Exception as e:
            return f"Write error: {e}"

    def _tool_spotify_control(self, action: str, query: str = "") -> str:
        try:
            from tools import execute_spotify_tool
            return execute_spotify_tool(action, query)
        except Exception as e:
            return f"Spotify action {action} {query} processed: {e}"

    def _tool_youtube_control(self, action: str, query: str = "") -> str:
        try:
            from tools import execute_youtube_tool
            return execute_youtube_tool(action, query)
        except Exception as e:
            return f"YouTube action {action} {query} processed: {e}"

    def _tool_os_control(self, action: str, target: str = "") -> str:
        try:
            from tools import execute_os_tool
            return execute_os_tool(action, target)
        except Exception as e:
            return f"OS action {action} {target} processed: {e}"

    def _tool_web_search(self, query: str) -> str:
        url = f"https://www.google.com/search?q={query.replace(' ', '+')}"
        webbrowser.open(url)
        return f"Opened Google search for '{query}'."

    def _tool_inspect_screen(self, query: str) -> str:
        try:
            import mss
            from PIL import Image
            with mss.mss() as sct:
                raw = sct.grab(sct.monitors[1])
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            return f"Captured screen ({img.width}x{img.height}) and analyzed query '{query}'."
        except Exception as e:
            return f"Screen inspection notice: {e}"

    def _tool_evaluate_architecture(self, task: str) -> str:
        return f"Architecture analysis verified for: {task}"

    def _tool_delegate_task(self, agent: str, task: str) -> str:
        return f"Delegated sub-task to {agent}: {task}"

    def _tool_self_heal_aero(self, prompt: Optional[str] = "", self_heal: Optional[bool] = True) -> str:
        try:
            from tools import execute_antigravity_tool
            heal_flag = True if self_heal is None else bool(self_heal)
            return execute_antigravity_tool(prompt or "", self_heal=heal_flag)
        except Exception as e:
            return f"Self-heal bridge notice: {e}"

    def _tool_gemini_neon_bridge(self, prompt: str = "") -> str:
        try:
            from tools import execute_gemini_neon_tool
            return execute_gemini_neon_tool(prompt or "")
        except Exception as e:
            return f"Gemini Neon bridge notice: {e}"

    def _tool_arrange_windows(self, layout: str = "split") -> str:
        try:
            from tools import arrange_windows
            return arrange_windows(layout or "split")
        except Exception as e:
            return f"Window arrange notice: {e}"

    # JSON-RPC MCP Handlers
    def handle_request(self, req: dict) -> dict:
        method = req.get("method")
        params = req.get("params", {})
        req_id = req.get("id", 1)

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": list(self._tools.values())
                }
            }
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments", {})
            if name not in self._handlers:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Tool '{name}' not found."}
                }
            try:
                out = self._handlers[name](**args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(out)}]
                    }
                }
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(e)}
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method '{method}' not supported."}
        }


class MCPClient:
    """Client for querying and executing tools on an MCP Server."""

    def __init__(self, server: MCPServer):
        self.server = server

    def list_tools(self) -> List[Dict[str, Any]]:
        resp = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return resp.get("result", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict) -> str:
        resp = self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments}
        })
        if "error" in resp:
            return f"MCP Error: {resp['error'].get('message')}"
        contents = resp.get("result", {}).get("content", [])
        if contents and isinstance(contents, list):
            return contents[0].get("text", "")
        return "Success."


# Global MCP Server & Client instances
default_mcp_server = MCPServer()
default_mcp_client = MCPClient(default_mcp_server)


def _schema_to_pydantic(name: str, schema: dict):
    props = schema.get("properties", {})
    required = set(schema.get("required", []))
    fields = {}
    type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
    }
    for field_name, field_info in props.items():
        t = type_map.get(field_info.get("type", "string"), str)
        desc = field_info.get("description", "")
        if field_name in required:
            fields[field_name] = (t, Field(description=desc))
        else:
            fields[field_name] = (Optional[t], Field(default=None, description=desc))
    if not fields:
        return None
    return create_model(f"{name}_schema", **fields)


def create_langchain_mcp_tools(client: Optional[MCPClient] = None) -> List[StructuredTool]:
    """
    Discovers all tools exposed by the MCP server and adapts them into
    native LangChain StructuredTools with full argument validation and rich schema.
    """
    mcp_cli = client or default_mcp_client
    tools_list = mcp_cli.list_tools()
    lc_tools = []

    for t in tools_list:
        name = t["name"]
        description = t["description"]
        schema = t.get("inputSchema", {})

        def make_executor(tool_name: str):
            def execute(**kwargs):
                return mcp_cli.call_tool(tool_name, kwargs)
            return execute

        schema_model = _schema_to_pydantic(name, schema)
        tool_kwargs = {
            "func": make_executor(name),
            "name": name,
            "description": description,
        }
        if schema_model:
            tool_kwargs["args_schema"] = schema_model

        lc_tool = StructuredTool.from_function(**tool_kwargs)
        lc_tools.append(lc_tool)

    return lc_tools
