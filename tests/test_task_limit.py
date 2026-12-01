"""Offline task-count policy tests; no real agents or model calls."""
import unittest
from uuid import uuid4

from super_agent.runtime import RuntimeErrorState
from super_agent.cli import dispatch, parser, payload_for
from test_scheduling_policy import SchedulingPolicyTests


class TaskPolicyTests(unittest.TestCase):
    def setUp(self):
        SchedulingPolicyTests.setUp(self)
        with self.store.transaction() as state:
            state["scheduling_policy"].pop("task_mode", None)  # Legacy finite fixture.

    def change(self, mode="router_controlled", reason="User authorized Router-controlled task count"):
        return dispatch(self.runtime, self.herdr.MAIN_SESSION, "set-task-policy",
                        dict(task_mode=mode, reason=reason))

    def test_only_task_policy_and_audit_change(self):
        self.runtime.enqueue("reviewer", "Existing review", "preserved")
        self.runtime.pause(True)
        self.runtime.stop()
        before = self.store.snapshot()
        tabs = self.herdr.count("create_tab")
        self.assertEqual(self.change()["status"], "task_policy_changed")
        after = self.store.snapshot()
        for key in before.keys() - {"scheduling_policy", "events", "revision"}:
            self.assertEqual(after[key], before[key], key)
        for key, value in before["scheduling_policy"].items():
            self.assertEqual(after["scheduling_policy"][key], value)
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["events"][-1]["kind"], "scheduling.task_policy_changed")
        self.assertEqual(after["events"][-1]["router_thread_id"], self.herdr.MAIN_SESSION)
        self.assertEqual(self.herdr.count("create_tab"), tabs)
        self.assertTrue(after["paused"] and after["stopped"])

    def test_foreign_and_worker_callers_refused(self):
        task = self.runtime.enqueue("reviewer", "Existing review", "worker")
        before = self.store.snapshot()
        for caller in (str(uuid4()), task["session_id"], None):
            with self.assertRaises(RuntimeErrorState):
                dispatch(self.runtime, caller, "set-task-policy",
                         dict(task_mode="router_controlled", reason="unauthorized"))
            self.assertEqual(self.store.snapshot(), before)

    def test_invalid_requests_leave_state_intact(self):
        before = self.store.snapshot()
        for mode, reason in (("infinity", "invalid"), (None, "missing"),
                             ("router_controlled", " "), ("router_controlled", "x" * 2001)):
            with self.assertRaises(RuntimeErrorState):
                self.change(mode, reason)
            self.assertEqual(self.store.snapshot(), before)
        with self.assertRaises(TypeError):
            dispatch(self.runtime, self.herdr.MAIN_SESSION, "set-task-policy",
                     dict(task_mode="router_controlled", reason="invalid", task_timeout=1800))
        self.assertEqual(self.store.snapshot(), before)

    def test_replay_does_not_duplicate_audit(self):
        self.change()
        before = self.store.snapshot()
        self.assertEqual(self.change()["status"], "unchanged")
        after = self.store.snapshot()
        for key in before.keys() - {"revision"}:
            self.assertEqual(after[key], before[key], key)

    def test_legacy_default_and_gate_preserved_until_authorized(self):
        with self.store.transaction() as state:
            state.pop("scheduling_policy")
            state["limits"]["max_tasks"] = 1  # Offline fixture only.
        self.runtime.enqueue("reviewer", "One", "one")
        with self.assertRaisesRegex(RuntimeErrorState, "budget"):
            self.runtime.enqueue("reviewer", "Two", "two")
        self.change()
        self.assertIsNone(self.runtime.status()["effective_max_tasks"])
        self.assertEqual(self.store.snapshot()["scheduling_policy"]["wall_mode"], "bounded")
        self.runtime.enqueue("reviewer", "Two", "two")
        self.change("bounded")
        self.assertEqual(self.runtime.status()["effective_max_tasks"], 1)
        with self.assertRaisesRegex(RuntimeErrorState, "budget"):
            self.runtime.enqueue("reviewer", "Three", "three")

    def test_wall_policy_switch_retains_task_policy(self):
        self.change()
        dispatch(self.runtime, self.herdr.MAIN_SESSION, "set-scheduling-policy",
                 dict(wall_mode="bounded", reason="Explicit test switch"))
        self.assertEqual(self.runtime.status()["scheduling_policy"]["task_mode"], "router_controlled")

    def test_single_task_timeout_and_concurrency_remain(self):
        self.change()
        one = self.runtime.enqueue("worker", "One", "one")
        self.runtime.enqueue("worker", "Two", "two")
        three = self.runtime.enqueue("worker", "Three", "three")
        self.assertEqual(three["state"], "queued")
        self.clock.advance(901)
        self.runtime.tick()
        self.assertEqual(self.runtime._task(one["id"])["state"], "expired")
        self.assertEqual(self.store.snapshot()["limits"]["max_workers"], 2)
        self.assertEqual(self.store.snapshot()["limits"]["task_timeout"], 900)

    def test_cli_exact_payload(self):
        args = parser().parse_args(["set-task-policy", "--task-mode", "router_controlled",
                                   "--reason", "authorized"])
        self.assertEqual(payload_for(args), dict(task_mode="router_controlled", reason="authorized"))


class DefaultTaskPolicyTests(unittest.TestCase):
    setUp = SchedulingPolicyTests.setUp

    def test_new_default_allows_more_than_64_issued_tasks_without_creating_agents(self):
        self.assertEqual(self.store.snapshot()["scheduling_policy"]["task_mode"], "router_controlled")
        for i in range(70):
            self.runtime.enqueue("worker", "Offline queued task", "default-" + str(i))
        state = self.store.snapshot()
        self.assertEqual(len(state["tasks"]), 70)
        self.assertEqual(state["limits"]["max_tasks"], 64)
        self.assertIsNone(self.runtime.status()["effective_max_tasks"])
        self.assertEqual(self.herdr.count("create_tab"), 0)
        self.assertEqual(self.herdr.count("start_agent"), 0)

    def test_explicit_finite_task_budget_remains_effective(self):
        from super_agent.runtime import Runtime
        from super_agent.state_store import StateStore
        store = StateStore(self.root / "explicit-task-budget")
        r = Runtime(store, self.herdr, clock=self.clock)
        r.bind(self.herdr.MAIN_SESSION, self.root, self.goal, self.criteria,
               {"max_tasks": 2, "watchdog_interval": 0, "max_watchdogs": 0})
        self.assertEqual(store.snapshot()["scheduling_policy"]["task_mode"], "bounded")
        r.enqueue("worker", "One", "one")
        r.enqueue("worker", "Two", "two")
        with self.assertRaisesRegex(RuntimeErrorState, "budget"):
            r.enqueue("worker", "Three", "three")

    def test_rebind_does_not_reenable_cumulative_gate_from_historical_limits(self):
        before = self.store.snapshot()
        self.runtime.bind(self.herdr.MAIN_SESSION, self.root, self.goal, self.criteria, before["limits"])
        after = self.store.snapshot()
        self.assertEqual(after["scheduling_policy"], before["scheduling_policy"])
        self.assertIsNone(self.runtime.status()["effective_max_tasks"])
        self.assertEqual(after["created_at"], before["created_at"])

    def test_invalid_policy_container_fails_closed(self):
        with self.store.transaction() as state:
            state["scheduling_policy"] = []
        with self.assertRaises(RuntimeErrorState):
            self.runtime.status()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([loader.loadTestsFromTestCase(TaskPolicyTests),
                               loader.loadTestsFromTestCase(DefaultTaskPolicyTests)])


if __name__ == "__main__":
    unittest.main()
