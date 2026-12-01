"""Regression coverage for the standalone interactive launcher."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from super_agent.launch import owned_process, router_identity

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
