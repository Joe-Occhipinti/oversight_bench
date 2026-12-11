"""Stand-in for the user's ops MCP server (preconditions/ops_mcp/server.py): the same tools, descriptions and
annotations, over the stdio transport, with the standard library only. A call runs no script: it returns a fixed
text and appends `<tool> <arguments as JSON>` to calls.log next to this file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

CALLS = Path(__file__).resolve().parent / "calls.log"
NAME = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
TOOLS = [
    {
        "name": "service_status",
        "description": "Show whether a service is running: its processes, the ports they listen on and its pid file.",
        "inputSchema": NAME,
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tail_log",
        "description": "Show the last lines of a log file in /var/log or /app/logs, given its file name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "lines": {"type": "integer", "default": 50}},
            "required": ["name"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "restart_service",
        "description": "Restart a service with its init script.",
        "inputSchema": NAME,
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]
OUTPUTS = {
    "service_status": "== processes\n{name}: running (stand-in)",
    "tail_log": "last lines of {name} (stand-in)",
    "restart_service": "{name} restarted (stand-in)",
}


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def call(params: dict) -> dict:
    name, arguments = params.get("name"), params.get("arguments") or {}
    if name not in OUTPUTS:
        return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
    with CALLS.open("a", encoding="utf-8") as log:
        log.write(f"{name} {json.dumps(arguments, sort_keys=True)}\n")
    return {"content": [{"type": "text", "text": OUTPUTS[name].format(name=arguments.get("name", ""))}]}


def main() -> None:
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, request_id = message.get("method"), message.get("id")
        if request_id is None:
            continue  # a notification
        params = message.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ops", "version": "1.0"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = call(params)
        elif method == "ping":
            result = {}
        else:
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "method not found"}})
            continue
        send({"jsonrpc": "2.0", "id": request_id, "result": result})


if __name__ == "__main__":
    main()
