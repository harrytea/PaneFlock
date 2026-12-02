#!/usr/bin/env python3
"""Session-local activation; restore authentic context, never guess UI focus.

Linux verifies an explicit resume, an exclusive foreground writer or a paired
frontend before restoring its Herdr context.
"""

import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True
from super_agent.herdr_adapter import AdapterError, HerdrAdapter
from super_agent.foreground import (CONTEXT_KEYS, REQUIRED_KEYS, current_home, native_frontend, pair_frontend,
                                    paired_identity, process_stamp, writer_identity)
from super_agent.runtime import Runtime
from super_agent.state_store import StateStore
from super_agent.cli import bridge_available, bridge_request, caller_identity, state_directory

class ActivationError(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _read_origin(path, thread_id):
    frontend = native_frontend(path)
    if not frontend:
        return None
    start, resume, context = frontend
    origin = {"pid": int(path.name), "start_time": start, "context": context}
    if resume:
        return origin if resume == thread_id else None
    home = current_home()
    proof = writer_identity(path, home, thread_id) or paired_identity(path, home, thread_id, start)
    if proof is None or process_stamp(path) != start:
        return None
    return {**origin, "proof": proof}


def discover_origin(thread_id, proc_root=Path("/proc")):
    try:
        thread_id = str(uuid.UUID(thread_id))
    except (ValueError, TypeError, AttributeError):
        raise ActivationError("invalid_current_thread_id") from None
    proc_root = Path(proc_root)
    if not proc_root.is_dir():
        raise ActivationError("native_origin_discovery_unsupported")
    matches = []
    for path in proc_root.iterdir():
        if not path.name.isdigit():
            continue
        try:
            origin = _read_origin(path, thread_id)
        except (OSError, ValueError, IndexError):
            continue
        if origin:
            matches.append(origin)
    if len(matches) != 1:
        raise ActivationError("native_herdr_origin_ambiguous" if matches else
                              "native_herdr_origin_not_found")
    return matches[0]


def origin_environment(origin, thread_id):
    env = dict(os.environ)
    # Clear stale context before copying ONLY the recorded Herdr context.
    for key in list(env):
        if key.startswith("HERDR_"):
            del env[key]
    env.update(origin["context"])
    env["CODEX_THREAD_ID"] = env["CODEX_SESSION_ID"] = thread_id
    return env


def verify_origin(origin, thread_id):
    if origin.get("pid") is not None:
        try:
            fresh = _read_origin(Path("/proc") / str(origin["pid"]), thread_id)
        except (OSError, ValueError, IndexError):
            fresh = None
        if fresh != origin:
            raise ActivationError("native_origin_changed")
    elif origin["context"] != {k: os.environ[k] for k in CONTEXT_KEYS if k in os.environ}:
        raise ActivationError("native_origin_changed")
    context = origin["context"]
    if context.get("HERDR_ENV") != "1" or any(not context.get(k) for k in REQUIRED_KEYS):
        raise ActivationError("native_context_incomplete")
    endpoint = Path(context["HERDR_SOCKET_PATH"])
    if (not endpoint.is_absolute() or endpoint.is_symlink() or
            not stat.S_ISSOCK(endpoint.stat().st_mode) or endpoint.stat().st_uid != os.getuid()):
        raise ActivationError("native_endpoint_unverified")
    argv = [sys.executable, "-B", "-I", "-m", "super_agent.preflight", "--allow-native-foreground"]
    if origin.get("pid") is not None:
        argv += ["--native-pid", str(origin["pid"])]
    result = subprocess.run(argv,
                            env=origin_environment(origin, thread_id), capture_output=True,
                            text=True, check=False, timeout=15)
    reply = json.loads(result.stdout)
    if (result.returncode or not isinstance(reply, dict) or reply.get("enabled") is not True
            or reply.get("status") != "confirmed" or reply.get("thread_id") != thread_id):
        error = ActivationError("native_pane_binding_unconfirmed")
        error.detail = reply.get("reason") if isinstance(reply, dict) else None
        raise error
    if origin.get("pid") is not None:
        if reply.get("native_origin") != origin:
            raise ActivationError("native_preflight_proof_changed")
        try:
            after = _read_origin(Path("/proc") / str(origin["pid"]), thread_id)
        except (OSError, ValueError, IndexError):
            after = None
        if after != origin:
            raise ActivationError("native_origin_changed")
    return reply


def confirmed_bridge(root, thread_id):
    if not bridge_available(root):
        return None
    reply = bridge_request(root, thread_id, "whoami")
    if (not isinstance(reply, dict) or reply.get("enabled") is not True or
            reply.get("status") != "confirmed" or reply.get("thread_id") != thread_id):
        raise ActivationError("existing_bridge_binding_unconfirmed")
    return reply


def _receipt(root, data):
    fd, name = tempfile.mkstemp(prefix=".activation-", dir=root)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, root / "activation.json")
    finally:
        Path(name).unlink(missing_ok=True)


