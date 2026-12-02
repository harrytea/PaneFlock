#!/usr/bin/env python3
"""Read-only Herdr eligibility check; never touches Herdr outside its environment."""

import json
import os
import shutil
import subprocess
import uuid
import sys
import hashlib

sys.dont_write_bytecode = True


def check(native_pid=None, allow_native_foreground=False):
    from pathlib import Path
    try:
        ids = [str(uuid.UUID(os.environ[key])) for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID") if os.environ.get(key)]
        if len(set(ids)) > 1:
            return {"enabled": False, "status": "unconfirmed", "reason": "conflicting_thread_ids"}
        thread_id = ids[0] if ids else None
    except (ValueError, AttributeError):
        return {"enabled": False, "status": "unconfirmed", "reason": "invalid_thread_id"}

    def unknown(reason):
        return {"enabled": False, "status": "unconfirmed", "reason": reason, "thread_id": thread_id}

    # No direct Herdr access from an unmarked tool process. A registered bridge
    # already runs in a genuine Herdr-side context and checks this dialogue ID.
    if os.environ.get("HERDR_ENV") != "1":
        project = hashlib.sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:16]
        default = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "super-agent-cli" / project / (thread_id or "unbound")
        root = Path(os.environ.get("SUPER_AGENT_STATE_DIR", str(default)))
        try:
            available = thread_id and ((root / "bridge.json").exists() or (root / "bridge.sock").exists())
        except OSError as error:
            result = unknown("bridge_state_access_denied" if error.errno in (1, 13) else "bridge_state_unavailable")
            result["diagnostic"] = {"errno": error.errno, "phase": "state_lookup", "submitted": False}
            return result
        if available:
            try:
                from super_agent.cli import bridge_request
                response = bridge_request(root, thread_id, "whoami")
                if response.get("enabled") is True and response.get("status") == "confirmed" and response.get("thread_id") == thread_id:
                    return response
            except (OSError, ValueError, AttributeError, RuntimeError) as error:
                if getattr(error, "code", None) == "bridge_ipc_denied":
                    result = unknown("bridge_ipc_denied")
                    result["diagnostic"] = json.loads(error.details)
                    return result
            return unknown("bridge_binding_unconfirmed")
        return unknown("herdr_context_missing")
    if not os.environ.get("HERDR_PANE_ID"):
        return unknown("missing_caller_pane")
    if not thread_id:
        return unknown("current_thread_id_missing")
    binary = shutil.which("herdr")
    if binary is None:
        return unknown("herdr_cli_unavailable")
    try:
        result = subprocess.run(
            [binary, "pane", "current", "--current"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return unknown("herdr_session_unavailable")
    if result.returncode != 0:
        return unknown("herdr_session_unavailable")
    try:
        pane = json.loads(result.stdout)["result"]["pane"]
        context = {key: pane[key] for key in ("pane_id", "workspace_id", "tab_id")}
        if not all(isinstance(value, str) and value for value in context.values()):
            raise ValueError("Incomplete caller context")
    except (ValueError, KeyError, TypeError):
        return unknown("invalid_caller_context")
    try:
        result = subprocess.run([binary, "agent", "get", context["pane_id"]],
                                capture_output=True, text=True, timeout=5, check=False)
        if result.returncode:
            return unknown("caller_agent_unavailable")
        agent = json.loads(result.stdout)["result"]["agent"]
        identity = {}
        if native_pid is not None or (allow_native_foreground and agent.get("agent_session") in (None, {})):
            # Explicit PID is only a candidate, never authority. Verify kernel
            # argv/starttime, listener and live foreground ownership ourselves.
            from super_agent.activate import ActivationError, _read_origin, discover_origin
            from super_agent.foreground import verify_pair_message
            from super_agent.native_identity import verify_native_router
            from super_agent.herdr_adapter import HerdrAdapter
            if native_pid is not None and (type(native_pid) is not int or native_pid <= 0):
                return unknown("invalid_native_pid")
            try:
                origin = (_read_origin(Path("/proc") / str(native_pid), thread_id)
                          if native_pid is not None else discover_origin(thread_id))
            except ActivationError as error:
                return unknown(error.reason)
            backend = HerdrAdapter()
            identity = verify_native_router(backend, agent, thread_id, origin)
            try:
                verify_pair_message(backend, context["pane_id"], identity)
            except (ValueError, RuntimeError) as error:
                return unknown(str(error))
            return {"enabled": True, "status": "confirmed", "reason": "native_foreground_verified",
                    "thread_id": thread_id, **context, **identity}
        session = agent.get("agent_session") or {}
        try:
            agent_uuid = str(uuid.UUID(session.get("value", "")))
        except (ValueError, TypeError, AttributeError):
            agent_uuid = None
        if (agent.get("pane_id") != context["pane_id"] or agent.get("agent") != "codex"
                or session.get("agent") != "codex" or session.get("kind") != "id"
                or agent_uuid != thread_id):
            return unknown("caller_session_mismatch")
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError, TypeError, IndexError):
        return unknown("caller_agent_unavailable")
    # Use Herdr's resolved context, not guessed or possibly stale inherited IDs.
    return {"enabled": True, "status": "confirmed", "reason": "herdr_ready", "thread_id": thread_id, **context}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-pid", type=int, help="Candidate foreground process to verify")
    parser.add_argument("--allow-native-foreground", action="store_true", help="Verify the native foreground when Session metadata is absent")
    args = parser.parse_args()
    print(json.dumps(check(args.native_pid, args.allow_native_foreground), ensure_ascii=False))
