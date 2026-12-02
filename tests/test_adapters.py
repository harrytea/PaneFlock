#!/usr/bin/env python3
"""Offline adapter tests: temporary fixtures only, no real CLI or agent sessions."""

import io
import json
from pathlib import Path
import queue
import runpy
import subprocess
import sys
import threading
import tempfile
import socket
import os
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True

from super_agent import codex_adapter
from super_agent import herdr_adapter
from super_agent.herdr_adapter import AdapterError, HerdrAdapter
from super_agent.codex_adapter import CodexAdapter, archive_cli

ENV = {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "PATH": "/fake"}
UUID = "01234567-89ab-4cde-8fab-0123456789ab"
PANE = {"pane_id": "w1:p9", "tab_id": "w1:t3", "workspace_id": "w1"}


def completed(body=None, code=0, stderr="", raw=None):
    stdout = raw if raw is not None else json.dumps({"result": body})
    return subprocess.CompletedProcess([], code, stdout, stderr)


class OfflineTest(unittest.TestCase):
    def setUp(self):
        # Even an accidental production fallback fails before executing anything.
        for name in ("run", "Popen"):
            guard = patch.object(subprocess, name,
                                 side_effect=AssertionError("Real subprocess forbidden"))
            guard.start()
            self.addCleanup(guard.stop)

    def error(self, action, uncertain=False):
        with self.assertRaises(AdapterError) as caught:
            action()
        self.assertIs(caught.exception.uncertain, uncertain)
        self.assertIsInstance(caught.exception.details, str)
        return caught.exception