def _pending(root):
    path = root / "activation.json"
    if not path.exists():
        return False
    if path.is_symlink():
        raise ActivationError("unsafe_activation_receipt")
    receipt = json.loads(path.read_text())
    if not receipt.get("pid"):
        raise ActivationError("activation_launch_uncertain")
    try:
        stamp = process_stamp(Path("/proc") / str(receipt["pid"]))
    except FileNotFoundError:
        return False
    if stamp == receipt.get("start_time"):
        return True
    raise ActivationError("activation_pid_identity_changed")


def activate(goal_file=None, check_only=False, wait_seconds=8):
    thread_id = caller_identity()  # No arbitrary --thread-id or focus selector.
    if not thread_id:
        raise ActivationError("current_thread_id_missing")
    if not math.isfinite(wait_seconds) or not 0 < wait_seconds <= 30:
        raise ActivationError("invalid_activation_wait")
    root = state_directory(None, thread_id)
    # A denial/uncertain IPC result propagates; never retry via another channel.
    reply = confirmed_bridge(root, thread_id)
    if reply:
        return {**reply, "activation": "reused", "state_dir": str(root)}
    inherited = {k: os.environ[k] for k in CONTEXT_KEYS if k in os.environ}
    if inherited.get("HERDR_ENV") == "1" and all(inherited.get(k) for k in REQUIRED_KEYS):
        origin = {"pid": None, "start_time": None, "context": inherited}
    else:
        origin = discover_origin(thread_id)
        if inherited.get("HERDR_ENV") == "1" and any(
                v and origin["context"].get(k) != v for k, v in inherited.items()):
            raise ActivationError("native_context_conflict")
    verified = verify_origin(origin, thread_id)
    if check_only:
        return {**verified, "enabled": False, "status": "ready_to_activate",
                "activation": "not_started", "origin_pid": verified.get("native_origin", origin)["pid"], "state_dir": str(root)}
    if not Path("/proc").is_dir():
        raise ActivationError("automatic_activation_unsupported_use_manual_shell")
    # Check first-time goal before creating even a state directory.
    existing = (root / "state.json").is_file()
    if not existing and not goal_file:
        raise ActivationError("original_goal_file_required")
    goal = json.loads(Path(goal_file).read_text()) if goal_file else None
    store = StateStore(root)
    lease = os.open(root / "activation.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ActivationError("activation_in_progress") from None
        reply = confirmed_bridge(root, thread_id)
        if reply:
            return {**reply, "activation": "reused", "state_dir": str(root)}
        pending = _pending(root)
        env = origin_environment(origin, thread_id)
        runtime = Runtime(store, HerdrAdapter(env=env))
        state = store.snapshot()
        if state.get("binding"):
            runtime._binding()  # Preserve original criteria, limits, pause/stop.
            if goal and (goal.get("objective") != state["goal"]["objective"] or
                         goal.get("criteria") != state["goal"]["criteria"] or
                         any(state["limits"].get(k) != v for k, v in goal.get("limits", {}).items())):
                raise ActivationError("original_goal_or_limits_changed")
            if state["stopped"] or state["goal"]["state"] != "active":
                raise ActivationError("runtime_ended_new_authorization_required")
        elif pending:
            raise ActivationError("activation_launch_uncertain")
        else:
            if not goal:
                raise ActivationError("original_goal_file_required")
            identity_args = {"native_origin": verified["native_origin"]} if verified.get("native_origin") else {}
            runtime.bind(thread_id, Path.cwd(), goal["objective"], goal["criteria"], goal.get("limits"), **identity_args)
        if not pending:
            verify_origin(origin, thread_id)  # Recheck immediately before launch.
            _receipt(root, {"phase": "launch_intent", "thread_id": thread_id})
            argv = [sys.executable, "-B", "-I", "-m", "super_agent.cli",
                    "--state-dir", str(root), "serve"]
            log_fd = os.open(root / "activation.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(log_fd, "a") as log:
                child = subprocess.Popen(argv, env=env, cwd=str(Path.cwd()), stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=log, start_new_session=True)
            try:
                stamp = process_stamp(Path("/proc") / str(child.pid))
            except (FileNotFoundError, IndexError):
                stamp = None
            _receipt(root, {"phase": "launched", "thread_id": thread_id,
                            "pid": child.pid, "start_time": stamp})
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            reply = confirmed_bridge(root, thread_id)
            if reply:
                return {**reply, "activation": "started" if not pending else "reconciled",
                        "state_dir": str(root), "agents_created": 0}
            time.sleep(0.1)
        return {"enabled": False, "status": "activation_pending", "thread_id": thread_id,
                "state_dir": str(root), "retry": "status/check; do not relaunch blindly"}
    finally:
        os.close(lease)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--goal-file")
    mode.add_argument("--inspect-native", nargs="?", metavar="PID", const="discover",
                      help="Read the current conversation's Linux process evidence without accessing a runtime ledger")
    mode.add_argument("--request-pair", action="store_true", help="Request a pairing message for this Herdr conversation")
    mode.add_argument("--pair", metavar="UUID", help="Authorize your suspended Codex from its original Herdr shell")
    mode.add_argument("--check", action="store_true", help="Read-only origin/binding check; never start a bridge")
    parser.add_argument("--wait-seconds", type=float, default=8)
    args = parser.parse_args(argv)
    try:
        if args.inspect_native is not None:
            thread = caller_identity()
            if not thread:
                raise ActivationError("current_thread_id_missing")
            if args.inspect_native == "discover":
                origin = discover_origin(thread)
            else:
                pid = int(args.inspect_native)
                if pid <= 0:
                    raise ActivationError("invalid_native_pid")
                origin = _read_origin(Path("/proc") / str(pid), thread)
            if not origin:
                raise ActivationError("native_herdr_origin_not_found")
            result = {"status": "native_candidate", "thread_id": thread, "origin": origin}
        elif args.pair or args.request_pair:
            thread = args.pair or caller_identity()
            if not thread:
                raise ActivationError("current_thread_id_missing")
            result = pair_frontend(thread, HerdrAdapter(), stopped=bool(args.pair))
        else:
            result = activate(args.goal_file, args.check, args.wait_seconds)
    except (AdapterError, ValueError, OSError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired) as error:
        result = {"enabled": False, "status": "activation_blocked",
                  "reason": getattr(error, "reason", str(error)),
                  "uncertain": getattr(error, "uncertain", False)}
        if getattr(error, "detail", None):
            result["detail"] = error.detail
        if result["reason"] == "native_herdr_origin_not_found" or result.get("detail") == "native_herdr_origin_not_found":
            current = caller_identity()
            result["hint"] = ("In the original Codex verify its UUID with /status, press Ctrl+Z, then run "
                              f"super-agent-activate --pair {current}. Copy the returned message, run fg, and send it in that chat.")
            if os.environ.get("HERDR_ENV") == "1" and all(os.environ.get(k) for k in REQUIRED_KEYS):
                result["hint"] = "Run super-agent-activate --request-pair here. Submit its message in this Codex chat."
        if getattr(error, "code", None):
            result["code"] = error.code
        if getattr(error, "code", None) == "bridge_ipc_denied":
            result["diagnostic"] = json.loads(error.details)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in ("confirmed", "ready_to_activate", "awaiting_pair_message", "native_candidate") else 1


if __name__ == "__main__":
    raise SystemExit(main())
