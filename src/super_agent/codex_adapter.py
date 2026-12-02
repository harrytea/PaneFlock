"""Persistent NDJSON or explicitly configured WebSocket Codex connection.

Construction/import is inert. The first operation opens exactly one transport,
initializes it, and never resumes/creates threads or falls back to a new server.
close() affects only the child transport or WebSocket connection, never the backend.
"""

from collections import deque
import json
import queue
import re
import subprocess
import threading
import time
import uuid

from super_agent.herdr_adapter import AdapterError, _target, _text, _timeout, _timeout_details
from super_agent.websocket_transport import WebSocketTransport, validate_url


class CodexAdapter:
    """popen is an optional subprocess.Popen-compatible factory for offline tests.

    url explicitly selects WebSocket instead of NDJSON and cannot be combined
    with command. An omitted url preserves the existing proxy command behavior.

    Requests may overlap; replies are matched by JSON-RPC ID, notifications are
    retained in arrival order and drained by notifications(). A transport failure
    or timeout latches the connection failed: subsequent calls never reconnect.
    """

    def __init__(self, command=None, timeout=10, *, popen=None, url=None):
        if url is not None:
            if command is not None:
                raise AdapterError("url and explicit command are mutually exclusive")
            try:
                validate_url(url)
            except ValueError as exc:
                raise AdapterError("Invalid Codex WebSocket URL", details=str(exc)) from exc
        elif command is None:
            command = ["codex", "app-server", "proxy"]
        if url is None and (not isinstance(command, (list, tuple)) or not command
                or any(not isinstance(x, str) or not x or "\0" in x for x in command)):
            raise AdapterError("command must be a nonempty argv sequence")
        self.command = list(command) if command is not None else None
        self.url = url
        self.timeout = _timeout(timeout)
        self._popen = popen
        self._process = None
        self._startup = threading.Lock()
        self._condition = threading.Condition()
        self._outgoing = queue.Queue()
        self._replies = {}
        self._pending = set()
        self._events = []
        self._stderr = deque(maxlen=40)
        self._threads = []
        self._sequence = 0
        self._ready = False
        self._closed = False
        self._failure = None

    def _fail(self, reason):
        with self._condition:
            if self._failure is None:
                self._failure = str(reason)
            self._condition.notify_all()

    def _details(self, method):
        return json.dumps({"method": method, "transport_error": self._failure,
                           "stderr": "".join(self._stderr)}, ensure_ascii=False)

    def _reader(self):
        try:
            for line in self._process.stdout:
                if not line.strip():
                    continue
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("NDJSON message must be an object")
                with self._condition:
                    if "id" in message:
                        if "method" in message:
                            # Do not answer approvals/server requests implicitly.
                            self._events.append(message)
                        else:
                            id = message["id"]
                            if (type(id) is not int or id not in self._pending
                                    or id in self._replies
                                    or ("result" in message) == ("error" in message)):
                                raise ValueError("Unexpected/invalid JSON-RPC reply: " + line)
                            self._replies[id] = message
                    elif isinstance(message.get("method"), str):
                        self._events.append(message)
                    else:
                        raise ValueError("Invalid JSON-RPC notification: " + line)
                    self._condition.notify_all()
            self._fail("Codex transport EOF")
        except (OSError, ValueError, TypeError) as exc:
            self._fail(exc)

    def _writer(self):
        try:
            while True:
                message = self._outgoing.get()
                if message is None:
                    return
                with self._condition:
                    if self._closed or self._failure is not None:
                        return
                self._process.stdin.write(message + "\n")
                self._process.stdin.flush()
        except (OSError, ValueError) as exc:
            self._fail(exc)

    def _stderr_reader(self):
        try:
            for line in self._process.stderr:
                with self._condition:
                    self._stderr.append(line[-4096:])
        except (OSError, ValueError):
            pass

    def _connect(self):
        with self._startup:
            with self._condition:
                if self._closed or self._failure is not None:
                    raise AdapterError("Codex transport unavailable", details=self._details("initialize"))
                if self._ready:
                    return
            try:
                if self.url is not None:
                    self._process = WebSocketTransport(self.url, self.timeout)
                else:
                    self._process = (self._popen or subprocess.Popen)(
                        self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True, encoding="utf-8",
                        bufsize=1, shell=False,
                    )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._fail(exc)
                raise AdapterError("Cannot open Codex transport", details=str(exc)) from exc
            for function in (self._reader, self._writer, self._stderr_reader):
                thread = threading.Thread(target=function, daemon=True)
                self._threads.append(thread)
                thread.start()
            try:
                self._rpc("initialize", {
                    "clientInfo": {"name": "super_agent_adapter", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                })
                with self._condition:
                    if self._failure is not None or self._closed:
                        raise AdapterError("Codex initialization failed", details=self._details("initialize"))
                    self._outgoing.put(json.dumps({"method": "initialized"}))
                    self._ready = True
            except AdapterError as exc:
                self._fail(exc.details or exc)
                raise

    def _rpc(self, method, params, mutation=False):
        deadline = time.monotonic() + self.timeout
        with self._condition:
            if self._closed or self._failure is not None:
                raise AdapterError("Codex transport unavailable", details=self._details(method))
            self._sequence += 1
            id = self._sequence
            message = json.dumps({"id": id, "method": method, "params": params},
                                 ensure_ascii=False)
            self._pending.add(id)
            self._outgoing.put(message)
            try:
                while id not in self._replies:
                    if self._failure is not None or self._closed:
                        raise AdapterError("Codex transport failed", uncertain=mutation,
                                           details=self._details(method))
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._fail("Timeout waiting for " + method + " (RPC id " + str(id) + ")")
                        raise AdapterError("Codex RPC timeout", uncertain=mutation,
                                           details=self._details(method))
                    self._condition.wait(remaining)
                reply = self._replies.pop(id)
                if "error" in reply:
                    error = reply["error"]
                    if (not isinstance(error, dict) or type(error.get("code")) is not int
                            or not isinstance(error.get("message"), str)):
                        raise AdapterError("Invalid Codex error receipt", uncertain=mutation,
                                           details=json.dumps(reply, ensure_ascii=False))
                    # JSON-RPC parse/invalid-request/method/parameter rejections
                    # are definitive. Other errors may follow partial mutation.
                    code = error["code"]
                    raise AdapterError("Codex RPC error", uncertain=mutation and code not in
                                       {-32700, -32600, -32601, -32602},
                                       details=json.dumps(reply, ensure_ascii=False))
                result = reply["result"]
                if not isinstance(result, dict):
                    raise AdapterError("Invalid Codex result", uncertain=mutation,
                                       details=json.dumps(reply, ensure_ascii=False))
                return result
            finally:
                self._pending.discard(id)

    def _call(self, method, params, mutation=False):
        self._connect()
        return self._rpc(method, params, mutation)

    def read_config(self, cwd):
        result = self._call("config/read", {"cwd": str(cwd), "includeLayers": False})
        config = result.get("config")
        if not isinstance(config, dict) or "developer_instructions" not in config:
            raise AdapterError("Codex did not return its effective developer instructions")
        value = config["developer_instructions"]
        if value is not None and not isinstance(value, str):
            raise AdapterError("Invalid Codex developer instructions")
        return config

    def developer_instructions(self, cwd):
        return self.read_config(cwd)["developer_instructions"]

    def read_thread(self, thread_id, *, include_turns=True) -> dict:
        thread_id = _target(thread_id, "thread ID")
        result = self._call("thread/read", {"threadId": thread_id, "includeTurns": include_turns})
        thread = result.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            raise AdapterError("Missing/mismatched Codex thread", details=json.dumps(result))
        return thread

    def archive(self, thread_id) -> dict:
        return self._call("thread/archive", {"threadId": _target(thread_id, "thread ID")}, True)

    @staticmethod
    def _input(thread_id, text, request_id):
        return {"threadId": _target(thread_id, "thread ID"),
                "clientUserMessageId": _text(request_id, "request ID"),
                "input": [{"type": "text", "text": _text(text, "text"), "text_elements": []}]}

    def start_turn(self, thread_id, text, request_id) -> dict:
        return self._call("turn/start", self._input(thread_id, text, request_id), True)

    def steer_turn(self, thread_id, turn_id, text, request_id) -> dict:
        params = self._input(thread_id, text, request_id)
        params["expectedTurnId"] = _target(turn_id, "turn ID")
        return self._call("turn/steer", params, True)

    def notifications(self) -> list:
        # Never connects, polls live sessions, or responds to server requests.
        with self._condition:
            events, self._events = self._events, []
            return events

    def close(self):
        """Idempotently close this transport only; pending mutations are uncertain."""
        with self._startup:
            with self._condition:
                if self._closed:
                    return
                self._closed = True
                self._condition.notify_all()
            self._outgoing.put(None)
            process = self._process
            if process is None:
                return
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=self.timeout)
                for thread in self._threads:
                    thread.join(timeout=self.timeout)
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise AdapterError("Cannot close Codex transport", details=str(exc)) from exc