class HerdrTests(OfflineTest):
    def adapter(self, body=None, *, code=0, raw=None, error=None):
        runner = Mock(return_value=completed(body, code, "failure evidence", raw),
                      side_effect=error)
        return HerdrAdapter(ENV, runner), runner

    def test_error_and_import_are_inert(self):
        error = AdapterError("failure", uncertain=True, details="evidence")
        self.assertIsInstance(error, RuntimeError)
        self.assertTrue(error.uncertain)
        self.assertIsNone(error.code)
        self.assertEqual(AdapterError("busy", code="agent_pane_busy").code, "agent_pane_busy")
        for name in ("herdr_adapter.py", "codex_adapter.py"):
            runpy.run_path(str(Path(herdr_adapter.__file__).with_name(name)), run_name="__main__")
        adapter = CodexAdapter()
        self.assertEqual(adapter.notifications(), [])
        adapter.close()

    def test_non_herdr_zero_lookup_zero_calls_for_every_operation(self):
        for value in (None, "", "0", "true", "01", 1):
            runner = Mock(side_effect=AssertionError("Runner must not be called"))
            env = {} if value is None else {"HERDR_ENV": value}
            adapter = HerdrAdapter(env, runner)
            operations = [adapter.ensure_context, adapter.instance_id, adapter.agents,
                          lambda: adapter.tabs("w1"), lambda: adapter.panes("w1"),
                          lambda: adapter.pane_get("w1:p1"),
                          lambda: adapter.process_info("w1:p1"),
                          lambda: adapter.create_tab("w1", "/cwd", "task"),
                          lambda: adapter.split_right("w1:p1", "/cwd", "task"),
                          lambda: adapter.start_agent("task", "w1:p1", "worker"),
                          lambda: adapter.get_agent("task"), lambda: adapter.prompt("task", "hello"),
                          lambda: adapter.read("task"), lambda: adapter.exit_agent("task"),
                          lambda: adapter.close_pane("w1:p1"), lambda: adapter.close_tab("w1:t1"),
                          lambda: adapter.launch_token("w1:p1")]
            with patch.object(herdr_adapter.shutil, "which",
                              side_effect=AssertionError("PATH lookup forbidden")):
                for operation in operations:
                    self.error(operation)
                self.error(HerdrAdapter(env).instance_id)
            runner.assert_not_called()

    def test_default_runner_gate_then_discovery_and_environment(self):
        runner = Mock(return_value=completed({"agents": []}))
        with patch.object(herdr_adapter.shutil, "which", return_value="/fake/herdr") as which:
            with patch.object(subprocess, "run", runner):
                self.assertEqual(HerdrAdapter(ENV).agents(), [])
        which.assert_called_once_with("herdr", path="/fake")
        self.assertEqual(runner.call_args.args[0], ["/fake/herdr", "agent", "list"])
        self.assertEqual(runner.call_args.kwargs["env"], ENV)
        self.assertFalse(runner.call_args.kwargs["shell"])
        with patch.object(herdr_adapter.shutil, "which", return_value=None):
            self.error(HerdrAdapter(ENV).agents)

    def test_instance_uses_hostname_and_status_socket_never_focus_or_env(self):
        body = {"client": {"session": "main"},
                "server": {"running": True, "socket": "/actual/server.sock", "instance_id": "actual-instance", "session": "main"}}
        adapter, runner = self.adapter(raw=json.dumps(body))
        adapter.env["HERDR_SOCKET_PATH"] = "/stale/env.sock"
        with patch.object(herdr_adapter.socket, "gethostname", return_value="host"):
            self.assertEqual(adapter.instance_id(), "host:actual-instance")
        self.assertEqual(runner.call_args.args[0], ["herdr", "status"])
        for body in ({"focused_pane": PANE}, {"server": {"session": "main"}},
                     {"server": {"running": False, "socket": "/not-live"}},
                     {"server": {"compatible": False, "socket": "/wrong"}}):
            adapter, runner = self.adapter(raw=json.dumps(body))
            self.error(adapter.instance_id)
            runner.assert_called_once()

    def test_installed_plaintext_status_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "listener.sock")
            raw = "client:\n  version: 0.9.5\n\nserver:\n  status: running\n  endpoint_compatible: yes\n  socket: " + path + "\n\nupdate:\n  restart_needed: no\n"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(path)
                adapter, _ = self.adapter(raw=raw)
                with patch.object(herdr_adapter.socket, "gethostname", return_value="host"):
                    first = adapter.instance_id()
                    self.assertTrue(first.startswith("host:" + path + ":"))
            Path(path).unlink()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(path)
                # Some temporary filesystems reuse the inode within one clock
                # tick. Explicitly vary metadata rather than assuming otherwise.
                stamp = os.stat(path)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000000))
                with patch.object(herdr_adapter.socket, "gethostname", return_value="host"):
                    self.assertNotEqual(adapter.instance_id(), first)

    def test_pid_existence_is_checked_without_terminating_any_process(self):
        adapter, _ = self.adapter()
        with patch.object(herdr_adapter.os, "kill", return_value=None) as check:
            self.assertTrue(adapter.pid_alive(123))
            check.assert_called_once_with(123, 0)
        with patch.object(herdr_adapter.os, "kill", side_effect=ProcessLookupError()):
            self.assertFalse(adapter.pid_alive(123))
        with patch.object(herdr_adapter.os, "kill", side_effect=PermissionError()):
            self.assertTrue(adapter.pid_alive(123))

    def test_read_methods_parse_expected_json(self):
        cases = [("agents", (), "agents", [PANE], ["agent", "list"]),
                 ("tabs", ("w1",), "tabs", [PANE], ["tab", "list", "--workspace", "w1"]),
                 ("panes", ("w1",), "panes", [PANE], ["pane", "list", "--workspace", "w1"]),
                 ("pane_get", ("w1:p9",), "pane", PANE, ["pane", "get", "w1:p9"]),
                 ("process_info", ("w1:p9",), "process_info", {"shell_pid": 123},
                  ["pane", "process-info", "--pane", "w1:p9"]),
                 ("get_agent", ("task",), "agent", {"pane_id": "w1:p9"},
                  ["agent", "get", "task"])]
        for method, args, key, value, command in cases:
            with self.subTest(method=method):
                adapter, runner = self.adapter({key: value})
                self.assertEqual(getattr(adapter, method)(*args), value)
                self.assertEqual(runner.call_args.args[0], ["herdr", *command])

    def test_create_and_split_preserve_ids_cwd_focus_and_launch_tags(self):
        cwd, label = "/repo path; $(touch forbidden)", "task-42"
        adapter, runner = self.adapter({"tab": {"tab_id": "w1:t3"}, "root_pane": PANE})
        receipt = adapter.create_tab("w1", cwd, label)
        self.assertEqual((receipt["tab_id"], receipt["pane_id"]), ("w1:t3", "w1:p9"))
        self.assertEqual(runner.call_args.args[0], ["herdr", "tab", "create", "--workspace", "w1",
                         "--cwd", cwd, "--label", label, "--env", "SUPER_AGENT_TASK_ID=task-42",
                         "--no-focus"])
        for label in (None, "task-42"):
            adapter, runner = self.adapter({"pane": PANE})
            self.assertEqual(adapter.split_right("w1:p1", cwd, label)["pane_id"], "w1:p9")
            args = runner.call_args.args[0]
            self.assertEqual(args[:6], ["herdr", "pane", "split", "--pane", "w1:p1", "--direction"])
            self.assertIn("right", args)
            self.assertIn("--no-focus", args)
            self.assertEqual("--env" in args, label is not None)
            if label:
                self.assertIn("SUPER_AGENT_TASK_ID=" + label, args)

    def test_worker_defaults_and_readonly_roles_no_model_override(self):
        for role in ("worker", "reviewer", "watchdog"):
            adapter, runner = self.adapter({"agent": {"pane_id": "w1:p9"}, "argv": ["codex"]})
            adapter.start_agent("task", "w1:p9", role)
            args = runner.call_args.args[0]
            self.assertEqual(args[:8], ["herdr", "agent", "start", "task", "--kind", "codex",
                                       "--pane", "w1:p9"])
            self.assertEqual(args[8:10], ["--", "--no-daemon"])
            self.assertEqual(args[10:], [] if role == "worker" else
                             ["--ask-for-approval", "never", "--sandbox", "read-only"])
            self.assertNotIn("--model", args)
            self.assertNotIn("--focus", args)

    def test_prompt_is_async_literal_and_read_is_plain_text(self):
        text = "--wait\n中文; $(false)"
        adapter, runner = self.adapter({"submitted": True})
        adapter.prompt("task", text)
        self.assertEqual(runner.call_args.args[0], ["herdr", "agent", "prompt", "task", "Input follows:\n" + text])
        adapter, runner = self.adapter(raw='中文 transcript\n{"not":"a receipt"}\n')
        self.assertEqual(adapter.read("task"), '中文 transcript\n{"not":"a receipt"}\n')
        self.assertEqual(runner.call_args.args[0], ["herdr", "agent", "read", "task", "--source",
                                                  "recent-unwrapped", "--lines", "200"])

    def test_cleanup_only_uses_explicit_target_and_returns_each_receipt(self):
        for method, target, args in (("exit_agent", "task", ["agent", "send-keys", "task", "ctrl+d"]),
                                    ("close_pane", "w1:p9", ["pane", "close", "w1:p9"]),
                                    ("close_tab", "w1:t3", ["tab", "close", "w1:t3"])):
            adapter, runner = self.adapter({"acknowledged": True})
            self.assertEqual(getattr(adapter, method)(target), {"acknowledged": True})
            self.assertEqual(runner.call_args.args[0], ["herdr", *args])
            runner.assert_called_once()

    def test_failure_and_timeout_uncertainty_no_mutation_retry(self):
        for method, args, mutation in (("agents", (), False),
                                       ("create_tab", ("w1", "/cwd", "task"), True),
                                       ("prompt", ("task", "hello"), True),
                                       ("close_pane", ("w1:p9",), True)):
            for code in (1, 2, -9):
                adapter, runner = self.adapter({}, code=code)
                error = self.error(lambda: getattr(adapter, method)(*args), mutation and code != 2)
                self.assertIn("failure evidence", error.details)
                runner.assert_called_once()
            adapter, runner = self.adapter(error=subprocess.TimeoutExpired("herdr", 10))
            self.error(lambda: getattr(adapter, method)(*args), mutation)
            runner.assert_called_once()
        adapter, runner = self.adapter(error=FileNotFoundError("missing"))
        self.error(lambda: adapter.close_pane("w1:p9"))
        runner.assert_called_once()

    def test_start_busy_precondition_is_definitive_and_preserves_structured_code(self):
        stderr = json.dumps({"error": {"code": "agent_pane_busy", "message": "shell startup still running"}})
        for role in ("worker", "reviewer", "watchdog"):
            with self.subTest(role=role):
                runner = Mock(return_value=completed(code=1, stderr=stderr, raw=""))
                adapter = HerdrAdapter(ENV, runner)
                error = self.error(lambda: adapter.start_agent("task", "w1:p9", role))
                self.assertEqual(error.code, "agent_pane_busy")
                receipt = json.loads(error.details)
                self.assertEqual(receipt["stderr"], stderr)
                self.assertEqual(receipt["returncode"], 1)
                self.assertEqual(receipt["argv"], runner.call_args.args[0])
                runner.assert_called_once()  # Retry belongs to Runtime, not the adapter.

    def test_busy_code_does_not_make_other_mutation_failures_definitive(self):
        stderr = json.dumps({"error": {"code": "agent_pane_busy"}})
        for method, args in (("prompt", ("task", "hello")),
                             ("create_tab", ("w1", "/cwd", "task")),
                             ("close_pane", ("w1:p9",))):
            with self.subTest(method=method):
                runner = Mock(return_value=completed(code=1, stderr=stderr, raw=""))
                adapter = HerdrAdapter(ENV, runner)
                error = self.error(lambda: getattr(adapter, method)(*args), uncertain=True)
                self.assertEqual(error.code, "agent_pane_busy")
                runner.assert_called_once()

    def test_start_busy_requires_exact_structured_stderr_not_text_or_other_code(self):
        cases = [
            (json.dumps({"error": {"code": "agent_not_ready", "message": "agent_pane_busy"}}), "agent_not_ready"),
            (json.dumps({"error": {"code": "agent_pane_busy_extra"}}), "agent_pane_busy_extra"),
            (json.dumps({"error": {"message": "agent_pane_busy"}}), None),
            ("agent_pane_busy: shell startup still running", None),
            ("[]", None),
        ]
        for stderr, code in cases:
            with self.subTest(stderr=stderr):
                runner = Mock(return_value=completed(code=1, stderr=stderr, raw=""))
                adapter = HerdrAdapter(ENV, runner)
                error = self.error(lambda: adapter.start_agent("task", "w1:p9", "worker"), uncertain=True)
                self.assertEqual(error.code, code)
                runner.assert_called_once()

    def test_invalid_json_shapes_and_lost_creation_receipt(self):
        for raw in ("broken", "null", "[]", "{}", '{"result":null}', '{"error":{"code":"timeout"}}',
                    '{"result":{"agents":[1]}}'):
            adapter, runner = self.adapter(raw=raw)
            self.error(adapter.agents)
            runner.assert_called_once()
        for body in ({}, {"pane": {}}, {"pane": {"pane_id": "w1:p9"}}):
            adapter, runner = self.adapter(body)
            self.error(lambda: adapter.split_right("w1:p1", "/cwd", "task"), True)
            runner.assert_called_once()
        adapter, _ = self.adapter({"tab": {"tab_id": "w1:t3"},
                                   "root_pane": {**PANE, "tab_id": "w2:t9"}})
        self.error(lambda: adapter.create_tab("w1", "/cwd", "task"), True)

    def test_invalid_parameters_never_call_runner(self):
        adapter, runner = self.adapter({})
        for target in (None, "", "--current", "focused", "recent", "has space", "bad\0id"):
            self.error(lambda: adapter.close_pane(target))
        for lines in (0, -1, True, 1.5, 2**32):
            self.error(lambda: adapter.read("task", lines))
        self.error(lambda: adapter.start_agent("task", "w1:p1", "router"))
        self.error(lambda: adapter.start_agent("Bad Name", "w1:p1", "worker"))
        runner.assert_not_called()

    def test_launch_token_only_reads_confirmed_shell_environ_exactly(self):
        adapter, runner = self.adapter({"process_info": {"shell_pid": 123, "foreground_pid": 999}})
        data = b"OTHER=x\0SUPER_AGENT_TASK_ID=task-42 \0"
        with patch("builtins.open", return_value=io.BytesIO(data)) as opened:
            self.assertEqual(adapter.launch_token("w1:p9"), "task-42 ")
        opened.assert_called_once_with("/proc/123/environ", "rb")
        self.assertEqual(runner.call_args.args[0], ["herdr", "pane", "process-info", "--pane", "w1:p9"])

    def test_launch_token_missing_unreadable_ambiguous_or_invalid_returns_none(self):
        for error in (PermissionError("denied"), FileNotFoundError("exited")):
            adapter, _ = self.adapter({"process_info": {"shell_pid": 123}})
            with patch("builtins.open", side_effect=error):
                self.assertIsNone(adapter.launch_token("w1:p9"))
        for data in (b"OTHER=task\0", b"SUPER_AGENT_TASK_ID=\0", b"SUPER_AGENT_TASK_ID=\xff\0",
                     b"SUPER_AGENT_TASK_ID=one\0SUPER_AGENT_TASK_ID=two\0"):
            adapter, _ = self.adapter({"process_info": {"shell_pid": 123}})
            with patch("builtins.open", return_value=io.BytesIO(data)):
                self.assertIsNone(adapter.launch_token("w1:p9"))
        for pid in (None, 0, -1, True, "123", "../../other"):
            adapter, _ = self.adapter({"process_info": {"shell_pid": pid}})
            with patch("builtins.open", side_effect=AssertionError("No confirmed shell PID")):
                self.assertIsNone(adapter.launch_token("w1:p9"))
        adapter, _ = self.adapter({"process_info": {"pane_id": "w2:p8", "shell_pid": 123}})
        with patch("builtins.open", side_effect=AssertionError("Wrong pane receipt")):
            self.assertIsNone(adapter.launch_token("w1:p9"))

    def test_lost_creation_reply_retains_tag_and_partial_evidence_without_recreating(self):
        runner = Mock(side_effect=[
            subprocess.TimeoutExpired(["herdr", "tab", "create"], 10,
                                      output=b"partial receipt", stderr=b"connection lost"),
            completed({"process_info": {"pane_id": "w1:p9", "shell_pid": 123}}),
        ])
        adapter = HerdrAdapter(ENV, runner)
        error = self.error(lambda: adapter.create_tab("w1", "/cwd", "task-42"), True)
        self.assertIn("partial receipt", error.details)
        self.assertIn("connection lost", error.details)
        self.assertIn("SUPER_AGENT_TASK_ID=task-42", runner.call_args.args[0])
        runner.assert_called_once()
        with patch("builtins.open", return_value=io.BytesIO(b"SUPER_AGENT_TASK_ID=task-42\0")):
            token = adapter.launch_token("w1:p9")
        self.assertEqual(token, "task-42")
        self.assertNotEqual(token, "task-4")
        self.assertEqual(runner.call_count, 2)  # create once, then read-only process-info


