#!/usr/bin/env python3
"""Real Unix IPC + CLI + Runtime integration, with offline Herdr/Codex fakes.

Run ``python -m unittest discover -s tests``. Only local temporary sockets and
artifacts are created. The real BridgeServer handles requests in a bounded
thread; serve(), signals, external commands and genuine adapters are forbidden.
"""

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import threading
import unittest
from collections import Counter
from unittest.mock import patch

sys.dont_write_bytecode = True

from super_agent import cli
from super_agent.runtime import Runtime
from super_agent.state_store import StateStore
from test_runtime import HerdrFake, CodexFake, FakeClock, framed_report, session_id


class LocalBridge:
    """Run the actual BridgeServer/BridgeHandler, never the signal-based serve."""

    def __init__(self, path, runtime, descriptor=False):
        self.path = Path(path)
        self.runtime = runtime
        self.descriptor = runtime.store.root / "bridge.json" if descriptor else None
        self.server = None
        self.thread = None
        self.errors = []
        self.connections = 0
        self.closed = False
        self.stopped = threading.Event()

    def __enter__(self):
        self.server = cli.BridgeServer(self.path, self.runtime)
        self.server.timeout = 0.05
        original_get_request = self.server.get_request

        def get_request():
            connection = original_get_request()
            self.connections += 1
            return connection

        self.server.get_request = get_request
        os.chmod(self.path, 0o600)
        if self.descriptor is not None:
            self.descriptor.write_text(json.dumps({
                "pid": os.getpid(), "owner_uid": os.getuid(),
                "state_dir": str(self.runtime.store.root), "socket": str(self.path),
                "thread_id": self.runtime.store.snapshot()["binding"]["thread_id"],
            }), encoding="utf-8")
            os.chmod(self.descriptor, 0o600)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def _run(self):
        try:
            while not self.stopped.is_set() and self.server.running:
                self.server.handle_request()
        except Exception as error:
            self.errors.append(error)

    def close(self, keep_descriptor=False):
        if self.closed:
            return
        self.stopped.set()
        self.thread.join(timeout=3)
        self.server.server_close()
        self.closed = True
        if self.thread.is_alive():
            raise AssertionError("real bridge request thread did not stop")
        self.path.unlink(missing_ok=True)
        if self.descriptor is not None and not keep_descriptor:
            self.descriptor.unlink(missing_ok=True)
        if self.errors:
            raise AssertionError("bridge thread errors: " + repr(self.errors))

    def __exit__(self, *_):
        self.close()


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "requires local Unix sockets")
class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        for target in ("subprocess.run", "subprocess.Popen", "os.system", "os.popen"):
            self.enterContext(patch(target, side_effect=AssertionError("external command forbidden")))
        self.enterContext(patch.object(signal, "signal", side_effect=AssertionError("signal registration forbidden")))
        self.enterContext(patch.object(cli, "serve", side_effect=AssertionError("serve is forbidden in tests")))
        self.enterContext(patch.object(cli, "HerdrAdapter", side_effect=AssertionError("genuine Herdr adapter forbidden")))
        self.enterContext(patch.object(cli, "CodexAdapter", side_effect=AssertionError("genuine Codex adapter forbidden")))
        self.enterContext(patch("super_agent.codex_adapter.archive_cli", side_effect=AssertionError("genuine Codex archive forbidden")))

        # The socket path must be short and local even if a caller's TMPDIR is
        # an inherited long NAS path. Runtime data below can remain arbitrarily long.
        self.temp = tempfile.TemporaryDirectory(prefix="sa-b-", dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env = {
            "CODEX_THREAD_ID": HerdrFake.MAIN_SESSION,
            "CODEX_HOME": str(self.root / "offline-codex-home"),
            "PATH": str(self.root / "no-external-commands"),
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        original_connect = socket.socket.connect

        def local_connect(connection, address):
            if not isinstance(address, (str, bytes, os.PathLike)):
                raise AssertionError("non-Unix connection forbidden")
            resolved = Path(os.fsdecode(address)).resolve()
            if self.root not in resolved.parents:
                raise AssertionError("connection outside this isolated bridge forbidden")
            return original_connect(connection, address)

        self.enterContext(patch.object(socket.socket, "connect", local_connect))
        self.clock = FakeClock()
        self.criteria = [
            {"id": "workflow", "description": "worker report and decision verified"},
            {"id": "review", "description": "independent review and cleanup verified"},
        ]
        self.configure_runtime(self.root / "state")
        self.main_agent = copy.deepcopy(self.herdr._agents[HerdrFake.MAIN_NAME])
        self.main_pane = copy.deepcopy(self.herdr._panes[HerdrFake.MAIN_PANE])
        self.main_process = copy.deepcopy(self.herdr._processes[HerdrFake.MAIN_PANE])
        self.addCleanup(self.assert_main_untouched)
        self.input_file = self.root / "source.txt"
        self.input_file.write_text("isolated immutable source\n", encoding="utf-8")
        self.prompt_file = self.root / "prompt.txt"
        self.prompt_file.write_text("verify offline bridge workflow\n", encoding="utf-8")
        self.evidence = self.root / "evidence.txt"
        self.evidence.write_text("test-owned evidence\n", encoding="utf-8")

    def configure_runtime(self, state_dir):
        self.store = StateStore(state_dir)
        self.state_dir = self.store.root
        self.herdr = HerdrFake(self.root)
        self.codex = CodexFake(self.herdr)
        self.runtime = Runtime(self.store, self.herdr, self.codex, clock=self.clock)
        self.runtime.bind(HerdrFake.MAIN_SESSION, str(self.root), "offline bridge delivery", self.criteria, limits={
            "archive_backend": "api", "watchdog_interval": 0, "max_watchdogs": 0,
        })

    def bridge(self, short=False):
        path = self.root / "b.sock" if short else self.state_dir / "bridge.sock"
        return LocalBridge(path, self.runtime, descriptor=short)

    def invoke(self, args, env=None, state_dir=None):
        environment = dict(self.env)
        for key, value in (env or {}).items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
        self.assertNotIn("HERDR_ENV", environment)
        output, errors = io.StringIO(), io.StringIO()
        directory = self.state_dir if state_dir is None else Path(state_dir)
        with patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            try:
                code = cli.main(["--state-dir", str(directory), *args])
            except SystemExit as error:
                code = error.code
        self.assertFalse(errors.getvalue(), "unexpected CLI stderr: " + errors.getvalue())
        try:
            result = json.loads(output.getvalue())
        except ValueError:
            self.fail("CLI output is not JSON: " + repr(output.getvalue()))
        return 0 if code is None else code, result

    def ok(self, args, **kwargs):
        code, result = self.invoke(args, **kwargs)
        self.assertEqual(code, 0, repr(result))
        self.assertIsInstance(result, dict)
        self.assertNotEqual(result.get("status"), "error", repr(result))
        return result

    def raw_request(self, bridge, **overrides):
        message = {
            "caller_thread_id": HerdrFake.MAIN_SESSION,
            "state_dir": str(self.state_dir), "operation": "doctor", "payload": {},
        }
        message.update(overrides)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(2)
            connection.connect(str(bridge.path))
            connection.sendall(json.dumps(message).encode() + b"\n")
            response = b""
            while b"\n" not in response:
                chunk = connection.recv(65536)
                self.assertTrue(chunk, "real bridge disconnected before a response")
                response += chunk
        return json.loads(response.split(b"\n", 1)[0])

    def task(self, task_id):
        return self.store.snapshot()["tasks"][task_id]

    def mutations(self):
        return Counter(method for method, _ in self.herdr.calls if method in {
            "create_tab", "split_right", "start_agent", "prompt", "exit_agent", "close_pane", "close_tab", "archive",
        })

    def assert_main_untouched(self):
        self.assertEqual(self.herdr._agents[HerdrFake.MAIN_NAME], self.main_agent)
        self.assertEqual(self.herdr._panes[HerdrFake.MAIN_PANE], self.main_pane)
        self.assertEqual(self.herdr._processes[HerdrFake.MAIN_PANE], self.main_process)
        self.assertNotIn(HerdrFake.MAIN_SESSION, self.codex.calls)
        for method, args in self.herdr.calls:
            if method in ("prompt", "exit_agent"):
                self.assertNotEqual(args[0], HerdrFake.MAIN_NAME)
            elif method == "close_pane":
                self.assertNotEqual(args[0], HerdrFake.MAIN_PANE)
            elif method == "close_tab":
                self.assertNotEqual(args[0], HerdrFake.MAIN_TAB)

    def enqueue(self, role="worker", request_id="bridge-worker", parent=None):
        args = ["enqueue", "--role", role, "--request-id", request_id,
                "--prompt-file", str(self.prompt_file), "--input-file", str(self.input_file)]
        if parent:
            args += ["--parent-task", parent, "--dependency", parent]
        return self.ok(args)

    def complete_report(self, task):
        current = self.task(task["id"])
        self.herdr.logs[current["name"]] = framed_report(current, evidence=[str(self.evidence)])
        self.herdr._agents[current["name"]]["agent_status"] = "done"
        return current

    def test_doctor_and_whoami_are_confirmed_by_real_bridge_without_herdr_env(self):
        with self.bridge() as bridge:
            for command in ("doctor", "whoami"):
                with self.subTest(command=command):
                    response = self.ok([command])
                    self.assertIs(response["enabled"], True)
                    self.assertEqual(response["status"], "confirmed")
                    self.assertEqual(response["thread_id"], HerdrFake.MAIN_SESSION)
            self.assertEqual(bridge.connections, 2)
            self.assertNotIn("HERDR_ENV", os.environ)

    def test_complete_worker_reviewer_cleanup_and_finish_through_cli(self):
        with self.bridge(short=True):
            self.assertIs(self.ok(["doctor"])["enabled"], True)
            worker = self.enqueue()
            self.ok(["tick"])
            worker = self.task(worker["id"])
            self.assertTrue(worker["session_id"])
            self.assertNotEqual(worker["tab_id"], HerdrFake.MAIN_TAB)
            self.assertNotEqual(worker["pane_id"], HerdrFake.MAIN_PANE)
            self.assertEqual(self.herdr.count("split_right"), 0)
            worker_pane = worker["pane_id"]
            self.complete_report(worker)
            delivered = self.ok(["collect", "--task-id", worker["id"]])
            self.assertEqual(delivered["state"], "delivered")
            self.assertEqual(delivered["report"]["verdict"], "PASS")
            self.assertIn(worker["session_id"], self.codex.reads)
            self.assertNotEqual(self.task(worker["id"])["state"], "accepted")
            self.ok(["decide", "--task-id", worker["id"], "--decision", "accepted",
                     "--evidence", str(self.evidence), "--goal-progress"])

            reviewer = self.enqueue("reviewer", "bridge-reviewer", parent=worker["id"])
            self.ok(["tick"])
            reviewer = self.task(reviewer["id"])
            self.assertEqual(reviewer["tab_id"], worker["tab_id"])
            self.assertEqual([args[0] for method, args in self.herdr.calls if method == "split_right"], [worker_pane])
            self.complete_report(reviewer)
            collected = self.ok(["collect", "--task-id", reviewer["id"]])
            self.assertEqual(collected["state"], "delivered")
            self.ok(["decide", "--task-id", reviewer["id"], "--decision", "accepted",
                     "--evidence", str(self.evidence)])
            cleaned = self.ok(["cleanup", "--task-id", reviewer["id"]])
            for phase in ("exit", "archive", "close"):
                self.assertEqual(cleaned[phase], "confirmed")
            self.assertNotIn(reviewer["pane_id"], self.herdr._panes)
            self.assertIn(worker_pane, self.herdr._panes)
            self.assertEqual(self.codex.calls, [reviewer["session_id"]])

            before = self.mutations()
            refused = self.ok(["cleanup", "--task-id", worker["id"]])
            self.assertEqual(refused["status"], "background_confirmation_required")
            self.assertEqual(self.mutations(), before)
            cleaned_worker = self.ok(["cleanup", "--task-id", worker["id"], "--confirm-no-background"])
            for phase in ("exit", "archive", "close"):
                self.assertEqual(cleaned_worker[phase], "confirmed")
            self.assertEqual(self.codex.calls, [reviewer["session_id"], worker["session_id"]])

            evidence_file = self.root / "finish.json"
            evidence_file.write_text(json.dumps({
                "workflow": [delivered["report_path"], str(self.evidence)],
                "review": [collected["report_path"]],
            }), encoding="utf-8")
            final = self.ok(["finish", "--evidence-file", str(evidence_file)])
            self.assertEqual(final["state"], "complete")
            self.assertEqual(StateStore(self.state_dir).snapshot()["goal"]["state"], "complete")
            before = self.mutations()
            self.ok(["tick"])
            self.assertEqual(self.mutations(), before)
            self.assertEqual(set(self.herdr._panes), {HerdrFake.MAIN_PANE})

    def test_stranger_caller_is_denied_by_real_handler_without_mutation(self):
        with self.bridge() as bridge:
            before = self.store.snapshot()
            for operation in ("doctor", "tick", "shutdown"):
                with self.subTest(operation=operation):
                    response = self.raw_request(bridge, caller_thread_id=session_id("stranger"), operation=operation)
                    self.assertEqual(response["status"], "error")
                    self.assertEqual(self.store.snapshot(), before)
                    self.assertFalse(self.mutations())
            self.assertIs(self.ok(["doctor"])["enabled"], True)

    def test_dispatch_capability_is_scoped_to_enabled_run_and_known_tools(self):
        payload = {"tool": "dispatch_task", "arguments": {"request_id": "one", "assignment": "read logs"}}
        with self.bridge():
            def call(token, body=payload):
                return cli.bridge_request(self.state_dir, "dispatcher", "dispatch-tool", body, token=token)
            self.assertEqual(call("run-secret")["status"], "error")
            self.runtime.dispatch_token = "run-secret"
            self.assertEqual(call("other-run")["status"], "error")
            self.assertEqual(call(None)["status"], "error")
            self.assertEqual(call("run-secret", {"tool": "shutdown", "arguments": {}})["status"], "error")
            self.assertFalse(self.store.snapshot()["tasks"])
            self.assertEqual(call("run-secret")["state"], "queued")

    def test_cli_stranger_current_uuid_does_not_impersonate_bound_router(self):
        with self.bridge():
            before = self.store.snapshot()
            code, response = self.invoke(["tick"], env={"CODEX_THREAD_ID": session_id("stranger")})
            self.assertNotEqual(code, 0)
            self.assertEqual(response["status"], "error")
            self.assertEqual(self.store.snapshot(), before)
            self.assertFalse(self.mutations())

    def test_wrong_or_missing_request_state_dir_is_rejected_before_dispatch(self):
        with self.bridge() as bridge:
            for state_dir in (str(self.root / "another-state"), None, ""):
                with self.subTest(state_dir=state_dir):
                    before_state = self.store.snapshot()
                    before_calls = list(self.herdr.calls)
                    response = self.raw_request(bridge, state_dir=state_dir, operation="tick")
                    self.assertEqual(response["status"], "error")
                    self.assertEqual(self.store.snapshot(), before_state)
                    self.assertEqual(self.herdr.calls, before_calls)

    def test_descriptor_redirect_to_other_runtime_is_denied_server_side(self):
        with self.bridge(short=True) as bridge:
            other = self.root / "other-state"
            other.mkdir()
            (other / "bridge.json").write_text(json.dumps({
                "owner_uid": os.getuid(), "state_dir": str(other), "socket": str(bridge.path),
            }), encoding="utf-8")
            before_state = self.store.snapshot()
            before_calls = list(self.herdr.calls)
            code, response = self.invoke(["tick"], state_dir=other)
            self.assertNotEqual(code, 0)
            self.assertEqual(response["status"], "error")
            self.assertEqual(self.store.snapshot(), before_state)
            self.assertEqual(self.herdr.calls, before_calls)
            self.assertFalse((other / "state.json").exists())

    def test_long_nas_style_state_path_uses_descriptor_to_short_local_socket(self):
        long_state = self.root / ("nas-project-" + "x" * 80) / ("experiment-" + "y" * 80) / "state"
        self.configure_runtime(long_state)
        self.assertGreater(len(os.fsencode(self.state_dir / "bridge.sock")), 108)
        with self.bridge(short=True) as bridge:
            self.assertLess(len(os.fsencode(bridge.path)), 104)
            self.assertFalse((self.state_dir / "bridge.sock").exists())
            descriptor = json.loads((self.state_dir / "bridge.json").read_text())
            self.assertEqual(descriptor["socket"], str(bridge.path))
            response = self.ok(["doctor"])
            self.assertIs(response["enabled"], True)
            self.assertEqual(response["thread_id"], HerdrFake.MAIN_SESSION)
            self.assertEqual(bridge.connections, 1)

    def test_clean_shutdown_becomes_unconfirmed_without_restarting_runtime(self):
        for short in (False, True):
            with self.subTest(short=short):
                with self.bridge(short=short) as bridge:
                    self.assertIs(self.ok(["doctor"])["enabled"], True)
                    response = self.ok(["shutdown"])
                    self.assertEqual(response["status"], "bridge_shutdown_requested")
                    self.assertIs(response["tasks_not_killed"], True)
                    bridge.close()
                before = self.mutations()
                code, response = self.invoke(["doctor"])
                self.assertEqual(code, 1)
                self.assertIs(response["enabled"], False)
                self.assertEqual(response["status"], "unconfirmed")
                self.assertEqual(self.mutations(), before)

    def test_stale_descriptor_after_socket_disappears_returns_unconfirmed_not_null(self):
        with self.bridge(short=True) as bridge:
            self.assertIs(self.ok(["doctor"])["enabled"], True)
            bridge.close(keep_descriptor=True)
            self.assertTrue((self.state_dir / "bridge.json").is_file())
            code, response = self.invoke(["doctor"])
            self.assertEqual(code, 1)
            self.assertIsInstance(response, dict, "closed bridge must not produce JSON null")
            self.assertIs(response["enabled"], False)
            self.assertEqual(response["status"], "unconfirmed")

    def test_conflicting_codex_environment_ids_do_not_reach_real_bridge(self):
        with self.bridge() as bridge:
            before = self.store.snapshot()
            code, response = self.invoke(["tick"], env={"CODEX_SESSION_ID": session_id("other-current")})
            self.assertNotEqual(code, 0)
            self.assertEqual(response["status"], "error")
            self.assertEqual(bridge.connections, 0)
            self.assertEqual(self.store.snapshot(), before)

    def test_codex_session_id_fallback_reaches_only_fake_main_session(self):
        with self.bridge() as bridge:
            response = self.ok(["whoami"], env={"CODEX_THREAD_ID": None, "CODEX_SESSION_ID": HerdrFake.MAIN_SESSION})
            self.assertIs(response["enabled"], True)
            self.assertEqual(response["thread_id"], HerdrFake.MAIN_SESSION)
            self.assertEqual(bridge.connections, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
