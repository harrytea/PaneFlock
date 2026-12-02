"""Session-scoped dispatch tools for the interactive lead."""
import json
import os
from pathlib import Path
import sys
import time

from super_agent.cli import bridge_available, bridge_request
from super_agent.runtime import RuntimeErrorState

ROUTING = """You are the dispatcher of a PaneFlock conversation. Answer conversational questions directly. Send every request requiring investigation, code, commands, experiments, implementation or verification to visible workers via paneflock_chat.dispatch_task. Keep coupled work together. Dispatch independent assignments together. Include the user's criteria, relevant context and permitted write paths in each assignment. Reuse the same request_id on retry. Give the user the queue receipt and return immediately, ready for their next message even while work is running. Task events arrive automatically. Never poll, wait in a loop, run the work yourself or start background terminals. On a completion event read the complete report, assess its evidence and settle that task with its sha256. Tell the user the verified result of their original request. Request clean_up when accepted or rejected and no jobs remain. Dispatch a repair for fixable findings, with the original acceptance checks. Surface a permission or environment blocker once and retry when its cause has changed. Keep unrelated requests independent."""

STR = {"type": "string", "minLength": 1}
PATHS = {"type": "array", "items": STR}


def tool(name, description, fields, required=()):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": fields, "required": list(required), "additionalProperties": False}}


TOOLS = [
    tool("dispatch_task", "Queue work in an independent visible conversation and return a receipt immediately.",
         {"request_id": STR, "assignment": STR, "write_paths": PATHS, "input_files": PATHS,
          "resources": PATHS, "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
          "role": {"enum": ["worker", "reviewer"]}, "dependencies": PATHS, "parent_task": STR},
         ["request_id", "assignment"]),
    tool("list_tasks", "Get task states and pane receipts for this conversation.", {}),
    tool("read_report", "Read a task's complete report and digest before deciding.", {"task_id": STR}, ["task_id"]),
    tool("settle_task", "Record an evidence-based decision. Set clean_up only after verifying no jobs remain.",
         {"task_id": STR, "report_sha256": STR, "decision": {"enum": ["accepted", "rejected", "needs_fix", "blocked"]},
          "evidence_files": PATHS, "clean_up": {"type": "boolean"}}, ["task_id", "report_sha256", "decision"]),
]


def receipt(task):
    return {key: task.get(key) for key in ("id", "request_id", "state", "pane_id", "session_id", "tab_id",
                                           "exit", "archive", "close")}


def execute(runtime, name, args):
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if not schema or not isinstance(args, dict) or args.keys() - schema["properties"].keys() or set(schema["required"]) - args.keys():
        raise RuntimeErrorState("Invalid dispatch tool or arguments")
    for key, value in args.items():
        field = schema["properties"][key]
        if ("enum" in field and value not in field["enum"]
                or field == STR and not (isinstance(value, str) and value.strip())
                or field == PATHS and not (isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value))
                or field.get("type") == "boolean" and type(value) is not bool):
            raise RuntimeErrorState("Invalid argument: " + key)
    if name == "dispatch_task":
        return receipt(runtime.enqueue(args.get("role", "worker"), args["assignment"], args["request_id"],
                                       dependencies=args.get("dependencies"), parent_task=args.get("parent_task"),
                                       write_paths=args.get("write_paths"), resources=args.get("resources"),
                                       input_files=args.get("input_files"), timeout=args.get("timeout_seconds")))
    if name == "list_tasks":
        runtime._binding()
        return [receipt(t) for t in runtime.store.snapshot()["tasks"].values()]
    if name == "read_report":
        report = runtime.read_report(args["task_id"])
        return {k: report[k] for k in ("task_id", "report", "report_path", "sha256")}
    if name == "settle_task":
        runtime._binding()
        tid = args["task_id"]
        t = runtime._task(tid)
        if not t.get("report") or t.get("report_sha256") != args["report_sha256"]:
            raise RuntimeErrorState("Read the complete current report first")
        decision = args["decision"]
        final = decision in ("accepted", "rejected")
        clean = args.get("clean_up", final and not t["report"]["background_jobs"])
        if clean and (t["report"]["background_jobs"] or not final):
            raise RuntimeErrorState("Cleanup needs a final decision and no surviving jobs")
        if t["state"] in ("accepted", "rejected") and t["state"] != decision:
            raise RuntimeErrorState("Task already settled with a different decision")
        if t["state"] != decision:
            runtime.decide(tid, decision, args.get("evidence_files") or [t["report_path"]])
        if clean and not t.get("cleanup_requested"):
            runtime._update(tid, cleanup_requested=True)
        return receipt(runtime._task(tid))
    raise RuntimeErrorState("Unknown dispatch operation")


def handle(message, root):
    method, params = message.get("method"), message.get("params", {})
    if "id" not in message:
        return None
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "instructions": ROUTING, "serverInfo": {"name": "PaneFlock", "version": "2"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call" and params.get("name") in {t["name"] for t in TOOLS}:
        try:
            token = os.environ["PANEFLOCK_DISPATCH_TOKEN"]
            # The first user turn can trigger the session hook and model tool
            # concurrently. Wait for binding only, before submitting anything.
            root = Path(root)
            deadline = time.monotonic() + 10
            while not bridge_available(root) and time.monotonic() < deadline:
                time.sleep(.05)
            value = bridge_request(root, "dispatcher", "dispatch-tool",
                                   {"tool": params["name"], "arguments": params.get("arguments", {})}, token=token)
            failed = isinstance(value, dict) and (value.get("status") == "error" or value.get("enabled") is False)
            result = {"isError": failed, "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    else:
        return {**reply, "error": {"code": -32601, "message": "Unknown method or tool"}}
    return {**reply, "result": result}


if __name__ == "__main__":
    for line in sys.stdin:
        reply = handle(json.loads(line), sys.argv[1])
        if reply is not None:
            print(json.dumps(reply), flush=True)