class QueueStream:
    def __init__(self):
        self.queue = queue.Queue()
        self.closed = False

    def __iter__(self):
        while True:
            line = self.queue.get()
            if line is None:
                return
            yield line

    def close(self):
        if not self.closed:
            self.closed = True
            self.queue.put(None)


class FakeInput:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, text):
        if self.closed:
            raise BrokenPipeError("stdin closed")
        self.process.receive(json.loads(text))
        return len(text)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeProcess:
    """Fully in-memory Popen double; responses are produced only after requests."""

    def __init__(self, handler=None):
        self.stdout, self.stderr = QueueStream(), QueueStream()
        self.stdin = FakeInput(self)
        self.handler = handler or self.respond
        self.messages = []
        self.condition = threading.Condition()
        self.returncode = None
        self.terminations = 0
        self.kills = 0

    def emit(self, message):
        self.stdout.queue.put(json.dumps(message, ensure_ascii=False) + "\n")

    def reply(self, request, result):
        self.emit({"id": request["id"], "result": result})

    def receive(self, message):
        with self.condition:
            self.messages.append(message)
            self.condition.notify_all()
        self.handler(self, message)

    @staticmethod
    def respond(process, message):
        method = message["method"]
        if method == "initialized":
            return
        if method == "thread/read":
            result = {"thread": {"id": message["params"]["threadId"], "turns": []}}
        elif method == "turn/start":
            result = {"turn": {"id": "turn-1"}}
        elif method == "turn/steer":
            result = {"turnId": "turn-1"}
        else:
            result = {}
        process.reply(message, result)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminations += 1
        self.returncode = 0
        self.stdout.close()
        self.stderr.close()

    def kill(self):
        self.kills += 1
        self.terminate()

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-proxy", timeout)
        return self.returncode


