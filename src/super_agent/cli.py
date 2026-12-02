#!/usr/bin/env python3
"""Coordinate visible independent Codex conversations in Herdr."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import struct
import sys
import time
import uuid
from importlib.metadata import version
import hmac
import hashlib
import tempfile

sys.dont_write_bytecode = True
from super_agent.herdr_adapter import AdapterError, HerdrAdapter
from super_agent.codex_adapter import CodexAdapter, read_final_message
from super_agent.state_store import StateStore
from super_agent.runtime import Runtime, RuntimeErrorState, session_id
from super_agent.native_identity import locate_router

MAX_PACKET = 1024 * 1024


def unconfirmed(reason="herdr_context_missing", thread_id=None):
    return {"enabled": False, "status": "unconfirmed", "reason": reason,
            "thread_id": thread_id}


def caller_identity(explicit=None, allow_bootstrap=False):
    inherited_ids = [str(uuid.UUID(os.environ[key])) for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID") if os.environ.get(key)]
    if len(set(inherited_ids)) > 1:
        raise RuntimeErrorState("Conflicting current dialogue identities")
    inherited = inherited_ids[0] if inherited_ids else None
    explicit = str(uuid.UUID(explicit)) if explicit else None
    if explicit and inherited and explicit != inherited:
        raise RuntimeErrorState("Cannot override the current dialogue identity")
    if explicit and not inherited and not (allow_bootstrap and os.environ.get("HERDR_ENV") == "1"):
        raise RuntimeErrorState("Cannot override current dialogue identity outside a verified Herdr shell")
    selected = explicit or inherited
    if selected:
        return str(uuid.UUID(selected))
    return None


def state_directory(explicit, thread_id):
    explicit = explicit or os.environ.get("SUPER_AGENT_STATE_DIR")
    if explicit:
        result = Path(explicit).expanduser().resolve()
    else:
        root = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
        project = hashlib.sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:16]
        result = root / "super-agent-cli" / project / (thread_id or "unbound")
    package = Path(__file__).resolve().parent
    if result == package or package in result.parents:
        raise RuntimeErrorState("Runtime state must not be stored inside the installed package")
    return result


def bridge_path(root):
    descriptor = root / "bridge.json"
    if descriptor.exists():
        if descriptor.is_symlink() or descriptor.stat().st_uid != os.getuid():
            raise RuntimeErrorState("Unsafe bridge descriptor")
        data = json.loads(descriptor.read_text(encoding="utf-8"))
        if data.get("state_dir") != str(root) or data.get("owner_uid") != os.getuid():
            raise RuntimeErrorState("Bridge descriptor ownership/scope mismatch")
        path = Path(data["socket"])
        if not path.is_absolute():
            raise RuntimeErrorState("Bridge socket path must be absolute")
        return path
    return root / "bridge.sock"  # Compatibility with explicit local test transports.


def bridge_available(root):
    return (root / "bridge.json").exists() or (root / "bridge.sock").exists()


def bridge_request(root, caller, operation, payload=None, *, token=None):
    path = bridge_path(root)
    if not path.exists():
        return unconfirmed("bridge_unavailable", caller)
    if path.is_symlink() or not stat.S_ISSOCK(path.stat().st_mode) or path.stat().st_uid != os.getuid():
        raise RuntimeErrorState("Unsafe bridge socket")
    if not caller:
        return unconfirmed("current_thread_id_missing")
    message = {"caller_thread_id": caller, "operation": operation, "payload": payload or {}, "state_dir": str(root)}
    if token is not None:
        message["dispatch_token"] = token
    raw = (json.dumps(message, ensure_ascii=False) + "\n").encode()
    if len(raw) > MAX_PACKET:
        raise RuntimeErrorState("Bridge request exceeds size limit")
    submitted = False
    phase = "socket_create"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(20)
            phase = "connect"
            connection.connect(str(path))
            if hasattr(socket, "SO_PEERCRED"):
                _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    raise RuntimeErrorState("Bridge belongs to a different OS user")
            submitted = True
            phase = "request"
            connection.sendall(raw)
            response = bytearray()
            while b"\n" not in response:
                chunk = connection.recv(65536)
                if not chunk:
                    raise AdapterError("Bridge disconnected; do not blindly resend", uncertain=True)
                response.extend(chunk)
                if len(response) > MAX_PACKET * 4:
                    raise AdapterError("Oversized bridge response", uncertain=True)
            try:
                return json.loads(bytes(response).split(b"\n", 1)[0])
            except ValueError as error:
                raise AdapterError("Invalid bridge reply; outcome unknown", uncertain=True) from error
    except OSError as error:
        denied = error.errno in (1, 13)
        raise AdapterError("Bridge IPC permission denied" if denied else "Bridge transport failure",
                           uncertain=submitted,
                           code="bridge_ipc_denied" if denied else "bridge_transport_failure",
                           details=json.dumps({"errno": error.errno, "phase": phase,
                                               "submitted": submitted, "message": str(error)})) from error


def dispatch(runtime, caller, operation, payload):
    if not isinstance(payload, dict):
        raise RuntimeErrorState("Operation payload must be an object")
    task_id = payload.get("task_id")
    runtime.authorize(caller, operation, task_id)
    if operation in ("doctor", "whoami"):
        return {"enabled": True, "status": "confirmed", **runtime._binding()}
    if operation == "status":
        return runtime.status()
    if operation == "read-report":
        return runtime.read_report(**payload)
    if operation == "begin":
        return runtime.begin(**payload)
    if operation == "enqueue":
        return runtime.enqueue(**payload)
    if operation == "collect":
        return runtime.collect(**payload)
    if operation == "report":
        return runtime.submit_report(**payload)
    if operation == "ack-report":
        return runtime.ack_report(**payload)
    if operation == "retry-archive":
        return runtime.retry_archive(**payload)
    if operation == "message":
        return runtime.message(**payload)
    if operation == "reconcile-input-snapshot":
        return runtime.reconcile_input_snapshot(**payload)
    if operation == "cleanup":
        return runtime.cleanup(**payload)
    if operation == "decide":
        return runtime.decide(**payload)
    if operation == "finish":
        return runtime.finish(**payload)
    if operation == "events":
        return runtime.events(**payload)
    if operation == "ack":
        return runtime.ack(**payload)
    if operation == "pause":
        return runtime.pause(True)
    if operation == "resume":
        return runtime.pause(False)
    if operation == "set-scheduling-policy":
        return runtime.set_scheduling_policy(**payload)
    if operation == "set-task-policy":
        return runtime.set_task_policy(**payload)
    if operation == "stop":
        return runtime.stop()
    if operation == "recover":
        return runtime.recover()
    if operation == "tick":
        return runtime.tick()
    if operation == "notify":
        return runtime.deliver_events()
    if operation == "shutdown":
        return {"status": "bridge_shutdown_requested", "tasks_not_killed": True}
    raise RuntimeErrorState("Unsupported operation")


class BridgeServer(socketserver.UnixStreamServer):
    allow_reuse_address = False

    def __init__(self, path, runtime):
        self.runtime = runtime
        self.scheduler = None
        self.running = True
        super().__init__(str(path), BridgeHandler)
        self.timeout = 2


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            if hasattr(socket, "SO_PEERCRED"):
                _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    raise RuntimeErrorState("Cross-user bridge request refused")
            raw = self.rfile.readline(MAX_PACKET + 1)
            if len(raw) > MAX_PACKET or not raw.endswith(b"\n"):
                raise RuntimeErrorState("Oversized or incomplete request")
            message = json.loads(raw)
            if message.get("state_dir") != str(self.server.runtime.store.root):
                raise RuntimeErrorState("Bridge request targets a different runtime")
            operation = message["operation"]
            runtime = self.server.runtime
            if operation == "dispatch-tool":
                from super_agent.chat_guide import execute
                token = message.get("dispatch_token")
                if not runtime.dispatch_token or not isinstance(token, str) or not hmac.compare_digest(runtime.dispatch_token, token):
                    raise RuntimeErrorState("Invalid dispatcher capability")
                payload = message["payload"]
                result = execute(runtime, payload["tool"], payload["arguments"])
            else:
                args = (runtime, message["caller_thread_id"], operation, message.get("payload", {}))
                # Legacy CLI mutations and pane operations retain one writer.
                if self.server.scheduler:
                    result = self.server.scheduler.submit(dispatch, *args).result()
                else:
                    result = dispatch(*args)
            if operation == "shutdown":
                self.server.running = False
        except (AdapterError, ValueError, KeyError, OSError, TypeError, AttributeError) as error:
            result = {"status": "error", "reason": str(error), "uncertain": getattr(error, "uncertain", False)}
        try:
            self.wfile.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
        except OSError:
            pass  # The durable ledger, not this connection, records the outcome.


def serve(runtime, owner_alive=None):
    runtime._binding()
    root = runtime.store.root
    # Unix sockets should not live on NAS or exceed sockaddr_un's path limit.
    filename = hashlib.sha256(str(root).encode()).hexdigest()[:24] + ".sock"
    suffix = f"super-agent-{os.getuid()}"
    explicit = os.environ.get("SUPER_AGENT_SOCKET_DIR")
    base = Path(os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir()))
    socket_dir = Path(explicit) if explicit else base / suffix
    if not explicit and len(os.fsencode(socket_dir / filename)) >= 104:
        socket_dir = Path("/tmp") / suffix
    if socket_dir.is_symlink():
        raise RuntimeErrorState("Unsafe local socket directory")
    socket_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if socket_dir.stat().st_uid != os.getuid() or socket_dir.stat().st_mode & 0o022:
        raise RuntimeErrorState("Socket directory must be private and owned by this user")
    path = socket_dir / filename
    if len(os.fsencode(path)) >= 104:
        raise RuntimeErrorState("Socket path too long; set a short private SUPER_AGENT_SOCKET_DIR")
    lock = os.open(root / "serve.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    server = None
    created_inode = None
    old_handlers = {}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not stat.S_ISSOCK(path.stat().st_mode) or path.stat().st_uid != os.getuid():
                raise RuntimeErrorState("Refusing to replace an unsafe socket path")
            # Only the process holding this runtime's exclusive serve lock may
            # remove the stale socket of a previous process.
            path.unlink()
        server = BridgeServer(path, runtime)
        os.chmod(path, 0o600)
        created_inode = path.stat().st_ino
        descriptor = {"pid": os.getpid(), "started_at": time.time(), "owner_uid": os.getuid(),
                      "state_dir": str(root), "socket": str(path),
                      "thread_id": runtime.store.snapshot()["binding"]["thread_id"]}
        fd, name = tempfile.mkstemp(prefix=".bridge-", dir=root)
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(descriptor))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, root / "bridge.json")
        for sig in (() if runtime.router_backend else (signal.SIGINT, signal.SIGTERM)):
            old_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda *_: setattr(server, "running", False))
        if owner_alive is None:
            print(json.dumps({"status": "serving", "socket": str(path), "tasks_not_restarted": True}), flush=True)
        runtime.recover()
        with runtime.store.transaction() as state:
            runtime._event(state, "runtime.ready", state_dir=str(root),
                           note="Verified bridge is ready; continue only the original authorized goal")
        last_error = None
        def tick():
            nonlocal last_error
            try:
                runtime.tick()
                last_error = None
            except (AdapterError, ValueError, OSError, KeyError, TypeError) as error:
                if str(error) != last_error:
                    with (root / "service.log").open("a", encoding="utf-8") as output:
                        output.write(json.dumps({"at": time.time(), "error": str(error)}) + "\n")
                    last_error = str(error)

        # Herdr may take seconds to launch or exit a pane. Keep the dispatch
        # socket responsive while a single scheduler owns those side effects.
        if runtime.router_backend:
            server.scheduler = ThreadPoolExecutor(max_workers=1)
        pending = None
        while server.running and (owner_alive is None or owner_alive()):
            server.handle_request()
            if not server.running:
                break
            if server.scheduler is None:
                tick()
            elif pending is None or pending.done():
                if pending is not None:
                    pending.result()
                pending = server.scheduler.submit(tick)
    finally:
        if server and server.scheduler:
            server.scheduler.shutdown()
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        if server:
            server.server_close()
        if created_inode is not None and path.exists() and path.stat().st_ino == created_inode:
            path.unlink()
        descriptor = root / "bridge.json"
        if descriptor.exists():
            try:
                if json.loads(descriptor.read_text(encoding="utf-8")).get("pid") == os.getpid():
                    descriptor.unlink()
            except (OSError, ValueError):
                pass
        os.close(lock)


def parser():
    result = argparse.ArgumentParser(prog="paneflock" if Path(sys.argv[0]).name == "paneflock" else "super-agent", description=__doc__)
    result.add_argument("--state-dir")
    result.add_argument("--thread-id", help="Bootstrap identity in a genuine Herdr shell; never a focus selector")
    result.add_argument("--version", action="version", version="%(prog)s " + version("herdr-super-agent"))
    sub = result.add_subparsers(dest="operation")
    result.set_defaults(operation="run", goal=None, task=[], criterion=[], write_path=[])
    sub.add_parser("check", help="Check local dependencies and the Codex integration before starting Herdr")
    launch = sub.add_parser("run", help="Start an interactive Router in this Herdr shell")
    launch.add_argument("goal", nargs="?", help="Start with a goal, or omit it to open a blank chat")
    launch.add_argument("--criterion", action="append", default=[], help="Acceptance condition (repeatable)")
    launch.add_argument("--task", action="append", default=[], help="Immediately dispatch this Worker assignment (repeatable)")
    launch.add_argument("--write-path", action="append", default=[], help="Writable path for a single initial task (repeatable)")
    for name in ("whoami", "status", "serve", "recover", "pause", "resume", "stop", "shutdown", "tick", "notify"):
        sub.add_parser(name)
    policy = sub.add_parser("set-scheduling-policy", help="Router-only audited wall policy; never resumes work or resets budgets")
    policy.add_argument("--wall-mode", choices=("router_controlled", "bounded"), required=True)
    policy.add_argument("--reason", required=True)
    task_policy = sub.add_parser("set-task-policy", help="Router-only audited task-count policy; other budgets unchanged")
    task_policy.add_argument("--task-mode", choices=("router_controlled", "bounded"), required=True)
    task_policy.add_argument("--reason", required=True)
    reconcile = sub.add_parser("reconcile-input-snapshot", help="Router-only exact historical snapshot for append-only JSON additions; no scope/budget/clock change")
    reconcile.add_argument("--task-id", required=True)
    reconcile.add_argument("--input-path", required=True)
    reconcile.add_argument("--snapshot-path", required=True)
    reconcile.add_argument("--reason", required=True)
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--probe-codex", action="store_true", help="Read only the authentic current thread; never start a turn")
    doctor.add_argument("--codex-url", help="Explicit existing WebSocket endpoint for the read-only probe")
    bind = sub.add_parser("bind")
    bind.add_argument("--goal-file", required=True)
    start = sub.add_parser("start", help="Bind and serve in a genuine Herdr shell, without installing a daemon")
    start.add_argument("--goal-file", required=True)
    begin = sub.add_parser("begin", help="Start delegation in an open chat using the agreed goal")
    begin.add_argument("--objective", required=True)
    begin.add_argument("--criterion", action="append", default=[])
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("--role", required=True, choices=("worker", "reviewer", "watchdog"))
    enqueue.add_argument("--request-id", required=True)
    enqueue.add_argument("--prompt-file", required=True)
    layout = enqueue.add_mutually_exclusive_group()
    layout.add_argument("--beside-router", action="store_true", default=None, help="Compatibility alias for the shared task tab")
    layout.add_argument("--separate-tab", dest="beside_router", action="store_false", default=None, help="Give this task its own tab instead of the shared task grid")
    enqueue.add_argument("--dependency", action="append", default=[])
    enqueue.add_argument("--parent-task")
    enqueue.add_argument("--write-path", action="append", default=[])
    enqueue.add_argument("--input-file", action="append", default=[])
    enqueue.add_argument("--resource", action="append", default=[])
    enqueue.add_argument("--timeout", type=float)
    for name in ("collect", "cleanup", "report", "read-report"):
        command = sub.add_parser(name)
        command.add_argument("--task-id", required=True)
        if name in ("collect", "report"):
            command.add_argument("--report-file", required=name == "report")
        elif name == "cleanup":
            command.add_argument("--confirm-no-background", action="store_true")
    events = sub.add_parser("events")
    events.add_argument("--after", type=int, default=0)
    ack = sub.add_parser("ack")
    ack.add_argument("--seq", type=int, required=True)
    consumed = sub.add_parser("ack-report")
    consumed.add_argument("--task-id", required=True)
    consumed.add_argument("--sha256", required=True)
    archive_retry = sub.add_parser("retry-archive")
    archive_retry.add_argument("--task-id", required=True)
    message = sub.add_parser("message")
    message.add_argument("--task-id", required=True)
    message.add_argument("--request-id", required=True)
    message.add_argument("--text-file", required=True)
    decide = sub.add_parser("decide")
    decide.add_argument("--task-id", required=True)
    decide.add_argument("--decision", choices=("accepted", "needs_fix", "blocked", "rejected"), required=True)
    decide.add_argument("--evidence", action="append", required=True)
    decide.add_argument("--goal-progress", action="store_true")
    finish = sub.add_parser("finish")
    finish.add_argument("--evidence-file", required=True)
    return result


def payload_for(args):
    operation = args.operation
    if operation == "set-scheduling-policy":
        return {"wall_mode": args.wall_mode, "reason": args.reason}
    if operation == "set-task-policy":
        return {"task_mode": args.task_mode, "reason": args.reason}
    if operation == "reconcile-input-snapshot":
        return {"task_id": args.task_id, "input_path": args.input_path,
                "snapshot_path": args.snapshot_path, "reason": args.reason}
    if operation == "begin":
        return {"objective": args.objective,
                "criteria": [{"id": f"c{i}", "description": desc}
                             for i, desc in enumerate(args.criterion or [args.objective], 1)]}
    if operation == "enqueue":
        return {"role": args.role, "prompt": Path(args.prompt_file).read_text(encoding="utf-8"), "request_id": args.request_id,
                "dependencies": args.dependency, "parent_task": args.parent_task,
                "write_paths": args.write_path, "input_files": args.input_file, "resources": args.resource,
                "timeout": args.timeout, "beside_router": args.beside_router}
    if operation == "collect":
        return {"task_id": args.task_id, "report_text": Path(args.report_file).read_text(encoding="utf-8") if args.report_file else None}
    if operation == "report":
        return {"task_id": args.task_id, "text": Path(args.report_file).read_text(encoding="utf-8")}
    if operation == "read-report":
        return {"task_id": args.task_id}
    if operation == "cleanup":
        return {"task_id": args.task_id, "confirm_no_background": args.confirm_no_background}
    if operation == "events":
        return {"after": args.after}
    if operation == "ack":
        return {"seq": args.seq}
    if operation == "ack-report":
        return {"task_id": args.task_id, "report_sha256": args.sha256}
    if operation == "retry-archive":
        return {"task_id": args.task_id}
    if operation == "message":
        return {"task_id": args.task_id, "text": Path(args.text_file).read_text(encoding="utf-8"), "request_id": args.request_id}
    if operation == "decide":
        return {"task_id": args.task_id, "decision": args.decision, "evidence_files": args.evidence,
                "goal_progress": args.goal_progress}
    if operation == "finish":
        return {"criteria_evidence": json.loads(Path(args.evidence_file).read_text(encoding="utf-8"))}
    return {}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.operation == "check":
            from super_agent.environment import setup_check
            return setup_check()
        if args.operation == "run":
            from super_agent.launch import launch
            return launch(args)
        caller = caller_identity(args.thread_id, allow_bootstrap=args.operation in ("bind", "start", "serve", "doctor", "whoami", "status", "events"))
        root = state_directory(args.state_dir, caller)
        if args.operation == "doctor" and args.probe_codex:
            response = bridge_request(root, caller, "whoami") if bridge_available(root) else unconfirmed(thread_id=caller)
            if not isinstance(response, dict):
                response = unconfirmed("bridge_unconfirmed", caller)
            if not caller:
                response["codex_probe"] = {"status": "unconfirmed", "reason": "current_thread_id_missing"}
            else:
                options = {"timeout": 3}
                if args.codex_url:
                    options["url"] = args.codex_url
                adapter = CodexAdapter(**options)
                try:
                    thread = adapter.read_thread(caller)
                    response["codex_probe"] = {"status": "read_verified", "thread_id": thread["id"], "backend_state": thread.get("status"), "turns_started": 0}
                except AdapterError as error:
                    response["codex_probe"] = {"status": "unavailable", "reason": str(error), "turns_started": 0}
                finally:
                    adapter.close()
            print(json.dumps(response, ensure_ascii=False))
            return 0
        if args.operation not in ("bind", "start", "serve"):
            # No state directory creation, PATH lookup, or Herdr CLI call here.
            # A registered bridge already runs in a genuine Herdr-side context.
            if bridge_available(root):
                response = bridge_request(root, caller, args.operation, payload_for(args))
                print(json.dumps(response, ensure_ascii=False))
                return 1 if isinstance(response, dict) and (response.get("status") == "error" or response.get("enabled") is False) else 0
            if os.environ.get("HERDR_ENV") != "1" or not caller:
                print(json.dumps(unconfirmed(thread_id=caller)))
                return 1
            if not (root / "state.json").is_file():
                print(json.dumps(unconfirmed("runtime_not_bound", caller)))
                return 1
        if os.environ.get("HERDR_ENV") != "1":
            print(json.dumps(unconfirmed(thread_id=caller)))
            return 1
        herdr = HerdrAdapter()
        if args.operation in ("bind", "start"):
            if not caller:
                raise RuntimeErrorState("Bootstrap requires an explicit current dialogue UUID")
            # Verify before even creating the persistent state directory.
            locate_router(herdr, caller)
            goal = json.loads(Path(args.goal_file).read_text(encoding="utf-8"))
            store = StateStore(root)
            store.snapshot()  # Validate the filesystem lock before service ownership.
            lease = os.open(root / "serve.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeErrorState("Shut down the active bridge before explicitly rebinding") from None
                # A crashed bridge may leave its descriptor. The exclusive
                # service lease proves no managed bridge is currently writing.
                runtime = Runtime(store, herdr)
                response = runtime.bind(caller, Path.cwd(), goal["objective"], goal["criteria"], goal.get("limits"))
            finally:
                os.close(lease)
            if args.operation == "start":
                limits = store.snapshot()["limits"]
                options = {"command": limits.get("codex_command")}
                if limits.get("codex_url"):
                    options["url"] = limits["codex_url"]
                codex = CodexAdapter(**options) if limits.get("auto_notify") or limits.get("archive_backend") == "api" else None
                try:
                    serve(Runtime(store, herdr, codex, report_reader=None if codex else read_final_message))
                finally:
                    if codex:
                        codex.close()
                return 0
        else:
            store = StateStore(root)
            limits = store.snapshot().get("limits", {})
            options = {"command": limits.get("codex_command")}
            if limits.get("codex_url"):
                options["url"] = limits["codex_url"]
            codex = CodexAdapter(**options) if limits.get("auto_notify") or limits.get("archive_backend") == "api" else None
            runtime = Runtime(store, herdr, codex, report_reader=None if codex else read_final_message)
            if args.operation == "serve":
                try:
                    serve(runtime)
                finally:
                    if codex:
                        codex.close()
                return 0
            response = dispatch(runtime, caller, args.operation, payload_for(args))
            if codex:
                codex.close()
        print(json.dumps(response, ensure_ascii=False))
        return 0
    except (AdapterError, ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        response = {"status": "error", "reason": str(error), "uncertain": getattr(error, "uncertain", False)}
        if getattr(error, "code", None) == "bridge_ipc_denied":
            response.update(code=error.code, diagnostic=json.loads(error.details))
        print(json.dumps(response))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
