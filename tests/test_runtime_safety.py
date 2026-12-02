#!/usr/bin/env python3
"""Focused Router-consumption, notification and uncertain-effect regressions."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import errno
from unittest.mock import patch

sys.dont_write_bytecode = True
from super_agent.herdr_adapter import AdapterError
from super_agent.runtime import Runtime
from super_agent.state_store import StateStore
from test_runtime import HerdrFake, CodexFake, FakeClock, framed_report
from super_agent.runtime import parse_report
from super_agent.chat_guide import execute


class NotificationCodex(CodexFake):
    def __init__(self, herdr):
        super().__init__(herdr)
        self.notifications_sent = []
        self.fail_mode = None
        self.loaded = True
        self.active = False
        self.read_back_message = None

    def notifications(self):
        return []

    def read_thread(self, thread_id, *, include_turns=True):
        if thread_id != self.herdr.MAIN_SESSION:
            return super().read_thread(thread_id)
        result = {"id": thread_id, "status": {"type": "active" if self.active else "idle" if self.loaded else "notLoaded"},
                  "turns": [{"id": "turn-current", "status": "inProgress" if self.active else "completed", "items": []}]}
        if self.read_back_message:
            result["turns"][0]["items"].append({"type": "userMessage", "text": self.read_back_message})
        return result

    def start_turn(self, thread_id, text, request_id):
        self.notifications_sent.append(("start", thread_id, request_id))
        if self.fail_mode:
            if self.fail_mode == "uncertain":
                self.read_back_message = text
            raise AdapterError("Injected notification error", uncertain=self.fail_mode == "uncertain")
        return {"turn": {"id": "new-turn"}}

    def steer_turn(self, thread_id, turn_id, text, request_id):
        self.notifications_sent.append(("steer", thread_id, request_id, turn_id))
        return {"turnId": turn_id}


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.h = HerdrFake(self.root)
        self.c = NotificationCodex(self.h)
        self.clock = FakeClock()
        self.store = StateStore(self.root / "state")
        self.r = Runtime(self.store, self.h, self.c, self.clock)
        self.r.bind(self.h.MAIN_SESSION, self.root, "Verify task", [{"id": "check", "description": "Real evidence"}],
                    {"archive_backend": "api", "watchdog_interval": 0, "max_watchdogs": 0})
        self.counter = 0

    def task(self, role="reviewer"):
        self.counter += 1
        t = self.r.enqueue(role, "Check evidence", "request-" + str(self.counter))
        self.r.tick()
        t = self.r._task(t["id"])
        self.h.logs[t["name"]] = framed_report(t)
        self.h._agents[t["name"]]["agent_status"] = "done"
        return t

    def test_automatic_cleanup_waits_for_router_report_consumption(self):
        t = self.task()
        self.r.tick()
        delivered = self.r._task(t["id"])
        self.assertEqual(delivered["state"], "delivered")
        self.assertFalse(delivered["report_consumed"])
        self.assertEqual(self.h.count("exit_agent"), 0)
        self.r.ack_report(t["id"], delivered["report_sha256"])
        self.r.tick()
        self.assertEqual(self.r._task(t["id"])["close"], "confirmed")
        self.assertEqual(self.h.count("exit_agent"), 1)

    def test_wrong_report_hash_does_not_authorize_cleanup(self):
        t = self.task()
        self.r.collect(t["id"])
        with self.assertRaises(ValueError):
            self.r.ack_report(t["id"], "wrong")
        self.r.tick()
        self.assertEqual(self.h.count("exit_agent"), 0)

    def test_uncertain_archive_is_not_automatically_repeated(self):
        t = self.task()
        self.r.collect(t["id"])
        self.c.failures = 1
        self.r.cleanup(t["id"])
        self.assertEqual(self.r._task(t["id"])["archive"], "uncertain")
        self.clock.advance(40)
        self.r.tick()
        self.assertEqual(len(self.c.calls), 1)
        self.r.retry_archive(t["id"])
        self.assertEqual(self.c.calls, [t["session_id"], t["session_id"]])
        self.assertEqual(self.h.count("close_pane"), 1)

    def notification(self):
        t = self.task("worker")
        self.r.collect(t["id"])
        return t

    def test_notification_sends_once_until_router_acknowledges(self):
        self.notification()
        self.r.deliver_events()
        self.r.deliver_events()
        self.assertEqual(len(self.c.notifications_sent), 1)
        self.assertEqual(self.c.notifications_sent[0][1], self.h.MAIN_SESSION)

    def test_native_bound_notification_does_not_require_hook_uuid(self):
        self.notification()
        live = self.h._agents[self.h.MAIN_NAME]
        live["agent_session"] = None
        origin = {"pid": 41001, "start_time": "100", "context": {}}
        with self.store.transaction() as state:
            state["binding"]["native_origin"] = origin
        with patch("super_agent.runtime.locate_router", return_value=(live, {"native_origin": origin})) as locate:
            result = self.r.deliver_events()
        self.assertEqual(result["status"], "sent")
        self.assertEqual(locate.call_count, 2)
        self.assertEqual(locate.call_args.args[2], origin)
        self.assertEqual(len(self.c.notifications_sent), 1)

    def test_native_notification_identity_failure_does_not_leave_intent(self):
        from super_agent.native_identity import IdentityError
        self.notification()
        live = self.h._agents[self.h.MAIN_NAME]
        live["agent_session"] = None
        with patch("super_agent.runtime.locate_router", side_effect=[(live, {}), IdentityError("changed native process")]):
            result = self.r.deliver_events()
        self.assertEqual(result["status"], "delivery_pending")
        self.assertEqual(self.c.notifications_sent, [])
        effects = self.store.snapshot()["effects"]
        self.assertTrue(effects)
        self.assertTrue(all(e["state"] == "failed" for e in effects.values()))

    def test_hook_bound_ledger_cannot_silently_adopt_unpinned_native_identity(self):
        live = self.h._agents[self.h.MAIN_NAME]
        live["agent_session"] = None
        before = self.store.snapshot()
        origin = {"pid": 41001, "start_time": "100", "context": {}}
        with patch("super_agent.runtime.locate_router", return_value=(live, {"identity_source": "native_foreground_resume", "native_origin": origin})):
            with self.assertRaisesRegex(ValueError, "explicitly rebind"):
                self.r._binding()
        self.assertEqual(self.store.snapshot(), before)

    def test_explicit_native_rebind_pins_proof_without_resetting_goal_or_pause(self):
        live = self.h._agents[self.h.MAIN_NAME]
        live["agent_session"] = None
        with self.store.transaction() as state:
            state["paused"] = True
            state["stopped"] = True
        before = self.store.snapshot()
        origin = {"pid": 41001, "start_time": "100", "context": {}}
        with patch("super_agent.runtime.locate_router", return_value=(live, {"identity_source": "native_foreground_resume", "native_origin": origin})):
            self.r.bind(self.h.MAIN_SESSION, self.root, before["goal"]["objective"], before["goal"]["criteria"])
        after = self.store.snapshot()
        self.assertEqual(after["binding"]["native_origin"], origin)
        for key in ("goal", "limits", "created_at", "paused", "stopped", "tasks"):
            self.assertEqual(after[key], before[key])

    def test_uncertain_notification_reconciles_without_second_send(self):
        self.notification()
        self.c.fail_mode = "uncertain"
        self.r.deliver_events()
        self.r.deliver_events()
        self.assertEqual(len(self.c.notifications_sent), 1)
        self.r.recover()
        self.r.deliver_events()
        self.assertEqual(len(self.c.notifications_sent), 1)
        self.assertTrue(any(e["state"] == "sent" for e in self.store.snapshot()["effects"].values()))

    def test_definitive_notification_errors_have_bounded_backoff(self):
        self.notification()
        self.c.fail_mode = "definitive"
        self.r.deliver_events()
        self.r.deliver_events()
        self.assertEqual(len(self.c.notifications_sent), 1)
        for delay in (6, 11, 21, 60):
            self.clock.advance(delay)
            self.r.deliver_events()
        self.assertEqual(len(self.c.notifications_sent), 3)

    def test_dispatcher_defers_busy_and_unloaded_without_losing_independent_events(self):
        first = self.notification()
        second = self.notification()
        self.r.router_backend = self.c
        self.c.active = True
        self.h._agents[self.h.MAIN_NAME]["agent_status"] = "working"
        self.assertEqual(self.r.deliver_events()["status"], "router_busy")
        self.c.active = False
        self.c.loaded = False
        for _ in range(4):
            self.assertEqual(self.r.deliver_events()["status"], "router_busy")
        self.assertFalse(self.c.notifications_sent)
        self.c.loaded = True
        self.h._agents[self.h.MAIN_NAME]["agent_status"] = "idle"
        events = [self.r.deliver_events()["event_seq"] for _ in (first, second)]
        self.assertEqual(len(set(events)), 2)
        self.assertEqual(self.r.deliver_events()["status"], "empty")
        self.assertTrue(all(method == "start" for method, *_ in self.c.notifications_sent))

    def test_dispatcher_retries_and_owned_cleanup(self):
        args = {"request_id": "A", "assignment": "work"}
        a = execute(self.r, "dispatch_task", args)
        self.assertEqual(execute(self.r, "dispatch_task", args), a)
        with self.assertRaises(ValueError):
            execute(self.r, "dispatch_task", {**args, "role": "watchdog"})
        self.r.tick()
        task = self.r._task(a["id"])
        self.h.logs[task["name"]] = framed_report(task)
        self.h._agents[task["name"]]["agent_status"] = "done"
        self.r.collect(task["id"])
        settle = {"task_id": task["id"], "report_sha256": "incorrect", "decision": "accepted", "clean_up": True}
        with self.assertRaises(ValueError):
            execute(self.r, "settle_task", settle)
        settle["report_sha256"] = execute(self.r, "read_report", {"task_id": task["id"]})["sha256"]
        execute(self.r, "settle_task", settle)
        execute(self.r, "settle_task", settle)
        self.assertEqual(sum(e["kind"] == "task.decided" for e in self.store.snapshot()["events"]), 1)
        self.h._processes[task["pane_id"]]["background_processes"] = [{"pid": 9001, "name": "job"}]
        self.r.tick()
        self.assertEqual(self.h.count("exit_agent"), 0)
        self.h._processes[task["pane_id"]]["background_processes"] = []
        self.clock.advance(10)
        self.r.tick()
        self.assertEqual(self.r._task(task["id"])["close"], "confirmed")
        self.assertEqual(self.c.archived, {task["session_id"]})

    def test_failed_router_reads_use_bounded_attempts(self):
        self.notification()
        self.r.router_backend = self.c
        with patch.object(self.c, "read_thread", side_effect=AdapterError("read unavailable")) as read:
            for _ in range(5):
                self.r.deliver_events()
                self.clock.advance(60)
        self.assertEqual(read.call_count, 3)
        self.assertFalse(self.c.notifications_sent)

    def test_unloaded_backend_is_not_resumed_or_woken(self):
        self.notification()
        self.c.loaded = False
        self.r.deliver_events()
        self.assertEqual(self.c.notifications_sent, [])

    def test_active_backend_with_idle_ui_is_not_steered(self):
        self.notification()
        self.c.active = True
        self.r.deliver_events()
        self.assertEqual(self.c.notifications_sent, [])

    def test_idle_backend_with_busy_ui_is_not_woken(self):
        self.notification()
        self.h._agents[self.h.MAIN_NAME]["agent_status"] = "working"
        self.r.deliver_events()
        self.assertEqual(self.c.notifications_sent, [])

    def test_matching_active_turn_is_steered_with_exact_turn_id(self):
        self.notification()
        self.c.active = True
        self.h._agents[self.h.MAIN_NAME]["agent_status"] = "working"
        self.r.deliver_events()
        self.assertEqual(self.c.notifications_sent[0][0], "steer")
        self.assertEqual(self.c.notifications_sent[0][-1], "turn-current")

    def test_stop_preserves_pause_and_never_sends_automatic_turn(self):
        self.notification()
        self.r.stop()
        self.r.deliver_events()
        self.assertEqual(self.c.notifications_sent, [])
        with self.assertRaises(ValueError):
            self.r.pause(False)

    def test_budget_expiry_does_not_kill_live_agent(self):
        self.r.set_scheduling_policy("bounded", "Explicit bounded fixture")
        t = self.task("worker")
        self.clock.advance(4000)
        self.r.tick()
        self.assertTrue(self.store.snapshot()["paused"])
        self.assertIn(t["pane_id"], self.h._panes)
        self.assertEqual(self.h.count("exit_agent"), 0)

    def test_suspended_codex_is_not_mistaken_for_exited_session(self):
        t = self.task()
        self.r.collect(t["id"])
        info = self.h._processes[t["pane_id"]]
        info["foreground_process_group_id"] = info["shell_pid"]
        info["foreground_processes"] = []
        self.h.pid_alive = lambda pid: True
        result = self.r.cleanup(t["id"])
        self.assertEqual(result["status"], "exit_pending")
        self.assertEqual(self.h.count("exit_agent"), 0)
        self.assertEqual(self.c.calls, [])

    def test_different_foreground_program_never_receives_task_prompt(self):
        t = self.task("worker")
        with self.store.transaction() as state:
            state["tasks"][t["id"]]["delivery"] = "pending"
        info = self.h._processes[t["pane_id"]]
        info["foreground_processes"] = [{"pid": info["shell_pid"] + 50, "name": "editor"}]
        before = self.h.count("prompt")
        self.r._submit(t["id"])
        self.assertEqual(self.h.count("prompt"), before)
        self.assertEqual(self.r._task(t["id"])["delivery"], "failed")

    def test_reused_pane_cwd_is_not_closed_or_archived(self):
        t = self.task()
        self.r.collect(t["id"])
        self.h._panes[t["pane_id"]]["cwd"] = str(self.root / "another-project")
        self.r.cleanup(t["id"])
        self.assertEqual(self.h.count("exit_agent"), 0)
        self.assertEqual(self.c.calls, [])

    def test_actual_process_exit_can_outlive_stale_agent_metadata(self):
        t = self.task()
        self.r.collect(t["id"])
        info = self.h._processes[t["pane_id"]]
        info["foreground_process_group_id"] = info["shell_pid"]
        info["foreground_processes"] = []
        self.h.pid_alive = lambda pid: False
        self.r.cleanup(t["id"])
        self.assertEqual(self.r._task(t["id"])["close"], "confirmed")
        self.assertEqual(self.h.count("exit_agent"), 0)

    def test_worker_can_edit_a_declared_input_and_version_is_frozen_at_delivery(self):
        source = self.root / "source.py"
        source.write_text("old")
        t = self.r.enqueue("worker", "Fix code", "edit", write_paths=[str(source)], input_files=[str(source)])
        self.r.tick()
        t = self.r._task(t["id"])
        source.write_text("fixed")
        self.h._agents[t["name"]]["agent_status"] = "done"
        result = self.r.collect(t["id"], framed_report(t))
        self.assertEqual(result["state"], "delivered")
        self.assertNotEqual(result["output_revision"], result["source_revision"])
        self.r.decide(t["id"], "accepted", [result["report_path"]])
        source.write_text("later unrelated edit")
        with self.assertRaises(ValueError):
            self.r.decide(t["id"], "accepted", [result["report_path"]])

    def test_worker_can_delete_an_input_only_inside_declared_write_scope(self):
        source = self.root / "obsolete.py"
        source.write_text("obsolete")
        t = self.r.enqueue("worker", "Remove obsolete code", "delete", write_paths=[str(source)], input_files=[str(source)])
        self.r.tick()
        t = self.r._task(t["id"])
        source.unlink()
        self.h._agents[t["name"]]["agent_status"] = "done"
        result = self.r.collect(t["id"], framed_report(t))
        self.assertEqual(result["state"], "delivered")
        self.assertTrue(result["delivered_files"][0]["missing"])
        self.r.decide(t["id"], "accepted", [result["report_path"]])

    def test_changed_saved_report_cannot_be_consumed_cleaned_or_accepted(self):
        t = self.task()
        result = self.r.collect(t["id"])
        Path(result["report_path"]).write_text("tampered")
        for action in (lambda: self.r.ack_report(t["id"], result["report_sha256"]), lambda: self.r.cleanup(t["id"]), lambda: self.r.decide(t["id"], "accepted", [result["report_path"]])):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.h.count("exit_agent"), 0)

    def test_duplex_input_is_deduplicated_and_must_be_acknowledged_in_report(self):
        t = self.task("worker")
        first = self.r.message(t["id"], "Clarify requirement", "clarify")
        before = self.h.count("prompt")
        self.assertEqual(self.r.message(t["id"], "Clarify requirement", "clarify"), first)
        self.assertEqual(self.h.count("prompt"), before)
        with self.assertRaises(ValueError):
            self.r.message(t["id"], "Different requirement", "clarify")
        self.h._agents[t["name"]]["agent_status"] = "done"
        self.assertEqual(self.r.collect(t["id"], framed_report(t))["status"], "needs_report")
        result = self.r.collect(t["id"], framed_report(t, input_nonces=[first["nonce"]]))
        self.assertEqual(result["state"], "delivered")

    def test_pause_prevents_new_duplex_input(self):
        t = self.task("worker")
        self.r.pause(True)
        before = self.h.count("prompt")
        with self.assertRaises(ValueError):
            self.r.message(t["id"], "More work", "new")
        self.assertEqual(self.h.count("prompt"), before)

    def test_explicit_rebind_updates_transport_but_not_goal_or_budget(self):
        original = self.store.snapshot()["created_at"]
        self.clock.advance(20)
        self.r.bind(self.h.MAIN_SESSION, self.root, "Verify task", [{"id": "check", "description": "Real evidence"}], {"codex_url": "unix:///example.sock"})
        self.assertEqual(self.store.snapshot()["created_at"], original)
        self.assertEqual(self.store.snapshot()["limits"]["codex_url"], "unix:///example.sock")
        with self.assertRaises(ValueError):
            self.r.bind(self.h.MAIN_SESSION, self.root, "Verify task", [{"id": "check", "description": "Real evidence"}], {"wall_seconds": 99999})

    def test_terminal_template_echo_is_not_a_second_valid_report(self):
        t = self.task()
        transcript = self.r._assignment(t) + "\n• " + framed_report(t)
        self.assertEqual(parse_report(transcript, t)["task_id"], t["id"])
        with self.assertRaises(ValueError):
            parse_report(self.r._assignment(t), t)
        with self.assertRaises(ValueError):
            parse_report(framed_report(t) + "\n" + framed_report(t), t)

    def test_code_fenced_json_and_marker_mentions_are_safe(self):
        t = self.task()
        report = framed_report(t, summary="Explains SA_RESULT_BEGIN:" + t["nonce"])
        first, body, last = report.split("\n", 2)
        self.assertEqual(parse_report(first + "\n```json\n" + body + "\n```\n" + last, t)["task_id"], t["id"])

    def test_first_turn_identity_handshake_can_initialize_late_session_metadata(self):
        self.h.omit_session = True
        original = self.h.prompt
        def handshake(name, text):
            receipt = original(name, text)
            if text.startswith("Session identity handshake only."):
                self.h._agents[name]["agent_session"] = {"agent": "codex", "kind": "id", "value": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}
                self.h._agents[name]["agent_status"] = "done"
            return receipt
        self.h.prompt = handshake
        t = self.r.enqueue("worker", "Actual authorized work", "late-session")
        self.r.tick()
        self.assertEqual(self.r._task(t["id"])["delivery"], "pending")
        self.r.tick()
        self.assertEqual(self.r._task(t["id"])["delivery"], "sent")
        prompts = self.h.prompts[t["name"]]
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[0].startswith("Session identity handshake only."))
        self.assertIn("Actual authorized work", prompts[1])

    def test_new_server_instance_cannot_reuse_live_pane_ids(self):
        self.task("worker")
        self.h.instance_id = lambda: "new-server-epoch"
        with self.assertRaises(ValueError):
            self.r.bind(self.h.MAIN_SESSION, self.root, "Verify task", [{"id": "check", "description": "Real evidence"}])

    def test_reused_shell_pid_or_launch_token_blocks_cleanup(self):
        t = self.task()
        self.r.collect(t["id"])
        self.h._processes[t["pane_id"]]["shell_pid"] += 100
        self.r.cleanup(t["id"])
        self.assertEqual(self.h.count("exit_agent"), 0)
        self.assertEqual(self.c.calls, [])

    def test_filesystem_without_flock_is_rejected_not_downgraded(self):
        with patch("super_agent.state_store.fcntl.flock", side_effect=OSError(errno.ENOSYS, "unsupported")):
            with self.assertRaisesRegex(ValueError, "local XDG_STATE_HOME"):
                self.store.snapshot()


if __name__ == "__main__":
    unittest.main(verbosity=2)