class CodexTests(OfflineTest):
    def adapter(self, handler=None, timeout=0.3, command=None):
        process = FakeProcess(handler)
        factory = Mock(return_value=process)
        adapter = CodexAdapter(command, timeout, popen=factory)
        self.addCleanup(adapter.close)
        return adapter, process, factory

    def test_persistent_proxy_handshake_explicit_threads_and_request_ids(self):
        adapter, process, factory = self.adapter()
        factory.assert_not_called()
        self.assertEqual(adapter.read_thread(UUID), {"id": UUID, "turns": []})
        self.assertEqual(adapter.start_turn(UUID, "中文\n--literal", "request-start"), {"turn": {"id": "turn-1"}})
        self.assertEqual(adapter.steer_turn(UUID, "turn-1", "next", "request-steer"), {"turnId": "turn-1"})
        self.assertEqual(adapter.archive(UUID), {})
        factory.assert_called_once_with(["codex", "app-server", "proxy"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       encoding="utf-8", bufsize=1, shell=False)
        methods = [m["method"] for m in process.messages]
        self.assertEqual(methods, ["initialize", "initialized", "thread/read", "turn/start", "turn/steer", "thread/archive"])
        for message in process.messages[2:]:
            self.assertEqual(message["params"]["threadId"], UUID)
        start, steer = process.messages[3:5]
        self.assertEqual(start["params"]["clientUserMessageId"], "request-start")
        self.assertEqual(steer["params"]["clientUserMessageId"], "request-steer")
        self.assertEqual(steer["params"]["expectedTurnId"], "turn-1")
        self.assertNotIn("turnId", steer["params"])
        self.assertEqual(start["params"]["input"], [{"type": "text", "text": "中文\n--literal", "text_elements": []}])
        self.assertTrue(all("model" not in m.get("params", {}) for m in process.messages))
        adapter.close()
        adapter.close()
        self.assertEqual(process.terminations, 1)
        self.error(lambda: adapter.read_thread(UUID))
        factory.assert_called_once()

    def test_websocket_url_is_explicit_inert_and_mutually_exclusive_with_command(self):
        process = FakeProcess()
        factory = Mock(return_value=process)
        popen = Mock(side_effect=AssertionError("No NDJSON fallback"))
        with patch.object(codex_adapter, "WebSocketTransport", factory):
            adapter = CodexAdapter(url="unix:///explicit/socket", timeout=1, popen=popen)
            self.addCleanup(adapter.close)
            factory.assert_not_called()
            self.assertIsNone(adapter.command)
            self.assertEqual(adapter.read_thread(UUID)["id"], UUID)
            self.assertEqual(adapter.archive(UUID), {})
            factory.assert_called_once_with("unix:///explicit/socket", 1)
            popen.assert_not_called()
        for command in ([], ["codex", "app-server", "proxy"]):
            self.error(lambda: CodexAdapter(command, url="unix:///explicit/socket"))
        for url in ("", "ws://example.test", "wss://user:password@example.test", "unix://relative"):
            self.error(lambda: CodexAdapter(url=url))

    def test_websocket_connect_failures_latch_without_scan_retry_or_fallback(self):
        for exc in (OSError("connection refused"), TimeoutError("upgrade timeout"), ValueError("bad URI")):
            factory = Mock(side_effect=exc)
            with patch.object(codex_adapter, "WebSocketTransport", factory):
                adapter = CodexAdapter(url="ws://127.0.0.1:1234", timeout=0.1)
                self.error(lambda: adapter.start_turn(UUID, "hello", "request"))
                self.error(lambda: adapter.read_thread(UUID))
                factory.assert_called_once_with("ws://127.0.0.1:1234", 0.1)
                adapter.close()

    def test_websocket_rpc_over_socketpair_preserves_handshake_notifications_and_ids(self):
        from test_websocket import Peer, client_frame, frame
        messages = []
        def serve(connection):
            while True:
                opcode, payload, _, _ = client_frame(connection)
                if opcode == 8:
                    return
                self.assertEqual(opcode, 1)
                request = json.loads(payload)
                messages.append(request)
                if request["method"] == "initialized":
                    continue
                if request["method"] == "thread/read":
                    connection.sendall(frame(json.dumps({"method": "turn/completed", "params": {"threadId": UUID}})))
                    result = {"thread": {"id": request["params"]["threadId"], "turns": []}}
                elif request["method"] == "turn/start":
                    result = {"turn": {"id": "turn-1"}}
                elif request["method"] == "turn/steer":
                    result = {"turnId": "turn-1"}
                else:
                    result = {}
                connection.sendall(frame(json.dumps({"id": request["id"], "result": result})))
        peer = Peer(self, serve)
        def connect(transport):
            transport._socket = peer.client
        adapter = CodexAdapter(url="unix:///socketpair-only", timeout=1)
        self.addCleanup(adapter.close)
        with patch.object(codex_adapter.WebSocketTransport, "_connect", connect):
            self.assertEqual(adapter.read_thread(UUID), {"id": UUID, "turns": []})
        self.assertEqual(adapter.notifications()[0]["method"], "turn/completed")
        self.assertEqual(adapter.start_turn(UUID, "fake text", "start-id"), {"turn": {"id": "turn-1"}})
        self.assertEqual(adapter.steer_turn(UUID, "turn-1", "fake steer", "steer-id"), {"turnId": "turn-1"})
        self.assertEqual(adapter.archive(UUID), {})
        adapter.close()
        peer.wait()
        self.assertEqual([r["method"] for r in messages], ["initialize", "initialized", "thread/read", "turn/start", "turn/steer", "thread/archive"])
        self.assertTrue(all(r["params"]["threadId"] == UUID for r in messages[2:]))
        self.assertEqual(messages[3]["params"]["clientUserMessageId"], "start-id")
        self.assertEqual(messages[4]["params"]["expectedTurnId"], "turn-1")

    def test_websocket_lost_mutation_reply_is_uncertain_no_resubmit(self):
        from test_websocket import Peer, client_frame, frame
        messages = []
        release = threading.Event()
        def serve(connection):
            while True:
                opcode, payload, _, _ = client_frame(connection)
                if opcode == 8:
                    return
                request = json.loads(payload)
                messages.append(request)
                if request["method"] == "initialized":
                    continue
                if request["method"] == "turn/start":
                    release.wait(1)
                    return
                connection.sendall(frame(json.dumps({"id": request["id"], "result": {}})))
        peer = Peer(self, serve)
        adapter = CodexAdapter(url="unix:///socketpair-only", timeout=0.05)
        self.addCleanup(adapter.close)
        def connect(transport):
            transport._socket = peer.client
        with patch.object(codex_adapter.WebSocketTransport, "_connect", connect):
            self.error(lambda: adapter.start_turn(UUID, "fake text", "exact-request"), True)
        self.error(lambda: adapter.start_turn(UUID, "fake text", "exact-request"))
        self.assertEqual([r["method"] for r in messages], ["initialize", "initialized", "turn/start"])
        release.set()
        adapter.close()
        peer.wait()

    def test_notification_interleaving_and_drain(self):
        def handler(process, request):
            if request["method"] == "initialize":
                process.emit({"method": "before/initialize", "params": {"n": 1}})
            if request["method"] == "thread/read":
                process.emit({"method": "turn/completed", "params": {"threadId": "other"}})
                process.emit({"id": "server-approval", "method": "item/commandExecution/requestApproval", "params": {}})
            FakeProcess.respond(process, request)
        adapter, process, _ = self.adapter(handler)
        adapter.read_thread(UUID)
        events = adapter.notifications()
        self.assertEqual([m["method"] for m in events], ["before/initialize", "turn/completed", "item/commandExecution/requestApproval"])
        self.assertEqual(adapter.notifications(), [])
        # No implicit approval response was written back.
        self.assertEqual([m["method"] for m in process.messages], ["initialize", "initialized", "thread/read"])

    def test_concurrent_replies_out_of_order_match_rpc_ids(self):
        waiting = []
        def handler(process, request):
            if request["method"] == "thread/archive":
                waiting.append(request)
                if len(waiting) == 2:
                    for item in reversed(waiting):
                        process.emit({"method": "thread/archived", "params": item["params"]})
                        process.reply(item, {"receipt": item["params"]["threadId"]})
            else:
                FakeProcess.respond(process, request)
        adapter, _, factory = self.adapter(handler, timeout=1)
        adapter.read_thread(UUID)
        results, errors = {}, []
        def archive(id):
            try:
                results[id] = adapter.archive(id)
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=archive, args=(id,)) for id in (UUID, "explicit-other-id")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, {id: {"receipt": id} for id in (UUID, "explicit-other-id")})
        self.assertEqual(len(adapter.notifications()), 2)
        factory.assert_called_once()

    def test_rpc_timeouts_latch_failure_no_retry_resume_or_fallback(self):
        for method in ("initialize", "thread/read", "thread/archive", "turn/start", "turn/steer"):
            def handler(process, request):
                if request["method"] != method:
                    FakeProcess.respond(process, request)
            adapter, process, factory = self.adapter(handler, timeout=0.02)
            operations = {"initialize": lambda: adapter.read_thread(UUID),
                          "thread/read": lambda: adapter.read_thread(UUID),
                          "thread/archive": lambda: adapter.archive(UUID),
                          "turn/start": lambda: adapter.start_turn(UUID, "hello", "request"),
                          "turn/steer": lambda: adapter.steer_turn(UUID, "turn-1", "hello", "request")}
            error = self.error(operations[method], method in {"thread/archive", "turn/start", "turn/steer"})
            self.assertIn("Timeout", error.details)
            before = list(process.messages)
            self.error(lambda: adapter.archive(UUID))
            self.assertEqual(process.messages, before)
            self.assertEqual(sum(m["method"] == method for m in process.messages), 1)
            factory.assert_called_once()
            adapter.close()

    def test_proxy_launch_failure_never_launches_replacement(self):
        factory = Mock(side_effect=FileNotFoundError("proxy unavailable"))
        adapter = CodexAdapter(popen=factory)
        self.error(lambda: adapter.read_thread(UUID))
        self.error(lambda: adapter.archive(UUID))
        factory.assert_called_once()
        self.assertEqual(factory.call_args.args[0], ["codex", "app-server", "proxy"])
        adapter.close()

    def test_initialize_error_latches_failure_without_initialized_or_fallback(self):
        def handler(process, request):
            process.emit({"id": request["id"], "error": {"code": -32601, "message": "unsupported"}})
        adapter, process, factory = self.adapter(handler)
        self.error(lambda: adapter.start_turn(UUID, "hello", "request"))
        self.error(lambda: adapter.read_thread(UUID))
        self.assertEqual([m["method"] for m in process.messages], ["initialize"])
        factory.assert_called_once()

    def test_rpc_error_classification_and_no_side_effect_retry(self):
        for code, uncertain in ((-32602, False), (-32601, False), (-32000, True)):
            def handler(process, request):
                if request["method"] == "turn/start":
                    process.emit({"id": request["id"], "error": {"code": code, "message": "rejected"}})
                else:
                    FakeProcess.respond(process, request)
            adapter, process, factory = self.adapter(handler)
            error = self.error(lambda: adapter.start_turn(UUID, "text", "request"), uncertain)
            self.assertIn("rejected", error.details)
            self.assertEqual(sum(m["method"] == "turn/start" for m in process.messages), 1)
            factory.assert_called_once()

    def test_malformed_ndjson_eof_and_write_failure_are_adapter_errors(self):
        for raw in ("bad JSON\n", "null\n", "[]\n", '{}\n',
                    '{"id":999,"result":{}}\n', '{"id":2,"result":{},"error":{}}\n'):
            def handler(process, request):
                if request["method"] == "thread/archive":
                    process.stdout.queue.put(raw)
                else:
                    FakeProcess.respond(process, request)
            adapter, _, factory = self.adapter(handler)
            self.error(lambda: adapter.archive(UUID), True)
            self.error(lambda: adapter.read_thread(UUID))
            factory.assert_called_once()
        for failure in ("eof", "write"):
            def handler(process, request):
                if request["method"] == "thread/archive":
                    if failure == "write":
                        raise BrokenPipeError("lost transport")
                    process.stdout.close()
                else:
                    FakeProcess.respond(process, request)
            adapter, _, factory = self.adapter(handler)
            self.error(lambda: adapter.archive(UUID), True)
            factory.assert_called_once()

    def test_invalid_result_and_mismatched_thread_rejected(self):
        for result in (None, [], {}, {"thread": {}}, {"thread": {"id": "other"}}):
            def handler(process, request):
                if request["method"] == "thread/read":
                    process.reply(request, result)
                else:
                    FakeProcess.respond(process, request)
            adapter, _, _ = self.adapter(handler)
            self.error(lambda: adapter.read_thread(UUID))
        for error in (None, [], {}, {"code": [], "message": "bad code"},
                      {"code": -32602, "message": 123}):
            def handler(process, request):
                if request["method"] == "thread/archive":
                    process.emit({"id": request["id"], "error": error})
                else:
                    FakeProcess.respond(process, request)
            adapter, _, factory = self.adapter(handler)
            self.error(lambda: adapter.archive(UUID), True)
            factory.assert_called_once()

    def test_invalid_parameters_before_connection_and_custom_argv_literal(self):
        adapter, _, factory = self.adapter(command=["/custom/proxy", "--sock", "/socket path"])
        for target in (None, "", "recent", "--latest", "has space"):
            self.error(lambda: adapter.read_thread(target))
            self.error(lambda: adapter.archive(target))
        self.error(lambda: adapter.start_turn(UUID, "hello", ""))
        self.error(lambda: adapter.steer_turn(UUID, "", "hello", "request"))
        factory.assert_not_called()
        adapter.read_thread(UUID)
        self.assertEqual(factory.call_args.args[0], ["/custom/proxy", "--sock", "/socket path"])
        for command in ("codex app-server proxy", [], [None], ["bad\0command"]):
            self.error(lambda: CodexAdapter(command))
        for timeout in (0, -1, True, float("inf"), float("nan"), "10"):
            self.error(lambda: CodexAdapter(timeout=timeout))
            self.error(lambda: HerdrAdapter(timeout=timeout))

    def test_close_only_terminates_transport_and_wakes_pending_rpc(self):
        arrived = threading.Event()
        def handler(process, request):
            if request["method"] == "thread/archive":
                arrived.set()
            else:
                FakeProcess.respond(process, request)
        adapter, process, factory = self.adapter(handler, timeout=1)
        adapter.read_thread(UUID)
        errors = []
        def archive():
            try:
                adapter.archive(UUID)
            except AdapterError as exc:
                errors.append(exc)
        thread = threading.Thread(target=archive)
        thread.start()
        self.assertTrue(arrived.wait(1))
        adapter.close()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].uncertain)
        self.assertEqual(process.terminations, 1)
        self.assertEqual(process.kills, 0)
        factory.assert_called_once()

    def test_archive_cli_explicit_uuid_and_saved_raw_receipt(self):
        runner = Mock(return_value=completed(raw="Archived exact thread\n"))
        receipt = archive_cli(UUID, runner)
        self.assertEqual(receipt, {"thread_id": UUID, "command": ["codex", "archive", UUID],
                                  "returncode": 0, "stdout": "Archived exact thread\n", "stderr": ""})
        self.assertFalse(runner.call_args.kwargs["shell"])
        for id in (None, "recent", "reviewer", "", UUID.replace("-", ""), " " + UUID, UUID + "; echo bad"):
            runner = Mock()
            self.error(lambda: archive_cli(id, runner))
            runner.assert_not_called()
        for code in (1, 2):
            runner = Mock(return_value=completed(code=code, raw="partial", stderr="error evidence"))
            error = self.error(lambda: archive_cli(UUID, runner), code != 2)
            self.assertIn(UUID, error.details)
            self.assertIn("error evidence", error.details)
            runner.assert_called_once()
        runner = Mock(side_effect=subprocess.TimeoutExpired("codex", 10))
        self.error(lambda: archive_cli(UUID, runner), True)
        runner.assert_called_once()
        runner = Mock(side_effect=FileNotFoundError("missing"))
        self.error(lambda: archive_cli(UUID, runner))
        runner.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