def read_final_message(thread_id):
    """Read the latest completed turn over a private, short-lived stdio connection."""
    reader = CodexAdapter(command=["codex", "app-server"], timeout=5)
    try:
        thread = reader.read_thread(thread_id)
    finally:
        reader.close()
    turns = thread.get("turns") or []
    if not turns or turns[-1].get("status") != "completed":
        raise AdapterError("Worker has no completed final turn yet", code="turn_pending")
    messages = [item for item in turns[-1].get("items", [])
                if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer")]
    if not messages or not isinstance(messages[-1].get("text"), str):
        raise AdapterError("Completed Worker turn has no final assistant text")
    return messages[-1]["text"]


def archive_cli(thread_id, runner=None) -> dict:
    """Explicit CLI alternative, never an automatic RPC fallback.

    Returns an in-memory receipt (including raw stdout/stderr) for the caller to
    persist in its own ledger. This adapter never writes files or selects names.
    """
    if not isinstance(thread_id, str) or re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id) is None:
        raise AdapterError("archive_cli requires an explicit canonical UUID", details=repr(thread_id))
    # Validate without replacing the exact caller-supplied identity.
    uuid.UUID(thread_id)
    argv = ["codex", "archive", thread_id]
    try:
        result = (runner or subprocess.run)(argv, capture_output=True, text=True,
                                            timeout=10, check=False, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise AdapterError("Codex archive CLI timeout", uncertain=True,
                           details=_timeout_details(exc)) from exc
    except OSError as exc:
        raise AdapterError("Cannot launch Codex archive CLI", details=str(exc)) from exc
    receipt = {"thread_id": thread_id, "command": argv, "returncode": result.returncode,
               "stdout": result.stdout, "stderr": result.stderr}
    if result.returncode != 0:
        raise AdapterError("Codex archive CLI failed", uncertain=result.returncode != 2,
                           details=json.dumps(receipt, ensure_ascii=False))
    return receipt
