#!/usr/bin/env python3
"""Offline scheduling policy tests. No real Herdr, Agents, or model calls."""

from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from super_agent.runtime import Runtime, RuntimeErrorState
from super_agent.state_store import StateStore
from super_agent.cli import dispatch, parser, payload_for
from test_runtime import HerdrFake, FakeClock


class SchedulingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.herdr = HerdrFake(self.root)
        self.clock = FakeClock()
        self.store = StateStore(self.root / "state")
        self.runtime = Runtime(self.store, self.herdr, clock=self.clock)
        self.goal = "Preserve the authorized scientific goal"
        self.criteria = [{"id": "quality", "description": "Original acceptance"}]
        self.runtime.bind(self.herdr.MAIN_SESSION, self.root, self.goal, self.criteria,
                          {"watchdog_interval": 0, "max_watchdogs": 0})

    def set_policy(self, mode="router_controlled"):
        return dispatch(self.runtime, self.herdr.MAIN_SESSION, "set-scheduling-policy",
                        {"wall_mode": mode, "reason": "User approved Router-controlled scheduling"})

    def test_default_new_runtime_has_no_global_deadline_after_long_wait(self):
        self.assertEqual(self.store.snapshot()["scheduling_policy"]["wall_mode"], "router_controlled")
        self.clock.advance(10 * 365 * 86400)
        self.assertEqual(self.runtime.tick()["status"], "processed")
        self.assertFalse(self.store.snapshot()["paused"])
        self.assertIsNone(self.runtime.status()["global_scheduling_deadline"])

    def test_explicit_wall_limit_still_selects_bounded_behavior(self):
        store = StateStore(self.root / "explicit")
        r = Runtime(store, self.herdr, clock=self.clock)
        r.bind(self.herdr.MAIN_SESSION, self.root, self.goal, self.criteria,
               {"wall_seconds": 12, "watchdog_interval": 0, "max_watchdogs": 0})
        self.assertEqual(store.snapshot()["scheduling_policy"]["wall_mode"], "bounded")
        self.clock.advance(13)
        self.assertEqual(r.tick()["status"], "budget_expired")

    def legacy_expired(self):
        with self.store.transaction() as state:
            state.pop("scheduling_policy")
        self.clock.advance(4000)
        self.assertEqual(self.runtime.tick()["status"], "budget_expired")
        return self.store.snapshot()

    def test_legacy_policy_is_not_silently_changed_by_status_or_reload(self):
        before = self.legacy_expired()
        view = self.runtime.status()
        self.assertEqual(view["scheduling_policy"]["wall_mode"], "bounded")
        self.assertEqual(self.store.snapshot(), before)
        reload = Runtime(self.store, self.herdr, clock=self.clock)
        reload.pause(False)
        self.assertEqual(reload.tick()["status"], "budget_expired")

    def test_expired_legacy_policy_switch_preserves_all_history_and_budgets(self):
        before = self.legacy_expired()
        receipt = self.set_policy()
        after = self.store.snapshot()
        self.assertTrue(receipt["paused"])
        for key in ("goal", "created_at", "limits", "tasks", "effects", "paused", "stopped", "acked_seq", "binding"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["events"][-1]["kind"], "scheduling.policy_changed")
        self.assertEqual(after["scheduling_policy"]["changed_by"], self.herdr.MAIN_SESSION)
        self.assertEqual(after["limits"]["task_timeout"], 900)
        self.assertEqual(after["limits"]["wall_seconds"], 3600)

    def test_router_switch_does_not_resume_goal_or_create_agents(self):
        self.legacy_expired()
        self.set_policy()
        self.assertTrue(self.store.snapshot()["paused"])
        self.assertEqual(self.runtime.tick()["status"], "inactive")
        self.assertEqual(self.herdr.count("create_tab"), 0)
        self.assertEqual(self.herdr.count("start_agent"), 0)

    def test_authorized_router_can_resume_without_reexpiring(self):
        self.legacy_expired()
        self.set_policy()
        self.runtime.pause(False)
        self.clock.advance(10 * 365 * 86400)
        self.assertEqual(self.runtime.tick()["status"], "processed")
        self.assertFalse(self.store.snapshot()["paused"])

    def test_pause_resume_is_reversible_and_stop_is_not_reopened(self):
        self.runtime.pause(True)
        self.set_policy()
        self.assertTrue(self.store.snapshot()["paused"])
        self.runtime.pause(False)
        self.runtime.stop()
        self.set_policy("bounded")
        self.set_policy()
        self.assertTrue(self.store.snapshot()["stopped"])
        self.assertEqual(self.store.snapshot()["goal"]["state"], "stopped")
        with self.assertRaises(RuntimeErrorState):
            self.runtime.pause(False)

    def test_worker_or_foreign_caller_cannot_change_policy(self):
        before = self.store.snapshot()
        for caller in (str(uuid4()), None):
            with self.assertRaises(RuntimeErrorState):
                dispatch(self.runtime, caller, "set-scheduling-policy",
                         {"wall_mode": "router_controlled", "reason": "not Router"})
            self.assertEqual(self.store.snapshot(), before)

    def test_invalid_mode_or_missing_reason_does_not_mutate_state(self):
        before = self.store.snapshot()
        for mode, reason in (("infinity", "wrong enum"), (None, "missing mode"),
                             ("router_controlled", ""), ("router_controlled", " " * 4)):
            with self.assertRaises(RuntimeErrorState):
                dispatch(self.runtime, self.herdr.MAIN_SESSION, "set-scheduling-policy",
                         {"wall_mode": mode, "reason": reason})
            self.assertEqual(self.store.snapshot(), before)

    def test_policy_repetition_does_not_duplicate_audit_or_reset_paused(self):
        self.legacy_expired()
        self.set_policy()
        before = self.store.snapshot()
        self.assertEqual(self.set_policy()["status"], "unchanged")
        after = self.store.snapshot()
        for key in ("scheduling_policy", "events", "limits", "goal", "created_at", "paused", "tasks"):
            self.assertEqual(after[key], before[key])

    def test_unlimited_global_time_does_not_remove_single_task_timeout(self):
        task = self.runtime.enqueue("worker", "Bounded task", "single-task")
        self.clock.advance(901)
        self.runtime.tick()
        self.assertEqual(self.runtime._task(task["id"])["state"], "expired")
        self.assertFalse(self.store.snapshot()["paused"])

    def test_other_count_limits_still_apply(self):
        with self.store.transaction() as state:
            state["limits"]["max_tasks"] = 1  # Test fixture, not a production limit change.
            state["scheduling_policy"]["task_mode"] = "bounded"
        self.runtime.enqueue("reviewer", "Review one", "one")
        with self.assertRaisesRegex(RuntimeErrorState, "budget"):
            self.runtime.enqueue("reviewer", "Review two", "two")

    def test_invalid_stored_policy_fails_closed(self):
        with self.store.transaction() as state:
            state["scheduling_policy"] = {"wall_mode": "unknown"}
        with self.assertRaises(RuntimeErrorState):
            self.runtime.tick()

    def test_cli_policy_parser_payload_requires_mode_and_reason(self):
        args = parser().parse_args(["set-scheduling-policy", "--wall-mode", "router_controlled", "--reason", "authorized"])
        self.assertEqual(payload_for(args), {"wall_mode": "router_controlled", "reason": "authorized"})


if __name__ == "__main__":
    unittest.main()
