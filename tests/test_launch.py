"""Regression coverage for the standalone interactive launcher."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

from super_agent.cli import main, parser
from super_agent.launch import ROUTING, chat_config, owned_process, router_identity

PANE = {"pane_id": "w1:p2", "tab_id": "w1:t1", "workspace_id": "w1"}
THREAD = "12345678-1234-4234-9234-123456789abc"


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.herdr = Mock()
        self.herdr.instance_id.return_value = "original"
        self.agent = {**PANE, "agent": "codex", "agent_session": {
            "agent": "codex", "kind": "id", "value": THREAD}}
        self.herdr.agents.return_value = [self.agent]
        self.herdr.process_info.return_value = {"foreground_process_group_id": os.getpgrp(),
                                                "foreground_processes": [{"pid": os.getpid(), "name": "codex"}]}
        self.process = Mock(pid=os.getpid())
        self.process.poll.return_value = None

    def test_blank_chat_and_run_alias_pass_no_initial_goal(self):
        for argv in ([], ["run"], ["--state-dir", "/tmp/example-chat"]):
            with self.subTest(argv=argv), patch("super_agent.launch.launch", return_value=0) as launch:
                self.assertEqual(main(argv), 0)
                args = launch.call_args.args[0]
                self.assertIsNone(args.goal)
                self.assertEqual(args.task, [])

    def test_chat_guide_exposes_only_workflow_for_this_run(self):
        from super_agent.chat_guide import handle
        root = "/tmp/this chat"
        def rpc(method, **params):
            return handle({"id": 1, "method": method, "params": params}, root)["result"]
        tools = rpc("tools/list")["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"dispatch_task", "list_tasks", "read_report", "settle_task"})
        with patch.dict(os.environ, {"PANEFLOCK_DISPATCH_TOKEN": "private-capability"}), \
                patch("super_agent.chat_guide.bridge_available", return_value=True), \
                patch("super_agent.chat_guide.bridge_request", return_value={"id": "A"}) as bridge:
            args = {"request_id": "request", "assignment": "check weather"}
            result = rpc("tools/call", name="dispatch_task", arguments=args)
            self.assertFalse(result["isError"])
            self.assertNotIn("private-capability", str(result))
            bridge.assert_called_once_with(Path(root), "dispatcher", "dispatch-tool",
                                           {"tool": "dispatch_task", "arguments": args}, token="private-capability")
        self.assertIsNone(handle({"method": "notifications/initialized"}, root))

    def test_blank_chat_provides_routing_at_startup(self):
        with patch("super_agent.launch.CodexAdapter") as reader:
            reader.return_value.read_config.return_value = {"developer_instructions": None, "mcp_servers": {"extra": {}}}
            with chat_config("codex", Path("/run/example")) as options:
                self.assertIn("developer_instructions=", options[1])
                self.assertIn(ROUTING, json.loads(options[1].partition("=")[2]))
                self.assertIn('mcp_servers={"extra"={enabled=false}}', options)
                self.assertIn("features.shell_tool=false", options)
                self.assertIn('sandbox_mode="read-only"', options)
        reader.return_value.close.assert_called_once_with()

    def test_existing_user_instructions_remain_private(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}), \
                patch("super_agent.launch.CodexAdapter") as reader:
            reader.return_value.read_config.return_value = {"developer_instructions": "existing private rules"}
            with chat_config("codex", Path("/run/example")) as options:
                profile = Path(home, options[1] + ".config.toml")
                self.assertEqual(options[0], "--profile")
                self.assertEqual(profile.stat().st_mode & 0o077, 0)
                rules = tomllib.loads(profile.read_text())["developer_instructions"]
                self.assertIn("existing private rules", rules)
                self.assertIn(ROUTING, rules)
                self.assertNotIn("existing private rules", " ".join(options))
            self.assertFalse(profile.exists())

    def test_assignment_still_requires_an_explicit_goal_at_startup(self):
        from super_agent.launch import launch
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "Supply a goal"):
            launch(parser().parse_args(["run", "--task", "check an export"]))

    def test_exit_before_first_chat_turn_is_normal(self):
        self.process.poll.return_value = 0
        self.assertIsNone(router_identity(self.herdr, PANE, self.process, "original", timeout=None))
        self.herdr.agents.assert_not_called()

    def test_requires_matching_process_and_hook(self):
        self.assertEqual(router_identity(self.herdr, PANE, self.process, "original"), THREAD)

    def test_wrong_process_cannot_bind_a_registered_conversation(self):
        self.process.pid = 0
        self.process.poll.side_effect = [None, 1]
        with patch("super_agent.launch.time.sleep"), self.assertRaisesRegex(ValueError, "did not register"):
            router_identity(self.herdr, PANE, self.process, "original")

    def test_changed_instance_or_tab_fails_before_dispatch(self):
        with self.assertRaisesRegex(ValueError, "instance changed"):
            router_identity(self.herdr, PANE, self.process, "replaced")
        self.agent["tab_id"] = "w1:t2"
        with self.assertRaisesRegex(ValueError, "moved"):
            router_identity(self.herdr, PANE, self.process, "original")
        self.herdr.process_info.assert_not_called()

    def test_wrapper_child_belongs_to_wrapper_only(self):
        self.assertTrue(owned_process(os.getpid(), os.getppid()))
        self.assertFalse(owned_process(os.getpid(), -1))

    def test_macos_wrapper_uses_real_process_parent(self):
        with patch("super_agent.launch.sys.platform", "darwin"):
            self.assertTrue(owned_process(os.getpid(), os.getppid()))

    def test_unreadable_mac_parent_cannot_prove_ownership(self):
        with patch("super_agent.launch.sys.platform", "darwin"), \
                patch("super_agent.launch.subprocess.run", side_effect=subprocess.TimeoutExpired("ps", 2)):
            self.assertFalse(owned_process(401, 400))

    def test_outside_herdr_refuses_run_before_creating_state(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "new-state"
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("HERDR_") and k not in ("CODEX_THREAD_ID", "CODEX_SESSION_ID")}
            reply = subprocess.run([sys.executable, "-I", "-m", "super_agent", "--state-dir",
                                    str(root), "run", "inspect a file"], env=env, capture_output=True)
            self.assertNotEqual(reply.returncode, 0)
            self.assertIn(b"Herdr-managed", reply.stdout)
            self.assertFalse(root.exists())
