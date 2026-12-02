#!/usr/bin/env python3
"""Offline StateStore/Runtime contract and fault tests.

Run with ``python -m unittest discover -s tests``.  All adapters are in-memory;
no HERDR_ENV is supplied, and process-launch APIs are fenced off.  Missing
implementation modules produce an explicit failure, not a green skipped suite.
"""

import copy
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from collections import Counter
from unittest.mock import patch
from uuid import UUID, uuid5, NAMESPACE_URL

sys.dont_write_bytecode = True

from super_agent import runtime, state_store

AdapterFault = runtime.AdapterError


def session_id(label):
    return str(uuid5(NAMESPACE_URL, "offline-super-agent/" + label))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class HerdrFake:
    """Exact-session fake with before/after mutation timeout injection.

    ``fail_once(method, after=True)`` simulates a committed mutation whose
    acknowledgement was lost. Every attempted command, including failures,
    enters ``calls``; observations return copies to prevent accidental aliasing.
    """

    MAIN_NAME = "main"
    MAIN_PANE = "pane-main"
    MAIN_TAB = "tab-main"
    WORKSPACE = "workspace-offline"
    MAIN_SESSION = session_id("main")

    def __init__(self, cwd):
        self.cwd = str(cwd)
        self.calls = []
        self.failures = {}
        self.sequence = 0
        self.omit_session = False
        self.shell_startup_busy = False
        self.start_busy_rejections = 0
        self.startup_transcript = "› Ask Codex to do anything\n"
        self.exit_stays_running = False
        self.exit_clears_session = False
        self.logs = {}
        self.terminal_ui = {}
        self.prompts = {}
        self._agents = {}
        self._tabs = {}
        self._panes = {}
        self._processes = {}
        self._launch_tokens = {}
        self._install_pane(self.MAIN_TAB, self.MAIN_PANE, self.cwd, "main")
        self._install_agent(self.MAIN_NAME, self.MAIN_PANE, "router", self.MAIN_SESSION)

    def count(self, method):
        return sum(call[0] == method for call in self.calls)

    def fail_once(self, method, after=False):
        self.failures.setdefault(method, []).append(after)

    def _call(self, method, args, action):
        self.calls.append((method, copy.deepcopy(args)))
        pending = self.failures.get(method, [])
        fault = pending.pop(0) if pending else None
        if fault is False:
            raise AdapterFault("offline injected timeout before " + method, uncertain=True)
        result = action()
        if fault is True:
            raise AdapterFault("offline injected timeout after " + method, uncertain=True)
        return copy.deepcopy(result)

    def _install_pane(self, tab, pane, cwd, label):
        self._tabs.setdefault(tab, {
            "tab_id": tab, "workspace_id": self.WORKSPACE, "label": label,
            "root_pane_id": pane,
        })
        self._panes[pane] = {
            "pane_id": pane, "tab_id": tab, "workspace_id": self.WORKSPACE,
            "cwd": str(cwd),
        }
        pid = 20000 + len(self._processes) * 10
        self._processes[pane] = {
            "shell_pid": pid, "foreground_process_group_id": pid,
            "foreground_processes": [], "background_processes": [],
        }
        if self.shell_startup_busy:
            self._processes[pane].update(
                foreground_process_group_id=pid + 1,
                foreground_processes=[{"pid": pid + 1, "name": "shell-init"}],
            )

    def _install_agent(self, name, pane, role, sid=None):
        info = self._panes[pane]
        agent = {
            "name": name, "agent_name": name, "agent": "codex", "role": role,
            "pane_id": pane, "workspace_id": info["workspace_id"],
            "tab_id": info["tab_id"], "cwd": info["cwd"], "agent_status": "idle",
        }
        if not self.omit_session:
            agent["agent_session"] = {
                "agent": "codex", "kind": "id", "value": sid or session_id(name),
            }
        self._agents[name] = agent
        # Report/model text and the live input UI are separate streams. A
        # completed report is not itself evidence that Enter targets an input.
        self.logs[name] = ""
        self.terminal_ui[name] = self.startup_transcript
        process = self._processes[pane]
        process["foreground_process_group_id"] = process["shell_pid"] + 1
        process["foreground_processes"] = [{
            "pid": process["shell_pid"] + 1, "command": "codex", "name": "codex",
        }]
        return agent

    def ensure_context(self):
        return self._call("ensure_context", (), lambda: {
            "enabled": True, **self._panes[self.MAIN_PANE],
        })

    def instance_id(self):
        return self._call("instance_id", (), lambda: "offline-instance")

    def agents(self):
        return self._call("agents", (), lambda: list(self._agents.values()))

    def tabs(self, workspace):
        return self._call("tabs", (workspace,), lambda: [
            tab for tab in self._tabs.values() if tab["workspace_id"] == workspace
        ])

    def panes(self, workspace):
        return self._call("panes", (workspace,), lambda: [
            pane for pane in self._panes.values() if pane["workspace_id"] == workspace
        ])

    def pane_get(self, pane):
        return self._call("pane_get", (pane,), lambda: self._panes[pane])

    def process_info(self, pane):
        return self._call("process_info", (pane,), lambda: self._processes[pane])

    def pid_alive(self, pid):
        return any(p.get("pid") == pid for info in self._processes.values()
                   for p in info.get("foreground_processes", []) + info.get("background_processes", []))

    def create_tab(self, workspace, cwd, label, *, title=None):
        def action():
            if workspace != self.WORKSPACE:
                raise ValueError("unknown fake workspace")
            self.sequence += 1
            tab, pane = "tab-" + str(self.sequence), "pane-" + str(self.sequence)
            self._install_pane(tab, pane, cwd, title or label)
            self._launch_tokens[pane] = label
            return {"tab_id": tab, "pane_id": pane}
        return self._call("create_tab", (workspace, str(cwd), label), action)

    def split_right(self, pane, cwd, label=None):
        def action():
            parent = self._panes[pane]
            self.sequence += 1
            child = "pane-review-" + str(self.sequence)
            self._install_pane(parent["tab_id"], child, cwd, "reviewer")
            self._launch_tokens[child] = label
            return {"tab_id": parent["tab_id"], "pane_id": child}
        return self._call("split_right", (pane, str(cwd), label), action)

    def pane_layout(self, pane):
        tab = self._panes[pane]["tab_id"]
        return {"tab_id": tab, "workspace_id": self.WORKSPACE,
                "area": {"width": 160, "height": 48},
                "panes": [{"pane_id": p["pane_id"], "rect": {"width": 80, "height": 48, "x": 0, "y": 0}}
                          for p in self._panes.values() if p["tab_id"] == tab]}

    def split_pane(self, pane, cwd, direction, label):
        return self._call("split_pane", (pane, direction), lambda: self.split_right(pane, cwd, label))

    def launch_token(self, pane_id):
        return self._call("launch_token", (pane_id,), lambda: self._launch_tokens.get(pane_id))

    def start_agent(self, name, pane, role):
        def action():
            if self.start_busy_rejections:
                self.start_busy_rejections -= 1
                details = json.dumps({
                    "argv": ["herdr", "agent", "start", name, "--kind", "codex", "--pane", pane],
                    "returncode": 1, "stdout": "",
                    "stderr": json.dumps({"error": {"code": "agent_pane_busy"}}),
                })
                raise AdapterFault("offline shell startup rejection", code="agent_pane_busy", details=details)
            if name in self._agents:
                raise ValueError("duplicate fake agent")
            return self._install_agent(name, pane, role)
        return self._call("start_agent", (name, pane, role), action)

    def get_agent(self, name):
        def action():
            if name not in self._agents:
                raise AdapterFault("offline agent not found")
            return self._agents[name]
        return self._call("get_agent", (name,), action)

    def prompt(self, name, text):
        def action():
            self.prompts.setdefault(name, []).append(text)
            self._agents[name]["agent_status"] = "working"
            return {"submitted": True}
        return self._call("prompt", (name, text), action)

    def read(self, name, lines=200, *, visible=False):
        def action():
            report = self.logs.get(name, "")
            ui = self.terminal_ui.get(name, "")
            return ui if visible else report + ("\n" if report and ui else "") + ui
        return self._call("read", (name, lines), action)

    def exit_agent(self, name):
        def action():
            agent = self._agents[name]
            if self.exit_clears_session:
                agent.pop("agent_session", None)
            if not self.exit_stays_running:
                process = self._processes[agent["pane_id"]]
                process["foreground_process_group_id"] = process["shell_pid"]
                process["foreground_processes"] = []
                agent["agent_status"] = "exited"
            return {"sent": True}
        return self._call("exit_agent", (name,), action)

    def close_pane(self, pane):
        def action():
            del self._panes[pane]
            del self._processes[pane]
            return {"closed": True}
        return self._call("close_pane", (pane,), action)

    def close_tab(self, tab):
        def action():
            del self._tabs[tab]
            for pane in list(self._panes):
                if self._panes[pane]["tab_id"] == tab:
                    del self._panes[pane]
                    del self._processes[pane]
            return {"closed": True}
        return self._call("close_tab", (tab,), action)


