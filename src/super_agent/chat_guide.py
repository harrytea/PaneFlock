"""Read-only stdio MCP tool advertised to a PaneFlock chat opened without a goal."""

import json
import shlex
import sys

from super_agent.launch import WORKFLOW


TOOL = {
    "name": "delegation_guide",
    "description": ("Use when a user wants to delegate work to visible PaneFlock workers in this "
                    "Codex conversation. Returns the commands for this session. For ordinary chat "
                    "or discussion of a possible task, simply reply to the user."),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
}


def handle(message, root):
    method, params = message.get("method"), message.get("params", {})
    if "id" not in message:
        return None
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "PaneFlock", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call" and params.get("name") == TOOL["name"]:
        cli = shlex.join([sys.executable, "-I", "-m", "super_agent", "--state-dir", root])
        text = (f"Use this command prefix for the current conversation: {cli}\n"
                "Check status. When goal.state is awaiting_goal, run begin --objective TEXT "
                "with the user's agreed goal and repeat --criterion TEXT for specific acceptance "
                "criteria. Wait for binding if necessary. Then dispatch each independent assignment.\n"
                + WORKFLOW)
        result = {"content": [{"type": "text", "text": text}]}
    else:
        return {**reply, "error": {"code": -32601, "message": "Unknown method or tool"}}
    return {**reply, "result": result}


if __name__ == "__main__":
    for line in sys.stdin:
        reply = handle(json.loads(line), sys.argv[1])
        if reply is not None:
            print(json.dumps(reply), flush=True)
