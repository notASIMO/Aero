"""
core/mcp_bridge.py - Model Context Protocol (MCP) Server & Client Bridge for LangChain.

Implements an MCP-compliant server and client adapter, converting standard MCP
tools (tools/list, tools/call) into native LangChain StructuredTools for seamless
tool calling within the LangChain agent framework.
"""

import os
import sys
import json
import asyncio
import subprocess
from typing import Dict, Any, List, Optional, Callable
from langchain_core.tools import StructuredTool, Tool
from pydantic import BaseModel, Field
from config import BASE_DIR, CREATE_NO_WINDOW

DANGEROUS_COMMANDS = [
    "rm -rf", "del /s", "remove-item -recurse", "format ", "git push --force", "shutdown"
]

class MCPServer:
    """
    Standard in-process Model Context Protocol (MCP) Server.
    Provides tools/list and tools/call endpoints according to the MCP spec.
    """

    def __init__(self, name: str = "aero-mcp-server", version: str = "1.0.0"):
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
        # 1. PowerShell execution tool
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

        # 2. Git audit tool
        self.register_tool(
            name="git_audit",
            description="Inspect git status, branch information, or recent commit logs.",
            input_schema={
                "type": "object",
                "properties": {
                    "subcommand": {"type": "string", "description": "status, log, or branch"}
                },
                "required": ["subcommand"]
            },
            handler=self._tool_git_audit
        )

        # 3. VS Code Bridge action tool
        self.register_tool(
            name="vscode_bridge",
            description="Trigger an action in VS Code via the Aero Bridge WebSocket.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Action name: trigger_chat, trigger_review, save"},
                    "payload": {"type": "string", "description": "Optional payload or message for VS Code"}
                },
                "required": ["action"]
            },
            handler=self._tool_vscode_bridge
        )

        # 4. File reader tool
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

        # 5. File writer tool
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

    # Tool Handlers
    def _tool_execute_powershell(self, command: str) -> str:
        low = command.lower()
        if any(bad in low for bad in DANGEROUS_COMMANDS):
            return f"MCP Security Guard: Command '{command}' was blocked for safety reasons."
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", command],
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
            async def _send():
                for port in (8766, 8765):
                    try:
                        async with websockets.connect(f"ws://localhost:{port}", open_timeout=0.8) as ws:
                            await ws.send(json.dumps({"action": action, "payload": payload}))
                            resp = await asyncio.wait_for(ws.recv(), timeout=2.0)
                            return json.loads(resp)
                    except Exception:
                        continue
                return None
            result = asyncio.run(_send())
            if result and result.get("status") == "success":
                return f"VS Code Bridge: Successfully executed '{action}'."
            return f"VS Code Bridge: Action '{action}' dispatched (Bridge idle)."
        except Exception as e:
            return f"Bridge notice: {e}"

    def _tool_read_file(self, path: str) -> str:
        fp = os.path.abspath(os.path.join(BASE_DIR, path)) if not os.path.isabs(path) else path
        if not os.path.exists(fp):
            return f"File not found: {path}"
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(4000)
        except Exception as e:
            return f"Read error: {e}"

    def _tool_write_file(self, path: str, content: str) -> str:
        fp = os.path.abspath(os.path.join(BASE_DIR, path)) if not os.path.isabs(path) else path
        try:
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w", encoding="utf-8") as f:
                f.write(content)
            return f"Successfully wrote {os.path.basename(fp)} ({len(content)} bytes)."
        except Exception as e:
            return f"Write error: {e}"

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


def create_langchain_mcp_tools(client: Optional[MCPClient] = None) -> List[StructuredTool]:
    """
    Discovers all tools exposed by the MCP server and adapts them into
    native LangChain StructuredTools with full argument validation.
    """
    mcp_cli = client or default_mcp_client
    tools_list = mcp_cli.list_tools()
    lc_tools = []

    for t in tools_list:
        name = t["name"]
        description = t["description"]

        # Closure to capture name correctly
        def make_executor(tool_name: str):
            def execute(**kwargs):
                return mcp_cli.call_tool(tool_name, kwargs)
            return execute

        lc_tool = StructuredTool.from_function(
            func=make_executor(name),
            name=name,
            description=description,
        )
        lc_tools.append(lc_tool)

    return lc_tools