class CodexFake:
    """Only the injected backend can archive a recorded, exact session ID."""

    def __init__(self, herdr):
        self.herdr = herdr
        self.calls = []
        self.archived = set()
        self.failures = 0
        self.reads = []

    def read_thread(self, thread_id):
        self.reads.append(thread_id)
        UUID(thread_id)
        matches = [agent for agent in self.herdr._agents.values()
                   if (agent.get("agent_session") or {}).get("value") == thread_id]
        if len(matches) != 1:
            raise AdapterFault("offline thread missing or ambiguous")
        agent = matches[0]
        name = agent["name"]
        complete = agent["agent_status"] in ("idle", "done", "exited")
        items = [{"type": "userMessage", "text": prompt}
                 for prompt in self.herdr.prompts.get(name, [])]
        if self.herdr.logs.get(name):
            items.append({"type": "agentMessage", "text": self.herdr.logs[name]})
        return {"id": thread_id, "turns": [{
            "id": "offline-turn-" + name,
            "status": "completed" if complete else "inProgress", "items": items,
        }]}

    def archive(self, thread_id):
        self.calls.append(thread_id)
        self.herdr.calls.append(("archive", (thread_id,)))
        UUID(thread_id)
        if thread_id == self.herdr.MAIN_SESSION:
            raise AssertionError("attempted to archive main")
        if self.failures:
            self.failures -= 1
            raise AdapterFault("offline archive unavailable", uncertain=True)
        self.archived.add(thread_id)
        return {"archived": True, "thread_id": thread_id}


def framed_report(task, **changes):
    report = {
        "schema_version": 1, "task_id": task["id"], "nonce": task["nonce"],
        "status": "complete", "verdict": "PASS", "summary": "offline verification",
        "findings": [], "evidence": [], "background_jobs": [],
        "source_revision": task["source_revision"],
    }
    report.update(changes)
    nonce = task["nonce"]
    return "SA_RESULT_BEGIN:" + nonce + "\n" + json.dumps(report) + "\nSA_RESULT_END:" + nonce


def _increment_store(path, count):
    store = state_store.StateStore(Path(path))
    for _ in range(count):
        with store.transaction() as state:
            state["offline_counter"] = state.get("offline_counter", 0) + 1


class OfflineCase(unittest.TestCase):
    def setUp(self):
        # Never enable Herdr. A bug falling through to a real adapter must fail.
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        for target in ("subprocess.run", "subprocess.Popen", "os.system", "os.popen"):
            self.enterContext(patch(target, side_effect=AssertionError("real command forbidden")))
        self.temp = tempfile.TemporaryDirectory(prefix="sa-runtime-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()


class HarnessTests(OfflineCase):
    def test_fake_context_succeeds_without_herdr_environment(self):
        fake = HerdrFake(self.root)
        self.assertNotIn("HERDR_ENV", os.environ)
        self.assertTrue(fake.ensure_context()["enabled"])
        self.assertEqual(fake.count("ensure_context"), 1)

    def test_fake_timeout_after_creation_preserves_resource_and_counts_attempt(self):
        fake = HerdrFake(self.root)
        fake.fail_once("create_tab", after=True)
        with self.assertRaises(AdapterFault):
            fake.create_tab(fake.WORKSPACE, self.root, "offline")
        self.assertEqual(len(fake._tabs), 2)
        self.assertEqual(fake.count("create_tab"), 1)

    def test_fake_observations_do_not_alias_internal_state(self):
        fake = HerdrFake(self.root)
        fake.agents()[0]["agent_session"]["value"] = "tampered"
        self.assertEqual(fake.agents()[0]["agent_session"]["value"], fake.MAIN_SESSION)


class StateStoreTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "state"
        self.store = state_store.StateStore(self.path)

    def test_initial_schema_and_detached_snapshot(self):
        initial = self.store.snapshot()
        self.assertTrue({
            "schema_version", "binding", "goal", "limits", "tasks", "events", "paused", "stopped",
        }.issubset(initial))
        self.assertEqual(initial["schema_version"], 1)
        initial["tasks"]["not-persisted"] = {"id": "not-persisted"}
        self.assertNotIn("not-persisted", self.store.snapshot()["tasks"])

    def test_transaction_commits_and_reopens(self):
        with self.store.transaction() as state:
            state["paused"] = True
            state["offline_counter"] = 7
        reopened = state_store.StateStore(self.path)
        self.assertTrue(reopened.snapshot()["paused"])
        self.assertEqual(reopened.snapshot()["offline_counter"], 7)

    def test_failed_transaction_does_not_commit(self):
        before = self.store.snapshot()
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as state:
                state["paused"] = True
                raise RuntimeError("offline rollback")
        self.assertEqual(state_store.StateStore(self.path).snapshot(), before)

    def test_failed_atomic_replace_preserves_last_committed_json(self):
        with self.store.transaction() as state:
            state["offline_counter"] = 5
        before = self.store.snapshot()
        with patch("os.replace", side_effect=OSError("offline disk failure")):
            with self.assertRaises(OSError):
                with self.store.transaction() as state:
                    state["offline_counter"] = 99
        self.assertEqual(state_store.StateStore(self.path).snapshot(), before)
        with self.store.transaction() as state:
            state["offline_counter"] = 6
        self.assertEqual(self.store.snapshot()["offline_counter"], 6)

    @unittest.skipUnless("fork" in multiprocessing.get_all_start_methods(), "flock test needs POSIX fork")
    def test_flock_serializes_independent_process_transactions(self):
        context = multiprocessing.get_context("fork")
        workers = [context.Process(target=_increment_store, args=(str(self.path), 12)) for _ in range(3)]
        for worker in workers:
            worker.start()
            self.addCleanup(lambda p=worker: p.terminate() if p.is_alive() else None)
        for worker in workers:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive(), "transaction process deadlocked")
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(self.store.snapshot()["offline_counter"], 36)


class RuntimeTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "state"
        self.store = state_store.StateStore(self.path)
        self.herdr = HerdrFake(self.root)
        self.codex = CodexFake(self.herdr)
        self.clock = FakeClock()
        self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)
        self.criteria = [
            {"id": "tests", "description": "fault tests verified"},
            {"id": "delivery", "description": "final artifacts delivered"},
        ]
        self.input = self.root / "source.txt"
        self.input.write_text("source v1\n", encoding="utf-8")
        self.evidence = self.root / "evidence.txt"
        self.evidence.write_text("offline test evidence\n", encoding="utf-8")

    def bind(self):
        return self.runtime.bind(
            self.herdr.MAIN_SESSION, str(self.root), "offline fault coverage", self.criteria,
            limits={"archive_backend": "api", "max_watchdogs": 0},
        )

    def task(self, task_id):
        return self.store.snapshot()["tasks"][task_id]

    def enqueue(self, request_id="request-1", role="worker", **kwargs):
        defaults = {"input_files": [str(self.input)], "beside_router": False}
        defaults.update(kwargs)
        return self.runtime.enqueue(role, "offline prompt", request_id, **defaults)

    def dispatch(self, task):
        for _ in range(2):
            self.runtime.tick()
            if self.agent_name(task):
                break
        task = self.task(task["id"])
        self.assertTrue(self.agent_name(task), "task did not reach a fake agent")
        return task

    def agent_name(self, task):
        # Prompts must carry the task identity; do not depend on name prefixes.
        for method, args in reversed(self.herdr.calls):
            if method == "prompt" and task["nonce"] in args[1] and task["id"] in args[1]:
                return args[0]
        return None

    def started(self, role="worker", request_id="request-1", **kwargs):
        return self.dispatch(self.enqueue(request_id=request_id, role=role, **kwargs))

    def delivered(self, task, **changes):
        name = self.agent_name(task)
        self.herdr.logs[name] = framed_report(self.task(task["id"]), **changes)
        self.herdr._agents[name]["agent_status"] = "done"
        self.runtime.collect(task["id"])
        current = self.task(task["id"])
        self.assertEqual(current["state"], "delivered")
        return current

    def accepted(self, task):
        self.delivered(task)
        self.runtime.decide(task["id"], "accepted", [str(self.evidence)])
        self.assertEqual(self.task(task["id"])["state"], "accepted")

    def attempt(self, function, *args, **kwargs):
        """Allow documented refusals either as faults or negative result dicts.

        Assertions are always on persistent state and external side effects;
        unexpected programming errors such as TypeError are not swallowed.
        """
        try:
            return function(*args, **kwargs)
        except (ValueError, RuntimeError, TimeoutError, PermissionError):
            return None

    def reopen(self):
        self.store = state_store.StateStore(self.path)
        self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)

    def mutation_counts(self):
        return Counter(method for method, _ in self.herdr.calls if method in {
            "create_tab", "split_right", "start_agent", "prompt", "exit_agent", "close_pane", "close_tab",
        })

    def test_bind_uses_exact_session_not_name_pane_or_focus(self):
        other = self.herdr.create_tab(self.herdr.WORKSPACE, self.root, "other")
        self.herdr._install_agent("similarly-named-main", other["pane_id"], "worker")
        self.herdr._agents = dict(reversed(list(self.herdr._agents.items())))
        result = self.bind()
        self.assertIsInstance(result, dict)
        binding = self.store.snapshot()["binding"]
        self.assertEqual(binding["thread_id"], self.herdr.MAIN_SESSION)
        self.assertEqual(binding["pane_id"], self.herdr.MAIN_PANE)
        self.assertEqual(binding["tab_id"], self.herdr.MAIN_TAB)

    def test_bind_rejects_missing_session(self):
        del self.herdr._agents[self.herdr.MAIN_NAME]["agent_session"]
        self.attempt(self.bind)
        self.assertFalse(self.store.snapshot()["binding"])
        self.assertFalse(self.mutation_counts())

    def test_bind_rejects_ambiguous_exact_session(self):
        extra = self.herdr.create_tab(self.herdr.WORKSPACE, self.root, "duplicate")
        self.herdr._install_agent("duplicate", extra["pane_id"], "worker", self.herdr.MAIN_SESSION)
        before = self.mutation_counts()
        self.attempt(self.bind)
        self.assertFalse(self.store.snapshot()["binding"])
        self.assertEqual(self.mutation_counts(), before)

    def test_bind_rejects_pane_id_in_place_of_codex_session(self):
        self.attempt(self.runtime.bind, self.herdr.MAIN_PANE, str(self.root), "goal", self.criteria)
        self.assertFalse(self.store.snapshot()["binding"])

    def test_enqueue_request_id_deduplicates_across_reopen(self):
        self.bind()
        first = self.enqueue()
        self.reopen()
        second = self.enqueue()
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["nonce"], first["nonce"])
        self.assertEqual(len(self.store.snapshot()["tasks"]), 1)

    def test_enqueue_same_request_id_changed_payload_is_rejected(self):
        self.bind()
        task = self.enqueue()
        before = self.task(task["id"])
        self.attempt(self.runtime.enqueue, "worker", "changed prompt", "request-1", input_files=[str(self.input)])
        self.assertEqual(len(self.store.snapshot()["tasks"]), 1)
        self.assertEqual(self.task(task["id"]), before)

    def test_request_deduplication_checks_all_declared_payload_fields(self):
        self.bind()
        task = self.enqueue()
        before = self.task(task["id"])
        variants = [
            {"role": "reviewer"}, {"dependencies": ["other-task"]},
            {"parent_task": "other-parent"}, {"write_paths": [str(self.root / "out")]},
            {"input_files": [str(self.evidence)]}, {"resources": ["gpu:1"]}, {"timeout": 30},
        ]
        for variant in variants:
            with self.subTest(payload=variant):
                arguments = {"input_files": [str(self.input)], **variant}
                role = arguments.pop("role", "worker")
                self.attempt(self.runtime.enqueue, role, "offline prompt", "request-1", **arguments)
                self.assertEqual(self.task(task["id"]), before)
                self.assertEqual(len(self.store.snapshot()["tasks"]), 1)

    def test_dependencies_wait_for_router_acceptance_not_report_pass(self):
        self.bind()
        parent = self.started()
        child = self.enqueue("child", dependencies=[parent["id"]])
        self.runtime.tick()
        self.assertIsNone(self.agent_name(child))
        self.delivered(parent)
        self.runtime.tick()
        self.assertIsNone(self.agent_name(child))
        self.runtime.decide(parent["id"], "accepted", [str(self.evidence)])
        self.dispatch(child)
        self.assertEqual(self.herdr.count("prompt"), 2)

    def test_write_path_conflicts_do_not_start_together(self):
        self.bind()
        directory = self.root / "output"
        first = self.started(write_paths=[str(directory)])
        second = self.enqueue("second", write_paths=[str(directory / "result.json")])
        self.runtime.tick()
        self.runtime.tick()
        self.assertIsNone(self.agent_name(second))
        self.assertEqual(self.herdr.count("prompt"), 1)
        self.assertNotEqual(self.task(first["id"])["state"], "accepted")

    def test_shared_resource_conflicts_do_not_start_together(self):
        self.bind()
        self.started(resources=["gpu:0"])
        second = self.enqueue("second", resources=["gpu:0"])
        self.runtime.tick()
        self.runtime.tick()
        self.assertIsNone(self.agent_name(second))
        self.assertEqual(self.herdr.count("prompt"), 1)

    def test_nonconflicting_work_can_start_in_parallel(self):
        self.bind()
        self.started(write_paths=[str(self.root / "a")], resources=["gpu:0"])
        self.started("worker", "second", write_paths=[str(self.root / "b")], resources=["gpu:1"])
        self.assertEqual(self.herdr.count("prompt"), 2)
        self.assertEqual(self.herdr.count("split_right"), 0)

    def test_blank_chat_waits_until_router_sets_the_goal(self):
        self.runtime.bind(self.herdr.MAIN_SESSION, self.root, None, [],
                          {"max_watchdogs": 0}, chat=True)
        self.clock.advance(3600)
        self.assertEqual(self.runtime.tick()["status"], "inactive")
        self.assertFalse(self.runtime.status()["tasks"])
        with self.assertRaises(ValueError):
            self.enqueue()
        with self.assertRaises(ValueError):
            self.runtime.finish({})
        with self.assertRaises(ValueError):
            self.runtime.begin("inspect", [])
        goal = self.runtime.begin("inspect", self.criteria)
        self.assertEqual(goal["state"], "active")
        self.assertEqual(goal, self.runtime.begin("inspect", self.criteria))
        with self.assertRaises(ValueError):
            self.runtime.begin("replace", self.criteria)
        worker = self.started(beside_router=None)
        self.assertNotEqual(worker["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(self.herdr.count("create_tab"), 1)

    def test_visible_worker_preserves_router_through_acceptance_and_cleanup(self):
        self.bind()
        worker = self.started(beside_router=None)
        self.assertNotEqual(worker["tab_id"], self.herdr.MAIN_TAB)
        self.assertNotEqual(worker["pane_id"], self.herdr.MAIN_PANE)
        self.assertNotEqual(worker["session_id"], self.herdr.MAIN_SESSION)
        self.assertEqual([args[0] for method, args in self.herdr.calls if method == "split_right"],
                         [])
        self.delivered(worker)
        held = self.runtime.cleanup(worker["id"], confirm_no_background=True)
        self.assertEqual(held["status"], "awaiting_router_acceptance")
        self.assertEqual(self.herdr.count("exit_agent"), 0)
        self.runtime.decide(worker["id"], "accepted", [str(self.evidence)])
        final = self.runtime.cleanup(worker["id"], confirm_no_background=True)
        self.assertEqual([final[k] for k in ("exit", "archive", "close")], ["confirmed"] * 3)
        self.assertIn(self.herdr.MAIN_PANE, self.herdr._panes)
        self.assertNotIn(worker["pane_id"], self.herdr._panes)
        self.assertEqual(self.herdr.count("close_tab"), 0)

    def test_legacy_tab_worker_retry_with_implicit_layout_keeps_its_pane(self):
        self.bind()
        original = self.started(beside_router=False)
        self.assertEqual(self.enqueue(beside_router=None)["id"], original["id"])
        self.assertEqual(original["layout"], "tab")
        with self.assertRaises(ValueError):
            self.enqueue(beside_router=True)

    def test_grid_reconciles_lost_tab_and_split_receipts_before_launching_more(self):
        self.bind()
        first = self.enqueue(beside_router=None)
        second = self.enqueue("second", beside_router=None)
        third = self.enqueue("third", beside_router=None)
        for task, method in ((first, "create_tab"), (second, "split_pane")):
            self.herdr.fail_once(method, after=True)
            self.runtime.tick()
            self.assertEqual(self.task(task["id"])["launch"], "uncertain")
            self.assertIsNone(self.task(third["id"])["pane_id"])
            self.reopen()
            self.runtime.recover()
            self.assertEqual(self.task(task["id"])["launch"], "pane_created")
        self.runtime.tick()
        rows = [self.task(t["id"]) for t in (first, second, third)]
        self.assertEqual(len({r["tab_id"] for r in rows}), 1)
        self.assertNotEqual(rows[0]["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(self.enqueue(beside_router=True)["id"], first["id"])
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("split_pane"), 2)

    def test_ninth_task_waits_for_a_confirmed_free_slot(self):
        self.bind()
        rows = [self.enqueue(str(i), beside_router=None) for i in range(9)]
        self.runtime.tick()
        self.assertEqual(self.herdr.count("start_agent"), 8)
        self.assertEqual(self.task(rows[-1]["id"])["state"], "queued")
        first = self.task(rows[0]["id"])
        self.accepted(first)
        self.runtime.tick()
        self.assertEqual(self.herdr.count("start_agent"), 8)
        self.runtime.cleanup(first["id"], confirm_no_background=True)
        last = self.dispatch(rows[-1])
        self.assertEqual(last["tab_id"], first["tab_id"])
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 9)

    def test_foreign_panes_count_towards_grid_capacity_and_are_never_split(self):
        self.bind()
        root = self.started(beside_router=None)
        for i in range(7):
            self.herdr._install_pane(root["tab_id"], f"foreign-{i}", self.root, "manual")
        task = self.enqueue("waiting", beside_router=None)
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["state"], "queued")
        self.assertEqual(self.herdr.count("split_pane"), 0)
        self.herdr.close_pane("foreign-6")
        self.dispatch(task)
        targets = [args[0] for method, args in self.herdr.calls if method == "split_pane"]
        self.assertEqual(targets, [root["pane_id"]])

    def test_saved_router_right_retry_keeps_the_original_fingerprint(self):
        self.bind()
        task = self.enqueue()
        with self.store.transaction() as state:
            saved = state["tasks"][task["id"]]
            keys = ("role", "prompt", "dependencies", "parent_task", "write_paths",
                    "input_files", "resources", "timeout")
            saved.update(layout="router_right", beside_router=True,
                         request_digest=runtime.digest({**{k: saved[k] for k in keys}, "beside_router": True}))
        for option in (True, None):
            self.assertEqual(self.enqueue(beside_router=option)["id"], task["id"])
        self.assertEqual(self.herdr.count("create_tab"), 0)

    def test_hard_wrapped_report_recovers_only_from_the_owned_thread(self):
        self.bind()
        worker = self.started(beside_router=True)
        name = self.agent_name(worker)
        full = framed_report(worker)
        self.herdr.logs[name] = full.replace(worker["nonce"], worker["nonce"][:12] + "\n" + worker["nonce"][12:])
        self.herdr._agents[name]["agent_status"] = "done"
        with patch.object(self.runtime, "report_reader", return_value=full) as read:
            result = self.runtime.collect(worker["id"])
        read.assert_called_once_with(worker["session_id"])
        self.assertEqual(result["report_source"], "thread/read")
        self.assertEqual(self.runtime.read_report(worker["id"])["text"], full)

    def test_wrong_nonce_in_raw_message_cannot_be_collected(self):
        self.bind()
        worker = self.started(beside_router=True)
        name = self.agent_name(worker)
        self.herdr.logs[name] = "wrapped"
        self.herdr._agents[name]["agent_status"] = "done"
        with patch.object(self.runtime, "report_reader", return_value=framed_report(worker).replace(worker["nonce"], "wrong")):
            self.assertEqual(self.runtime.collect(worker["id"])["status"], "needs_report")
        self.assertIsNone(self.task(worker["id"])["report"])

    def test_old_beside_router_option_uses_task_tab_without_a_worker(self):
        self.bind()
        reviewer = self.started("reviewer", beside_router=True)
        self.assertNotEqual(reviewer["tab_id"], self.herdr.MAIN_TAB)
        self.assertNotEqual(reviewer["pane_id"], self.herdr.MAIN_PANE)
        self.accepted(reviewer)
        result = self.runtime.cleanup(reviewer["id"])
        self.assertTrue(all(result[k] == "confirmed" for k in ("exit", "archive", "close")))
        self.assertIn(self.herdr.MAIN_PANE, self.herdr._panes)

    def test_reviewer_beside_visible_worker_shares_tab_but_has_own_pane(self):
        self.bind()
        worker = self.started(beside_router=True)
        reviewer = self.started("reviewer", "review", parent_task=worker["id"], beside_router=None)
        self.assertNotEqual(reviewer["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(len({self.herdr.MAIN_PANE, worker["pane_id"], reviewer["pane_id"]}), 3)
        self.assertEqual([args[0] for method, args in self.herdr.calls if method == "split_right"],
                         [worker["pane_id"]])

    def legacy_review(self, request_id, parent):
        task = self.enqueue(request_id, role="reviewer", parent_task=parent["id"])
        with self.store.transaction() as state:
            state["tasks"][task["id"]]["layout"] = "right"
        return self.task(task["id"])

    def test_reviewer_splits_only_reviewed_worker_right_side(self):
        self.bind()
        worker = self.started()
        worker_pane = self.herdr._agents[self.agent_name(worker)]["pane_id"]
        reviewer = self.dispatch(self.legacy_review("review", worker))
        splits = [args[0] for method, args in self.herdr.calls if method == "split_right"]
        self.assertEqual(splits, [worker_pane])
        reviewer_agent = self.herdr._agents[self.agent_name(reviewer)]
        self.assertEqual(reviewer_agent["tab_id"], self.herdr._agents[self.agent_name(worker)]["tab_id"])
        self.assertNotIn(self.herdr.MAIN_PANE, splits)

    def test_reviewer_without_worker_uses_independent_tab(self):
        self.bind()
        reviewer = self.started("reviewer")
        agent = self.herdr._agents[self.agent_name(reviewer)]
        self.assertNotEqual(agent["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(self.herdr.count("split_right"), 0)

    def test_reviewer_of_confirmed_closed_worker_uses_independent_tab(self):
        self.bind()
        worker = self.started()
        self.accepted(worker)
        self.runtime.cleanup(worker["id"], confirm_no_background=True)
        closed = self.task(worker["id"])
        self.assertEqual(closed["close"], "confirmed")
        self.assertNotIn(closed["pane_id"], self.herdr._panes)
        reviewer = self.started("reviewer", "review-closed-worker", parent_task=worker["id"])
        self.assertEqual(reviewer["parent_task"], worker["id"])
        self.assertEqual(reviewer["layout"], "tab")
        self.assertNotEqual(reviewer["tab_id"], closed["tab_id"])
        self.assertNotEqual(reviewer["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(self.herdr.count("split_right"), 0)
        self.assertEqual(self.herdr.count("create_tab"), 2)

    def test_queued_reviewer_falls_back_to_tab_when_worker_closes_before_launch(self):
        self.bind()
        worker = self.started()
        self.accepted(worker)
        reviewer = self.legacy_review("review-queued-before-close", worker)
        self.assertEqual(reviewer["layout"], "right")
        self.assertEqual(reviewer["state"], "queued")
        self.runtime.cleanup(worker["id"], confirm_no_background=True)
        self.assertEqual(self.task(worker["id"])["close"], "confirmed")
        # Real Herdr may have already removed the exited Agent row as well.
        del self.herdr._agents[worker["name"]]
        self.reopen()
        reviewer = self.dispatch(reviewer)
        self.assertEqual(reviewer["layout"], "tab")
        self.assertEqual(reviewer["parent_task"], worker["id"])
        self.assertNotEqual(reviewer["tab_id"], worker["tab_id"])
        self.assertNotEqual(reviewer["tab_id"], self.herdr.MAIN_TAB)
        self.assertEqual(self.herdr.count("split_right"), 0)
        self.assertEqual(self.herdr.count("create_tab"), 2)
        self.assertEqual(self.herdr.count("start_agent"), 2)

    def test_reviewer_does_not_use_tab_fallback_to_hide_unclosed_parent_identity_mismatch(self):
        self.bind()
        worker = self.started()
        self.herdr._agents[worker["name"]]["agent_session"]["value"] = session_id("different-parent-owner")
        reviewer = self.legacy_review("review-mismatched-parent", worker)
        before = self.mutation_counts()
        self.runtime.tick()
        current = self.task(reviewer["id"])
        self.assertEqual(current["state"], "blocked")
        self.assertIsNone(current["pane_id"])
        self.assertEqual(self.mutation_counts(), before)

    def test_reviewer_split_timeout_is_not_repeated_or_replaced_with_main_split(self):
        self.bind()
        worker = self.started()
        reviewer = self.legacy_review("review", worker)
        self.herdr.fail_once("split_right", after=True)
        self.attempt(self.runtime.tick)
        before = self.store.snapshot()
        self.reopen()
        self.assertEqual(self.store.snapshot(), before)
        self.attempt(self.runtime.recover)
        for _ in range(2):
            self.attempt(self.runtime.tick)
        self.assertEqual(self.herdr.count("split_right"), 1)
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertNotIn(self.herdr.MAIN_PANE, [
            args[0] for method, args in self.herdr.calls if method == "split_right"
        ])
        self.assertIn(reviewer["id"], self.store.snapshot()["tasks"])

    def test_recover_lost_creation_receipt_requires_matching_launch_token(self):
        for layout in ("tab", "right"):
            with self.subTest(layout=layout):
                path = self.root / ("matching-token-" + layout)
                self.path = path
                self.store = state_store.StateStore(path)
                self.herdr = HerdrFake(self.root)
                self.codex = CodexFake(self.herdr)
                self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)
                self.bind()
                if layout == "right":
                    parent = self.started()
                    task = self.legacy_review("review-token", parent)
                    mutation = "split_right"
                else:
                    task = self.enqueue()
                    mutation = "create_tab"
                self.herdr.fail_once(mutation, after=True)
                self.attempt(self.runtime.tick)
                candidates = [pane for pane, token in self.herdr._launch_tokens.items()
                              if token == task["name"]]
                self.assertEqual(len(candidates), 1)
                expected_pane = candidates[0]
                self.assertIsNone(self.task(task["id"])["pane_id"])
                self.reopen()
                self.runtime.recover()
                self.assertEqual(self.task(task["id"])["pane_id"], expected_pane)
                self.dispatch(task)
                self.assertEqual(self.herdr.count(mutation), 1)

    def test_recover_lost_receipt_does_not_adopt_missing_or_wrong_token(self):
        for layout in ("tab", "right"):
            for invalid in (None, "unrelated-task"):
                with self.subTest(layout=layout, token=invalid):
                    path = self.root / ("wrong-token-" + layout + "-" + str(invalid))
                    self.path = path
                    self.store = state_store.StateStore(path)
                    self.herdr = HerdrFake(self.root)
                    self.codex = CodexFake(self.herdr)
                    self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)
                    self.bind()
                    if layout == "right":
                        parent = self.started()
                        task = self.legacy_review("review-token", parent)
                        mutation = "split_right"
                    else:
                        task = self.enqueue()
                        mutation = "create_tab"
                    self.herdr.fail_once(mutation, after=True)
                    self.attempt(self.runtime.tick)
                    for pane, token in self.herdr._launch_tokens.items():
                        if token == task["name"]:
                            self.herdr._launch_tokens[pane] = invalid
                    before = self.mutation_counts()
                    self.reopen()
                    self.runtime.recover()
                    self.attempt(self.runtime.tick)
                    self.assertIsNone(self.task(task["id"])["pane_id"])
                    self.assertIsNone(self.task(task["id"])["session_id"])
                    self.assertEqual(self.mutation_counts(), before)

    def test_missing_worker_session_never_submits_actual_work(self):
        self.bind()
        self.herdr.omit_session = True
        task = self.enqueue()
        for _ in range(3):
            self.attempt(self.runtime.tick)
        self.assertLessEqual(self.herdr.count("prompt"), 1)
        for prompts in self.herdr.prompts.values():
            for prompt in prompts:
                self.assertTrue(prompt.startswith("Session identity handshake only."))
                self.assertNotIn("Original goal:", prompt)
        self.assertEqual(self.task(task["id"])["delivery"], "pending")
        self.assertNotEqual(self.task(task["id"])["state"], "delivered")

    def test_shell_startup_busy_waits_without_starting_or_recreating_pane(self):
        self.bind()
        self.herdr.shell_startup_busy = True
        task = self.enqueue()
        self.runtime.tick()
        waiting = self.task(task["id"])
        pane = waiting["pane_id"]
        self.assertEqual(waiting["launch"], "pane_created")
        self.assertEqual(waiting["next_launch_at"], self.clock() + 2)
        self.assertEqual(self.herdr.count("start_agent"), 0)
        self.assertEqual(self.herdr.count("prompt"), 0)
        self.assertEqual(waiting["errors"], [])

        info = self.herdr._processes[pane]
        info.update(foreground_process_group_id=info["shell_pid"], foreground_processes=[])
        reads = self.herdr.count("process_info")
        self.clock.advance(1)
        self.runtime.tick()
        self.assertEqual(self.herdr.count("process_info"), reads)
        self.assertEqual(self.herdr.count("start_agent"), 0)
        self.clock.advance(1)
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["pane_id"], pane)
        self.assertEqual(self.task(task["id"])["launch"], "confirmed")
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.assertEqual(self.herdr.count("prompt"), 1)

    def test_definitive_busy_start_retries_after_backoff_without_duplicate_creation(self):
        self.bind()
        self.herdr.start_busy_rejections = 1
        task = self.enqueue()
        self.runtime.tick()
        rejected = self.task(task["id"])
        pane = rejected["pane_id"]
        self.assertEqual(rejected["launch"], "pane_created")
        self.assertNotIn(rejected["state"], ("uncertain", "blocked"))
        self.assertEqual(rejected["errors"], [])
        self.assertNotIn(task["name"], self.herdr._agents)
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.assertEqual(self.herdr.count("prompt"), 0)
        self.assertEqual(rejected["next_launch_at"], self.clock() + 2)

        self.reopen()
        self.runtime.recover()
        self.clock.advance(1)
        self.runtime.tick()
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.clock.advance(1)
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["pane_id"], pane)
        self.assertEqual(self.task(task["id"])["launch"], "confirmed")
        for _ in range(3):
            self.runtime.tick()
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 2)  # One rejected attempt, one actual start.
        self.assertEqual(self.herdr.count("prompt"), 1)

    def test_splash_false_idle_or_done_never_receives_identity_handshake(self):
        self.bind()
        self.herdr.omit_session = True
        self.herdr.startup_transcript = "OpenAI Codex\nLoading model and tools\nUse › to enter a prompt after startup.\n"
        task = self.enqueue()
        self.runtime.tick()
        for status in ("idle", "done", "idle"):
            self.herdr._agents[task["name"]]["agent_status"] = status
            self.clock.advance(2)
            self.runtime.tick()
            pending = self.task(task["id"])
            self.assertEqual(pending["launch"], "session_pending")
            self.assertEqual(pending["delivery"], "pending")
            self.assertIsNone(pending.get("identity_probe"))
            self.assertIsNone(pending["session_id"])
            self.assertEqual(self.herdr.count("prompt"), 0)
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)

    def test_trust_folder_menu_false_idle_or_done_never_receives_identity_handshake(self):
        self.bind()
        self.herdr.omit_session = True
        menus = (
            "Folder access\nTrust this folder?\n› 1. Trust and continue\n  2. Quit\nEnter to confirm\n",
            "Trust this folder?\n  › 1. Trust and continue\n    2. No, exit\n",
        )
        self.herdr.startup_transcript = menus[0]
        task = self.enqueue()
        self.runtime.tick()
        self.assertEqual(self.herdr.count("prompt"), 0)
        for menu in menus:
            for status in ("idle", "done"):
                with self.subTest(menu=menu, status=status):
                    self.herdr.terminal_ui[task["name"]] = menu
                    self.herdr._agents[task["name"]]["agent_status"] = status
                    self.clock.advance(2)
                    self.runtime.tick()
                    pending = self.task(task["id"])
                    self.assertEqual(pending["launch"], "session_pending")
                    self.assertEqual(pending["delivery"], "pending")
                    self.assertIsNone(pending.get("identity_probe"))
                    self.assertIsNone(pending["session_id"])
                    self.assertEqual(pending["errors"], [])
                    self.assertEqual(self.herdr.count("prompt"), 0)
                    self.assertEqual(self.herdr.prompts, {})
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)

    def test_visible_codex_prompt_sends_one_inert_handshake_then_waits_for_uuid(self):
        self.bind()
        self.herdr.omit_session = True
        self.herdr.startup_transcript = "OpenAI Codex\nStarting up\n"
        task = self.enqueue()
        self.runtime.tick()
        self.assertEqual(self.herdr.count("prompt"), 0)
        self.herdr.terminal_ui[task["name"]] = "OpenAI Codex\n  › Ask Codex to do anything...\n  ? for shortcuts\n"
        self.clock.advance(1)
        self.runtime.tick()
        self.assertEqual(self.herdr.count("prompt"), 0)
        self.clock.advance(1)
        self.runtime.tick()
        probe = self.task(task["id"])
        self.assertEqual(probe["identity_probe"], "sent")
        self.assertEqual(probe["delivery"], "pending")
        prompts = self.herdr.prompts[task["name"]]
        self.assertEqual(len(prompts), 1)
        self.assertTrue(prompts[0].startswith("Session identity handshake only."))
        self.assertIn("SUPER_AGENT_READY " + task["nonce"], prompts[0])
        self.assertNotIn("Original goal:", prompts[0])
        self.assertIn(("read", (task["name"], 80)), self.herdr.calls)

        self.herdr._agents[task["name"]]["agent_status"] = "done"
        for _ in range(3):
            self.clock.advance(2)
            self.runtime.tick()
        self.assertEqual(self.herdr.count("prompt"), 1)
        self.assertIsNone(self.task(task["id"])["session_id"])
        self.herdr._agents[task["name"]]["agent_session"] = {
            "agent": "codex", "kind": "id", "value": session_id(task["name"]),
        }
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["launch"], "confirmed")
        self.assertEqual(self.task(task["id"])["delivery"], "sent")
        self.assertEqual(len(prompts), 2)
        self.assertIn("Original goal:", prompts[1])
        self.assertIn(task["id"], prompts[1])

    def test_existing_session_never_submits_into_menu_unknown_or_localized_ui(self):
        self.bind()
        menus = (
            "› Ask Codex to do anything\nFolder access\nTrust this folder?\n› 1. Trust and continue\n",
            "Permission required\n› 1. Allow once\n  2. Deny\n",
            "› 请输入你的任务\n",
            "› Unknown input screen\n",
        )
        self.herdr.startup_transcript = menus[0]
        task = self.enqueue()
        self.runtime.tick()
        confirmed = self.task(task["id"])
        self.assertIsNotNone(confirmed["session_id"])
        self.assertEqual(confirmed["launch"], "confirmed")
        self.assertEqual(confirmed["delivery"], "pending")
        self.assertEqual(self.herdr.count("prompt"), 0)
        for ui in menus:
            for status in ("idle", "done"):
                with self.subTest(ui=ui, status=status):
                    self.herdr.terminal_ui[task["name"]] = ui
                    self.herdr._agents[task["name"]]["agent_status"] = status
                    self.runtime._submit(task["id"])
                    self.runtime.tick()
                    pending = self.task(task["id"])
                    self.assertEqual(pending["delivery"], "pending")
                    self.assertEqual(pending["errors"], [])
                    self.assertIsNone(pending.get("identity_probe"))
                    self.assertEqual(self.herdr.count("prompt"), 0)
        self.herdr.terminal_ui[task["name"]] = "› Ask Codex to do anything…\n"
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["delivery"], "sent")
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.assertEqual(self.herdr.count("prompt"), 1)
        self.assertIn(task["id"], self.herdr.prompts[task["name"]][0])

    def test_message_never_submits_into_menu_unknown_or_localized_ui(self):
        self.bind()
        task = self.started()
        initial_prompts = self.herdr.count("prompt")
        menus = (
            "› Ask Codex to do anything\nTrust this folder?\n› 1. Trust and continue\n",
            "Permission required\n› 1. Allow once\n",
            "› 请输入你的任务\n",
            "› Unknown input screen\n",
        )
        for index, ui in enumerate(menus):
            for status in ("idle", "done"):
                with self.subTest(ui=ui, status=status):
                    self.herdr.terminal_ui[task["name"]] = ui
                    self.herdr._agents[task["name"]]["agent_status"] = status
                    request_id = "menu-input-" + str(index) + "-" + status
                    before = self.mutation_counts()
                    effect = self.runtime.message(task["id"], "Clarify original task", request_id)
                    self.assertEqual(effect["state"], "failed")
                    self.assertIn("input UI is not confirmed", effect["error"])
                    self.assertEqual(self.mutation_counts(), before)
                    duplicate = self.runtime.message(task["id"], "Clarify original task", request_id)
                    self.assertEqual(duplicate, effect)
                    self.assertEqual(self.herdr.count("prompt"), initial_prompts)
        self.assertFalse(any(event["kind"] == "input.sent" for event in self.runtime.events()))
        self.herdr.terminal_ui[task["name"]] = "› Ask Codex to do anything\n"
        # Restoring a prompt does not silently retry a failed request.
        old = self.runtime.message(task["id"], "Clarify original task", "menu-input-0-idle")
        self.assertEqual(old["state"], "failed")
        self.assertEqual(self.herdr.count("prompt"), initial_prompts)
        sent = self.runtime.message(task["id"], "Clarify original task", "confirmed-input-new-request")
        self.assertEqual(sent["state"], "sent")
        self.assertEqual(self.herdr.count("prompt"), initial_prompts + 1)
        self.assertIn("SUPER_AGENT_INPUT " + sent["nonce"], self.herdr.prompts[task["name"]][-1])

    def test_fake_report_text_is_separate_from_live_terminal_prompt(self):
        self.bind()
        task = self.started()
        report = framed_report(task, summary="The report quotes › Ask Codex to do anything, not an input UI.")
        self.herdr.logs[task["name"]] = report
        self.herdr._agents[task["name"]]["agent_status"] = "done"
        self.herdr.terminal_ui[task["name"]] = "Trust this folder?\n› 1. Trust and continue\n"
        self.assertFalse(self.runtime._codex_input_ready(task["name"]))
        backend = self.codex.read_thread(task["session_id"])
        model_text = [item["text"] for item in backend["turns"][0]["items"] if item["type"] == "agentMessage"]
        self.assertEqual(model_text, [report])
        self.herdr.terminal_ui[task["name"]] = "› Ask Codex to do anything\n"
        self.assertTrue(self.runtime._codex_input_ready(task["name"]))
        self.assertEqual(self.herdr.logs[task["name"]], report)

    def _persist_legacy_busy_start(self, request_id="legacy-busy", details=None):
        """Seed an owned temporary ledger as if an older launcher lost the rejection classification."""
        # Each recovery case needs its own ledger: unresolved resources from a
        # previous negative case must not consume this case's Worker slots.
        self.path = self.root / ("legacy-state-" + request_id)
        self.store = state_store.StateStore(self.path)
        self.herdr = HerdrFake(self.root)
        self.codex = CodexFake(self.herdr)
        self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)
        self.bind()
        self.herdr.shell_startup_busy = True
        task = self.enqueue(request_id)
        self.runtime.tick()
        current = self.task(task["id"])
        pane = current["pane_id"]
        info = self.herdr._processes[pane]
        info.update(foreground_process_group_id=info["shell_pid"], foreground_processes=[])
        self.herdr.shell_startup_busy = False
        if details is None:
            details = json.dumps({
                "argv": ["herdr", "agent", "start", task["name"], "--kind", "codex", "--pane", pane],
                "returncode": 1, "stdout": "",
                "stderr": json.dumps({"error": {"code": "agent_pane_busy"}}),
            })
        with self.store.transaction() as state:
            state["tasks"][task["id"]].update(launch="uncertain", state="uncertain", errors=[{
                "phase": "launch", "message": "Herdr CLI failed", "details": details, "uncertain": True,
            }])
        return self.task(task["id"])

    def test_busy_recovery_adopts_only_exact_owned_token_without_restarting_or_creating(self):
        task = self._persist_legacy_busy_start()
        before = self.mutation_counts()
        self.reopen()
        self.runtime.recover()
        recovered = self.task(task["id"])
        self.assertEqual(recovered["launch"], "pane_created")
        self.assertEqual(recovered["state"], "ready")
        self.assertEqual(recovered["pane_id"], task["pane_id"])
        self.assertEqual(self.mutation_counts(), before)
        self.clock.advance(2)
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["launch"], "confirmed")
        self.assertEqual(self.herdr.count("create_tab"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.assertEqual(self.herdr.count("prompt"), 1)

    def test_busy_recovery_rejects_missing_wrong_or_prefix_only_launch_token(self):
        for index, token_kind in enumerate(("missing", "wrong", "prefix", "suffix")):
            with self.subTest(token=token_kind):
                task = self._persist_legacy_busy_start("legacy-token-" + str(index))
                tokens = {"missing": None, "wrong": "other-task", "prefix": task["name"][:-1],
                          "suffix": task["name"] + "-other"}
                self.herdr._launch_tokens[task["pane_id"]] = tokens[token_kind]
                before = self.mutation_counts()
                self.reopen()
                self.runtime.recover()
                self.runtime.tick()
                self.assertEqual(self.task(task["id"])["launch"], "uncertain")
                self.assertIsNone(self.task(task["id"])["session_id"])
                self.assertEqual(self.mutation_counts(), before)

    def test_busy_recovery_requires_exact_persisted_error_code_not_message_or_malformed_receipt(self):
        details_cases = [
            json.dumps({"stderr": json.dumps({"error": {"code": "agent_pane_busy_extra"}})}),
            json.dumps({"stderr": json.dumps({"error": {"code": "agent_not_ready", "message": "agent_pane_busy"}})}),
            json.dumps({"stderr": "agent_pane_busy"}),
            "agent_pane_busy: not a structured CLI receipt",
        ]
        for index, details in enumerate(details_cases):
            with self.subTest(details=details):
                task = self._persist_legacy_busy_start("legacy-receipt-" + str(index), details)
                before = self.mutation_counts()
                self.reopen()
                self.runtime.recover()
                self.runtime.tick()
                self.assertEqual(self.task(task["id"])["launch"], "uncertain")
                self.assertEqual(self.mutation_counts(), before)

    def test_busy_recovery_does_not_take_pane_occupied_by_another_agent(self):
        task = self._persist_legacy_busy_start()
        self.herdr._install_agent("unrelated-owner", task["pane_id"], "worker")
        before = self.mutation_counts()
        self.reopen()
        self.runtime.recover()
        self.runtime.tick()
        self.assertEqual(self.task(task["id"])["launch"], "uncertain")
        self.assertIsNone(self.task(task["id"])["session_id"])
        self.assertEqual(self.mutation_counts(), before)

    def test_mutation_ack_timeout_does_not_blindly_repeat_after_recover(self):
        for method in ("create_tab", "start_agent", "prompt"):
            with self.subTest(method=method):
                # Use a new independent runtime for each committed-timeout fault.
                path = self.root / ("timeout-" + method)
                self.store = state_store.StateStore(path)
                self.path = path
                self.herdr = HerdrFake(self.root)
                self.codex = CodexFake(self.herdr)
                self.runtime = runtime.Runtime(self.store, self.herdr, self.codex, clock=self.clock)
                self.bind()
                task = self.enqueue()
                self.herdr.fail_once(method, after=True)
                self.attempt(self.runtime.tick)
                before = self.store.snapshot()
                self.reopen()
                self.assertEqual(self.store.snapshot(), before)
                self.attempt(self.runtime.recover)
                for _ in range(3):
                    self.attempt(self.runtime.tick)
                self.assertEqual(self.herdr.count(method), 1)
                self.assertIn(task["id"], self.store.snapshot()["tasks"])
                self.assertLessEqual(self.herdr.count("prompt"), 1)

    def test_complete_matching_report_delivers_but_does_not_accept(self):
        self.bind()
        task = self.started()
        self.delivered(task)
        self.assertNotEqual(self.task(task["id"])["state"], "accepted")
        self.runtime.tick()
        self.assertNotEqual(self.task(task["id"])["state"], "accepted")

    def test_read_report_returns_verified_text_without_accepting_or_consuming(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        before = self.store.snapshot()
        result = self.runtime.read_report(task["id"])
        saved = self.task(task["id"])
        self.assertEqual(result["text"], Path(saved["report_path"]).read_text())
        self.assertEqual(result["sha256"], saved["report_sha256"])
        self.assertEqual(result["report"], saved["report"])
        self.assertEqual(self.store.snapshot(), before)
        self.assertFalse(saved["report_consumed"])
        self.assertEqual(saved["state"], "delivered")

    def test_read_report_rejects_external_path_symlink_and_tampered_report(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        saved = self.task(task["id"])
        path = Path(saved["report_path"])
        text = path.read_text()
        external = self.root / "external.txt"
        external.write_text(text)
        with self.store.transaction() as state:
            state["tasks"][task["id"]]["report_path"] = str(external)
        with self.assertRaises(runtime.RuntimeErrorState):
            self.runtime.read_report(task["id"])
        with self.store.transaction() as state:
            state["tasks"][task["id"]]["report_path"] = str(path)
        path.unlink()
        path.symlink_to(external)
        with self.assertRaises(runtime.RuntimeErrorState):
            self.runtime.read_report(task["id"])
        path.unlink()
        path.write_text(text + "changed")
        with self.assertRaises(runtime.RuntimeErrorState):
            self.runtime.read_report(task["id"])
        self.assertFalse(self.task(task["id"])["report_consumed"])

    def test_read_report_requires_known_task_and_complete_report(self):
        self.bind()
        task = self.started("reviewer")
        for task_id in (task["id"], "00000000-0000-4000-8000-000000000001", "../../arbitrary-file"):
            with self.subTest(task_id=task_id), self.assertRaises(runtime.RuntimeErrorState):
                self.runtime.read_report(task_id)

    def test_invalid_reports_cannot_deliver(self):
        self.bind()
        task = self.started()
        self.herdr._agents[self.agent_name(task)]["agent_status"] = "done"
        valid = framed_report(task)
        body = json.loads(valid.splitlines()[1])
        cases = {
            "no-report": "PASS: done", "truncated": valid.rsplit("\n", 1)[0],
            "duplicate-frame": valid + "\n" + valid,
            "wrong-task": framed_report(task, task_id="other-task"),
            "wrong-nonce": framed_report(task, nonce="other-nonce"),
            "wrong-frame": valid.replace("SA_RESULT_END:" + task["nonce"], "SA_RESULT_END:other"),
            "wrong-revision": framed_report(task, source_revision="unrelated-source"),
            "not-complete": framed_report(task, status="running"),
            "bad-verdict": framed_report(task, verdict="SUCCESS"),
            "bad-schema": framed_report(task, schema_version=2),
            "nonlist-findings": framed_report(task, findings="none"),
            "nonlist-evidence": framed_report(task, evidence="none"),
            "nonlist-jobs": framed_report(task, background_jobs="none"),
        }
        for key in body:
            incomplete = dict(body)
            del incomplete[key]
            cases["missing-" + key] = valid.replace(valid.splitlines()[1], json.dumps(incomplete))
        # Last-value-wins parsing would accept this forged duplicate task key.
        duplicate = '{"task_id":"forged",' + valid.splitlines()[1][1:]
        cases["duplicate-json-key"] = valid.replace(valid.splitlines()[1], duplicate)
        for label, text in cases.items():
            with self.subTest(case=label):
                self.attempt(self.runtime.collect, task["id"], report_text=text)
                self.assertNotIn(self.task(task["id"])["state"], {"delivered", "accepted"})
        # Refusal of garbage must not make a later genuine report uncollectable.
        self.delivered(task)

    def test_input_change_during_review_invalidates_old_report(self):
        self.bind()
        task = self.started("reviewer")
        self.herdr._agents[self.agent_name(task)]["agent_status"] = "done"
        old_report = framed_report(task)
        self.input.write_text("source v2\n", encoding="utf-8")
        self.attempt(self.runtime.collect, task["id"], report_text=old_report)
        self.assertNotIn(self.task(task["id"])["state"], {"delivered", "accepted"})

    def test_source_revision_tracks_content_not_only_path(self):
        self.bind()
        first = self.enqueue()
        self.input.write_text("source v2\n", encoding="utf-8")
        second = self.enqueue("second")
        self.assertIsInstance(first["source_revision"], str)
        self.assertNotEqual(first["source_revision"], second["source_revision"])

    def test_done_status_without_report_is_not_delivery(self):
        self.bind()
        task = self.started()
        self.herdr._agents[self.agent_name(task)]["agent_status"] = "done"
        self.attempt(self.runtime.collect, task["id"])
        self.assertNotEqual(self.task(task["id"])["state"], "delivered")

    def test_collect_refuses_a_report_from_a_replacement_session(self):
        self.bind()
        task = self.started()
        name = self.agent_name(task)
        self.herdr._agents[name]["agent_status"] = "done"
        self.herdr._agents[name]["agent_session"]["value"] = session_id("replacement")
        self.attempt(self.runtime.collect, task["id"], report_text=framed_report(task))
        self.assertNotIn(self.task(task["id"])["state"], {"delivered", "accepted"})

    def test_repeated_collection_is_idempotent_and_does_not_redeliver(self):
        self.bind()
        task = self.started()
        self.delivered(task)
        before = self.store.snapshot()
        self.runtime.collect(task["id"], report_text=framed_report(task))
        self.assertEqual(self.store.snapshot(), before)

    def test_cleanup_without_complete_report_never_exits_archives_or_closes(self):
        self.bind()
        task = self.started("reviewer")
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.herdr.count("exit_agent"), 0)
        self.assertEqual(self.herdr.count("close_pane") + self.herdr.count("close_tab"), 0)
        self.assertEqual(self.codex.calls, [])

    def test_cleanup_refuses_reported_background_even_if_confirmation_true(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task, background_jobs=[{"pid": 99999, "command": "offline-job"}])
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.herdr.count("exit_agent"), 0)
        self.assertEqual(self.codex.calls, [])
        self.assertEqual(self.herdr.count("close_pane") + self.herdr.count("close_tab"), 0)

    def test_cleanup_requires_exit_confirmation_before_archive_and_close(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        self.herdr.exit_stays_running = True
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertGreaterEqual(self.herdr.count("exit_agent"), 1)
        self.assertEqual(self.codex.calls, [])
        self.assertEqual(self.herdr.count("close_pane") + self.herdr.count("close_tab"), 0)

    def test_cleanup_session_mismatch_refuses_all_mutation(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        name = self.agent_name(task)
        self.herdr._agents[name]["agent_session"]["value"] = session_id("replacement")
        before = self.mutation_counts()
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])

    def test_cleanup_requested_exit_waits_for_metadata_settling_then_finishes_owned_review(self):
        self.bind()
        worker = self.started()
        reviewer = self.started("reviewer", "review-exit-settling", parent_task=worker["id"])
        self.delivered(reviewer)
        self.herdr.exit_stays_running = True
        self.herdr.exit_clears_session = True
        first = self.runtime.cleanup(reviewer["id"])
        self.assertEqual(first["status"], "exit_pending")
        exiting = self.task(reviewer["id"])
        self.assertEqual(exiting["exit"], "requested")
        self.assertEqual(exiting["session_id"], reviewer["session_id"])
        self.assertNotIn("agent_session", self.herdr._agents[reviewer["name"]])
        before = self.mutation_counts()
        self.reopen()
        for automatic in (False, True):
            waiting = self.runtime.cleanup(reviewer["id"], _automatic=automatic)
            self.assertEqual(waiting["status"], "exit_pending")
            self.assertEqual(self.mutation_counts(), before)
            self.assertEqual(self.codex.calls, [])
            self.assertEqual(self.task(reviewer["id"])["errors"], [])
            self.assertEqual(self.task(reviewer["id"])["exit"], "requested")

        # Even a returned shell is not permission to archive while the
        # identity-less Agent row is still settling.
        process = self.herdr._processes[reviewer["pane_id"]]
        process.update(foreground_process_group_id=process["shell_pid"], foreground_processes=[])
        self.assertEqual(self.runtime.cleanup(reviewer["id"])["status"], "exit_pending")
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])
        del self.herdr._agents[reviewer["name"]]
        cleaned = self.runtime.cleanup(reviewer["id"])
        for phase in ("exit", "archive", "close"):
            self.assertEqual(cleaned[phase], "confirmed")
        self.assertEqual(self.herdr.count("exit_agent"), 1)
        self.assertEqual(self.codex.calls, [reviewer["session_id"]])
        self.assertEqual([args[0] for method, args in self.herdr.calls if method == "close_pane"],
                         [reviewer["pane_id"]])
        self.assertIn(worker["pane_id"], self.herdr._panes)
        self.assertIn(self.herdr.MAIN_PANE, self.herdr._panes)

    def test_cleanup_requested_exit_still_refuses_nonempty_different_session(self):
        self.bind()
        reviewer = self.started("reviewer")
        self.delivered(reviewer)
        self.herdr.exit_stays_running = True
        self.assertEqual(self.runtime.cleanup(reviewer["id"])["status"], "exit_pending")
        self.herdr._agents[reviewer["name"]]["agent_session"]["value"] = session_id("replacement-during-exit")
        before = self.mutation_counts()
        result = self.runtime.cleanup(reviewer["id"])
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertIn("different Agent Session", result["reason"])
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])
        self.assertEqual(self.task(reviewer["id"])["exit"], "requested")

    def test_cleanup_missing_session_before_exit_request_is_not_treated_as_settling(self):
        self.bind()
        reviewer = self.started("reviewer")
        self.delivered(reviewer)
        self.herdr._agents[reviewer["name"]].pop("agent_session")
        before = self.mutation_counts()
        result = self.runtime.cleanup(reviewer["id"])
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertIn("different Agent Session", result["reason"])
        self.assertEqual(self.task(reviewer["id"])["exit"], "pending")
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])

    def test_cleanup_pane_mismatch_refuses_all_mutation(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        self.herdr._agents[self.agent_name(task)]["pane_id"] = self.herdr.MAIN_PANE
        before = self.mutation_counts()
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])

    def test_cleanup_checks_exact_identity_even_when_pane_already_returned_to_shell(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        name = self.agent_name(task)
        agent = self.herdr._agents[name]
        process = self.herdr._processes[agent["pane_id"]]
        process["foreground_process_group_id"] = process["shell_pid"]
        process["foreground_processes"] = []
        agent["agent_session"]["value"] = session_id("replacement-after-exit")
        before = self.mutation_counts()
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.codex.calls, [])
        self.assertEqual(self.mutation_counts(), before)

    def test_exit_ack_timeout_can_be_reconciled_without_duplicate_exit(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        self.herdr.fail_once("exit_agent", after=True)
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.codex.calls, [])
        self.reopen()
        self.runtime.cleanup(task["id"], confirm_no_background=True)
        self.assertEqual(self.herdr.count("exit_agent"), 1)
        self.assertEqual(len(self.codex.calls), 1)
        self.assertEqual(self.herdr.count("close_pane") + self.herdr.count("close_tab"), 1)

    def test_close_ack_timeout_recovers_without_duplicate_archive_or_close(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        self.herdr.fail_once("close_pane", after=True)
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.reopen()
        self.runtime.recover()
        self.runtime.cleanup(task["id"], confirm_no_background=True)
        self.assertEqual(self.herdr.count("close_pane"), 1)
        self.assertEqual(len(self.codex.calls), 1)

    def test_cleanup_reviewer_never_closes_reviewed_worker_or_main(self):
        self.bind()
        worker = self.started()
        worker_pane = self.herdr._agents[self.agent_name(worker)]["pane_id"]
        reviewer = self.dispatch(self.legacy_review("review", worker))
        self.delivered(reviewer)
        reviewer_agent = self.herdr._agents[self.agent_name(reviewer)]
        self.runtime.cleanup(reviewer["id"], confirm_no_background=True)
        self.assertEqual(self.codex.calls, [reviewer_agent["agent_session"]["value"]])
        self.assertEqual([args[0] for method, args in self.herdr.calls if method == "close_pane"],
                         [reviewer_agent["pane_id"]])
        self.assertEqual(self.herdr.count("close_tab"), 0)
        self.assertIn(worker_pane, self.herdr._panes)
        self.assertIn(self.herdr.MAIN_PANE, self.herdr._panes)

    def test_archive_failure_still_closes_owned_pane_and_retries_without_reclose(self):
        self.bind()
        worker = self.started()
        task = self.started("reviewer", "review", parent_task=worker["id"])
        self.delivered(task)
        sid = self.herdr._agents[self.agent_name(task)]["agent_session"]["value"]
        self.codex.failures = 1
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.codex.calls, [sid])
        self.assertEqual(self.herdr.count("close_pane"), 1)
        failed_state = self.store.snapshot()
        self.reopen()
        self.assertEqual(self.store.snapshot(), failed_state)
        self.runtime.cleanup(task["id"], confirm_no_background=True)
        self.assertEqual(self.codex.calls, [sid, sid])
        self.assertIn(sid, self.codex.archived)
        self.assertEqual(self.herdr.count("close_pane"), 1)
        self.assertEqual(self.herdr.count("exit_agent"), 1)

    def test_cleanup_nonowned_and_main_panes_are_never_closed(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        # Ownership is part of the persisted task contract, not agent_status.
        with self.store.transaction() as state:
            state["tasks"][task["id"]]["owned"] = False
        before = self.mutation_counts()
        self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
        self.assertEqual(self.mutation_counts(), before)
        self.assertEqual(self.codex.calls, [])
        self.assertIn(self.herdr.MAIN_PANE, self.herdr._panes)

    def test_cleanup_rejects_ledger_resources_identifying_main(self):
        self.bind()
        task = self.started("reviewer")
        self.delivered(task)
        original = self.task(task["id"])
        for field, value in (("pane_id", self.herdr.MAIN_PANE),
                             ("session_id", self.herdr.MAIN_SESSION)):
            with self.subTest(field=field):
                with self.store.transaction() as state:
                    state["tasks"][task["id"]] = {**original, field: value}
                before = self.mutation_counts()
                self.attempt(self.runtime.cleanup, task["id"], confirm_no_background=True)
                self.assertEqual(self.mutation_counts(), before)
                self.assertEqual(self.codex.calls, [])

    def test_pause_persists_and_blocks_start_even_after_recover(self):
        self.bind()
        task = self.enqueue()
        self.runtime.pause(True)
        self.reopen()
        self.runtime.recover()
        self.runtime.tick()
        self.assertTrue(self.store.snapshot()["paused"])
        self.assertEqual(self.herdr.count("start_agent"), 0)
        self.assertEqual(self.herdr.count("prompt"), 0)
        self.runtime.pause(False)
        self.dispatch(task)

    def test_stop_persists_and_cannot_be_undone_by_pause_false_or_recover(self):
        self.bind()
        self.enqueue()
        self.runtime.stop()
        self.reopen()
        self.attempt(self.runtime.pause, False)
        self.runtime.recover()
        self.runtime.tick()
        self.assertTrue(self.store.snapshot()["stopped"])
        self.assertEqual(self.herdr.count("start_agent"), 0)
        self.assertEqual(self.herdr.count("prompt"), 0)

    def test_recover_keeps_live_task_without_restarting_or_resubmitting(self):
        self.bind()
        task = self.started()
        before = self.mutation_counts()
        self.reopen()
        self.runtime.recover()
        self.runtime.tick()
        self.assertEqual(self.mutation_counts(), before)
        self.assertIn(task["id"], self.store.snapshot()["tasks"])

    def test_recover_missing_agent_does_not_spawn_replacement_work(self):
        self.bind()
        task = self.started()
        del self.herdr._agents[self.agent_name(task)]
        before = self.mutation_counts()
        self.reopen()
        self.runtime.recover()
        self.attempt(self.runtime.tick)
        self.assertEqual(self.mutation_counts(), before)
        self.assertIn(task["id"], self.store.snapshot()["tasks"])

    def test_running_task_timeout_does_not_resubmit_prompt(self):
        self.bind()
        task = self.started(timeout=5)
        self.clock.advance(6)
        self.attempt(self.runtime.tick)
        self.reopen()
        self.attempt(self.runtime.recover)
        self.attempt(self.runtime.tick)
        self.assertEqual(self.herdr.count("prompt"), 1)
        self.assertEqual(self.herdr.count("start_agent"), 1)
        self.assertIn(task["id"], self.store.snapshot()["tasks"])

    def test_router_decision_requires_delivered_report_and_existing_evidence(self):
        self.bind()
        task = self.started()
        self.attempt(self.runtime.decide, task["id"], "accepted", [str(self.evidence)])
        self.assertNotEqual(self.task(task["id"])["state"], "accepted")
        self.delivered(task)
        self.attempt(self.runtime.decide, task["id"], "accepted", [str(self.root / "missing")])
        self.assertNotEqual(self.task(task["id"])["state"], "accepted")
        self.runtime.decide(task["id"], "accepted", [str(self.evidence)])
        self.assertEqual(self.task(task["id"])["state"], "accepted")

    def test_decision_cannot_accept_a_previously_delivered_stale_revision(self):
        self.bind()
        task = self.started()
        self.delivered(task)
        self.input.write_text("source v2\n", encoding="utf-8")
        self.attempt(self.runtime.decide, task["id"], "accepted", [str(self.evidence)])
        self.assertNotEqual(self.task(task["id"])["state"], "accepted")

    def test_rejection_can_retire_needs_fix_after_source_change_and_unblock_finish(self):
        self.bind()
        task = self.started()
        self.delivered(task, verdict="FAIL", findings=["The implementation needs a fix."])
        self.runtime.decide(task["id"], "needs_fix", [str(self.evidence)])
        held = self.runtime.cleanup(task["id"], confirm_no_background=True)
        self.assertEqual(held["status"], "awaiting_router_acceptance")
        old = self.task(task["id"])
        self.input.write_text("source v2: repaired implementation\n", encoding="utf-8")
        self.reopen()
        rejected = self.runtime.decide(task["id"], "rejected", [str(self.evidence)])
        self.assertEqual(rejected["state"], "rejected")
        self.assertTrue(rejected["report_consumed"])
        self.assertEqual(rejected["report"], old["report"])
        self.assertEqual(rejected["report_sha256"], old["report_sha256"])
        self.assertEqual(rejected["source_revision"], old["source_revision"])
        self.assertEqual(rejected["delivered_files"], old["delivered_files"])
        self.assertEqual(rejected["decision_evidence"][0]["path"], str(self.evidence))
        self.runtime.cleanup(task["id"], confirm_no_background=True)
        result = self.runtime.finish({criterion["id"]: [str(self.evidence)] for criterion in self.criteria})
        self.assertEqual(result["state"], "complete")

    def test_non_rejection_decisions_still_refuse_changed_delivered_inputs(self):
        self.bind()
        task = self.started()
        self.delivered(task)
        self.input.write_text("source v2\n", encoding="utf-8")
        before = self.task(task["id"])
        events = self.runtime.events()
        for decision in ("accepted", "needs_fix", "blocked"):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(ValueError, "stale inputs"):
                    self.runtime.decide(task["id"], decision, [str(self.evidence)])
                self.assertEqual(self.task(task["id"]), before)
                self.assertEqual(self.runtime.events(), events)

    def test_stale_rejection_still_requires_complete_intact_report_and_evidence(self):
        self.bind()
        task = self.started()
        with self.assertRaisesRegex(ValueError, "complete delivered report"):
            self.runtime.decide(task["id"], "rejected", [str(self.evidence)])
        self.delivered(task)
        self.input.write_text("source v2\n", encoding="utf-8")
        before = self.task(task["id"])
        for evidence in ([], [str(self.root / "missing-rejection-evidence")]):
            with self.subTest(evidence=evidence):
                with self.assertRaises(ValueError):
                    self.runtime.decide(task["id"], "rejected", evidence)
                self.assertEqual(self.task(task["id"]), before)
        report = Path(before["report_path"])
        report.write_text(report.read_text(encoding="utf-8") + "\ntampered report\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Saved complete report"):
            self.runtime.decide(task["id"], "rejected", [str(self.evidence)])
        self.assertEqual(self.task(task["id"]), before)

    def test_finish_cannot_use_reviewer_pass_or_partial_criteria(self):
        self.bind()
        reviewer = self.started("reviewer")
        self.delivered(reviewer)
        for evidence in ({}, {"tests": [str(self.evidence)]},
                         {"tests": [str(self.evidence)], "delivery": [str(self.root / "missing")]},
                         {"tests": [str(self.evidence)], "delivery": [str(self.evidence)]}):
            with self.subTest(evidence=evidence):
                self.attempt(self.runtime.finish, evidence)
                self.assertEqual(self.store.snapshot()["goal"]["state"], "active")
        self.assertNotEqual(self.task(reviewer["id"])["state"], "accepted")

    def test_finish_with_all_criteria_evidence_stops_further_start(self):
        self.bind()
        result = self.runtime.finish({criterion["id"]: [str(self.evidence)] for criterion in self.criteria})
        self.assertIsInstance(result, dict)
        self.assertEqual(self.store.snapshot()["goal"]["state"], "complete")
        self.runtime.tick()
        self.assertEqual(self.herdr.count("start_agent"), 0)

    def test_events_are_ordered_durable_and_ack_does_not_delete_history(self):
        self.bind()
        self.enqueue()
        self.runtime.pause(True)
        events = self.runtime.events()
        self.assertTrue(events)
        seqs = [event["seq"] for event in events]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertEqual(self.runtime.events(after=seqs[0]), [event for event in events if event["seq"] > seqs[0]])
        self.runtime.ack(seqs[-1])
        self.reopen()
        self.assertEqual(self.runtime.events(), events)


if __name__ == "__main__":
    unittest.main(verbosity=2)
